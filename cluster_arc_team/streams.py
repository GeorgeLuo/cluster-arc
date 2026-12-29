"""Read-only local inputs for timeline adapters. No persistent offsets or raw log cache."""

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import stat


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def _number(s):
    n = float(s)
    if not math.isfinite(n):
        raise ValueError("nonfinite number")
    return n


def decode(raw):
    """Decode a single UTF-8 object without guessing encodings or overwriting keys."""
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object,
                       parse_constant=_number, parse_float=_number)
    if not isinstance(value, dict):
        raise ValueError("object required")
    return value


@contextmanager
def _directory(path):
    # Check every component at open, including after an earlier directory listing.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in Path(path).absolute().parts[1:]:
            if part == "..":
                raise ValueError("ambiguous directory")
            previous, fd = fd, os.open(part, flags, dir_fd=fd)
            os.close(previous)
        yield fd
    finally:
        os.close(fd)


def names(directory, *, directories=False):
    """Snapshot regular children of one directory. Ignore all symbolic links."""
    with _directory(directory) as fd, os.scandir(fd) as entries:
        return sorted(e.name for e in entries if (
            e.is_dir(follow_symlinks=False) if directories else e.is_file(follow_symlinks=False)))


@contextmanager
def reader(path):
    """Open one ordinary unshared file, never a pipe, device or link."""
    path = Path(path)
    with _directory(path.parent) as parent:
        def check(info):
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("not a single regular file")

        before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        check(before)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            current = os.fstat(fd)
            check(current)
            if not os.path.samestat(before, current):
                raise ValueError("file replaced during open")
            yield source, current


def read_small(path, limit=65536):
    with reader(path) as (source, info):
        raw = source.read(limit + 1)
        if len(raw) > limit or len(raw) != info.st_size:
            raise ValueError("oversized or unstable input")
        return raw


class JsonLines:
    """Incrementally project complete records of one append-only stream.

    The adapter supplies a fresh accumulator with an add(row) method. A bad row
    increments 'invalid' and is never interpolated into a diagnostic. Reset the
    projection on replacement, observed shrinkage or changed boundary bytes.
    """

    def __init__(self, factory, *, limit=16 << 20, start=None):
        self.factory = factory
        self.limit = limit
        self.start = start
        self._reset()

    def _reset(self):
        self.value = self.factory()
        self.invalid = self.offset = self.size = 0
        self.identity = self.changed = None
        self.boundary = b""
        self.partial = self.skipping = False

    def _same(self, source, info):
        if (self.identity != (info.st_dev, info.st_ino) or info.st_size < self.size
                or (info.st_size == self.size and self.changed != info.st_mtime_ns)):
            return False
        source.seek(self.offset - len(self.boundary))
        return source.read(len(self.boundary)) == self.boundary

    def read(self, path):
        with reader(path) as (source, info):
            if not self._same(source, info):
                self._reset()
                if self.start is not None:
                    offset, prefix = self.start
                    if type(offset) is not int or not 0 < offset <= info.st_size:
                        raise ValueError("invalid history boundary")
                    source.seek(0)
                    checksum = hashlib.sha256()
                    remaining = offset
                    while remaining:
                        raw = source.read(min(remaining, 1 << 20))
                        if not raw:
                            raise ValueError("short history prefix")
                        checksum.update(raw)
                        remaining -= len(raw)
                    if not raw.endswith(b"\n") or checksum.hexdigest() != prefix:
                        raise ValueError("changed history prefix")
                    self.offset = offset
            self.identity = (info.st_dev, info.st_ino)
            self.changed, self.size = info.st_mtime_ns, info.st_size
            source.seek(self.offset)
            while self.offset < self.size:
                # Stop at this scan's cut even if a writer keeps appending.
                raw = source.readline(min(self.size - self.offset, self.limit + 1))
                if not raw:
                    break
                complete = raw.endswith(b"\n")
                if self.skipping or len(raw) > self.limit:
                    if not self.skipping:
                        self.invalid += 1
                    self.skipping = not complete
                elif not complete:
                    break  # Re-read from the start of this record next time.
                else:
                    try:
                        self.value.add(decode(raw))
                    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
                        self.invalid += 1
                self.offset += len(raw)
            self.partial = self.skipping or self.offset < self.size
            source.seek(max(0, self.offset - 256))
            self.boundary = source.read(min(self.offset, 256))
        return self.value
