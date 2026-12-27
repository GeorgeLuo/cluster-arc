"""A surviving request must never be detached from its original journal."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc import Hold, Ledger
from cluster_arc.plan import example, workflow
from cluster_arc.records import hashfile, put
from cluster_arc.runtime import initialize, open_run


def snapshot(root):
    return {p.relative_to(root): hashfile(p) if p.is_file() else None
            for p in root.rglob("*")}


class Recovery(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve() / "job"
        self.plan = example()
        self.plan["staff"]["profiles"]["author"]["adapter"] = "file"

    def pending(self):
        first = initialize(self.root, self.plan)
        earlier = (self.root / "journal.sqlite").read_bytes()
        with open_run(self.root) as job:
            job.control("resume")
            result = job.execute(once=True)
            self.assertTrue(result["pending"])
            self.assertEqual(first["run"], result["run"])
        return earlier, result

    def refuse(self, root):
        before = snapshot(root)
        with (
            patch("cluster_arc.runtime.Ledger", wraps=Ledger) as opened,
            patch("cluster_arc.runtime.secrets.token_hex", return_value="0" * 32) as nonce,
        ):
            with self.assertRaises(Hold):
                initialize(root, self.plan)
            nonce.assert_not_called()
            self.assertEqual(snapshot(root), before)
            for readonly in (True, False):
                with self.assertRaises(Hold):
                    with open_run(root, readonly=readonly):
                        self.fail("Opened work without its journal")
                self.assertEqual(snapshot(root), before)
            self.assertTrue(all(call.kwargs.get("readonly") for call in opened.call_args_list))

    def test_missing_zero_empty_and_older_journals(self):
        earlier, _ = self.pending()
        for damage in ("missing", "zero", "empty", "older"):
            with self.subTest(damage=damage):
                root = self.root.with_name(damage)
                shutil.copytree(self.root, root)
                journal = root / "journal.sqlite"
                if damage == "missing":
                    journal.unlink()
                elif damage == "zero":
                    journal.write_bytes(b"")
                elif damage == "empty":
                    with closing(sqlite3.connect(journal, isolation_level=None)) as db:
                        db.execute("delete from events")
                else:
                    journal.write_bytes(earlier)
                self.refuse(root)

    def test_work_is_evidence_even_without_lock_files(self):
        self.pending()
        for name in ("driver.lock", "advance.lock", "journal.sqlite"):
            (self.root / name).unlink()
        self.refuse(self.root)


    def test_empty_interrupted_initialization_and_intact_reentry(self):
        for stage in ("fresh", "plan", "folder", "zero", "schema"):
            with self.subTest(stage=stage):
                root = self.root.with_name(stage)
                root.mkdir(mode=0o700)
                if stage != "fresh":
                    put(root / "plan.json", self.plan)
                if stage in ("folder", "zero", "schema"):
                    (root / "work").mkdir(mode=0o700)
                if stage == "zero":
                    (root / "journal.sqlite").touch(mode=0o600)
                if stage == "schema":
                    Ledger(root / "journal.sqlite", workflow(self.plan)).close()
                first = initialize(root, self.plan)
                self.assertTrue(first["paused"])
                self.assertEqual(initialize(root, self.plan), first)
                with open_run(root) as job:
                    self.assertTrue(job.verify()["verified"])
        _, pending = self.pending()
        before = snapshot(self.root)
        self.assertEqual(initialize(self.root, self.plan), pending)
        self.assertEqual(snapshot(self.root), before)

    def test_verify_rechecks_newly_discovered_work(self):
        self.pending()
        with open_run(self.root) as job:
            (self.root / "work" / "unaccounted").mkdir(mode=0o700)
            before = snapshot(self.root)
            with self.assertRaises(Hold):
                job.verify()
            self.assertEqual(snapshot(self.root), before)

    def test_completed_work_and_driver_marker_prevent_reinitialization(self):
        initialize(self.root)
        with open_run(self.root) as job:
            job.control("resume")
            job.execute(once=True)
        self.plan = example()
        (self.root / "journal.sqlite").unlink()
        self.refuse(self.root)
        # Even after losing request files, a prior driver is inconsistent
        # with an interrupted initialization.
        shutil.rmtree(self.root / "work")
        (self.root / "work").mkdir(mode=0o700)
        self.refuse(self.root)

    def test_publication_during_observation_is_accounted_for(self):
        initialize(self.root, self.plan)
        original = Path.iterdir
        submitted = []
        with open_run(self.root) as writer:
            writer.control("resume")

            def interleave(path):
                if path == self.root / "work" and not submitted:
                    submitted.append(writer.execute(once=True)["intent"])
                return original(path)

            with patch.object(Path, "iterdir", interleave), open_run(self.root, readonly=True) as reader:
                self.assertEqual(len(submitted), 1)
                self.assertEqual(reader.status()["intent"], submitted[0])
