"""Rename the files and directories named by a bare message id, so that the data home can be
copied to a disk that folds letter case and lose nothing.

    python -m src.cli maint case-safe-names            # count; change nothing
    python -m src.cli maint case-safe-names --apply    # rename, and update the rows
    python -m src.cli maint case-safe-names --verify   # exit 1 while a name is unsafe

Two message ids can differ in letter case alone (src/message_names.py). New names carry a digest
of the id; this gives it to the names written before: attachments/<id>/ with the paths the store
records in it (attachments.file_path, sharepoint_links.fetched_path), and extracted/<id>.json.
Only that part of a path changes: one recorded on another host keeps its own prefix, and is found
under this root as before (src/store/file_hashes.py locate_file). Two files in one attachment
directory whose names differ in case alone are told apart as the downloader tells two equal names:
the second becomes "name (1).ext", on disk and in its row.

An item's rows are committed before its rename. What is left on disk under an old name is then
always the work still owed, so a run killed at any point is finished by running it again; a row
left behind by a tree already renamed (a store restored from an older backup) is brought up to
date too. A rename that fails puts its rows back.

Nothing is deleted or overwritten with other content. Where both names exist, the old one's files
move into the new one, and a file already there with the same bytes is the same file. With
different bytes an attachment directory is left whole under its old name and reported (exit 1).
An old extraction file is then one that a later extraction replaced (extraction_files.py reads the
new name first), and goes to extracted/superseded/, which nothing reads.

--apply holds the sync's lock, and the other jobs that write here take none: stop the timers
first. It refuses to run on a replica.
"""

import argparse
import filecmp
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

from src.message_names import fold, is_bare_id, message_id_of, safe_name
from src.store.file_hashes import locate_file

_PATH_COLUMNS = (("attachments", "file_path"), ("sharepoint_links", "fetched_path"))
SUPERSEDED = "superseded"
SHOWN = 20


def collisions(names) -> list[list[str]]:
    """The names that are one name on a disk that folds case, group by group, sorted."""
    groups = defaultdict(list)
    for name in sorted(set(names)):
        groups[fold(name)].append(name)
    return [group for group in groups.values() if len(group) > 1]


def free_name(name: str, taken) -> str:
    """`name` with the first " (n)" no name in `taken` collides with, the downloader's scheme."""
    folded = {fold(t) for t in taken}
    stem, ext = os.path.splitext(name)
    n = 1
    while fold(f"{stem} ({n}){ext}") in folded:
        n += 1
    return f"{stem} ({n}){ext}"


def _bare_id_in(path: str) -> tuple[list[str], int] | None:
    """The parts of a recorded path and which of them is a bare message id: the directory of
    the file, or the one above "sharepoint" (src/export/outlook_attachments.py)."""
    if path.startswith("text:"):
        return None
    parts = path.split("/")
    at = len(parts) - (3 if parts[-2:-1] == ["sharepoint"] else 2)
    return (parts, at) if at >= 0 and is_bare_id(parts[at]) else None


def _rows_by_id(conn: sqlite3.Connection) -> dict[str, list[tuple[str, int, str, str]]]:
    """message id -> (its UPDATE, rowid, path now, path after) of each path naming it bare."""
    rows = defaultdict(list)
    for table, column in _PATH_COLUMNS:
        update = f"UPDATE {table} SET {column} = ? WHERE rowid = ?"
        for rowid, path in conn.execute(
            f"SELECT rowid, {column} FROM {table} WHERE {column} IS NOT NULL"
        ):
            found = _bare_id_in(path)
            if found:
                parts, at = found
                message_id = parts[at]
                new = "/".join([*parts[:at], safe_name(message_id), *parts[at + 1 :]])
                rows[message_id].append((update, rowid, path, new))
    return rows


def _files_under(directory: Path) -> list[Path]:
    return [p for p in sorted(directory.rglob("*")) if p.is_symlink() or not p.is_dir()]


def _same_bytes(a: Path, b: Path) -> bool:
    filecmp.clear_cache()  # it answers for a changed file of the same size and mtime
    return a.is_file() and b.is_file() and filecmp.cmp(a, b, shallow=False)


def _clash(old: Path, new: Path) -> bool:
    """Whether a file of `old` is in `new` with other content."""
    return any(
        os.path.lexists(target := new / f.relative_to(old)) and not _same_bytes(f, target)
        for f in _files_under(old)
    )


def _move_directory(old: Path, new: Path) -> None:
    """Give `old` the name `new`, or move its files into a `new` that _clash() cleared."""
    if not new.exists():
        old.rename(new)
        return
    for f in _files_under(old):
        target = new / f.relative_to(old)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(f, target)
    for directory in sorted((d for d in old.rglob("*") if d.is_dir()), reverse=True):
        directory.rmdir()
    old.rmdir()


def _directories(conn: sqlite3.Connection, root: Path, stats: dict, apply: bool) -> None:
    names = {e.name for e in os.scandir(root) if e.is_dir(follow_symlinks=False)}
    found = {n for n in names if is_bare_id(n)}
    stats["dirs_found"] = len(found)
    stats["dirs_done"] = sum(message_id_of(n) != n for n in names)
    rows = _rows_by_id(conn)
    for message_id in sorted(found | rows.keys()):
        old, new = root / message_id, root / safe_name(message_id)
        on_disk, mine = message_id in found, rows.get(message_id, [])
        if on_disk and new.name in names and _clash(old, new):
            stats["conflicts"].append(str(old))
            continue
        if apply:
            for update, rowid, _path, path in mine:
                conn.execute(update, (path, rowid))
            conn.commit()
            try:
                if on_disk:
                    _move_directory(old, new)
            except OSError as e:
                for update, rowid, path, _new in mine:
                    conn.execute(update, (path, rowid))
                conn.commit()
                stats["failed"].append(f"{old}: {e}")
                continue
        stats["rows_updated"] += len(mine)
        stats["dirs_renamed"] += on_disk


def _aside(old: Path, name: str) -> Path | None:
    """Where in superseded/ the extraction `old` goes: `name`, or `name` with its mtime when that
    holds other content. None when both do."""
    for target in (f"{name}.json", f"{name}.{int(old.stat().st_mtime)}.json"):
        path = old.parent / SUPERSEDED / target
        if not os.path.lexists(path) or _same_bytes(old, path):
            return path
    return None


def _extractions(directory: Path, stats: dict, apply: bool) -> None:
    names = set(os.listdir(directory))
    stats["files_done"] = sum(
        n.endswith(".json") and message_id_of(n[:-5]) != n[:-5] for n in names
    )
    for name in sorted(n for n in names if n.endswith(".json") and is_bare_id(n[:-5])):
        stats["files_found"] += 1
        safe = safe_name(name[:-5])
        old, new, counted = directory / name, directory / f"{safe}.json", "files_renamed"
        if new.name in names and not _same_bytes(old, new):
            aside = _aside(old, safe)
            if aside is None:
                stats["conflicts"].append(str(old))
                continue
            new, counted = aside, "files_set_aside"
        if apply:
            try:
                new.parent.mkdir(exist_ok=True)
                os.replace(old, new)
            except OSError as e:
                stats["failed"].append(f"{old}: {e}")
                continue
        stats[counted] += 1


def _within_directories(conn: sqlite3.Connection, root: Path, stats: dict, apply: bool) -> None:
    """Tell apart the files of one directory whose names differ in case alone."""
    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        if not entry.is_dir(follow_symlinks=False):
            continue
        names = os.listdir(entry.path)
        for group in collisions(names):
            for name in group[1:]:
                if Path(entry.path, name).is_dir():
                    continue  # --verify names it
                stats["in_directory"] += 1
                if not apply:
                    continue
                new = free_name(name, names)
                message_id = message_id_of(entry.name)
                rows = [
                    (att_id, path)
                    for att_id, path in conn.execute(
                        "SELECT id, file_path FROM attachments WHERE substr(file_path, ?) = ?",
                        (-len(name) - 1, f"/{name}"),
                    )
                    if message_id_of(Path(path).parent.name) == message_id
                ]
                # The registrar knows a file by its message and `filename`, so both follow.
                for att_id, path in rows:
                    conn.execute(
                        "UPDATE attachments SET file_path = ?, filename = ? WHERE id = ?",
                        (str(Path(path).with_name(new)), new, att_id),
                    )
                conn.commit()
                try:
                    Path(entry.path, name).rename(Path(entry.path, new))
                except OSError as e:
                    for att_id, path in rows:
                        conn.execute(
                            "UPDATE attachments SET file_path = ?, filename = ? WHERE id = ?",
                            (path, name, att_id),
                        )
                    conn.commit()
                    stats["failed"].append(f"{Path(entry.path, name)}: {e}")
                    continue
                stats["rows_updated"] += len(rows)
                names.append(new)


def migrate(conn: sqlite3.Connection, data_root: Path, *, apply: bool) -> dict:
    """Count the old names under `data_root`, and with `apply` rename them (module docstring).
    A dry run counts in `*_renamed`, `rows_updated` and `in_directory` what --apply would do."""
    stats: dict = dict.fromkeys(
        "dirs_found dirs_renamed dirs_done files_found files_renamed files_set_aside files_done"
        " rows_updated in_directory".split(),
        0,
    )
    stats.update(conflicts=[], failed=[])
    if apply:
        # A commit must be on disk before the rename that follows it, also if the power goes.
        conn.execute("PRAGMA synchronous = FULL")
    attachments, extracted = data_root / "attachments", data_root / "extracted"
    if attachments.is_dir():
        _directories(conn, attachments, stats, apply)
        _within_directories(conn, attachments, stats, apply)
    if extracted.is_dir():
        _extractions(extracted, stats, apply)
    return stats


def _found_rows(conn: sqlite3.Connection, root: Path) -> tuple[set[int], int]:
    """The attachment rows whose file should be on disk and is, and how many should be."""
    live = conn.execute(
        "SELECT id, file_path FROM attachments"
        " WHERE file_removed_at IS NULL AND file_path NOT LIKE 'text:%'"
    ).fetchall()
    return {att_id for att_id, path in live if locate_file(path, root) is not None}, len(live)


def check(conn: sqlite3.Connection, data_root: Path) -> dict:
    """What a disk that folds case would lose: every name in the tree that another in its
    directory equals once folded, counted by top-level directory, with examples; and the names
    and paths that hold a bare id still."""
    colliding: Counter[str] = Counter()
    examples: list[str] = []
    unsafe = sum(len(rows) for rows in _rows_by_id(conn).values())
    seen = set()
    # Links are followed, since attachments/ can be one; each real directory is read once.
    for here, dirs, files in os.walk(data_root, followlinks=True):
        real = os.path.realpath(here)
        if real in seen:
            dirs.clear()
            continue
        seen.add(real)
        top = os.path.relpath(here, data_root).split(os.sep)[0]
        for group in collisions(dirs + files):
            colliding[top] += len(group)
            examples += [os.path.join(here, name) for name in group]
        if here == str(data_root / "attachments"):
            unsafe += sum(is_bare_id(d) for d in dirs)
        elif here == str(data_root / "extracted"):
            unsafe += sum(f.endswith(".json") and is_bare_id(f[:-5]) for f in files)
    return {"colliding": colliding, "examples": examples, "unsafe": unsafe}


def _show(label: str, items: list[str]) -> None:
    for item in items[:SHOWN]:
        print(f"    {label}: {item}")
    if len(items) > SHOWN:
        print(f"    and {len(items) - SHOWN:,} more")


def _print_check(conn: sqlite3.Connection, data_root: Path, *, examples: bool) -> bool:
    """Print check() and how many rows find their file; whether every name is safe."""
    state = check(conn, data_root)
    found, live = _found_rows(conn, data_root / "attachments")
    where = ", ".join(f"{top} {n:,}" for top, n in sorted(state["colliding"].items()))
    total = sum(state["colliding"].values())
    print(
        f"  {total:,} names collide once letter case is folded" + (f" ({where})" if where else "")
    )
    if examples:
        _show("collides", state["examples"])
    print(f"  {state['unsafe']:,} names and recorded paths hold a bare message id")
    print(f"  {len(found):,} of {live:,} attachment rows not swept find their file")
    return not total and not state["unsafe"]


def _apply(args) -> dict:
    from src import config
    from src.store.schema import ensure_schema, get_connection

    root = Path(config.DATA_ROOT)
    conn = get_connection(str(args.db))
    try:
        ensure_schema(conn)
        before, _ = _found_rows(conn, root / "attachments")
        stats = migrate(conn, root, apply=True)
        after, _ = _found_rows(conn, root / "attachments")
        stats["lost"] = len(before - after)
        _print_stats(stats)
        print(f"  rows that found their file before and do not now: {stats['lost']:,}")
        stats["safe"] = _print_check(conn, root, examples=True)
    finally:
        conn.close()
    return stats


def _print_stats(stats: dict) -> None:
    for label, kind in (("attachment directories", "dirs"), ("extraction files", "files")):
        print(
            f"  {label}: {stats[f'{kind}_found']:,} found under a bare id,"
            f" {stats[f'{kind}_renamed']:,} renamed, {stats[f'{kind}_done']:,} already done"
        )
    print(f"  superseded extractions, set aside in {SUPERSEDED}/: {stats['files_set_aside']:,}")
    print(f"  recorded paths updated: {stats['rows_updated']:,}")
    print(f"  files told apart from another in their directory: {stats['in_directory']:,}")
    print(f"  conflicts, left as they were: {len(stats['conflicts']):,}")
    _show("conflict", stats["conflicts"])
    if stats["failed"]:
        print(f"  failed, left as they were: {len(stats['failed']):,}")
        _show("failed", stats["failed"])


def cmd_case_safe_names(args) -> int:
    """`brain maint case-safe-names`. Exit 1 when something is left to look at."""
    from src import config
    from src.store.sql_readonly import connect_read_only

    if args.apply:
        from src.pipeline.sync import _holding_the_sync_lock

        if config.is_replica():
            print(config.replica_refusal("case-safe-names --apply"), file=sys.stderr)
            return 2
        print("case-safe-names:")
        stats = _holding_the_sync_lock(_apply)(args)
        if not isinstance(stats, dict):  # a sync holds the lock, which said so
            return 1
        return int(
            bool(stats["conflicts"] or stats["failed"] or stats["lost"] or not stats["safe"])
        )

    root = Path(config.DATA_ROOT)
    conn = connect_read_only(str(args.db))
    try:
        if args.verify:
            print("case-safe-names --verify:")
            return int(not _print_check(conn, root, examples=True))
        print("case-safe-names: DRY RUN, nothing changed; --apply would do this")
        _print_stats(migrate(conn, root, apply=False))
        print("now:")
        _print_check(conn, root, examples=False)
    finally:
        conn.close()
    return 0


def add_maint_parser(maint_subparsers) -> None:
    """`brain maint case-safe-names`."""
    parser = maint_subparsers.add_parser(
        "case-safe-names",
        help="Rename what is named by a bare message id, so the data home can be copied to a"
        " disk that folds letter case (a dry run unless --apply)",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Count only (default)")
    mode.add_argument("--apply", action="store_true", help="Rename, and update the rows")
    mode.add_argument(
        "--verify", action="store_true", help="Check every name and path; exit 1 if one is unsafe"
    )
    parser.set_defaults(func=cmd_case_safe_names)
