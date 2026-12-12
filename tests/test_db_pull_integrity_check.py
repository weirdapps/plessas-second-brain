"""Tests for the integrity check in scripts/wrappers/launchd/sb-db-pull.sh.

That check has now been wrong twice, in opposite directions, and both times it
was a one-flag mistake that no syntax check could see:

  * before 2026-08-25 it was `SELECT COUNT(*) FROM emails`, which passed on a
    torn database for 386 consecutive runs;
  * from 2026-08-25 it was `sqlite3 -readonly`, which failed on a healthy one
    for all 21 runs it ever made, because brain.db is in WAL mode and the rsync
    that feeds it copies the database file alone, with no `-shm`. A read-only
    open may not create the `-shm` it needs, so it returns "unable to open
    database file (14)" and the job can never exit 0.

Reasoning about flags is what produced both. So these tests do not assert on the
flags: they extract the wrapper's real sqlite3 invocation and run it, once
against a freshly-copied healthy WAL database (must say ok) and once against a
corrupted one (must not). Any future flag that breaks either direction fails
here rather than in production.
"""

import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

_WRAPPER = Path(__file__).parent.parent / "scripts" / "wrappers" / "launchd" / "sb-db-pull.sh"

# The sidecar cleanup that has to bracket the moment the new copy takes the name
# brain.db. `rm -f` on a file that is already gone is a no-op, so running it
# twice costs nothing and closes the gap where a reader recreates a -wal against
# the newly renamed file.
_SIDECAR_RM = 'rm -f "$LOCAL_DATA/brain.db-wal" "$LOCAL_DATA/brain.db-shm"'
# The copy lands under a new name, is checked there, and only then is renamed
# over the replica (issue #149). The rename is the line that replaces brain.db.
_SWAP = 'mv -f "$NEW_DB" "$LOCAL_DATA/brain.db"'

# Captures whatever sits between `sqlite3` and the database path, i.e. the flags
# the wrapper actually passes. An empty capture (a plain open) is the fix.
_INTEGRITY_RE = re.compile(
    r"INTEGRITY=\$\(\s*sqlite3\s+(?P<flags>.*?)\"\$NEW_DB\"\s+'PRAGMA quick_check;'"
)

pytestmark = pytest.mark.skipif(shutil.which("sqlite3") is None, reason="sqlite3 CLI not installed")


# Same principle as _INTEGRITY_RE above: read the real command out of the
# wrapper rather than restating it here. A behavioural test that runs its own
# private copy of the cleanup proves only that `rm` works, and stays green while
# the wrapper it is supposed to be guarding loses the line entirely.
_SIDECAR_RM_RE = re.compile(
    r"^\s*(rm -f [^\n]*brain\.db-wal[^\n]*brain\.db-shm[^\n]*)$", re.MULTILINE
)


def _sidecar_cleanup() -> str:
    """The wrapper's own sidecar-removal command, as written in the wrapper."""
    m = _SIDECAR_RM_RE.search(_WRAPPER.read_text())
    assert m, f"no sidecar cleanup command found in {_WRAPPER}"
    return m.group(1).strip()


def _integrity_flags() -> list[str]:
    """The flags the wrapper passes to sqlite3, read out of the wrapper itself."""
    text = _WRAPPER.read_text()
    m = _INTEGRITY_RE.search(text)
    assert m, f"could not find the quick_check invocation in {_WRAPPER}"
    return m.group("flags").split()


def _make_wal_db(path: Path, rows: int = 50) -> None:
    """A WAL database as the rsync leaves it: the db file alone, no -shm, no -wal.

    The missing -shm is the whole point. A WAL database that still has its
    sidecars opens read-only quite happily, so a fixture that keeps them would
    pass under the exact flag that broke production.
    """
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE emails (id INTEGER PRIMARY KEY, v TEXT)")
    conn.executemany("INSERT INTO emails (v) VALUES (?)", [(f"row-{i}",) for i in range(rows)])
    conn.commit()
    conn.close()
    path.with_suffix(path.suffix + "-shm").unlink(missing_ok=True)
    path.with_suffix(path.suffix + "-wal").unlink(missing_ok=True)


# Builds a database whose -wal OUTLIVES the process, which is the only way to
# reproduce the incident: a clean `conn.close()` checkpoints and unlinks the WAL,
# so a fixture that closes politely can never leave the sidecar the bug needs.
# SIGKILL is the point, not an accident.
#
# `wal_autocheckpoint=0` from the very first statement is the other half. With it
# off, nothing is ever folded back into the main file, so the wal ends up holding
# EVERY page including page 1 and the database file itself stays a stub. That is
# the shape that reproduces: measured here, a 1-frame wal left by a checkpointed
# writer is simply ignored, while a full-coverage one replays in full.
#
# Which makes this the SILENT variant, and the reason these tests assert on
# contents rather than only on quick_check. Replaying a complete older database
# over a newer one leaves a perfectly well-formed file, so quick_check returns
# "ok" and every row is quietly the wrong one. Production caught the louder
# cousin (`sender_signature_index` rowids out of order, from a wal that covered
# only part of the file); this one would have passed the check and been believed.
_WAL_ORPHAN_MAKER = """
import os, signal, sqlite3, sys

path, rows = sys.argv[1], int(sys.argv[2])
conn = sqlite3.connect(path)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA wal_autocheckpoint=0")
conn.execute("CREATE TABLE emails (id INTEGER PRIMARY KEY, v TEXT)")
conn.executemany("INSERT INTO emails (v) VALUES (?)", [(f"old-{i}",) for i in range(rows)])
conn.commit()
os.kill(os.getpid(), signal.SIGKILL)
"""


def _make_db_with_orphan_wal(path: Path, rows: int = 400) -> None:
    """A database left exactly as a killed local writer leaves one: db + live -wal."""
    proc = subprocess.run(
        [sys.executable, "-c", _WAL_ORPHAN_MAKER, str(path), str(rows)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == -signal.SIGKILL, f"maker did not SIGKILL itself: {proc.stderr}"
    wal = path.with_name(f"{path.name}-wal")
    assert wal.exists() and wal.stat().st_size > 0, (
        "no -wal survived; the fixture is not reproducing the bug"
    )


def _content(db: Path) -> list[str]:
    """What a reader actually sees, WAL replay and all.

    Opening is not read-only in effect: it is the act of opening that replays a
    stale wal, which is precisely how the integrity check damaged the copy it was
    checking.
    """
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute("SELECT v FROM emails ORDER BY id")]
    finally:
        conn.close()


def _run_check(db: Path, flags: list[str]) -> str:
    """Reproduce the wrapper's pipeline: sqlite3 … | head -3 | tr '\\n' ' '."""
    proc = subprocess.run(
        ["sqlite3", *flags, str(db), "PRAGMA quick_check;"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    out = (proc.stdout + proc.stderr).splitlines()[:3]
    return " ".join(out).strip()


class TestIntegrityCheck:
    def test_healthy_freshly_copied_wal_db_passes(self, tmp_path):
        """The regression that shipped: a healthy copy must not be called broken."""
        db = tmp_path / "brain.db"
        _make_wal_db(db)
        assert not db.with_name("brain.db-shm").exists(), "fixture must have no -shm"

        assert _run_check(db, _integrity_flags()) == "ok"

    def test_corrupt_db_still_fails(self, tmp_path):
        """The regression before it: the check must not be weakened into a no-op."""
        db = tmp_path / "brain.db"
        _make_wal_db(db, rows=2000)
        with db.open("r+b") as fh:
            fh.seek(3 * 4096)  # scribble over a b-tree page, not the header
            fh.write(b"\xde\xad\xbe\xef" * 256)

        assert _run_check(db, _integrity_flags()) != "ok"


class TestStaleSidecarRemoval:
    """The rsync replaces brain.db but cannot know about its -wal and -shm.

    On 2026-08-29 a 4.5 MB -wal, left behind by a local `src.cli embed` that had
    been killed, outlived the file it belonged to. SQLite does not bind a WAL to
    the particular database it was written for, since replay simply writes frame
    page N over page N, so the integrity check's own read-write open replayed
    stale pages onto the freshly copied database and then reported the damage it
    had just caused, `sender_signature_index` rowids out of order, while both the
    VPS original and the snapshot it had copied verified `ok`.

    The copy was never the problem, so no amount of hardening the copy would have
    found this. What matters is that nothing belonging to the old database is
    still lying beside the new one when anything opens it.
    """

    def test_sidecars_are_cleared_on_both_sides_of_the_swap(self):
        """Before, because the old -wal must not survive the swap; after, because
        a reader holding the old inode can recreate one against the new file
        straight after the rename."""
        text = _WRAPPER.read_text()
        swap_at = text.find(_SWAP)
        assert swap_at != -1, f"could not find the rename that replaces brain.db in {_WRAPPER}"
        check_at = text.find("INTEGRITY=$(sqlite3")
        assert -1 < check_at < swap_at, "the new copy must be checked before it replaces brain.db"

        before = text.rfind(_SIDECAR_RM, check_at, swap_at)
        after = text.find(_SIDECAR_RM, swap_at)
        assert before != -1, "no sidecar cleanup before the swap: a stale -wal survives it"
        assert after != -1, "no sidecar cleanup after the swap: a reader can recreate one"

    def test_cleanup_removes_sidecars_and_spares_the_database(self, tmp_path):
        """Run the wrapper's own line, not a paraphrase of it."""
        db = tmp_path / "brain.db"
        _make_wal_db(db)
        pristine = db.read_bytes()
        for suffix in ("-wal", "-shm"):
            db.with_name(f"brain.db{suffix}").write_bytes(b"stale frames from the old database")

        subprocess.run(
            ["bash", "-c", f'LOCAL_DATA="{tmp_path}"; {_sidecar_cleanup()}'],
            check=True,
            timeout=30,
        )

        assert not db.with_name("brain.db-wal").exists()
        assert not db.with_name("brain.db-shm").exists()
        assert db.read_bytes() == pristine, "cleanup must not touch the database itself"
        assert _run_check(db, _integrity_flags()) == "ok"

    # The two tests above assert on the wrapper's TEXT and on what `rm` does.
    # Neither reproduces the replay, so commenting both cleanup lines out of the
    # wrapper leaves them green. The two below fail in that state, which is the
    # only reason they are worth their runtime: this check has now been wrong
    # three times, and each time the previous test suite still passed.

    def test_an_orphan_wal_silently_replaces_the_replica_it_lands_beside(self, tmp_path):
        """The incident itself, from scratch: replay writes frame page N over page
        N of whatever file now sits at that path, and SQLite never checks that it
        is the same database the frames came from.

        Note what passes and what fails here: quick_check says "ok". The copy is
        structurally perfect and entirely the wrong data."""
        db = tmp_path / "brain.db"
        _make_db_with_orphan_wal(db)
        snapshot = tmp_path / "brain.snapshot.db"
        _make_wal_db(snapshot, rows=120)
        expected = _content(snapshot)

        shutil.copy(snapshot, db)  # what the rsync does, sidecars untouched
        assert db.with_name("brain.db-wal").exists(), "the orphan -wal is the premise"

        verdict = _run_check(db, _integrity_flags())
        assert verdict != "ok" or _content(db) != expected, (
            "a stale -wal beside a freshly copied replica must not go unnoticed; "
            f"quick_check said {verdict!r} and the contents matched the snapshot"
        )

    def test_the_wrappers_cleanup_makes_the_copy_faithful(self, tmp_path):
        """Same setup, with the wrapper's own rm run first. Asserting on contents
        and not only on quick_check is deliberate: the full-coverage variant of
        this bug replays as a clean whole-file revert that quick_check calls ok."""
        db = tmp_path / "brain.db"
        _make_db_with_orphan_wal(db)
        snapshot = tmp_path / "brain.snapshot.db"
        _make_wal_db(snapshot, rows=120)
        expected = _content(snapshot)

        subprocess.run(
            ["bash", "-c", f'LOCAL_DATA="{tmp_path}"; {_sidecar_cleanup()}'],
            check=True,
            timeout=30,
        )
        shutil.copy(snapshot, db)

        assert _run_check(db, _integrity_flags()) == "ok"
        assert _content(db) == expected, "the replica must be exactly what was copied"


class TestSnapshotPathAgreement:
    """The path `.backup` WRITES must be the path rsync READS.

    Making the producer-side snapshot per-consumer changed the first and not the
    second, so both Macs wrote brain.snapshot.<host>.db and then pulled the old
    shared brain.snapshot.db, which nothing updates any more. Every run still
    exited 0 and logged "synced OK" against a frozen file. Two spellings of one
    path was the entire cause.
    """

    def test_both_sides_derive_from_one_variable(self):
        text = _WRAPPER.read_text()
        assert 'SNAP_NAME="brain.snapshot.$(hostname -s).db"' in text, (
            "the snapshot filename should be defined once, from the hostname"
        )
        assert 'REMOTE_SNAP="\\$HOME/.second-brain/$SNAP_NAME"' in text, (
            "REMOTE_SNAP must be built from SNAP_NAME, not spelled out again"
        )
        assert '"$RSYNC" $DB_RSYNC_OPTS "$VPS:~/.second-brain/$SNAP_NAME"' in text, (
            "the rsync must read $SNAP_NAME, the same file .backup wrote"
        )

    def test_no_bare_shared_snapshot_path_survives(self):
        """The shared path is what every consumer used to collide on."""
        text = _WRAPPER.read_text()
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            assert 'brain.snapshot.db"' not in line, (
                f"a shared, non-per-host snapshot path is back: {line.strip()}"
            )


class TestRsyncChoice:
    """macOS /usr/bin/rsync is openrsync, which fails a delta transfer once the
    local copy passes 4 GiB. brain.db crossed it on 2026-10-01 and every hourly
    pull then died at the same byte (rc=12) while embeddings.npz kept syncing,
    because launchd's PATH has no Homebrew."""

    def _choice(self, present: set[str], tmp_path: Path) -> tuple[str, str]:
        text = _WRAPPER.read_text()
        start = text.index("RSYNC=/usr/bin/rsync")
        fallback = 'DB_RSYNC_OPTS="$RSYNC_OPTS --whole-file"'
        end = text.index("\n", text.index(fallback))
        block = text[start:end]
        for name in ("/opt/homebrew/bin/rsync", "/usr/local/bin/rsync"):
            fake = tmp_path / name.strip("/").replace("/", "_")
            if name in present:
                fake.write_text("#!/bin/sh\n")
                fake.chmod(0o755)
            block = block.replace(name, str(fake))
        script = (
            f'RSYNC_OPTS="-az --timeout=180"\n{block}\nprintf "%s|%s" "$RSYNC" "$DB_RSYNC_OPTS"\n'
        )
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
        rsync, opts = out.stdout.split("|")
        return rsync, opts

    def test_homebrew_rsync_is_preferred(self, tmp_path):
        rsync, opts = self._choice({"/opt/homebrew/bin/rsync", "/usr/local/bin/rsync"}, tmp_path)
        assert rsync.endswith("opt_homebrew_bin_rsync")
        assert "--whole-file" not in opts
        assert "--inplace" in opts

    def test_usr_local_rsync_is_next(self, tmp_path):
        rsync, opts = self._choice({"/usr/local/bin/rsync"}, tmp_path)
        assert rsync.endswith("usr_local_bin_rsync")
        assert "--whole-file" not in opts

    def test_openrsync_alone_copies_brain_db_whole(self, tmp_path):
        rsync, opts = self._choice(set(), tmp_path)
        assert rsync == "/usr/bin/rsync"
        assert opts.split() == ["-az", "--timeout=180", "--whole-file"]

    def test_every_transfer_goes_through_the_choice(self):
        for line in _WRAPPER.read_text().splitlines():
            code = line.split("#", 1)[0]
            assert not re.match(r"\s*rsync\s", code), (
                f"a bare rsync call bypasses the chosen binary: {line.strip()}"
            )


class TestSnapshotUnderWriters:
    """The producer-side snapshot must finish while another connection keeps committing.

    The sqlite3 CLI's `.backup` copies 100 pages a step and starts again whenever another
    connection writes between two steps: on 2026-10-16 a commit about every 6 s kept the
    21:45 pull copying for an hour. SNAPSHOT_PY copies every page in one step, under one
    read transaction, so a writer cannot restart it. At this size (about 200 MB) the CLI's
    `.backup` was still copying after 20 s beside the same writer, and SNAPSHOT_PY took
    0.4 s (measured on the Mac, 2026-10-16); at 10 MB both finish, which proves nothing.
    """

    def test_the_snapshot_finishes_and_reads_clean_while_a_writer_commits(self, tmp_path):
        code = re.search(r"^SNAPSHOT_PY='([^']*)'$", _WRAPPER.read_text(), re.MULTILINE)
        assert code, "the snapshot code should be one single-quoted SNAPSHOT_PY line"
        src = tmp_path / "brain.db"
        conn = sqlite3.connect(src)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
        conn.executemany("INSERT INTO t (body) VALUES (?)", [("x" * 2000,)] * 100_000)
        conn.commit()
        conn.close()
        stop = threading.Event()
        commits = []

        def write():
            writer = sqlite3.connect(src, timeout=30)
            while not stop.is_set():
                writer.execute("INSERT INTO t (body) VALUES ('y')")
                writer.commit()
                commits.append(1)
            writer.close()

        thread = threading.Thread(target=write)
        thread.start()
        try:
            out = subprocess.run(
                [sys.executable, "-c", code.group(1), str(src), str(tmp_path / "snap.db")],
                capture_output=True,
                text=True,
                timeout=60,
            )
        finally:
            stop.set()
            thread.join()

        assert out.returncode == 0, out.stderr
        assert commits, "the writer should have committed while the snapshot ran"
        snap = sqlite3.connect(tmp_path / "snap.db")
        assert snap.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert snap.execute("SELECT COUNT(*) FROM t").fetchone()[0] >= 100_000
        snap.close()
