"""Adapter that answers outlook-cli's mail verbs through a Microsoft Graph CLI.

An alternative backend for `run_outlook_cli`, chosen with SB_MAIL_BACKEND (see
outlook_cli.py). The Graph CLI is a separate binary set by GRAPH_CLI_PATH, signed in
with its own app registration and refresh token, so it renews without a browser. Its
command shape:

    mail list --folder F [--after T] [--before T] --top N [--skip N] --json
        -> {"data": [{"id", "date", "subject", "from", "read", "attachments", ...}],
            "nextSkip": N | null}
    mail read <id> --full --json              -> {"data": <Graph message, camelCase>}
    mail attachments list <id> --json
        -> {"data": [{"id", "name", "contentType", "size", "inline", "contentId"}]}
    mail attachments download <id> --out D [--force] --json
        -> {"data": {"saved": [{"name", "path", "size"}], "skipped": [{"name", "reason"}]}}
    status --json                             -> exit 0 when signed in
    exit 2 means sign in again; exit 1 is every other failure.

Callers read outlook-cli's output: Outlook REST v2.0, PascalCase. Graph has the same
schema in camelCase and the same Exchange item ids, so the translation is a key
rename plus a few verb-level emulations below. What it cannot answer faithfully raises
GraphCliUnsupported, and the dispatcher sends that call to outlook-cli instead:

  - calendar verbs: calendar_graph.py reads them, for the SB_CAL_BACKEND shadow only;
  - get-mail --body text;
  - get-mail --body none, outlook-cli's way to list a message's attachments, unless
    SB_GRAPH_ATTACH_LIST=1: no shadow has compared it. With the switch, still refused when
    a row has no content type: the listing (2.8.1) does not say what an attachment is;
  - a listing whose fields go beyond the native ones and which is larger than
    SB_GRAPH_ENRICH_MAX (default 2000): each such message costs one read.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PAGE = 1000  # the Graph CLI's largest page
DEFAULT_ENRICH_MAX = 2000
_CACHE_MAX = 4000

# Fields a listing row carries without a read, and how to get each from it.
_NATIVE = {
    "Id": lambda r: r.get("id"),
    "ReceivedDateTime": lambda r: r.get("date"),
    "Subject": lambda r: r.get("subject"),
    "HasAttachments": lambda r: r.get("attachments") == "yes",
    "IsRead": lambda r: r.get("read") == "yes",
}

# Full reads kept for the get-mail that follows a listing in the same run.
_READ_CACHE: dict[str, dict] = {}
_CACHE_LOCK = threading.Lock()

# Ids a listing left out because Exchange no longer had them at read time, for the
# dispatcher to log as `vanished` (take_vanished). Per thread: listings run in parallel.
_VANISHED = threading.local()


def take_vanished() -> list[str]:
    """The ids the last call on this thread dropped as vanished, then forgotten."""
    ids = list(getattr(_VANISHED, "ids", None) or [])
    _VANISHED.ids = []
    return ids


class GraphCliError(Exception):
    def __init__(self, exit_code: int, stderr: str):
        self.exit_code = exit_code
        self.stderr = stderr
        super().__init__(f"graph cli exit {exit_code}: {stderr}")


class GraphCliAuthRequired(GraphCliError):
    """Exit 2: signing in again fixes it."""

    def __init__(self, stderr: str):
        super().__init__(2, stderr)


class GraphCliUnsupported(GraphCliError):
    """A call this adapter cannot answer in outlook-cli's shape."""

    def __init__(self, reason: str):
        super().__init__(-1, reason)


def _binary() -> str:
    path = os.environ.get("GRAPH_CLI_PATH")
    if not path:
        raise GraphCliUnsupported("GRAPH_CLI_PATH is not set")
    return path


def _spawn(cmd: list[str], timeout_sec: int, env: dict) -> subprocess.CompletedProcess:
    """Run the CLI with stdout going to a file, never a pipe.

    Into a pipe, the Graph CLI sometimes exits 0 having written only the first 64 KiB
    (2 runs in 5 on a 168 KB listing, 2026-11-06); into a file it wrote all of it 20
    times in 20. A cut listing never parses, so it would fail loudly, but it would
    fail every large page at random."""
    with tempfile.TemporaryFile() as out:
        res = subprocess.run(
            cmd, stdout=out, stderr=subprocess.PIPE, timeout=timeout_sec, check=False, env=env
        )
        out.seek(0)
        stdout = out.read().decode("utf-8", errors="replace")
    stderr = (
        res.stderr.decode("utf-8", errors="replace")
        if isinstance(res.stderr, bytes)
        else (res.stderr or "")
    )
    return subprocess.CompletedProcess(cmd, res.returncode, stdout, stderr)


def _run(args: list[str], timeout_sec: int, unwrap: bool = True) -> Any:
    cmd = [_binary(), *args, "--json"]
    # Plain dates are read in the CLI's own zone; every bound we pass carries a Z,
    # and TZ pins the rest, so the window means the same on every host.
    env = {**os.environ, "TZ": "UTC"}
    try:
        res = _spawn(cmd, timeout_sec=timeout_sec, env=env)
    except FileNotFoundError as e:
        raise GraphCliUnsupported(f"graph cli not found at {cmd[0]}") from e
    if res.returncode == 2:
        raise GraphCliAuthRequired(res.stderr.strip())
    if res.returncode != 0:
        raise GraphCliError(res.returncode, res.stderr.strip())
    try:
        out = json.loads(res.stdout)
    except json.JSONDecodeError:
        out = json.JSONDecoder().raw_decode(res.stdout.lstrip())[0]
    if unwrap and isinstance(out, dict) and "data" in out:
        return out["data"]
    return out


def failure(e: Exception) -> dict:
    """A failed shadow read as a log may hold it: its kind and exit code, never its text,
    which can name a person, a site or a file. `unavailable`: the Graph CLI cannot run at
    all (signed out, or not installed), so nothing was compared."""
    outcome = "error"
    if isinstance(e, GraphCliAuthRequired):
        outcome, reason = "unavailable", "auth"
    elif isinstance(e, GraphCliUnsupported):
        outcome, reason = "unavailable", "missing"
    elif isinstance(e, GraphCliError):
        if e.exit_code == 4:
            reason = "temporary"  # a timeout, throttling or a 5xx, after the CLI's retries
        elif "403" in e.stderr:
            reason = "access"
        elif "404" in e.stderr or "not found" in e.stderr.lower() or "NotFound" in e.stderr:
            reason = "not_found"
        else:
            reason = "error"
    elif isinstance(e, subprocess.TimeoutExpired):
        reason = "timeout"
    else:
        reason = "unexpected"
    event: dict[str, Any] = {"outcome": outcome, "reason": reason, "error": type(e).__name__}
    if isinstance(e, GraphCliError):
        event["exit_code"] = e.exit_code
    return event


def _pascal(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            (k if k.startswith("@") else k[:1].upper() + k[1:]): _pascal(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_pascal(v) for v in value]
    return value


def _to_outlook(msg: dict) -> dict:
    out = _pascal(msg)
    # Enum values are camelCase in Graph and PascalCase in Outlook REST v2.0.
    for key in ("Importance", "InferenceClassification"):
        if isinstance(out.get(key), str):
            out[key] = out[key][:1].upper() + out[key][1:]
    flag = out.get("Flag")
    if isinstance(flag, dict) and isinstance(flag.get("FlagStatus"), str):
        flag["FlagStatus"] = flag["FlagStatus"][:1].upper() + flag["FlagStatus"][1:]
    body = out.get("Body")
    if isinstance(body, dict) and isinstance(body.get("ContentType"), str):
        body["ContentType"] = {"html": "HTML", "text": "Text"}.get(
            body["ContentType"].lower(), body["ContentType"]
        )
    return out


def _utc(stamp: str) -> str:
    dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _flags(args: list[str]) -> tuple[list[str], dict[str, str | bool]]:
    positional: list[str] = []
    flags: dict[str, str | bool] = {}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            if i + 1 < len(args) and not args[i + 1].startswith("--"):
                flags[a[2:]] = args[i + 1]
                i += 2
                continue
            flags[a[2:]] = True
        else:
            positional.append(a)
        i += 1
    return positional, flags


def _read(message_id: str, timeout_sec: int) -> dict:
    with _CACHE_LOCK:
        hit = _READ_CACHE.get(message_id)
    if hit is not None:
        return hit
    msg = _to_outlook(_run(["mail", "read", message_id, "--full"], timeout_sec))
    with _CACHE_LOCK:
        if len(_READ_CACHE) >= _CACHE_MAX:
            _READ_CACHE.clear()
        _READ_CACHE[message_id] = msg
    return msg


# Exchange's answer for an item that is no longer there (moved to another folder, or
# deleted); the Graph CLI exits 1 with it, as it does for every other failure.
_GONE_MARKERS = ("not found in the store", "ErrorItemNotFound", "itemNotFound")


def says_gone(stderr: str) -> bool:
    return any(m in stderr for m in _GONE_MARKERS)


def _gone(e: GraphCliError) -> bool:
    return type(e) is GraphCliError and says_gone(e.stderr)


def _enrich(rows: list[dict], fields: list[str], timeout_sec: int) -> list[dict]:
    """One read per row for the fields a listing lacks.

    A message moved or deleted between the listing and its read is left out, as a
    listing taken a moment later would leave it out: on the VPS (2026-11-09 10:13Z)
    one such message failed the whole listing. Any other failure still fails it."""
    out = []
    for r in rows:
        try:
            msg = _read(r["id"], timeout_sec)
        except GraphCliError as e:
            if _gone(e):
                _VANISHED.ids = [*(getattr(_VANISHED, "ids", None) or []), r["id"]]
                continue
            raise
        out.append({f: msg.get(f) for f in fields})
    return out


def _is_inline(row: dict) -> bool:
    return row.get("inline") in ("yes", True)


def _attachment_list(message_id: str, timeout_sec: int) -> list[dict]:
    """The message's attachments as outlook-cli's get-mail embeds them, all of them files."""
    rows = _run(["mail", "attachments", "list", message_id], timeout_sec) or []
    if any(not r.get("contentType") for r in rows):
        raise GraphCliUnsupported("an attachment whose type the listing does not give")
    return [
        {
            "@odata.type": "#Microsoft.OutlookServices.FileAttachment",
            "Id": r.get("id"),
            "Name": r.get("name"),
            "ContentType": r.get("contentType"),
            "Size": r.get("size"),
            "IsInline": _is_inline(r),
            "ContentId": r.get("contentId") or None,
        }
        for r in rows
    ]


def _get_mail(pos: list[str], flags: dict, timeout_sec: int) -> dict:
    body = flags.get("body", "html")
    if body == "none" and os.environ.get("SB_GRAPH_ATTACH_LIST") == "1":
        attachments = _attachment_list(pos[0], timeout_sec)
        msg = {k: v for k, v in _read(pos[0], timeout_sec).items() if k != "Body"}
        return {**msg, "Attachments": attachments}
    if body != "html":
        raise GraphCliUnsupported(f"get-mail --body {body}")
    return dict(_read(pos[0], timeout_sec))


def _list_mail(flags: dict, timeout_sec: int) -> list[dict]:
    fields = [f for f in str(flags.get("select") or "Id").split(",") if f]
    folder = str(flags.get("folder") or "Inbox")
    base = ["mail", "list", "--folder", folder]
    if isinstance(flags.get("since"), str):
        base += ["--after", _utc(flags["since"])]
    if isinstance(flags.get("until"), str):
        base += ["--before", _utc(flags["until"])]

    if flags.get("all"):
        limit = int(flags.get("max") or 100_000)
        page = PAGE
    else:
        limit = int(flags.get("top") or 10)
        page = min(limit, PAGE)

    rows: list[dict] = []
    seen: set[str] = set()
    skip = 0
    while len(rows) < limit:
        args = [*base, "--top", str(page)] + (["--skip", str(skip)] if skip else [])
        out = _run(args, timeout_sec, unwrap=False)
        data = out.get("data", []) if isinstance(out, dict) else out
        for r in data or []:
            if r.get("id") and r["id"] not in seen:
                seen.add(r["id"])
                rows.append(r)
        nxt = out.get("nextSkip") if isinstance(out, dict) else None
        if not flags.get("all") or not nxt or not data:
            break
        skip = int(nxt)
    rows = rows[:limit]

    if all(f in _NATIVE for f in fields):
        return [{f: _NATIVE[f](r) for f in fields} for r in rows]

    cap = int(os.environ.get("SB_GRAPH_ENRICH_MAX") or DEFAULT_ENRICH_MAX)
    if len(rows) > cap:
        raise GraphCliUnsupported(f"{len(rows)} messages need a read each (cap {cap})")
    return _enrich(rows, fields, timeout_sec)


def _inline_saves(listed: list[dict], saved: list[dict]) -> set[int]:
    """Positions in `saved` of the inline attachments.

    A saved row that says so, or carries an id the listing has, is taken at its word. In
    2.8.1 it has neither, only the attachment's own name and size, so it is found in the
    listing by those. Where an inline and a real attachment share both, the order decides,
    the same in the two answers; when a copy is missing the order says nothing and the file
    is kept."""
    by_id = {a["id"]: _is_inline(a) for a in listed if a.get("id")}
    known = {i: _is_inline(s) for i, s in enumerate(saved) if s.get("inline") is not None}
    known |= {i: by_id[s["id"]] for i, s in enumerate(saved) if s.get("id") in by_id}
    if len(known) == len(saved):
        return {i for i, inline in known.items() if inline}
    out: set[int] = set()
    for key in {(s.get("name"), s.get("size")) for s in saved}:
        at = [i for i, s in enumerate(saved) if (s.get("name"), s.get("size")) == key]
        rows = [a for a in listed if (a.get("name"), a.get("size")) == key]
        rows = rows or [a for a in listed if a.get("name") == key[0]]
        flags = [_is_inline(a) for a in rows]
        if flags and all(flags):
            out.update(at)
        elif len(flags) == len(at):
            out.update(i for i, inline in zip(at, flags, strict=True) if inline)
    return out


def _download(pos: list[str], flags: dict, timeout_sec: int) -> dict:
    msg_id = pos[0]
    out_dir = str(flags.get("out") or ".")
    listed: list[dict] = []
    if not flags.get("include-inline"):
        listed = _run(["mail", "attachments", "list", msg_id], timeout_sec) or []
    args = ["mail", "attachments", "download", msg_id, "--out", out_dir]
    if flags.get("overwrite"):
        args.append("--force")
    res = _run(args, timeout_sec) or {}
    saved, skipped = [], []
    rows = res.get("saved", []) if isinstance(res, dict) else []
    inline = _inline_saves(listed, rows)
    for i, s in enumerate(rows):
        path = Path(s.get("path") or Path(out_dir) / s.get("name", ""))
        if i in inline:
            path.unlink(missing_ok=True)
            skipped.append({"name": s.get("name"), "reason": "inline"})
            continue
        size = path.stat().st_size if path.exists() else s.get("size")
        saved.append({"name": s.get("name"), "path": str(path), "size": size})
    return {"messageId": msg_id, "outDir": out_dir, "saved": saved, "skipped": skipped}


def translate(args: list[str], timeout_sec: int = 60) -> Any:
    """Answer one outlook-cli invocation through the Graph CLI, in outlook-cli's shape."""
    if not args:
        raise GraphCliUnsupported("no verb")
    verb, rest = args[0], [a for a in args[1:] if a not in ("--json", "--no-auto-reauth")]
    _binary()
    pos, flags = _flags(rest)
    _VANISHED.ids = []
    if verb == "auth-check":
        _run(["status"], timeout_sec)
        return {"ok": True}
    if verb == "get-mail" and pos:
        return _get_mail(pos, flags, timeout_sec)
    if verb == "list-mail":
        return _list_mail(flags, timeout_sec)
    if verb == "download-attachments" and pos:
        return _download(pos, flags, timeout_sec)
    raise GraphCliUnsupported(verb)
