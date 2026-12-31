"""The journal is the only state, so losing or replacing it must never go unnoticed."""
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from cluster_arc import Hold, Job
from cluster_arc.journal import Journal, _intact
from cluster_arc.records import canonical, digest, private, sha
from support import DESK, FLOW, TEAM, JobTest, done


class Counter:
    """The smallest possible rules."""

    def apply(self, s, kind, d, at):
        if kind == "open":
            return dict(phase="counting", total=0)
        if kind == "upgrade":
            return s
        if kind != "add" or d["n"] < 1:
            raise Hold("Only additions")
        return s | dict(total=s["total"] + d["n"])


class Chain(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path, self.release = self.root / "journal", digest("one")
        self.s = self.first = Journal.create(self.path, Counter(), self.release, {"plan": 1})

    def add(self, n=1, state=None):
        with Journal(self.path, Counter(), readonly=False) as journal:
            self.s = journal.record(state or self.s, "add", {"n": n})
        return self.s

    def replay(self):
        with Journal(self.path, Counter()) as journal:
            return journal.check()

    def test_replay_and_stale_writers(self):
        self.add(2)
        self.add(3)
        self.assertEqual(self.replay(), self.s)
        self.assertEqual((self.s["total"], self.s["seq"]), (5, 3))
        self.assertRaises(Hold, self.add, 1, self.first)
        self.assertRaises(Hold, self.add, 0)
        self.assertEqual(self.replay()["seq"], 3)

    def test_a_known_state_is_taken_up_where_it_ended(self):
        second, third = self.add(2), self.add(3)
        with Journal(self.path, Counter()) as journal:
            self.assertEqual(journal.replay(self.first), third)
            self.assertEqual(journal.replay(third), third)
            self.assertEqual([row["seq"] for row, _, _ in journal.walk(second)], [3])
            for other in (dict(second, receipt=self.first["receipt"]), dict(third, seq=9)):
                with self.assertRaisesRegex(Hold, "replaced"):
                    journal.replay(other)

    def test_readers_cannot_write_and_files_are_private(self):
        with Journal(self.path, Counter()) as journal, self.assertRaises(sqlite3.Error):
            journal.record(self.s, "add", {"n": 1})
        private(self.path)
        self.assertEqual([p.name for p in self.root.iterdir()], ["journal"])
        self.path.chmod(0o640)
        self.assertRaises(Hold, self.replay)

    def test_ordinary_read_only_access_does_not_suggest_crash_recovery(self):
        with Journal(self.path, Counter()) as reader, self.assertRaisesRegex(Hold, "read-only") as error:
            with _intact():
                reader.db.execute("delete from events")
        self.assertEqual(error.exception.__cause__.sqlite_errorname, "SQLITE_READONLY")
        self.assertNotIn("status", str(error.exception))
        self.assertEqual(self.replay(), self.first)

    def test_any_changed_byte_or_missing_event_stops_the_replay(self):
        self.add()
        self.add()
        good = self.path.read_bytes()
        with Journal(self.path, Counter()) as journal:
            second = next(journal.events(self.first))[0]
        row, moved = (canonical(second | change) for change in ({"data": {"n": 9}}, {"parent": "0" * 64}))
        for sql, values in (("delete from events where seq=2", ()),
                            ("delete from events where seq=1", ()),
                            ("delete from events", ()),
                            ("update events set raw=x'7b7d' where seq=2", ()),
                            ("update events set raw=? where seq=2", (row,)),
                            ("update events set raw=?,digest=? where seq=2", (row, sha(row))),
                            ("update events set raw=?,digest=? where seq=2", (moved, sha(moved)))):
            with self.subTest(sql=sql):
                self.path.write_bytes(b"not a database, whatever its name says" * 9)
                self.assertRaises(Hold, self.replay)
                self.path.write_bytes(good)
                db = sqlite3.connect(self.path, isolation_level=None)
                db.execute(sql, values)
                db.close()
                self.assertRaises(Hold, self.replay)

    def test_damage_that_a_replay_does_not_touch(self):
        self.add()
        with Journal(self.path, Counter()) as journal:
            (page,), (size,) = (journal.db.execute(sql).fetchone() for sql in (
                "select rootpage from sqlite_master where type='index'", "pragma page_size"))
        for at, spoiled in ((30, b"zz"), (200, b"\xff" * 200)):
            with self.path.open("r+b") as file:
                file.seek(page * size - at)
                file.write(spoiled)
            with Journal(self.path, Counter()) as journal:
                self.assertEqual(journal.replay(), self.s)
                with self.assertRaisesRegex(Hold, "Damaged journal file"):
                    journal.check()

    def test_damage_that_a_replay_does_touch(self):
        for _ in range(40):
            self.add()
        size = self.path.stat().st_size
        with self.path.open("r+b") as file:
            file.seek(size // 2)
            file.write(b"\xff" * (size // 2))
        with Journal(self.path, Counter()) as journal, self.assertRaisesRegex(Hold, "Damaged"):
            journal.replay()

    def test_only_an_upgrade_moves_the_release(self):
        other = digest("two")
        with Journal(self.path, Counter(), readonly=False) as journal:
            self.assertRaises(Hold, journal.record, self.s, "upgrade", dict(source=other, target=other))
            s = journal.record(self.s, "upgrade", dict(source=self.release, target=other))
            self.assertEqual(s["release"], other)
            s = journal.record(s, "add", {"n": 1})
            self.assertEqual([row["release"] for row, _ in journal.events()],
                             [self.release, self.release, other])
            row = dict(seq=4, utc=s["seq"], kind="add", data={"n": 1}, release=self.release,
                       parent=s["receipt"])
            raw = canonical(row)
            journal.db.execute("insert into events values(4,?,?)", (raw, sha(raw)))
        self.assertRaises(Hold, self.replay)

    def test_rules_that_do_not_repeat_are_noticed(self):
        class Unsteady(Counter):
            calls = 0

            def apply(self, s, kind, d, at):
                self.calls += 1
                return super().apply(s, kind, d, at) | dict(calls=self.calls)

        with Journal(self.path, Unsteady()) as journal:
            self.assertRaises(Hold, journal.check)

    def test_a_second_journal_is_never_created(self):
        self.assertRaises(Hold, Journal.create, self.path, Counter(), self.release, {})
        self.assertEqual(self.replay(), self.s)
        self.path.unlink()
        self.assertRaises(Hold, Journal, self.path, Counter())
        self.assertFalse(self.path.exists())
        self.path.touch(mode=0o600)
        self.assertRaises(Hold, Journal, self.path, Counter())

    def test_a_commit_cut_short_by_a_crash_rolls_back(self):
        before = self.add()
        code = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("pragma cache_spill=1"); db.execute("pragma cache_size=1")
db.execute("begin immediate")
db.execute("update events set raw=zeroblob(200000)")
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", code, str(self.path)], check=True)
        self.assertTrue(self.path.with_name("journal-journal").exists(), "no interrupted commit")
        self.assertEqual(self.replay(), before)
        self.assertEqual(self.add()["seq"], 3)


class Loss(JobTest):
    """Requests are paid for. A job that lost its journal must not ask again."""

    def test_a_lost_journal_never_starts_over(self):
        job = self.job(DESK, {"reviewer": done(text="Answer.")})
        job.ask("reviewer", b"Question?", key="first")
        job.run()
        self.assertEqual(len(self.agents.calls), 1)
        job.path.unlink()
        with self.assertRaisesRegex(Hold, "Restore the original journal"):
            Job(job.root)
        for attempt in (lambda: job.ask("reviewer", b"Question?", key="first"),
                        lambda: self.job(DESK), job.run, job.pause):
            self.assertRaises(Hold, attempt)
        self.assertFalse(job.path.exists())
        self.assertEqual(self.agents.calls, [])

    def test_an_older_journal_is_recognized_by_the_attempts_it_does_not_know(self):
        job = self.job(FLOW)
        older = self.base / "older"
        shutil.copyfile(job.path, older)
        job.run(once=True)
        shutil.copyfile(older, job.path)
        with self.assertRaisesRegex(Hold, "replaced while it was in use"):
            job.run()
        with self.assertRaisesRegex(Hold, "older than the attempts"):
            self.reopen(job).run()
        self.assertEqual(len(self.agents.calls), 1)

    def test_a_job_is_private_whatever_the_umask(self):
        previous = os.umask(0o022)
        try:
            job = self.job(TEAM)
            job.run()
        finally:
            os.umask(previous)
        for path in job.root.rglob("*"):
            if path.is_file():
                self.assertEqual(path.stat().st_mode & 0o077, 0, path)
        job.root.chmod(0o750)
        self.assertRaises(Hold, Job, job.root)

    def test_a_journal_without_events_is_not_a_job(self):
        job = self.job(FLOW)
        db = sqlite3.connect(job.path, isolation_level=None)
        db.execute("delete from events")
        db.close()
        self.assertRaises(Hold, Job, job.root)
        self.assertRaises(Hold, job.state)

    def test_a_directory_without_a_journal_was_never_a_job(self):
        (self.base / "empty").mkdir(mode=0o700)
        with self.assertRaisesRegex(Hold, "no job"):
            Job(self.base / "empty")
        job = self.job(FLOW, name="empty")
        self.assertRaises(Hold, self.job, FLOW, name="empty")
        self.assertEqual(job.state()["seq"], 1)


if __name__ == "__main__":
    unittest.main()
