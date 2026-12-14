"""File and directory names made from message ids, safe on a disk that folds letter case.

A mailbox id is case-sensitive base64 built on a counter, so two ids can differ in letter case
alone. Named by the bare id, such a pair shares one file or directory on a disk that folds case
(macOS's default). Every name made from an id therefore ends in a digest of the exact id:
"<id>.<digest>". Names written before hold the bare id until `maint case-safe-names` renames them
(src/store/case_safe_names.py), so a reader goes by message_id_of(), or tries both of dir_names().
"""

import hashlib
import re
import unicodedata

_DIGEST = re.compile(r"(.+)\.([0-9a-f]{16})", re.DOTALL)
_BARE_ID = re.compile(r"(?=.*[A-Z])[A-Za-z0-9+=_-]{20,}")


def _digest(message_id: str) -> str:
    return hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:16]


def safe_name(message_id: str) -> str:
    """The name of what belongs to exactly `message_id`."""
    return f"{message_id}.{_digest(message_id)}"


def message_id_of(name: str) -> str:
    """The id a name was made from, in either form: a name with no digest of its own is the id."""
    match = _DIGEST.fullmatch(name)
    return match[1] if match and match[2] == _digest(match[1]) else name


def dir_names(name: str) -> tuple[str, str]:
    """Both names of the directory `name` (an id, or either name) stands for, the new one first."""
    message_id = message_id_of(name)
    return safe_name(message_id), message_id


def is_bare_id(name: str) -> bool:
    """Whether `name` is a mailbox id with no digest, the names that can collide.

    A number (Apple Mail's ids, documents') has no case to fold, and keeps its name.
    """
    return _BARE_ID.fullmatch(name) is not None


def fold(name: str) -> str:
    """`name` as a disk that folds case compares it: case, and how an accent is spelled."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())
