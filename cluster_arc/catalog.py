"""Discover explicitly named jobs, without importing their adapters or starting a driver."""
from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat

from . import messages, streams
from .records import Hold, decode, exclusive, private, put, require


def label(value):
    require(type(value) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,63}", value),
            "Use a short name starting with a letter, then letters, digits, hyphens, dots or underscores")
    return value


@dataclass(frozen=True)
class Entry:
    root: Path
    opening: str
    inode: tuple


def sealed(path, *, mode=0o400, limit=131072):
    """One bounded record, owned by this account and reached without links."""
    with streams.reader(path) as (file, info):
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode and info.st_size <= limit,
                "Unsafe catalog record")
        raw = file.read(limit + 1)
        end = os.fstat(file.fileno())
        require(len(raw) == info.st_size and end.st_ctime_ns == info.st_ctime_ns, "Catalog record changed")
        return raw


def _entry(root):
    private(root, directory=True)
    path = private(root / "journal.sqlite")
    before = path.stat()
    with messages._Observer(path, None) as journal:
        row, opening = next(journal.events(), (None, None))
    require(row and row["kind"] == "open" and os.path.samestat(before, path.stat()), "Unstable job")
    return Entry(root, opening, (before.st_dev, before.st_ino))


def registered(root):
    data = decode(sealed(root / "registration.json", limit=1024))
    require(type(data) is dict and data.keys() == {"name", "opening"}, "Invalid registration")
    entry = _entry(root)
    require(data["opening"] == entry.opening, "A different job is registered here")
    return label(data["name"]), entry


def discover(folder, admit=registered, *, fixed=None, reserved=()):
    """Ask a trusted local reader which direct children were admitted.

    An installation can require stronger evidence than a local registration.
    The callback returns a name and a selection with an opening receipt. Neither
    names nor records are paths. A collision makes both dynamic entries unavailable.
    """
    base = private(Path(folder).absolute(), directory=True)
    aliases = dict(fixed or {})
    blocked = {name.casefold() for name in (*aliases, *reserved)}
    existing = {item.opening for item in aliases.values()}
    candidates = []
    for child in streams.names(base, directories=True):
        try:
            name, entry = admit(private(base / child, directory=True))
            if label(name).casefold() not in blocked and entry.opening not in existing:
                candidates.append((name, entry))
        except (OSError, KeyError, TypeError, ValueError, Hold, RecursionError):
            continue
    names = Counter(name.casefold() for name, _ in candidates)
    openings = Counter(entry.opening for _, entry in candidates)
    return aliases | {name: entry for name, entry in candidates
                      if names[name.casefold()] == openings[entry.opening] == 1}


def record(root, name):
    """Bind a job to its opening. For sites with a separate admission/name lock.

    This does not reserve a name or grant read access. Use register for local jobs.
    """
    name = label(name)
    entry = _entry(Path(root).absolute())
    path = entry.root / "registration.json"
    data = dict(name=name, opening=entry.opening)
    if not os.path.lexists(path):
        put(path, data)
    require(registered(entry.root) == (name, entry), "Unknown registration")
    return data


def register(root, name):
    """Complete or repair a registration. Never move a name to another job."""
    name = label(name)
    root = Path(root).absolute()
    base = private(root.parent, directory=True)
    lock = base / ".registration.lock"
    if os.path.lexists(lock):
        private(lock)
    with exclusive(lock, wait=True):
        private(lock)
        entry = _entry(root)
        for child in streams.names(base, directories=True):
            path = base / child / "registration.json"
            if not os.path.lexists(path) or base / child == root:
                continue
            other, previous = registered(base / child)
            require(other.casefold() != name.casefold() and previous.opening != entry.opening,
                    "The name or job already has a registration")
        record(root, name)
        require(registered(root) == (name, entry) and discover(base).get(name) == entry,
                "Registration changed or conflicts with another job")
    return dict(name=name, opening=entry.opening)


def resolve(folder, name, available=discover):
    """Return the selected record and a guard for both sides of each observation."""
    name = label(name)
    entry = available(folder).get(name)
    require(entry, "No unambiguous registration for this name")

    def check():
        require(available(folder).get(name) == entry, "The registered job changed")

    return entry, check


def guarded(source, check):
    if check is None:
        return source

    def read():
        check()
        snapshot = source()
        check()
        return snapshot

    return read
