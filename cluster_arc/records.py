"""Canonical bytes, digests, write-once files and locks."""

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time


class Hold(Exception):
    """Something needs an operator or verified evidence before work can go on."""


class Interrupted(Hold):
    """An operator stopped this work, and that is verified. There will be no answer."""


class Pending(Exception):
    """Nothing is wrong. Another owner is busy or a result has not arrived yet."""


def require(condition, message):
    if not condition:
        raise Hold(str(message))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(value):
    return sha(canonical(value))


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def decode(data):
    """Parse strict JSON. Duplicate keys and nonfinite numbers are ambiguous."""
    def mapping(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "Duplicate JSON field")
        return obj

    try:
        value = json.loads(data, object_pairs_hook=mapping)
        canonical(value)
        return value
    except (ValueError, TypeError, RecursionError) as exc:
        raise Hold("Invalid JSON record") from exc


def private(path, *, directory=False):
    """Require an owner-only entry reached without links. A file has a single name."""
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise Hold(f"Missing {path.name}") from exc
    kind = stat.S_ISDIR(info.st_mode) if directory else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    require(kind and path.resolve() == path and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077, f"Use an owner-only {path.name} without links")
    return path


def _regular(path):
    require(path.resolve() == path and path.is_file(), f"Invalid record {path.name}")


def read(path, limit=64 << 20):
    _regular(path)
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, f"Oversized record {path.name}")
    return data


def load(path):
    return decode(read(path))


def _content(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def hashfile(path):
    _regular(path)
    return _content(path)


def syncdir(folder):
    fd = os.open(folder, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def directory(path):
    """Create one private directory, or accept the one already there."""
    require(path.parent.resolve() == path.parent and not path.is_symlink(),
            f"Unsafe directory {path.name}")
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        path.chmod(0o700)
        syncdir(path.parent)
    return private(path, directory=True)


def put(path, data, *, mode=0o400, change=False, create_only=False):
    """Publish a complete record. Identical repeats are allowed by default.

    Use create_only for a durable claim. Any earlier record then needs an
    operator, even an identical one.
    """
    require(type(create_only) is bool and not (change and create_only),
            "Invalid publication mode")
    payload = data if isinstance(data, bytes) else canonical(data) + b"\n"
    folder = path.parent
    require(folder.resolve() == folder and folder.is_dir() and not path.is_symlink(),
            f"Unsafe destination {path.name}")
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
        if change:
            os.replace(name, path)
        else:
            try:
                os.link(name, path)
            except FileExistsError:
                require(not create_only, f"Record already exists at {path.name}")
                require(hashfile(path) == sha(payload), f"Existing record differs at {path.name}")
        syncdir(folder)
    finally:
        Path(name).unlink(missing_ok=True)


def copy(source, target, *, mode=0o400):
    """Copy a file of any size to a new name and return the digest of the copy."""
    _regular(source)
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as stream:
            shutil.copyfileobj(stream, out)
            out.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
        os.link(name, target)
        syncdir(target.parent)
    finally:
        Path(name).unlink(missing_ok=True)
    return hashfile(target)


def holds(stream, path):
    """Whether a locked stream is still the file that others would lock."""
    try:
        return os.path.samestat(os.fstat(stream.fileno()), path.lstat())
    except FileNotFoundError:
        return False


def _owned(stream):
    """Whether somebody owns the lock of this open file. A look shares it for an instant."""
    try:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(stream, fcntl.LOCK_UN)
    return False


def claim(stream):
    """Own the lock of an open file, or return False because somebody else does.

    A look is no owner, so it is waited out. Otherwise anyone who asks for the status could
    keep a driver from starting. The wait ends after two seconds, whoever is looking.
    """
    for _ in range(200):
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if _owned(stream):
                return False
            time.sleep(0.01)
    return False


@contextlib.contextmanager
def exclusive(path, *, wait=False):
    """Hold a process lock. Without wait a lock with an owner is Pending, never a queue.

    A lock file that was replaced meanwhile protects nothing, so it is refused.
    """
    require(path.parent.resolve() == path.parent and not path.is_symlink()
            and (not path.exists() or path.is_file()), f"Unsafe lock {path.name}")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb+") as stream:
        if wait:
            fcntl.flock(stream, fcntl.LOCK_EX)
        elif not claim(stream):
            raise Pending(f"Another process holds {path.name}")
        require(holds(stream, path), f"The lock {path.name} was replaced")
        yield stream


def busy(path):
    """Report whether a process holds this lock, without creating or keeping it."""
    if not path.exists():
        return False
    with private(path).open("rb") as stream:
        return _owned(stream)


def scan(root, ignore=("__pycache__",)):
    """Describe a tree by content. Links are recorded by target and never followed.

    Ignored names are skipped wherever they appear, with everything below them.
    """
    require(root.resolve() == root and root.is_dir(), f"Invalid directory {root.name}")
    entries, folders = {}, [("", root)]
    while folders:
        above, folder = folders.pop()
        with os.scandir(folder) as found:
            for entry in found:
                if entry.name in ignore:
                    continue
                name, mode = above + entry.name, entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISLNK(mode):
                    entries[name] = {"link": os.readlink(entry.path)}
                elif stat.S_ISREG(mode):
                    entries[name] = {"sha256": _content(entry.path), "exec": bool(mode & 0o100)}
                else:
                    require(stat.S_ISDIR(mode), f"Unsupported file {name}")
                    folders.append((name + "/", entry.path))
    return entries


class Objects:
    """Private bytes addressed by their SHA-256. The journal stores only the digests."""

    def __init__(self, root):
        self.root = root

    def save(self, value):
        raw = value if type(value) is bytes else (
            value.encode() if type(value) is str else canonical(value))
        key = sha(raw)
        if not (self.root / key).exists():
            put(self.root / key, raw)
        return key

    def read(self, key):
        raw = read(self.root / key)
        require(sha(raw) == key, "A saved object changed")
        return raw

    def load(self, key):
        return decode(self.read(key))

    def tree(self, root, ignore=("__pycache__",)):
        """Save every file of a quiet tree and return the digest of its listing."""
        entries = scan(root, ignore)
        for name, entry in entries.items():
            key = entry.get("sha256")
            if key and not (self.root / key).exists():
                if copy(root / name, self.root / key) != key:
                    (self.root / key).unlink()
                    raise Hold("The files are changing. Try again when they are quiet")
        require(scan(root, ignore) == entries, "The files are changing. Try again when they are quiet")
        return self.save(entries)

    def write(self, entry, path, *, writable=True):
        """Write one entry of a saved tree."""
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if "link" in entry:
            path.symlink_to(entry["link"])
        else:
            mode = (0o600 if writable else 0o400) | (0o100 if entry["exec"] else 0)
            require(copy(self.root / entry["sha256"], path, mode=mode) == entry["sha256"],
                    "A saved object changed")

    def restore(self, key, root, *, writable=True):
        """Write a saved tree into an empty directory."""
        require(not any(directory(root).iterdir()), f"The directory {root.name} is not empty")
        for name, entry in self.load(key).items():
            self.write(entry, root / name, writable=writable)

    def reset(self, key, root, kept, ignore=("__pycache__",)):
        """Make a tree match a saved one. Whatever differs moves to kept first.

        Ignored names are not in the saved tree, so nothing happens to them.
        """
        wanted, present = self.load(key), scan(root, ignore)
        changed = sorted(name for name in wanted.keys() | present.keys()
                         if wanted.get(name) != present.get(name))
        if changed:
            kept.mkdir(mode=0o700)

        def move(name):
            (kept / name).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(root / name, kept / name)

        for name in filter(present.__contains__, changed):
            move(name)
            # Folders that this leaves empty go too. Any other folder stays.
            folder = (root / name).parent
            while folder != root and not os.listdir(folder):
                folder.rmdir()
                folder = folder.parent
        for name in filter(wanted.__contains__, changed):
            if os.path.lexists(root / name):    # a folder took the place of a file
                move(name)
            self.write(wanted[name], root / name)
        require(scan(root, ignore) == wanted, "The files are changing. Try again when they are quiet")
        return changed
