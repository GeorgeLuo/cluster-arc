"""Recover closed SQLite indexes on private copies, never on the original files."""
from contextlib import closing, contextmanager, ExitStack
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tempfile

from cluster_arc.records import Hold, Pending, hashfile, require


def _generation(paths):
    result = {}
    for db in paths:
        require(db.is_absolute() and db.resolve() == db, "Unsafe index path")
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = db.with_name(db.name + suffix)
            try:
                st = path.lstat()
            except FileNotFoundError:
                require(suffix, "Missing index")
                continue
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and suffix != "-journal",
                    "Unsafe or unsettled index file")
            require(suffix or st.st_size >= 100, "Incomplete main index")
            result[path] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return result


def _committed(wal):
    """Find the last commit of this generation, excluding recycled tail slots.

    SQLite itself must independently validate and recover that many frames.
    A failed recovery must never silently become a main-file-only snapshot.
    """
    with wal.open("rb") as stream:
        header = stream.read(32)
        page = int.from_bytes(header[8:12], "big")
        require(len(header) == 32 and 512 <= page <= 65536 and page & (page - 1) == 0,
                "Invalid WAL header")
        count, partial = divmod(wal.stat().st_size - 32, page + 24)
        require(not partial, "Truncated WAL")
        committed = 0
        recycled = False
        for frame in range(1, count + 1):
            prefix = stream.read(24)
            stream.seek(page, os.SEEK_CUR)
            if prefix[8:16] != header[16:24]:
                recycled = True
                continue
            require(not recycled, "Discontinuous WAL generation")
            if int.from_bytes(prefix[4:8], "big"):
                committed = frame
        require(committed, "No recoverable WAL commit")
        return committed


def _recover(path, shared):
    wal = path.with_name(path.name + "-wal")
    frames = _committed(wal) if wal.exists() and wal.stat().st_size else 0
    if frames:
        with path.open("rb") as main:
            require(main.read(20)[18:20] == b"\x02\x02", "WAL on a rollback-mode index")
    if shared:
        # A published WAL index is corroboration only. Never give its lock
        # bytes or cached page mappings to the recovering connection.
        header = shared.read(96)
        if header and header[12:13] == b"\x01":
            require(header[:48] == header[48:]
                    and int.from_bytes(header[16:20], sys.byteorder) == frames,
                    "Conflicting WAL boundary")
            if frames:
                with wal.open("rb") as stream:
                    require(header[32:40] == stream.read(24)[16:24], "Different WAL generation")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
        db.execute("pragma trusted_schema=off")
        if frames:
            require(db.execute("pragma wal_checkpoint(passive)").fetchone() == (0, frames, frames),
                    "Incomplete WAL recovery")
        require(db.execute("pragma journal_mode=delete").fetchone() == ("delete",)
                and db.execute("pragma integrity_check").fetchall() == [("ok",)],
                "Invalid recovered index")
    require(not wal.exists() or not wal.stat().st_size, "Recovery left a pending log")
    return frames


@contextmanager
def snapshots(paths, scratch):
    """Yield standalone indexes and recovery counts inside a disposable private directory.

    The caller holds the owner's lifecycle lock and has no open SQLite handles
    on these files. Shared byte-range locks also reject outside SQLite writers.
    The original WAL is copied in full. SQLite regenerates its transient shared
    memory from the copied log. Publish only after successful context exit.
    """
    paths = tuple(paths)
    require(paths and len({p.name for p in paths}) == len(paths), "Duplicate index name")
    before = _generation(paths)
    with ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=scratch))).resolve()
        opened = {}
        for path, info in before.items():
            file = stack.enter_context(path.open("rb"))
            st = os.fstat(file.fileno())
            require((st.st_dev, st.st_ino) == info[:2], "Replaced index file")
            try:
                fcntl.lockf(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Pending("Index in use") from exc
            opened[path] = file
        require(_generation(paths) == before, "Index changed before copy")
        for path, file in opened.items():
            if path.name.endswith("-shm"):
                continue
            dest = folder / path.name
            with dest.open("xb") as out:
                shutil.copyfileobj(file, out)
            file.seek(0)
            require(hashfile(dest) == hashlib.file_digest(file, "sha256").hexdigest(),
                    "Index copy mismatch")
        try:
            counts = {db.name: _recover(folder / db.name, opened.get(db.with_name(db.name + "-shm")))
                      for db in paths}
        except sqlite3.Error as exc:
            raise Hold("Cannot recover retained index") from exc
        yield folder, counts
        require(_generation(paths) == before, "Index changed during copy")
