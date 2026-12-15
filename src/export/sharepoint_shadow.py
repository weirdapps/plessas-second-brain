"""The SharePoint shadow: read again through the Graph CLI what sharepoint-cli just read, and compare.

sharepoint_fetcher.py calls `after_get` once `sharepoint-cli get` has fetched a file, and
`after_page` once `sharepoint-cli page` has read an intranet page. With SB_SP_SHADOW on, the
Graph CLI reads the same link:

  get   `files info <url>` for the name and `files download <url> --output <tmp>` for the
        bytes, into a temporary directory that is deleted. Compared: the name the file is
        stored under, its size and its sha256 (`name`, `size`, `hash`).
  page  `sites pages read <url> --format html`. Compared as the store keys and keeps a page
        (src/extract/sharepoint_ingest.py ingest_page): the title, the lower-cased decoded
        path, and the text html_to_text makes of the HTML (`title`, `path`, `text`).

Nothing is written to brain.db or the attachments tree, and the real result is never
touched. A read sharepoint-cli failed is not repeated.

A process compares at most SB_SP_SHADOW_MAX reads (default 5), and none after a lost login,
a missing Graph CLI or a timeout. Each Graph call may take CALL_TIMEOUT_S. A repeat that fails
leaves an `error` line, one whose Graph CLI is signed out or not installed an `unavailable`
line, and changes nothing for the caller.

One line per read goes to data/sharepoint_backend_events.jsonl: the verb, outcome, the kinds
of difference, sizes and short hashes. A link, a file name, a title and a text can each carry
personal data, so each is hashed, and an error is recorded by its kind alone.
`brain sharepoint-backend-report` counts the lines.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from src.store.file_hashes import sha256_of_file

logger = logging.getLogger(__name__)

EVENTS = "sharepoint_backend_events.jsonl"
DEFAULT_MAX = 5
CALL_TIMEOUT_S = 30
GRAPH, SHAREPOINT = "graph", "sharepoint-cli"

# What a difference can be, as the report names it, by verb.
KINDS = {"get": ("name", "size", "hash"), "page": ("title", "path", "text")}

_LOCK = threading.Lock()
_compared = 0


def enabled() -> bool:
    return (os.environ.get("SB_SP_SHADOW") or "").strip().lower() in {"1", "true", "yes", "on"}


def cap() -> int:
    """Reads one process may compare; a value that is no number is the default."""
    try:
        return max(0, int(os.environ.get("SB_SP_SHADOW_MAX") or DEFAULT_MAX))
    except ValueError:
        return DEFAULT_MAX


def reset() -> None:
    """Start the process's count again (tests)."""
    global _compared
    _compared = 0


def _take_slot() -> bool:
    global _compared
    with _LOCK:
        if _compared >= cap():
            return False
        _compared += 1
        return True


def _stop() -> None:
    """No more comparisons in this process."""
    global _compared
    with _LOCK:
        _compared = max(_compared, cap())


def text_hash(text: str | None) -> str | None:
    if text is None:
        return None
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _graph(args: list[str]) -> Any:
    from src.export import graph_cli

    return graph_cli._run(args, CALL_TIMEOUT_S)


def _compare_get(path: Path, file_name: str, url: str, tmp: str) -> dict:
    info = _graph(["files", "info", url]) or {}
    out = Path(tmp) / "file"
    _graph(["files", "download", url, "--output", str(out), "--force"])
    sides = {
        GRAPH: (str(info.get("name") or ""), out.stat().st_size, sha256_of_file(out)),
        SHAREPOINT: (file_name, path.stat().st_size, sha256_of_file(path)),
    }
    diffs = [kind for i, kind in enumerate(KINDS["get"]) if sides[GRAPH][i] != sides[SHAREPOINT][i]]
    return {
        "outcome": "mismatch" if diffs else "match",
        "diffs": diffs,
        "name_hash": {k: text_hash(v[0]) for k, v in sides.items()},
        "size": {k: v[1] for k, v in sides.items()},
        "sha256": {k: v[2] for k, v in sides.items()},
    }


def _page_key(path: str | None, url: str | None) -> str:
    """The key the store files a page under: its decoded path, lower-cased."""
    return (path or unquote(urlparse(url or "").path)).lower()


def _holds_in_order(graph_text: str, old_text: str) -> bool:
    """Every non-empty line of the old reader's text appears in Graph's text, in order.

    Graph also returns the text of web-part buttons and links, which the old reader
    skips; that extra text is allowed (owner decision 2026-12-15)."""
    lines = iter(line.strip() for line in graph_text.splitlines())
    return all(
        any(line == want for line in lines)
        for want in (w.strip() for w in old_text.splitlines())
        if want
    )


def _compare_page(url: str, path: str | None, title: str | None, html: str | None) -> dict:
    from src.extract.html_text import html_to_text

    page = _graph(["sites", "pages", "read", url, "--format", "html"]) or {}
    sides = {
        GRAPH: (
            (page.get("title") or "").strip(),
            _page_key(None, page.get("webUrl")),
            html_to_text(page.get("content") or "").strip(),
        ),
        SHAREPOINT: (
            (title or "").strip(),
            _page_key(path, url),
            html_to_text(html or "").strip(),
        ),
    }
    same = (
        sides[GRAPH][0] == sides[SHAREPOINT][0],
        sides[GRAPH][1] == sides[SHAREPOINT][1],
        _holds_in_order(sides[GRAPH][2], sides[SHAREPOINT][2]),
    )
    diffs = [kind for kind, ok in zip(KINDS["page"], same, strict=True) if not ok]
    return {
        "outcome": "mismatch" if diffs else "match",
        "diffs": diffs,
        "title_hash": {k: text_hash(v[0]) for k, v in sides.items()},
        "path_hash": {k: text_hash(v[1]) for k, v in sides.items()},
        "text_hash": {k: text_hash(v[2]) for k, v in sides.items()},
        "text_chars": {k: len(v[2]) for k, v in sides.items()},
    }


def _shadow(verb: str, url: str, compare) -> None:
    if not enabled() or not _take_slot():
        return
    from src.export.outlook_cli import _record

    event: dict[str, Any] = {"verb": verb, "url_hash": text_hash(url)}
    tmp = None
    try:
        tmp = tempfile.mkdtemp(prefix="sb-sp-shadow-")
        event |= compare(tmp)
    except Exception as e:  # a shadow must never cost the real fetch
        from src.export.graph_cli import failure

        event |= failure(e)
        if event["outcome"] == "unavailable" or event["reason"] == "timeout":
            _stop()  # the next one would end the same way, and a timeout costs its whole wait
        logger.info("sharepoint shadow: no comparison (%s)", event["reason"])
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    _record(event, EVENTS)


def after_get(url: str, path: Path, file_name: str) -> None:
    """Compare a file sharepoint-cli has just fetched to `path` with the Graph CLI's.
    Never raises, and never touches `path`."""
    _shadow("get", url, lambda tmp: _compare_get(path, file_name, url, tmp))


def after_page(url: str, path: str | None, title: str | None, html: str | None) -> None:
    """Compare a page sharepoint-cli has just read with the Graph CLI's. Never raises."""
    _shadow("page", url, lambda _tmp: _compare_page(url, path, title, html))
