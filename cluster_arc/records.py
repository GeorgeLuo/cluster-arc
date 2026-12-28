"""Canonical receipts and private, write-once records for local coordinators."""

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path


class Hold(Exception):
    """A precondition requires an operator or a verified repair."""


class Pending(Exception):
    """The same action may be polled again with its original key."""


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
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _regular(path):
    require(path.resolve() == path and path.is_file(), f"Invalid record {path}")


def read(path, limit=64 << 20):
    _regular(path)
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, f"Oversized record {path}")
    return data


def decode(data):
    """Reject ambiguous records, including duplicate keys and nonfinite numbers."""
    def mapping(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "Duplicate JSON field")
        return obj

    try:
        obj = json.loads(data, object_pairs_hook=mapping)
        canonical(obj)
        return obj
    except (ValueError, TypeError, RecursionError) as exc:
        raise Hold("Invalid JSON record") from exc


def load(path):
    return decode(read(path))


def hashfile(path):
    _regular(path)
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def syncdir(folder):
    fd = os.open(folder, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def directory(path, *, mode=0o700, owner=None):
    require(path.resolve() == path, f"Unsafe directory {path}")
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        pass
    else:
        if owner:
            os.chown(path, *owner)
        path.chmod(mode)
        syncdir(path.parent)
    uid = owner[0] if owner else os.getuid()
    require(path.is_dir() and path.stat().st_uid == uid, f"Unexpected owner {path}")
    return path


def put(path, data, *, mode=0o400, owner=None, change=False, create_only=False):
    """Publish a complete record. Identical repeats are allowed by default.

    Use create_only for a durable claim before an external effect. Any prior
    publication requires reconciliation, including an identical repeat.
    """
    require(type(create_only) is bool and not (change and create_only),
            "Invalid publication mode")
    payload = data if isinstance(data, bytes) else canonical(data) + b"\n"
    folder = path.parent
    require(folder.resolve() == folder and folder.is_dir() and not path.is_symlink(),
            f"Unsafe destination {path}")
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            if owner:
                os.fchown(fd, *owner)
            os.fchmod(fd, mode)
            os.fsync(fd)
        if change:
            os.replace(name, path)
        else:
            try:
                os.link(name, path)
            except FileExistsError:
                require(not create_only, f"Record already exists at {path}")
                require(hashfile(path) == sha(payload), f"Existing record differs at {path}")
        syncdir(folder)
    finally:
        Path(name).unlink(missing_ok=True)


@contextlib.contextmanager
def exclusive(path, *, wait=False):
    """Take a process lock without queuing a second driver."""
    require(path.resolve() == path and (not path.exists() or path.is_file()),
            f"Unsafe lock {path}")
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "ab") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise Pending(f"Another invocation owns {path.name}") from exc
        yield
