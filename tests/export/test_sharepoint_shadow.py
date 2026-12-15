"""SB_SP_SHADOW repeats a successful SharePoint read through the Graph CLI and compares.

sharepoint-cli still answers every fetch. After a file it fetched, the Graph CLI reads the
same link's name (files info) and bytes (files download, into a temporary directory); after
a page, the Graph CLI reads the page (sites pages read --format html) and its text is made
the way the store makes it. Off by default, capped per process, never able to fail or
change the real fetch, and the log holds hashes, never a link, a name or a title.
"""

import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from src import config
from src.export import sharepoint_shadow
from src.export.graph_cli import GraphCliAuthRequired, GraphCliError, GraphCliUnsupported
from src.export.sharepoint_fetcher import fetch_sharepoint_link, fetch_sharepoint_page
from tests.patching import unset_env

MANAGED = "contoso.sharepoint.com"
FILE_URL = f"https://{MANAGED}/sites/team/Shared%20Documents/plan.pdf"
PAGE_URL = f"https://{MANAGED}/sites/news/SitePages/Launch-day.aspx?from=mail"
GRAPH = "src.export.graph_cli._run"
SP_CLI = "src.export.sharepoint_fetcher.run_sharepoint_cli"
PAGE_HTML = "<div><h2>Launch day</h2><p>The new app goes live on Monday.</p></div>"


def _log() -> Path:
    return config.DATA_ROOT / sharepoint_shadow.EVENTS


def _events() -> list[dict]:
    return [json.loads(x) for x in _log().read_text().splitlines()] if _log().exists() else []


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("SB_SP_SHADOW", "SB_SP_SHADOW_MAX"):
        unset_env(monkeypatch, name)
    _log().unlink(missing_ok=True)
    sharepoint_shadow.reset()
    yield
    _log().unlink(missing_ok=True)


def _sp_get(data: bytes = b"%PDF-1 plan", filename: str = "plan.pdf"):
    """sharepoint-cli `get --out` writes the bytes itself and returns metadata."""

    def run(args, host, **_kw):
        out = Path(args[args.index("--out") + 1])
        out.write_bytes(data)
        return {"source": args[1], "size": len(data), "outPath": str(out), "filename": filename}

    return run


def _sp_page(title="Launch day", html=PAGE_HTML, path="/sites/news/SitePages/Launch-day.aspx"):
    def run(args, host, **_kw):
        return {"source": args[1], "path": path, "title": title, "html": html}

    return run


class Graph:
    """The Graph CLI: answers files info, files download and sites pages read."""

    def __init__(
        self,
        data: bytes = b"%PDF-1 plan",
        name: str = "plan.pdf",
        title: str = "Launch day",
        html: str = PAGE_HTML,
        web_url: str = f"https://{MANAGED}/sites/news/SitePages/Launch-day.aspx",
        error: Exception | None = None,
    ):
        self.data, self.name, self.title, self.html, self.web_url = data, name, title, html, web_url
        self.error = error
        self.calls: list[list[str]] = []
        self.outputs: list[Path] = []

    def __call__(self, args, timeout_sec=60, unwrap=True):
        self.calls.append(list(args))
        if self.error:
            raise self.error
        if args[:2] == ["files", "info"]:
            return {"id": "item-1", "name": self.name, "type": "file", "size": len(self.data)}
        if args[:2] == ["files", "download"]:
            out = Path(args[args.index("--output") + 1])
            self.outputs.append(out)
            out.write_bytes(self.data)
            return {"id": args[2], "path": str(out), "size": len(self.data), "replaced": False}
        if args[:3] == ["sites", "pages", "read"]:
            return {
                "title": self.title,
                "name": Path(self.web_url).name,
                "webUrl": self.web_url,
                "format": "html",
                "content": self.html,
            }
        raise AssertionError(f"unexpected Graph call {args}")


def _fetch(tmp_path: Path, graph: Graph, sp=None):
    with patch(SP_CLI, side_effect=sp or _sp_get()), patch(GRAPH, side_effect=graph):
        return fetch_sharepoint_link(FILE_URL, tmp_path / "out", managed_host=MANAGED)


def _page(graph: Graph, sp=None):
    with patch(SP_CLI, side_effect=sp or _sp_page()), patch(GRAPH, side_effect=graph):
        return fetch_sharepoint_page(PAGE_URL, managed_host=MANAGED)


def test_off_by_default_nothing_is_repeated(tmp_path):
    graph = Graph()
    result = _fetch(tmp_path, graph)
    page = _page(graph)
    assert result.status == "ok" and page.status == "ok"
    assert graph.calls == []
    assert _events() == []


def test_a_file_both_read_alike_is_a_match(tmp_path, monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    graph = Graph()
    result = _fetch(tmp_path, graph)
    assert result.status == "ok"
    assert graph.calls[0][:3] == ["files", "info", FILE_URL]
    assert graph.calls[1][:3] == ["files", "download", FILE_URL]
    (event,) = _events()
    assert event["verb"] == "get"
    assert event["outcome"] == "match"
    assert event["diffs"] == []
    assert event["size"] == {"graph": 11, "sharepoint-cli": 11}
    assert event["url_hash"] == sharepoint_shadow.text_hash(FILE_URL)


def test_the_repeat_goes_to_a_temporary_directory_that_is_deleted(tmp_path, monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    graph = Graph()
    result = _fetch(tmp_path, graph)
    (out,) = graph.outputs
    assert tmp_path not in out.parents
    assert not out.parent.exists()
    # The real file is where the fetch put it, untouched.
    assert result.local_path.read_bytes() == b"%PDF-1 plan"


@pytest.mark.parametrize(
    ("graph", "kinds"),
    [
        (Graph(data=b"%PDF-1 plam"), ["hash"]),
        (Graph(data=b"%PDF-1 plan, v2"), ["size", "hash"]),
        (Graph(name="plan (1).pdf"), ["name"]),
    ],
)
def test_a_file_read_differently_is_a_mismatch_by_kind(tmp_path, monkeypatch, graph, kinds):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    _fetch(tmp_path, graph)
    (event,) = _events()
    assert event["outcome"] == "mismatch"
    assert event["diffs"] == kinds


def test_a_page_both_read_alike_is_a_match(monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    graph = Graph()
    page = _page(graph)
    assert page.status == "ok" and page.html == PAGE_HTML
    assert graph.calls == [["sites", "pages", "read", PAGE_URL, "--format", "html"]]
    (event,) = _events()
    assert event["verb"] == "page"
    assert event["outcome"] == "match"
    assert event["diffs"] == []
    assert event["text_chars"]["graph"] == event["text_chars"]["sharepoint-cli"] > 0


def test_markup_that_makes_the_same_text_is_a_match(monkeypatch):
    """The store keeps the page's text, so a wrapper element or an attribute is no difference."""
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    _page(Graph(html=f'<section class="canvas">{PAGE_HTML}</section>'))
    assert _events()[0]["outcome"] == "match"


def test_web_part_text_graph_adds_around_the_old_text_is_a_match(monkeypatch):
    """Graph also returns the text of web-part buttons and links; the page passes when every
    line the old reader saw is there, in order (owner decision 2026-12-15)."""
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    html = (
        '<div><a href="https://example.com/x">Open the app</a><h2>Launch day</h2>'
        "<button>Share</button><p>The new app goes live on Monday.</p>"
        '<a href="https://example.com/y">Read more</a></div>'
    )
    _page(Graph(html=html))
    (event,) = _events()
    assert event["outcome"] == "match"
    assert event["text_chars"]["graph"] > event["text_chars"]["sharepoint-cli"]


@pytest.mark.parametrize(
    "html",
    [
        "<div><h2>Launch day</h2></div>",
        "<div><p>The new app goes live on Monday.</p><h2>Launch day</h2></div>",
    ],
    ids=["a line missing", "lines out of order"],
)
def test_graph_text_that_lacks_the_old_text_is_a_mismatch(monkeypatch, html):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    _page(Graph(html=html))
    (event,) = _events()
    assert event["outcome"] == "mismatch"
    assert event["diffs"] == ["text"]


@pytest.mark.parametrize(
    ("graph", "kinds"),
    [
        (Graph(title="Launch day!"), ["title"]),
        (Graph(html="<p>The new app goes live on Tuesday.</p>"), ["text"]),
        (Graph(web_url=f"https://{MANAGED}/sites/news/SitePages/Other.aspx"), ["path"]),
    ],
)
def test_a_page_read_differently_is_a_mismatch_by_kind(monkeypatch, graph, kinds):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    _page(graph)
    (event,) = _events()
    assert event["outcome"] == "mismatch"
    assert event["diffs"] == kinds


def test_the_page_path_is_compared_as_the_store_keys_it(monkeypatch):
    """The document key is the lower-cased, decoded path: letter case and escapes are no
    difference."""
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    sp = _sp_page(path="/sites/news/SitePages/Καλή-μέρα.aspx")
    url = f"https://{MANAGED}/sites/News/SitePages/%CE%9A%CE%B1%CE%BB%CE%AE-%CE%BC%CE%AD%CF%81%CE%B1.aspx"
    _page(Graph(web_url=url), sp=sp)
    assert _events()[0]["diffs"] == []


def test_the_log_holds_no_link_name_title_or_text(tmp_path, monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    _fetch(tmp_path, Graph(name="secret plan.pdf"))
    _page(Graph(title="Secret launch"))
    text = _log().read_text()
    for word in ("contoso", "plan", "Launch", "launch", "Monday", "Secret"):
        assert word not in text


def test_the_cap_limits_comparisons_per_process(tmp_path, monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    monkeypatch.setenv("SB_SP_SHADOW_MAX", "1")
    graph = Graph()
    _fetch(tmp_path, graph)
    _page(graph)
    assert len(_events()) == 1


def test_the_default_cap_is_five(tmp_path, monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    graph = Graph()
    for _ in range(7):
        _page(graph)
    assert len(_events()) == 5


def test_a_signed_out_graph_cli_is_unavailable_and_stops_the_shadow(tmp_path, monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    graph = Graph(error=GraphCliAuthRequired("sign in"))
    result = _fetch(tmp_path, graph)
    _page(graph)
    assert result.status == "ok"
    (event,) = _events()
    assert event["outcome"] == "unavailable"
    assert event["reason"] == "auth"
    assert len(graph.calls) == 1


def test_no_graph_cli_is_unavailable(monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    _page(Graph(error=GraphCliUnsupported("GRAPH_CLI_PATH is not set")))
    assert _events()[0] | {"at": None} == {
        "at": None,
        "verb": "page",
        "url_hash": sharepoint_shadow.text_hash(PAGE_URL),
        "outcome": "unavailable",
        "reason": "missing",
        "error": "GraphCliUnsupported",
        "exit_code": -1,
    }


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        ("Graph 403 accessDenied", "access"),
        ("Graph 404 itemNotFound", "not_found"),
        ("something else", "error"),
    ],
)
def test_a_graph_failure_is_an_error_by_kind_and_the_fetch_stands(monkeypatch, stderr, reason):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    page = _page(Graph(error=GraphCliError(1, stderr)))
    assert page.status == "ok" and page.html == PAGE_HTML
    (event,) = _events()
    assert event["outcome"] == "error"
    assert event["reason"] == reason
    assert event["exit_code"] == 1
    assert stderr not in json.dumps(event)


def test_a_temporary_failure_is_throttled(monkeypatch):
    """Exit 4 is the Graph CLI's temporary failure: a timeout, throttling or a 5xx."""
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    _page(Graph(error=GraphCliError(4, "429")))
    assert _events()[0]["reason"] == "temporary"


def test_a_timeout_stops_the_shadow(monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    graph = Graph(error=subprocess.TimeoutExpired("graph-cli", 30))
    _page(graph)
    _page(graph)
    (event,) = _events()
    assert event["reason"] == "timeout"
    assert len(graph.calls) == 1


def test_a_failed_sharepoint_fetch_is_not_repeated(tmp_path, monkeypatch):
    from src.export.sharepoint_cli import SharepointCliError

    monkeypatch.setenv("SB_SP_SHADOW", "1")
    graph = Graph()
    err = SharepointCliError(5, '{"error":"http","status":404}', retryable=True)
    with patch(SP_CLI, side_effect=err), patch(GRAPH, side_effect=graph):
        result = fetch_sharepoint_link(FILE_URL, tmp_path / "out", managed_host=MANAGED)
    assert result.status != "ok"
    assert graph.calls == [] and _events() == []


def test_an_unexpected_error_in_the_shadow_never_reaches_the_fetch(tmp_path, monkeypatch):
    monkeypatch.setenv("SB_SP_SHADOW", "1")
    result = _fetch(tmp_path, Graph(error=RuntimeError("boom")))
    assert result.status == "ok"
    assert _events()[0]["reason"] == "unexpected"


def test_text_hash_is_short_and_stable():
    assert sharepoint_shadow.text_hash("x") == hashlib.sha256(b"x").hexdigest()[:16]
