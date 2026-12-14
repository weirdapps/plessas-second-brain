"""SB_ATTACH_SHADOW repeats a download on the other backend, in a temp dir, and compares.

Whichever CLI served the real download, the other one is the shadow: under auto the
Graph CLI downloads and outlook-cli is repeated, under shadow or the default it is the
other way round. Off by default, capped per run, and never able to fail or change the
real download.
"""

import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from src import config
from src.export import attachment_shadow, outlook_cli
from src.export.graph_cli import GraphCliAuthRequired, GraphCliError, GraphCliUnsupported
from src.export.outlook_cli import OutlookCliAuthRequired, OutlookCliError, run_outlook_cli
from tests.patching import unset_env

GRAPH = "src.export.graph_cli.translate"


def _log() -> Path:
    return config.DATA_ROOT / attachment_shadow.EVENTS


def _events() -> list[dict]:
    return [json.loads(x) for x in _log().read_text().splitlines()] if _log().exists() else []


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("SB_ATTACH_SHADOW", "SB_ATTACH_SHADOW_MAX", "SB_MAIL_BACKEND"):
        unset_env(monkeypatch, name)
    logs = (_log(), config.DATA_ROOT / "mail_backend_events.jsonl")
    for p in logs:
        p.unlink(missing_ok=True)
    attachment_shadow.reset()
    yield
    for p in logs:
        p.unlink(missing_ok=True)


class Cli:
    """A backend that writes `files` into --out, and remembers where it was told to."""

    def __init__(self, files: dict[str, bytes] | None = None, error: Exception | None = None):
        self.files, self.error = files or {}, error
        self.outs: list[Path] = []

    def __call__(self, args, timeout_sec=60):
        out = Path(args[args.index("--out") + 1])
        self.outs.append(out)
        if self.error:
            raise self.error
        saved = []
        for name, data in self.files.items():
            (out / name).write_bytes(data)
            saved.append({"name": name, "path": str(out / name), "size": len(data)})
        return {"messageId": args[1], "outDir": str(out), "saved": saved, "skipped": []}


def _download(monkeypatch, tmp_path, graph: Cli, old: Cli, backend="auto", n=1):
    monkeypatch.setenv("SB_ATTACH_SHADOW", "1")
    monkeypatch.setenv("SB_MAIL_BACKEND", backend)
    real = tmp_path / "real"
    real.mkdir(exist_ok=True)
    with patch.object(outlook_cli, "_run_binary", old), patch(GRAPH, graph):
        for i in range(n):
            result = run_outlook_cli(
                ["download-attachments", f"m{i}", "--out", str(real), "--overwrite"]
            )
    return real, result


def test_off_by_default_the_other_backend_is_never_called(monkeypatch, tmp_path):
    monkeypatch.setenv("SB_MAIL_BACKEND", "auto")
    graph, old = Cli({"a.txt": b"1"}), Cli({"a.txt": b"1"})
    with patch.object(outlook_cli, "_run_binary", old), patch(GRAPH, graph):
        run_outlook_cli(["download-attachments", "m", "--out", str(tmp_path)])
    assert len(graph.outs) == 1 and old.outs == [] and _events() == []


def test_under_auto_outlook_cli_is_repeated_into_a_temp_dir_that_goes(monkeypatch, tmp_path):
    graph, old = Cli({"a.txt": b"one", "b.bin": b"two!"}), Cli({"a.txt": b"one", "b.bin": b"two!"})
    real, result = _download(monkeypatch, tmp_path, graph, old)
    assert graph.outs == [real] and len(old.outs) == 1
    assert real not in (old.outs[0], *old.outs[0].parents) and not old.outs[0].exists()
    assert sorted(p.name for p in real.iterdir()) == ["a.txt", "b.bin"]
    assert result["saved"][0]["path"] == str(real / "a.txt")
    (e,) = _events()
    assert e["outcome"] == "match" and e["message_id"] == "m0"
    assert (e["served_by"], e["repeated_on"]) == ("graph", "outlook-cli")
    assert e["files"] == {"graph": 2, "outlook-cli": 2}
    assert e["bytes"] == {"graph": 7, "outlook-cli": 7}
    assert e["diffs"] == []


@pytest.mark.parametrize("backend", ["shadow", "outlook-cli"])
def test_when_outlook_cli_serves_the_graph_cli_is_repeated(monkeypatch, tmp_path, backend):
    graph, old = Cli({"a.txt": b"one"}), Cli({"a.txt": b"one"})
    real, _ = _download(monkeypatch, tmp_path, graph, old, backend)
    assert old.outs == [real] and len(graph.outs) == 1 and not graph.outs[0].exists()
    (e,) = _events()
    assert (e["served_by"], e["repeated_on"]) == ("outlook-cli", "graph")


def test_a_fallback_is_not_shadowed_the_graph_cli_has_just_failed(monkeypatch, tmp_path):
    graph, old = Cli(error=GraphCliError(1, "boom")), Cli({"a.txt": b"1"})
    _download(monkeypatch, tmp_path, graph, old)
    assert len(graph.outs) == 1 and len(old.outs) == 1 and _events() == []


def test_each_difference_is_named_by_kind_and_the_file_name_is_hashed(monkeypatch, tmp_path):
    graph = Cli({"same": b"s", "hash.x": b"aaa", "size.x": b"aaaa", "extra.x": b"only graph"})
    old = Cli({"same": b"s", "hash.x": b"bbb", "size.x": b"a", "gone.x": b"only old"})
    _download(monkeypatch, tmp_path, graph, old)
    (e,) = _events()
    assert e["outcome"] == "mismatch"
    by_kind = {d["kind"]: d for d in e["diffs"]}
    assert sorted(by_kind) == ["extra_on_graph", "hash", "missing_on_graph", "size"]
    assert by_kind["size"]["size"] == {"graph": 4, "outlook-cli": 1}
    assert by_kind["hash"]["sha256"] == {
        "graph": hashlib.sha256(b"aaa").hexdigest(),
        "outlook-cli": hashlib.sha256(b"bbb").hexdigest(),
    }
    assert by_kind["missing_on_graph"]["size"] == {"graph": None, "outlook-cli": 8}
    assert by_kind["hash"]["name_hash"]["graph"] == attachment_shadow.name_hash("hash.x")
    for name in ("hash.x", "size.x", "extra.x", "gone.x"):
        assert name not in _log().read_text()


def test_copies_numbered_differently_are_a_name_difference_not_a_hash_one(monkeypatch, tmp_path):
    # Three attachments called x.png: outlook-cli numbers from (1), the Graph CLI from (2).
    graph = Cli({"x.png": b"A", "x (2).png": b"B", "x (3).png": b"C"})
    old = Cli({"x.png": b"A", "x (1).png": b"B", "x (2).png": b"C"})
    _download(monkeypatch, tmp_path, graph, old)
    (e,) = _events()
    assert [d["kind"] for d in e["diffs"]] == ["name", "name"]


def test_only_the_files_this_download_saved_are_compared(monkeypatch, tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "from-an-earlier-run.txt").write_bytes(b"old")
    _download(monkeypatch, tmp_path, Cli({"a": b"1"}), Cli({"a": b"1"}))
    assert _events()[0]["outcome"] == "match"


@pytest.mark.parametrize(
    "error, reason",
    [
        (OutlookCliError(5, "secret name.docx", True), "error"),
        (subprocess.TimeoutExpired("x", 1), "timeout"),
        (RuntimeError("secret name.docx"), "unexpected"),
    ],
)
def test_a_failing_shadow_is_recorded_without_its_text(monkeypatch, tmp_path, error, reason):
    real, result = _download(monkeypatch, tmp_path, Cli({"a": b"1"}), old := Cli(error=error))
    assert result["saved"][0]["path"] == str(real / "a") and (real / "a").read_bytes() == b"1"
    (e,) = _events()
    assert (e["outcome"], e["reason"]) == ("error", reason)
    assert "secret" not in _log().read_text() and not old.outs[0].exists()


@pytest.mark.parametrize(
    "backend, error, reason",
    [
        ("auto", OutlookCliAuthRequired("secret"), "auth"),
        ("auto", OutlookCliError(127, "secret", False), "missing"),
        ("shadow", GraphCliAuthRequired("secret"), "auth"),
        ("shadow", GraphCliUnsupported("secret"), "missing"),
    ],
)
def test_a_shadow_side_that_cannot_run_is_unavailable_never_a_mismatch(
    monkeypatch, tmp_path, backend, error, reason
):
    good, bad = Cli({"a": b"1"}), Cli(error=error)
    graph, old = (good, bad) if backend == "auto" else (bad, good)
    _download(monkeypatch, tmp_path, graph, old, backend)
    (e,) = _events()
    assert (e["outcome"], e["reason"]) == ("unavailable", reason)
    assert "files" not in e and "secret" not in _log().read_text()


@pytest.mark.parametrize(
    "backend, error",
    [
        ("auto", OutlookCliError(5, json.dumps({"error": {"httpStatus": 404}}), True)),
        ("shadow", GraphCliError(1, "failed: The specified object was not found in the store.")),
    ],
)
def test_a_message_gone_before_the_repeat_is_no_disagreement(monkeypatch, tmp_path, backend, error):
    good, bad = Cli({"a": b"1"}), Cli(error=error)
    graph, old = (good, bad) if backend == "auto" else (bad, good)
    _download(monkeypatch, tmp_path, graph, old, backend)
    assert _events()[0]["outcome"] == "vanished"


def test_a_run_compares_at_most_the_cap(monkeypatch, tmp_path):
    monkeypatch.setenv("SB_ATTACH_SHADOW_MAX", "2")
    graph, old = Cli({"a": b"1"}), Cli({"a": b"1"})
    _download(monkeypatch, tmp_path, graph, old, n=5)
    assert len(graph.outs) == 5 and len(old.outs) == 2 and len(_events()) == 2


@pytest.mark.parametrize(
    "error, tries",
    [
        (subprocess.TimeoutExpired("x", 60), 1),
        (OutlookCliAuthRequired("x"), 1),
        (OutlookCliError(5, "busy", True), 3),
    ],
)
def test_a_timeout_or_a_lost_login_ends_the_shadow_for_the_run(monkeypatch, tmp_path, error, tries):
    old = Cli(error=error)
    _download(monkeypatch, tmp_path, Cli({"a": b"1"}), old, n=3)
    assert len(old.outs) == tries


@pytest.mark.parametrize("value", ["", "many", "-3"])
def test_a_bad_cap_never_lifts_the_limit(monkeypatch, value):
    monkeypatch.setenv("SB_ATTACH_SHADOW_MAX", value)
    assert 0 <= attachment_shadow.cap() <= attachment_shadow.DEFAULT_MAX


def test_nothing_the_shadow_does_can_fail_the_real_download(monkeypatch, tmp_path):
    with patch.object(attachment_shadow.tempfile, "mkdtemp", side_effect=OSError("disk full")):
        _, result = _download(monkeypatch, tmp_path, Cli({"a": b"1"}), Cli({"a": b"1"}))
    assert len(result["saved"]) == 1


def test_a_failed_real_download_is_not_shadowed(monkeypatch, tmp_path):
    graph, old = Cli({"a": b"1"}), Cli(error=OutlookCliError(5, "x", True))
    with pytest.raises(OutlookCliError):
        _download(monkeypatch, tmp_path, graph, old, "shadow")
    assert graph.outs == [] and _events() == []


def test_reads_are_not_this_shadows_business(monkeypatch):
    monkeypatch.setenv("SB_ATTACH_SHADOW", "1")
    monkeypatch.setenv("SB_MAIL_BACKEND", "auto")
    with patch.object(outlook_cli, "_run_binary") as old, patch(GRAPH, return_value=[]):
        run_outlook_cli(["list-mail"])
    old.assert_not_called()
    assert _events() == []
