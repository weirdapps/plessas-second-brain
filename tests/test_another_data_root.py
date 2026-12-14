"""A row keeps the absolute path of the host that wrote it. Every reader finds the file under
this host's root, by its directory and name, when nothing lies at the recorded path
(src/store/file_hashes.py locate_file)."""

import json
import os
import sqlite3

import pytest
from PIL import Image

import tests.test_orphan_reaper as reaper
from src.extract import attachment_pipeline, image_pipeline
from src.store import loader
from src.store.schema import create_database

ELSEWHERE = "/some/other/root/attachments"
NAME = "a.png"


@pytest.fixture
def root(tmp_path, monkeypatch):
    here = tmp_path / "attachments"
    here.mkdir()
    for module in (attachment_pipeline, image_pipeline):
        monkeypatch.setattr(module, "ATTACHMENTS_DIR", here)
    monkeypatch.setattr("src.config.ATTACHMENTS_DIR", here)
    return here


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "brain.db"
    create_database(str(path)).close()
    return str(path)


@pytest.fixture
def conn(db_path):
    c = sqlite3.connect(db_path)
    yield c
    c.close()


def _row(conn, name, data, *, mime=None, sha=None, message_id="1000"):
    """An email with one attachment, recorded under the other host's root."""
    email_id = conn.execute(
        "INSERT INTO emails (message_id, date_received, subject) VALUES (?, ?, 's')",
        (message_id, "2026-08-01T10:00:00Z"),
    ).lastrowid
    att = conn.execute(
        "INSERT INTO attachments (email_id, message_id, filename, mime_type, file_size, file_path,"
        " sha256, exported_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'now')",
        (email_id, message_id, name, mime, len(data), f"{ELSEWHERE}/{message_id}/{name}", sha),
    ).lastrowid
    conn.commit()
    return att


def _file(root, name, data, message_id="1000"):
    path = root / message_id / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)
    return path


def _png(root, message_id="1000"):
    path = root / message_id / NAME
    path.parent.mkdir(exist_ok=True)
    Image.effect_noise((200, 200), 80).save(path)
    return path


def test_phase_1_reads_it(root, conn, db_path):
    text = "The text of a note, long enough for the reader to take it as text."
    _file(root, "note.txt", text.encode())
    _row(conn, "note.txt", text.encode(), mime="text/plain")

    attachment_pipeline.run_phase1(db_path)

    held = conn.execute("SELECT extracted_text FROM attachment_content").fetchone()[0]
    assert held.strip() == text


def test_the_transcription_finds_it(root, conn):
    path = _png(root)
    _row(conn, NAME, b"", mime="image/png", sha="abc")

    assert image_pipeline.file_on_disk(conn, "abc") == path


def test_the_image_pass_classifies_it(root, conn):
    _png(root)
    _row(conn, NAME, b"", mime="image/png")

    stats = image_pipeline.run_backfill(conn=conn, run_vision=False)

    assert (stats["classified"], stats["missing"], stats["failed"]) == (1, 0, 0)


def test_an_image_that_is_nowhere_is_missing(root, conn):
    _row(conn, NAME, b"", mime="image/png")

    assert image_pipeline.run_backfill(conn=conn, run_vision=False)["missing"] == 1


def test_the_loaders_image_hook_finds_it(root, conn, db_path, tmp_path, monkeypatch):
    path = _png(root)
    seen = []
    monkeypatch.setattr(
        image_pipeline, "process_single_image", lambda **kw: seen.append(kw["img_path"])
    )
    # The hook reads the rows its email has when it is loaded: here they wait for it, as they
    # do for an email loaded again.
    email = {"message_id": "1000", "subject": "s", "date_received": "2026-08-01T10:00:00Z"}
    email |= {"sender": {"name": "A", "address": "a@example.com"}, "content": "body"}
    conn.executescript(
        "CREATE TRIGGER att AFTER INSERT ON emails BEGIN"
        " INSERT INTO attachments (email_id, message_id, filename, mime_type, file_path,"
        f" exported_at) VALUES (NEW.id, '1000', '{NAME}', 'image/png',"
        f" '{ELSEWHERE}/1000/{NAME}', 'now'); END;"
    )
    staging, extracted = tmp_path / "staging", tmp_path / "extracted"
    staging.mkdir()
    extracted.mkdir()
    (staging / "batch-1.json").write_text(json.dumps({"emails": [email]}))
    (extracted / "1000.json").write_text(json.dumps({"message_id": "1000", "summary": "s"}))

    loader.load_extractions(db_path, str(extracted), str(staging))

    assert seen == [path]


# --- the orphan reaper -------------------------------------------------------------------------


def _orphan(root, name, data):
    """An old directory no row names."""
    path = _file(root, name, data, message_id="2000")
    os.utime(path, (0, 0))
    os.utime(path.parent, (0, 0))
    return path


def _reap(db_path, root):
    return reaper._REAPER.reap_orphan_attachments(db_path, root, apply=True)


def test_the_reaper_compares_an_orphan_with_the_registered_copy(root, conn, db_path):
    _file(root, "a.pdf", b"same bytes")
    _row(conn, "a.pdf", b"same bytes")
    orphan = _orphan(root, "a.pdf", b"same bytes")

    stats = _reap(db_path, root)

    assert (stats["deleted"], stats["adopted"], orphan.exists()) == (1, 0, False)


def test_the_reaper_takes_the_hash_of_a_registered_copy_on_disk(root, conn, db_path):
    kept = _file(root, "b.pdf", b"same bytes")
    _row(conn, "b.pdf", b"same bytes", sha=reaper._REAPER.sha256_of_file(kept))
    orphan = _orphan(root, "a.pdf", b"same bytes")

    stats = _reap(db_path, root)

    assert (stats["deleted"], orphan.exists(), kept.exists()) == (1, False, True)


def test_the_reaper_keeps_the_last_copy_when_the_registered_file_is_nowhere(root, conn, db_path):
    orphan = _orphan(root, "a.pdf", b"same bytes")
    _row(conn, "a.pdf", b"same bytes", sha=reaper._REAPER.sha256_of_file(orphan))

    stats = _reap(db_path, root)

    # Adopted: the bytes are filed as a document, not deleted as a duplicate.
    assert (stats["deleted"], stats["adopted"]) == (0, 1)
    assert [p.read_bytes() for p in root.rglob("a.pdf")] == [b"same bytes"]


def test_a_file_is_never_a_copy_of_itself(root):
    """A recorded path can lead to the orphan itself: on a disk that folds case, two ids one
    letter's case apart name one directory."""
    orphan = _orphan(root, "a.pdf", b"same bytes")
    known = {("a.pdf", 10): [f"{ELSEWHERE}/2000/a.pdf"]}

    assert not reaper._REAPER._is_duplicate(orphan, 10, known, set(), {}, root)


def test_an_adopted_file_settled_under_the_other_root_is_not_deleted(
    root, conn, db_path, monkeypatch
):
    """Adoption answers with the recorded path of the copy it holds. When that is the orphan
    itself, deleting it would lose the copy; when it is another file, the orphan can go."""
    orphan = _orphan(root, "a.pdf", b"same bytes")
    answer = {"skipped": True, "file_path": f"{ELSEWHERE}/2000/a.pdf"}
    monkeypatch.setattr(reaper._REAPER, "ingest_document", lambda *a, **kw: answer)

    assert _reap(db_path, root)["originals_kept"] == 0
    assert orphan.exists()

    _file(root, "a.pdf", b"same bytes")
    answer["file_path"] = f"{ELSEWHERE}/1000/a.pdf"
    os.utime(orphan.parent, (0, 0))

    assert _reap(db_path, root)["originals_kept"] == 0
    assert not orphan.exists()
