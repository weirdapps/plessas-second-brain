"""Names made from message ids are safe on a disk that folds letter case, and
`maint case-safe-names` renames what was written before.

Two ids can differ in letter case alone, so a directory or file named by the bare id is
shared by both on macOS's default disk. A developer's Mac has such a disk and cannot hold a
real pair, so most tests here compare the names; the one that needs a pair runs where the
disk tells them apart, which CI's does.
"""

import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

import tests.test_orphan_reaper as reaper
from src import cli, config
from src.export import outlook_attachments, outlook_export
from src.export.outlook_attachments import register_downloaded_attachments
from src.extract.extraction_files import read_extraction
from src.message_names import fold, is_bare_id, message_id_of, safe_name
from src.store import case_safe_names as csn
from src.store import retention
from src.store.file_hashes import locate_file
from src.store.file_sweep import PENDING_TEXT, classify_files
from src.store.loader import load_extractions
from src.store.schema import create_database

_SPEC = importlib.util.spec_from_file_location(
    "health_check_for_names", Path(__file__).parent.parent / "scripts" / "health_check.py"
)
assert _SPEC and _SPEC.loader
health_check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(health_check)

# Made up, shaped like the mailbox's: long, base64, one letter's case apart.
UPPER = "AAMkAGQ0TESTTWINCOUNTER0000000000000OAAA="
LOWER = "AAMkAGQ0TESTTWINCOUNTER0000000000000oAAA="
OTHER = "AAMkAGQ0TESTMESSAGE00000000000000001AAA="

# The name a row records and the one on disk: each reader finds its file either way, as after
# a run that stopped between the two.
EITHER_WAY = pytest.mark.parametrize(
    ("recorded", "on_disk"), [(UPPER, safe_name(UPPER)), (safe_name(UPPER), UPPER)]
)


def _folds_case(directory: Path) -> bool:
    (directory / "Probe").touch()
    folded = (directory / "probe").exists()
    (directory / "Probe").unlink()
    return folded


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An empty data home with a store."""
    data = tmp_path / "data"
    (data / "attachments").mkdir(parents=True)
    (data / "extracted" / "conversations").mkdir(parents=True)
    monkeypatch.setattr(config, "DATA_ROOT", data)
    create_database(str(data / "brain.db")).close()
    return data


@pytest.fixture
def conn(home):
    c = sqlite3.connect(home / "brain.db")
    yield c
    c.close()


def _file(home, message_id, name="a.pdf", data=b"x", prefix=None, removed=None):
    """An attachment as the exporter left it: a directory named by the bare id, and its row."""
    d = home / "attachments" / message_id
    d.mkdir(exist_ok=True)
    if not removed:
        (d / name).write_bytes(data)
    return _row(home, f"{prefix or home / 'attachments'}/{message_id}/{name}", message_id, removed)


def _row(home, path, message_id="m", removed=None):
    c = sqlite3.connect(home / "brain.db")
    with c:
        rowid = c.execute(
            "INSERT INTO attachments (message_id, filename, file_path, exported_at,"
            " file_removed_at) VALUES (?, ?, ?, 'now', ?)",
            (message_id, Path(path).name, path, removed),
        ).lastrowid
    c.close()
    return rowid


def _extraction(home, message_id, summary="s"):
    path = home / "extracted" / f"{message_id}.json"
    path.write_text(json.dumps({"message_id": message_id, "summary": summary}))
    return path


def _path(conn, rowid):
    return conn.execute("SELECT file_path FROM attachments WHERE id = ?", (rowid,)).fetchone()[0]


def _names(directory):
    return sorted(p.name for p in directory.iterdir())


def _cli(monkeypatch, home, *argv):
    """Run the command as `./brain` does; its exit code."""
    monkeypatch.setattr(
        sys, "argv", ["brain", "--db", str(home / "brain.db"), "maint", "case-safe-names", *argv]
    )
    try:
        cli.main()
    except SystemExit as e:
        return e.code
    return 0


# --- the rule ----------------------------------------------------------------------------------


def test_ids_one_letters_case_apart_get_names_that_differ_once_folded():
    assert fold(UPPER) == fold(LOWER)
    assert fold(safe_name(UPPER)) != fold(safe_name(LOWER))


def test_a_name_gives_its_id_back_in_either_form():
    assert message_id_of(safe_name(UPPER)) == UPPER
    assert message_id_of(UPPER) == UPPER
    assert message_id_of("1000") == "1000"
    # Sixteen hex digits that are not the id's digest are part of the name.
    assert message_id_of("report.0123456789abcdef") == "report.0123456789abcdef"


def test_only_a_bare_mailbox_id_is_renamed():
    assert is_bare_id(UPPER)
    for name in (
        safe_name(UPPER),
        "1001835861126423384",
        "sharepoint-refetch",
        "a-plain-folder-name",
    ):
        assert not is_bare_id(name)


def test_names_fold_as_the_disk_folds_them():
    """Case, the final sigma and the two spellings of an accent, checked on APFS."""
    groups = csn.collisions(["Όνομα.pdf", "ΌΝΟΜΑ.pdf", "λόγος", "ΛΌΓΟΣ", "é", "é", "z"])
    assert sorted(len(g) for g in groups) == [2, 2, 2]
    assert csn.collisions([UPPER, LOWER, OTHER]) == [[UPPER, LOWER]]
    assert csn.collisions([safe_name(UPPER), safe_name(LOWER)]) == []


# --- writers -----------------------------------------------------------------------------------


def test_the_export_downloads_into_a_case_safe_directory(tmp_path, monkeypatch):
    outs = []
    monkeypatch.setattr(
        outlook_export, "run_outlook_cli", lambda args: outs.append(args[args.index("--out") + 1])
    )

    outlook_export.download_attachments_for_messages(
        [{"Id": i, "HasAttachments": True} for i in (UPPER, LOWER)], tmp_path
    )

    assert outs == [str(tmp_path / safe_name(UPPER)), str(tmp_path / safe_name(LOWER))]
    assert len({fold(n) for n in _names(tmp_path)}) == 2


def test_the_per_message_dispatch_uses_the_same_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(outlook_attachments, "run_outlook_cli", lambda args: {})
    message = {"Id": UPPER, "Attachments": [{"@odata.type": outlook_attachments.FILE_ATTACHMENT}]}

    outlook_attachments.process_message_attachments(message, tmp_path)

    assert _names(tmp_path) == [safe_name(UPPER)]


# --- readers, before and after -----------------------------------------------------------------


@pytest.mark.parametrize("directory", [UPPER, safe_name(UPPER)])
@pytest.mark.parametrize("only", [None, [UPPER]])
def test_the_registrar_finds_the_email_under_either_name(home, conn, directory, only):
    conn.execute(
        "INSERT INTO emails (message_id, date_received) VALUES (?, '2026-12-01')", (UPPER,)
    )
    conn.commit()
    d = home / "attachments" / directory
    d.mkdir()
    (d / "a.pdf").write_bytes(b"x")

    register_downloaded_attachments(conn, home / "attachments", only=only)

    assert conn.execute("SELECT message_id, file_path FROM attachments").fetchall() == [
        (UPPER, str(d / "a.pdf"))
    ]
    # Downloaded again under the new name before the old one is renamed: not a new attachment.
    again = home / "attachments" / safe_name(UPPER)
    again.mkdir(exist_ok=True)
    (again / "a.pdf").write_bytes(b"x")
    assert register_downloaded_attachments(conn, home / "attachments", only=only)["registered"] == 0


@EITHER_WAY
def test_a_file_is_located_under_the_other_name(tmp_path, recorded, on_disk):
    (tmp_path / on_disk).mkdir()
    (tmp_path / on_disk / "a.pdf").write_bytes(b"x")

    found = locate_file(f"/old/host/attachments/{recorded}/a.pdf", tmp_path)

    assert found == tmp_path / on_disk / "a.pdf"


@EITHER_WAY
def test_the_sweep_knows_a_registered_file_under_the_other_name(home, conn, recorded, on_disk):
    (home / "attachments" / on_disk).mkdir()
    (home / "attachments" / on_disk / "a.pdf").write_bytes(b"x")
    _row(home, f"/old/host/attachments/{recorded}/a.pdf")

    assert [f.state for f in classify_files(conn, home / "attachments")] == [PENDING_TEXT]


@EITHER_WAY
def test_the_reaper_leaves_a_registered_directory_under_the_other_name(
    home, conn, recorded, on_disk
):
    """Taken for an orphan, its files would be deleted or adopted as documents."""
    d = home / "attachments" / on_disk
    d.mkdir()
    (d / "a.pdf").write_bytes(b"x")
    _row(home, f"{home}/attachments/{recorded}/a.pdf")
    os.utime(d / "a.pdf", (0, 0))
    os.utime(d, (0, 0))

    stats = reaper._REAPER.reap_orphan_attachments(
        home / "brain.db", home / "attachments", apply=True
    )

    assert (d / "a.pdf").is_file()
    assert (stats["scanned"], stats["strays_kept"], stats["strays_deleted"]) == (0, 0, 0)


@EITHER_WAY
def test_the_health_check_counts_it_registered(home, conn, recorded, on_disk):
    d = home / "attachments" / on_disk
    d.mkdir()
    (d / "a.pdf").write_bytes(b"x")
    _row(home, f"/old/host/attachments/{recorded}/a.pdf")

    assert health_check.split_unregistered_attachment_dirs(conn, home / "attachments") == (0, 0, 0)


def test_a_forget_takes_the_file_under_both_names(home, conn, monkeypatch):
    monkeypatch.setattr(config, "ATTACHMENTS_DIR", home / "attachments")
    conn.execute(
        "INSERT INTO emails (message_id, date_received) VALUES (?, '2024-06-01')", (UPPER,)
    )
    conn.commit()
    _file(home, UPPER)
    conn.execute("UPDATE attachments SET email_id = (SELECT id FROM emails)")
    conn.commit()
    again = home / "attachments" / safe_name(UPPER)
    again.mkdir()
    (again / "a.pdf").write_bytes(b"x")

    retention.forget(conn, cutoff="2025-01-01", apply=True)

    assert not list((home / "attachments").rglob("*.pdf"))


# --- the migration -----------------------------------------------------------------------------


def test_a_dry_run_counts_and_changes_nothing(home, conn, monkeypatch, capsys):
    row = _file(home, UPPER)
    _extraction(home, OTHER)
    before = sorted(str(p) for p in home.rglob("*") if "brain.db" not in p.name)
    path = _path(conn, row)

    assert _cli(monkeypatch, home) == 0

    assert sorted(str(p) for p in home.rglob("*") if "brain.db" not in p.name) == before
    assert _path(conn, row) == path
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    stats = csn.migrate(conn, home, apply=False)
    assert (stats["dirs_found"], stats["files_found"], stats["rows_updated"]) == (1, 1, 1)


def test_apply_renames_updates_the_rows_and_a_second_run_finds_it_done(home, conn, monkeypatch):
    mine = _file(home, UPPER, data=b"mine")
    # Recorded by another host, and one whose file the sweep already took.
    away = _file(home, OTHER, data=b"away", prefix="/old/host/attachments")
    swept = _file(home, OTHER, name="gone.pdf", removed="2026-12-01")
    number = _file(home, "1001835861126423384")
    shared = home / "attachments" / "sharepoint-refetch"
    shared.mkdir()
    _extraction(home, UPPER, "kept")
    (home / "extracted" / "-1001835861126423384.json").write_text("{}")

    assert _cli(monkeypatch, home, "--apply") == 0

    assert _names(home / "attachments") == sorted(
        [safe_name(UPPER), safe_name(OTHER), "1001835861126423384", "sharepoint-refetch"]
    )
    assert _path(conn, mine) == str(home / "attachments" / safe_name(UPPER) / "a.pdf")
    assert Path(_path(conn, mine)).read_bytes() == b"mine"
    # The prefix another host recorded stays: locate_file finds the file under this root.
    assert _path(conn, away) == f"/old/host/attachments/{safe_name(OTHER)}/a.pdf"
    assert locate_file(_path(conn, away), home / "attachments").read_bytes() == b"away"
    assert _path(conn, swept).endswith(f"/{safe_name(OTHER)}/gone.pdf")
    assert _path(conn, number).endswith("/1001835861126423384/a.pdf")
    assert read_extraction(home / "extracted", UPPER)["summary"] == "kept"
    assert _names(home / "extracted") == sorted(
        [f"{safe_name(UPPER)}.json", "-1001835861126423384.json", "conversations"]
    )

    again = csn.migrate(conn, home, apply=True)
    assert (again["dirs_renamed"], again["files_renamed"], again["rows_updated"]) == (0, 0, 0)
    assert (again["dirs_done"], again["files_done"]) == (2, 1)
    assert _cli(monkeypatch, home, "--verify") == 0


@pytest.mark.parametrize("when", ["before the rename", "after the rename"])
def test_an_interrupted_run_is_repaired_by_the_next(home, conn, monkeypatch, when):
    rows = [_file(home, i, data=i.encode()) for i in (UPPER, OTHER)]
    _extraction(home, UPPER)
    real = csn._move_directory

    def killed(old, new):
        if when == "after the rename":
            real(old, new)
        raise KeyboardInterrupt

    monkeypatch.setattr(csn, "_move_directory", killed)
    with pytest.raises(KeyboardInterrupt):
        csn.migrate(conn, home, apply=True)
    conn.rollback()  # as a killed process leaves it
    # Every row still finds its file between the two runs.
    for row in rows:
        assert locate_file(_path(conn, row), home / "attachments") is not None

    monkeypatch.setattr(csn, "_move_directory", real)
    csn.migrate(conn, home, apply=True)

    for row, message_id in zip(rows, (UPPER, OTHER), strict=True):
        assert Path(_path(conn, row)).read_bytes() == message_id.encode()
    assert _names(home / "attachments") == sorted([safe_name(UPPER), safe_name(OTHER)])
    assert csn.check(conn, home)["unsafe"] == 0


def test_rows_restored_from_before_the_run_are_brought_up_to_date(home, conn):
    """A store restored from an older backup beside a renamed tree: the rows alone are owed."""
    row = _file(home, UPPER)
    old = _path(conn, row)
    csn.migrate(conn, home, apply=True)
    conn.execute("UPDATE attachments SET file_path = ?", (old,))
    conn.commit()

    stats = csn.migrate(conn, home, apply=True)

    assert stats["rows_updated"] == 1
    assert Path(_path(conn, row)).is_file()


def test_a_rename_that_fails_leaves_the_item_as_it_was(home, conn, monkeypatch):
    row = _file(home, UPPER)
    old = _path(conn, row)

    def refused(old, new):
        raise PermissionError("no")

    monkeypatch.setattr(csn, "_move_directory", refused)
    stats = csn.migrate(conn, home, apply=True)

    assert len(stats["failed"]) == 1
    assert _path(conn, row) == old


def test_a_message_downloaded_under_both_names_is_merged(home, conn):
    """The cursor's message is listed again, so it can have been downloaded twice."""
    row = _file(home, UPPER, data=b"same")
    only_old = _file(home, UPPER, name="b.pdf", data=b"b")
    new = home / "attachments" / safe_name(UPPER)
    new.mkdir()
    (new / "a.pdf").write_bytes(b"same")
    (new / "c.pdf").write_bytes(b"c")

    stats = csn.migrate(conn, home, apply=True)

    assert not stats["conflicts"]
    assert _names(home / "attachments") == [safe_name(UPPER)]
    assert {p.name: p.read_bytes() for p in new.iterdir()} == {
        "a.pdf": b"same",
        "b.pdf": b"b",
        "c.pdf": b"c",
    }
    assert all(Path(_path(conn, r)).is_file() for r in (row, only_old))


def test_different_content_under_the_new_name_stops_that_item_alone(
    home, conn, monkeypatch, capsys
):
    row = _file(home, UPPER, data=b"old")
    free = _file(home, UPPER, name="b.pdf", data=b"b")
    new = home / "attachments" / safe_name(UPPER)
    new.mkdir()
    (new / "a.pdf").write_bytes(b"other")
    _file(home, OTHER)
    paths = [_path(conn, r) for r in (row, free)]

    assert _cli(monkeypatch, home, "--apply") == 1

    assert "conflicts" in capsys.readouterr().out
    assert [_path(conn, r) for r in (row, free)] == paths
    assert [Path(p).read_bytes() for p in paths] == [b"old", b"b"]
    assert (new / "a.pdf").read_bytes() == b"other"
    assert (home / "attachments" / safe_name(OTHER)).is_dir()  # the others went on


def test_paths_of_shared_files_fetched_beside_a_message_follow_it(home, conn):
    d = home / "attachments" / UPPER / "sharepoint"
    d.mkdir(parents=True)
    (d / "plan.docx").write_bytes(b"x")
    conn.execute(
        "INSERT INTO sharepoint_links (url, message_id, fetched_path)"
        " VALUES ('https://example.com/plan', ?, ?)",
        (UPPER, str(d / "plan.docx")),
    )
    conn.commit()

    csn.migrate(conn, home, apply=True)

    (path,) = conn.execute("SELECT fetched_path FROM sharepoint_links").fetchone()
    assert path == str(home / "attachments" / safe_name(UPPER) / "sharepoint" / "plan.docx")
    assert Path(path).is_file()


def test_a_name_taken_in_another_case_gets_the_downloaders_suffix():
    assert csn.free_name("report.pdf", ["Report.pdf", "report.pdf"]) == "report (1).pdf"
    assert csn.free_name("report.pdf", ["Report.pdf", "REPORT (1).pdf"]) == "report (2).pdf"
    assert csn.free_name("notes", ["Notes"]) == "notes (1)"


def test_verify_fails_while_an_old_name_is_left(home, conn, monkeypatch, capsys):
    _file(home, UPPER)
    assert _cli(monkeypatch, home, "--verify") == 1
    assert _cli(monkeypatch, home, "--apply") == 0
    assert _cli(monkeypatch, home, "--verify") == 0
    assert "0 names collide" in capsys.readouterr().out


def test_apply_waits_for_no_running_sync(home, monkeypatch, capsys):
    import fcntl

    from src.pipeline import sync

    monkeypatch.setattr(sync, "DATA_ROOT", home)
    _file(home, UPPER)
    (home / "state").mkdir()
    with open(home / "state" / "sync.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert _cli(monkeypatch, home, "--apply") == 1
    assert _names(home / "attachments") == [UPPER]


def test_apply_is_refused_on_a_replica(home, monkeypatch, capsys):
    _file(home, UPPER)
    monkeypatch.setenv("BRAIN_ROLE", "replica")
    assert _cli(monkeypatch, home, "--apply") == 2
    assert _names(home / "attachments") == [UPPER]


def test_a_real_pair_survives(home, conn, monkeypatch):
    if _folds_case(home):
        pytest.skip("this disk folds letter case, so it cannot hold the pair")
    rows = {i: _file(home, i, data=i.encode()) for i in (UPPER, LOWER)}
    for i in (UPPER, LOWER):
        _extraction(home, i, i)
    # One message with two attachments a letter's case apart.
    pair = {n: _file(home, OTHER, name=n, data=n.encode()) for n in ("Report.pdf", "report.pdf")}
    assert csn.check(conn, home)["colliding"]["attachments"] == 4
    assert csn.migrate(conn, home, apply=False)["in_directory"] == 1

    assert _cli(monkeypatch, home, "--apply") == 0

    for i, row in rows.items():
        assert Path(_path(conn, row)).read_bytes() == i.encode()
        assert read_extraction(home / "extracted", i)["summary"] == i
    for n, row in pair.items():
        assert Path(_path(conn, row)).read_bytes() == n.encode()
    assert Path(_path(conn, pair["report.pdf"])).name == "report (1).pdf"
    # The registrar knows a file by (message id, filename): the renamed one is not new to it.
    conn.execute(
        "INSERT INTO emails (message_id, date_received) VALUES (?, '2026-12-01')", (OTHER,)
    )
    assert register_downloaded_attachments(conn, home / "attachments")["registered"] == 0
    assert sum(csn.check(conn, home)["colliding"].values()) == 0
    assert _cli(monkeypatch, home, "--verify") == 0


def test_an_interrupted_rename_within_a_directory_is_repaired(home, conn, monkeypatch):
    if _folds_case(home):
        pytest.skip("this disk folds letter case, so it cannot hold the pair")
    number = "1001835861126423384"
    pair = {n: _file(home, number, name=n, data=n.encode()) for n in ("Report.pdf", "report.pdf")}

    def killed(self, target):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(Path, "rename", killed)
        with pytest.raises(KeyboardInterrupt):
            csn.migrate(conn, home, apply=True)
    conn.rollback()

    csn.migrate(conn, home, apply=True)

    for name, row in pair.items():
        assert Path(_path(conn, row)).read_bytes() == name.encode()


# --- an extraction a later one replaced ---------------------------------------------------------


def _summaries(directory):
    return {p.name: json.loads(p.read_text())["summary"] for p in directory.glob("*.json")}


def _extracted_twice(home, old="first"):
    path = _extraction(home, UPPER, old)
    os.utime(path, (1_700_000_000, 1_700_000_000))
    _extraction(home, safe_name(UPPER), "second")


def test_a_superseded_extraction_is_set_aside(home, conn, monkeypatch, capsys):
    _extracted_twice(home)

    assert _cli(monkeypatch, home) == 0
    assert "set aside in superseded/: 1" in capsys.readouterr().out
    assert not (home / "extracted" / "superseded").exists()  # a dry run

    assert _cli(monkeypatch, home, "--apply") == 0
    out = capsys.readouterr().out
    assert "set aside in superseded/: 1" in out
    assert "conflicts, left as they were: 0" in out
    assert _summaries(home / "extracted") == {f"{safe_name(UPPER)}.json": "second"}
    aside = {f"{safe_name(UPPER)}.json": "first"}
    assert _summaries(home / "extracted" / "superseded") == aside

    assert _cli(monkeypatch, home, "--apply") == 0
    assert "set aside in superseded/: 0" in capsys.readouterr().out
    assert _summaries(home / "extracted" / "superseded") == aside
    assert _cli(monkeypatch, home, "--verify") == 0


def test_set_aside_twice_keeps_both_and_overwrites_neither(home, conn):
    """The old file is back (a restored tree) after one was set aside."""
    for old in ("first", "first", "third", "third"):
        _extracted_twice(home, old)
        assert csn.migrate(conn, home, apply=True)["files_set_aside"] == 1
    kept = {
        f"{safe_name(UPPER)}.json": "first",
        f"{safe_name(UPPER)}.1700000000.json": "third",
    }
    assert _summaries(home / "extracted" / "superseded") == kept

    # Both names hold other content: it stays, and is reported.
    _extracted_twice(home, "fourth")
    stats = csn.migrate(conn, home, apply=True)

    assert stats["conflicts"] == [str(home / "extracted" / f"{UPPER}.json")]
    assert _summaries(home / "extracted" / "superseded") == kept
    assert _summaries(home / "extracted")[f"{UPPER}.json"] == "fourth"


def test_the_loader_reads_nothing_set_aside(home, conn):
    """Nothing lists extracted/: an extraction is asked for by its email's id."""
    (home / "extracted" / "superseded").mkdir()
    _extraction(home, f"superseded/{safe_name(UPPER)}", "first")
    _extraction(home, OTHER, "other")
    (home / "staging").mkdir()
    emails = [
        {"message_id": m, "subject": m, "date_received": "2026-08-01T10:00:00Z", "content": "c"}
        for m in (UPPER, OTHER)
    ]
    (home / "staging" / "batch-1.json").write_text(json.dumps({"emails": emails}))

    load_extractions(str(home / "brain.db"), str(home / "extracted"), str(home / "staging"))

    assert conn.execute("SELECT message_id, summary FROM emails").fetchall() == [(OTHER, "other")]
