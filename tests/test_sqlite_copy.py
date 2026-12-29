"""Offline snapshots of settled, busy, recycled and damaged SQLite logs."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from cluster_arc.records import Hold, hashfile
from cluster_arc_team.sqlite_copy import snapshots


class IndexCopies(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.base / "source"
        self.source.mkdir()
        self.data = self.source / "index.sqlite"
        self.wal = self.source / "index.sqlite-wal"
        self.shm = self.source / "index.sqlite-shm"
        self.prepare()

    def prepare(self):
        # Save the on-disk state just before the last connection closes.
        with closing(sqlite3.connect(self.base / self.data.name)) as db:
            db.execute("pragma journal_mode=wal")
            db.execute("pragma wal_autocheckpoint=0")
            db.execute("create table entries (val)")
            db.execute("insert into entries values(zeroblob(100000))")
            db.commit()
            db.execute("pragma wal_checkpoint(full)").fetchall()
            db.execute("insert into entries values('new')")
            db.commit()
            for path in (self.data, self.wal, self.shm):
                shutil.copyfile(self.base / path.name, path)

    def evidence(self):
        return {p.name: hashfile(p) for p in self.source.iterdir()}

    def copy(self):
        before = self.evidence()
        with snapshots([self.data], self.base) as (folder, counts):
            with closing(sqlite3.connect((folder / self.data.name).as_uri() +
                                         "?mode=ro&immutable=1", uri=True)) as db:
                self.assertEqual(db.execute("select count(*) from entries where val='new'").fetchone(), (1,))
                self.assertEqual(db.execute("pragma integrity_check").fetchone(), ("ok",))
            self.assertFalse((folder / self.wal.name).exists())
            self.assertGreater(counts[self.data.name], 0)
        self.assertFalse(folder.exists())
        self.assertEqual(before, self.evidence())
        return counts[self.data.name]

    def reject(self):
        with self.assertRaises(Hold), snapshots([self.data], self.base):
            self.fail("accepted an ambiguous source")

    def test_recycled_tail_and_no_shared_memory(self):
        frames = self.copy()
        page = int.from_bytes(self.wal.read_bytes()[8:12], "big")
        self.assertGreater(self.wal.stat().st_size, 32 + frames * (page + 24))
        self.shm.unlink()
        self.assertEqual(self.copy(), frames)

    def test_plain_without_log_and_empty_sidecar(self):
        self.shm.unlink()
        self.wal.unlink()
        for _ in range(2):
            with snapshots([self.data], self.base) as (folder, counts):
                self.assertEqual(counts, {self.data.name: 0})
                self.assertTrue((folder / self.data.name).is_file())
            self.wal.touch()

    def test_full_frame_with_invalid_checksum(self):
        raw = bytearray(self.wal.read_bytes())
        raw[64] ^= 1
        self.wal.write_bytes(raw)
        self.reject()

    def test_partial_frame_and_missing_wal(self):
        raw = self.wal.read_bytes()
        for data in (raw[:10], raw[:-1], b""):
            self.wal.write_bytes(data)
            self.reject()
        self.wal.unlink()
        self.reject()

    def test_non_wal_database_cannot_swallow_log(self):
        self.shm.unlink()
        other = self.base / "other"
        with closing(sqlite3.connect(other)) as db:
            db.execute("create table other (value)")
        other.replace(self.data)
        self.assertGreater(self.wal.stat().st_size, 0)
        self.reject()

    def test_links_journals_and_ambiguous_names(self):
        self.shm.unlink()
        self.shm.symlink_to(self.data)
        self.reject()
        self.shm.unlink()
        self.shm.hardlink_to(self.wal)
        self.reject()
        self.shm.unlink()
        with self.assertRaises(Hold), snapshots([self.data, self.data], self.base):
            self.fail()
        (self.source / "index.sqlite-journal").touch()
        self.reject()

    def test_generation_changes_during_projection(self):
        with self.assertRaises(Hold), snapshots([self.data], self.base):
            self.wal.write_bytes(self.wal.read_bytes() + b"x")

    def test_live_writer_prevents_snapshot(self):
        with closing(sqlite3.connect(self.data)) as db:
            db.execute("begin immediate")
            code = """
import sys
from pathlib import Path
from cluster_arc.records import Pending
from cluster_arc_team.sqlite_copy import snapshots
try:
    with snapshots([Path(sys.argv[1])], Path(sys.argv[2])):
        sys.exit(1)
except Pending:
    sys.exit(0)
"""
            subprocess.run([sys.executable, "-BS", "-W", "error", "-c", code, self.data, self.base],
                           cwd=Path(__file__).resolve().parents[1], check=True)
            db.rollback()
