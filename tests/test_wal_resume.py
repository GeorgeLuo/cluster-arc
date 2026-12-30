"""A retained session or its latest position exists only in committed WAL frames."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import unittest
from unittest.mock import patch

from cluster_arc import Adapter, Done, Hold, Job, views
from cluster_arc.records import hashfile, require
from support import DESK, TEAM, JobTest, done, plan
from test_docs import blocks

PAGE = Path(__file__).resolve().parents[1] / "docs/adapters.md"


class Resume(JobTest):
    def setUp(self):
        super().setUp()
        home = self.base / "index"
        home.mkdir()
        self.index = home / "threads.sqlite"
        self.wal, self.shm = (home / (self.index.name + suffix) for suffix in ("-wal", "-shm"))
        # Run the adapter guide's reader on a real index, with no live writer.
        code, = (s for s in blocks(PAGE, "python") if s.startswith("# retained.py\n"))
        example = {}
        exec(compile(code, str(PAGE), "exec"), example)
        self.position = example["position"]

    def publish(self, rows):
        # Freeze the three files just before closing. The generator and the
        # adapter never have open connections to the same files.
        with closing(sqlite3.connect(self.base / self.index.name)) as db:
            db.execute("pragma journal_mode=wal")
            db.execute("pragma wal_autocheckpoint=0")
            db.execute("create table if not exists threads (id, position)")
            db.execute("delete from threads")
            db.execute("insert into threads values ('old', 1)")
            db.commit()
            db.execute("pragma wal_checkpoint(truncate)").fetchall()
            db.execute("delete from threads")
            db.executemany("insert into threads values (?, ?)", rows)
            db.commit()
            for path in (self.index, self.wal, self.shm):
                shutil.copyfile(self.base / path.name, path)

    def evidence(self):
        return {p.name: (hashfile(p), p.stat().st_ino, p.stat().st_mtime_ns)
                for p in self.index.parent.iterdir()}

    def desk(self, name, session="old"):
        index, position, publish = self.index, self.position, self.publish
        sent = []

        class Member(Adapter):
            def adopt(self, role, handle):
                return position(index, self.storage, handle)

            def run(self, turn, say):
                end = position(index, self.storage, turn.session)
                require(end == turn.position, "The conversation moved")
                sent.append((turn.session, end))
                publish([(turn.session, end + 1)])
                return Done(turn.session, turn.profile, "Seven.",
                            position=position(index, self.storage, turn.session))

        root = self.base / name
        job = Job.create(root, plan(DESK, members__reviewer__session=session), adapter=Member(root))
        return job, sent

    def test_resume_a_changed_position_or_a_new_session(self):
        for session, end in (("old", 2), ("new", 1)):
            with self.subTest(session=session):
                job, sent = self.desk(session, session)
                self.publish([("old", 2), ("new", 1)])
                before = self.evidence()
                self.assertGreater(self.wal.stat().st_size, 32)
                copy = shutil.copyfile(self.index, self.base / "main-only.sqlite")
                with closing(sqlite3.connect(copy)) as db:
                    self.assertEqual(db.execute("pragma integrity_check").fetchall(), [("ok",)])
                    self.assertEqual(db.execute("select * from threads").fetchall(), [("old", 1)])
                job.admit("reviewer")
                self.assertEqual((self.evidence(), sent), (before, []))
                job = self.reopen(job, job.adapter)
                key, _ = job.ask("reviewer", b"Which number?")
                job.run()
                self.assertEqual(job.answer(key), "Seven.")
                self.assertEqual(sent, [(session, end)])
                self.assertTrue(views.verify(job)["verified"])
                self.assertEqual(list(job.adapter.storage.iterdir()), [])

    def test_worker_resumes_at_the_committed_position_after_reopening(self):
        def worker(turn):
            if turn.session:
                current = self.position(self.index, turn.folder, turn.session)
                require(current == turn.position, "The worker moved")
            answer = done("return", position=turn.number)(turn)
            self.publish([(answer.session, answer.position)])
            return answer

        job = self.job(TEAM, {("lead", 2): done("assign"), "writer": worker})
        for _ in range(3):     # dispatch, assign, first return
            job.run(once=True)
        session = job.objects.read(job.state()["sessions"]["writer"]["id"]).decode()
        before = self.evidence()
        job = self.reopen(job)
        self.assertTrue(views.verify(job)["verified"])
        self.assertEqual(before, self.evidence())
        self.assertEqual(job.run()["phase"], "approved")
        first, again = self.agents.of("writer")
        self.assertEqual((first.session, again.session, again.position), (None, session, 1))
        self.assertTrue(views.verify(job)["verified"])

    def test_missing_or_ambiguous_position_cannot_be_admitted(self):
        for name, rows in (("missing", []), ("duplicate", [("old", 2)] * 2),
                           ("null", [("old", None)]), ("negative", [("old", -1)])):
            with self.subTest(name=name):
                job, sent = self.desk(name)
                self.publish(rows)
                before = self.evidence()
                with self.assertRaises(Hold):
                    job.admit("reviewer")
                self.assertEqual(job.state()["roster"]["reviewer"]["status"], "pending")
                self.assertEqual((self.evidence(), sent), (before, []))

    def test_changes_between_admission_and_resume_hold_without_sending(self):
        for name in ("moved", "main-only", "truncated", "missing-log", "duplicate"):
            with self.subTest(name=name):
                job, sent = self.desk(name)
                self.publish([("old", 2)])
                job.admit("reviewer")
                job.ask("reviewer", b"Which number?")
                if name == "moved":
                    self.publish([("old", 3)])
                elif name == "duplicate":
                    self.publish([("old", 2)] * 2)
                elif name == "truncated":
                    self.wal.write_bytes(self.wal.read_bytes()[:-1])
                else:
                    self.wal.unlink()
                    if name == "main-only":
                        self.shm.unlink()
                before = self.evidence()
                self.assertEqual(job.run()["active"]["reviewer"]["status"], "held")
                self.reopen(job, job.adapter).run()
                self.assertTrue(views.verify(job)["verified"])
                self.assertEqual((self.evidence(), sent), (before, []))

    def test_a_change_during_the_private_read_invalidates_the_position(self):
        job, sent = self.desk("race")
        self.publish([("old", 2)])
        connect = sqlite3.connect

        def late(path, *args, **options):
            if "immutable=1" in str(path):
                self.wal.write_bytes(self.wal.read_bytes() + b"x")
            return connect(path, *args, **options)

        with patch("sqlite3.connect", late), self.assertRaisesRegex(Hold, "changed during copy"):
            job.admit("reviewer")
        self.assertEqual((job.state()["roster"]["reviewer"]["status"], sent), ("pending", []))


if __name__ == "__main__":
    unittest.main()
