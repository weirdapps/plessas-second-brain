"""SB_DIR_SHADOW asks the Graph CLI's directory what teams-cli's directory just answered.

Two reads are shadowed. `teams-cli lookup-users` (brain directory-sync) fills
directory_entries; a sample of each chunk's answers is asked again with one
`org users <address>...` call and compared field by field as the store would hold them.
`teams-cli resolve-mri` (the Teams sync's step 4) maps a sender's MRI to an address and a
name; a sample of a run's resolutions is asked again with one `org users <object id>...`.
teams-cli still answers both; the shadow writes nothing to the store and never raises, and
the log holds hashes, never an address or a name.
"""

import json
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

from src import config
from src.export import directory_shadow
from src.export.graph_cli import GraphCliAuthRequired, GraphCliError, GraphCliUnsupported
from tests.patching import unset_env

GRAPH = "src.export.graph_cli._run"
BOSS = {"displayName": "Bea Boss", "mail": "Bea.Boss@example.com", "jobTitle": "Director"}


def _log() -> Path:
    return config.DATA_ROOT / directory_shadow.EVENTS


def _events() -> list[dict]:
    return [json.loads(x) for x in _log().read_text().splitlines()] if _log().exists() else []


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("SB_DIR_SHADOW", "SB_DIR_SHADOW_MAX", "SB_DIR_SHADOW_MRI_MAX"):
        unset_env(monkeypatch, name)
    _log().unlink(missing_ok=True)
    directory_shadow.reset()
    yield
    _log().unlink(missing_ok=True)


def _teams(address: str, **over) -> dict:
    """One user as teams-cli lookup-users answers it."""
    user = {
        "query": address,
        "status": "ok",
        "id": f"id-{address}",
        "displayName": address.split("@")[0].title(),
        "mail": address,
        "userPrincipalName": address,
        "jobTitle": "Analyst",
        "department": "Payments",
        "officeLocation": "01234",
        "companyName": "Example Bank",
        "accountEnabled": True,
        "manager": {"displayName": "Bea Boss", "mail": "bea.boss@example.com", "jobTitle": None},
    }
    return user | over


def _graph_user(t: dict, **over) -> dict:
    """The same user as the Graph CLI's org users answers it."""
    if t["status"] != "ok":
        row = {"input": t["query"], "status": "not found", "id": "", "displayName": ""}
        return row | {"accountEnabled": None, "managerEmail": "", "managerName": ""} | over
    manager = t.get("manager") or {}
    row = {
        "input": t["query"],
        "status": "found",
        "id": t["id"],
        "displayName": t["displayName"],
        "email": t["mail"],
        "jobTitle": t["jobTitle"] or "",
        "department": t["department"] or "",
        "officeLocation": t["officeLocation"],
        "companyName": t["companyName"],
        "accountEnabled": t["accountEnabled"],
        "managerId": "id-boss",
        "managerName": manager.get("displayName") or "",
        "managerEmail": manager.get("mail") or "",
    }
    return row | over


class Graph:
    """The Graph CLI's org users: answers each input from `rows`, keyed by input."""

    def __init__(self, rows: dict[str, dict] | None = None, error: Exception | None = None):
        self.rows, self.error = rows or {}, error
        self.calls: list[list[str]] = []

    def __call__(self, args, timeout_sec=60, unwrap=True):
        self.calls.append(list(args))
        if self.error:
            raise self.error
        assert args[:2] == ["org", "users"]
        return [self.rows[a] for a in args[2:]]


def _graph_for(users, **over) -> Graph:
    return Graph({u["query"]: _graph_user(u, **over) for u in users})


def _lookup(users, graph):
    with patch(GRAPH, side_effect=graph):
        directory_shadow.after_lookup(users)


# --- lookup-users ---


def test_off_by_default_nothing_is_asked():
    users = [_teams("ann@example.com")]
    graph = _graph_for(users)
    _lookup(users, graph)
    assert graph.calls == [] and _events() == []


def test_the_same_entry_on_both_is_a_match(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams("ann@example.com"), _teams("bob@example.com")]
    graph = _graph_for(users)
    _lookup(users, graph)
    (call,) = graph.calls
    assert sorted(call[2:]) == ["ann@example.com", "bob@example.com"]
    events = _events()
    assert [e["outcome"] for e in events] == ["match", "match"]
    assert all(e["verb"] == "lookup-users" and e["fields"] == [] for e in events)


def test_a_field_that_differs_is_named(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams("ann@example.com")]
    _lookup(users, _graph_for(users, department="Cards", managerEmail="other@example.com"))
    (event,) = _events()
    assert event["outcome"] == "mismatch"
    assert event["fields"] == ["department", "manager_email"]


def test_empty_on_graph_is_none_as_the_store_holds_it(monkeypatch):
    """The Graph CLI sends "" for a field the directory leaves empty; teams-cli sends null.
    The store keeps None for both."""
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams("ann@example.com", jobTitle=None, department="  ")]
    _lookup(users, _graph_for(users, jobTitle="", department=""))
    assert _events()[0]["outcome"] == "match"


def test_address_case_is_no_difference(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams("ann@example.com")]
    _lookup(users, _graph_for(users, managerEmail="BEA.BOSS@EXAMPLE.COM"))
    assert _events()[0]["outcome"] == "match"


def test_the_managers_title_graph_does_not_give_is_known_not_a_mismatch(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams("ann@example.com", manager=BOSS)]
    _lookup(users, _graph_for(users))
    (event,) = _events()
    assert event["outcome"] == "match"
    assert event["known"] == ["manager_title_absent_on_graph"]


def test_not_found_on_both_is_a_match(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [{"query": "gone@example.com", "status": "not_found"}]
    _lookup(users, _graph_for(users))
    (event,) = _events()
    assert event["outcome"] == "match"
    assert event["status"] == {"graph": "not_found", "teams-cli": "not_found"}


def test_found_on_one_side_only_is_a_status_mismatch(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [{"query": "gone@example.com", "status": "not_found"}]
    graph = Graph({"gone@example.com": _graph_user(_teams("gone@example.com"))})
    _lookup(users, graph)
    (event,) = _events()
    assert event["outcome"] == "mismatch"
    assert event["fields"] == ["status"]


def test_a_graph_status_it_does_not_know_is_a_graph_error(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams("ann@example.com")]
    _lookup(users, _graph_for(users, status="throttled"))
    (event,) = _events()
    assert event["outcome"] == "error"
    assert event["reason"] == "status"


def test_an_answer_teams_cli_failed_is_not_asked_again(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [{"query": "x@example.com", "status": "error"}, _teams("ann@example.com")]
    graph = _graph_for(users[1:])
    _lookup(users, graph)
    assert graph.calls[0][2:] == ["ann@example.com"]
    assert len(_events()) == 1


def test_a_missing_answer_from_graph_is_a_graph_error(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams("ann@example.com")]

    def graph(args, timeout_sec=60, unwrap=True):
        return []

    _lookup(users, graph)
    (event,) = _events()
    assert event["outcome"] == "error"
    assert event["reason"] == "no_answer"


def test_the_cap_holds_across_chunks(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    monkeypatch.setenv("SB_DIR_SHADOW_MAX", "3")
    first = [_teams(f"a{n}@example.com") for n in range(5)]
    second = [_teams(f"b{n}@example.com") for n in range(5)]
    graph = _graph_for(first + second)
    _lookup(first, graph)
    _lookup(second, graph)
    _lookup(second, graph)
    assert sum(len(c) - 2 for c in graph.calls) == 3
    assert len(_events()) == 3


def test_the_default_cap_is_twenty(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams(f"a{n}@example.com") for n in range(30)]
    _lookup(users, _graph_for(users))
    assert len(_events()) == 20


def test_the_log_holds_no_address_or_name(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams("ann.secret@example.com", manager=BOSS)]
    _lookup(users, _graph_for(users, department="Cards"))
    text = _log().read_text()
    for word in ("ann", "secret", "example", "Bea", "Boss", "Cards", "Payments", "Analyst"):
        assert word not in text


def test_a_signed_out_graph_cli_is_unavailable_and_stops_the_shadow(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    users = [_teams("ann@example.com")]
    graph = Graph(error=GraphCliAuthRequired("sign in"))
    _lookup(users, graph)
    _lookup(users, graph)
    (event,) = _events()
    assert event["outcome"] == "unavailable"
    assert event["reason"] == "auth"
    assert event["items"] == 1
    assert len(graph.calls) == 1


def test_no_graph_cli_is_unavailable(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    _lookup([_teams("ann@example.com")], Graph(error=GraphCliUnsupported("no path")))
    assert _events()[0]["reason"] == "missing"


def test_a_graph_failure_is_an_error_without_its_text(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    _lookup([_teams("ann@example.com")], Graph(error=GraphCliError(4, "ann@example.com 429")))
    (event,) = _events()
    assert event["outcome"] == "error"
    assert event["reason"] == "temporary"
    assert "ann" not in json.dumps(event)


def test_an_unexpected_failure_never_raises(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    _lookup([_teams("ann@example.com")], Graph(error=RuntimeError("boom")))
    assert _events()[0]["reason"] == "unexpected"


# --- resolve-mri ---

OID = "aaaa1111-0000-0000-0000-000000000001"
MRI = f"8:orgid:{OID}"


def _mris(resolved, graph):
    with patch(GRAPH, side_effect=graph):
        directory_shadow.after_mris(resolved)


def _found(oid=OID, email="ann@example.com", name="Ann Example") -> dict:
    return {"input": oid, "status": "found", "id": oid, "displayName": name, "email": email}


def test_a_resolution_both_agree_on_is_a_match(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    graph = Graph({OID: _found(email="Ann@Example.com")})
    _mris([(MRI, {"id": OID, "email": "ann@example.com", "displayName": "Ann Example"})], graph)
    assert graph.calls == [["org", "users", OID]]
    (event,) = _events()
    assert event["verb"] == "resolve-mri"
    assert event["outcome"] == "match"


def test_a_resolution_that_differs_names_the_field(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    graph = Graph({OID: _found(name="Ann E.")})
    _mris([(MRI, {"id": OID, "email": "ann@example.com", "displayName": "Ann Example"})], graph)
    (event,) = _events()
    assert event["outcome"] == "mismatch"
    assert event["fields"] == ["display_name"]


def test_a_resolution_graph_does_not_find_is_a_status_mismatch(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    graph = Graph({OID: {"input": OID, "status": "not found", "id": "", "email": ""}})
    _mris([(MRI, {"id": OID, "email": "ann@example.com", "displayName": "Ann"})], graph)
    assert _events()[0]["fields"] == ["status"]


def test_mri_resolutions_have_their_own_cap_of_five(monkeypatch):
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    oids = [f"aaaa1111-0000-0000-0000-00000000000{n}" for n in range(8)]
    graph = Graph({o: _found(oid=o) for o in oids})
    resolved = [
        (f"8:orgid:{o}", {"id": o, "email": "ann@example.com", "displayName": "Ann Example"})
        for o in oids
    ]
    _mris(resolved, graph)
    assert len(_events()) == 5


def test_mri_resolutions_are_off_by_default():
    graph = Graph({OID: _found()})
    _mris([(MRI, {"id": OID, "email": "ann@example.com", "displayName": "Ann"})], graph)
    assert graph.calls == []


# --- where the reads happen ---


def test_directory_sync_hands_each_chunk_to_the_shadow(tmp_path, monkeypatch):
    from src.pipeline import directory_sync
    from src.store.normalizer import find_or_create_person
    from src.store.schema import create_database

    db = str(tmp_path / "brain.db")
    c = create_database(db)
    for n in range(3):
        find_or_create_person(c, f"Colleague {n}", f"c{n}@example.com")
    c.commit()
    c.close()
    monkeypatch.setenv("SB_DIR_SHADOW", "1")
    monkeypatch.setattr(directory_sync, "CHUNK", 2)

    def teams(args, timeout_sec=60):
        return {"users": [_teams(a) for a in args[3:]]}

    users = [_teams(f"c{n}@example.com") for n in range(3)]
    graph = _graph_for(users)
    args = Namespace(db=db, limit=0, domain=["example.com"], dry_run=False)
    with patch.object(directory_sync, "run_teams_cli", side_effect=teams), patch(GRAPH, graph):
        assert directory_sync.run(args) == 0
    assert len(graph.calls) == 2
    assert [e["outcome"] for e in _events()] == ["match"] * 3
