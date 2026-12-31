"""Two installed builds take a job over from each other. The journal says which one may drive it."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from cluster_arc import Job
from cluster_arc.records import exclusive
from support import FLOW, TEAM, plan

PACKAGE = Path(__file__).resolve().parents[1] / "cluster_arc"


class Builds(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.old, self.new = self.build("old"), self.build("new", "__init__.py", "", "\n# Another build.\n")
        (self.base / "plan.json").write_text(json.dumps(plan(FLOW, max_turns=9)))
        self.call(self.old, "create", "job", "--plan", "plan.json", "--adapter", "demo")
        self.call(self.old, "run", "job", "--once")

    def build(self, name, file=None, before="", after=""):
        """Install the package once more, with a change that makes it another build."""
        folder = self.base / name
        shutil.copytree(PACKAGE, folder / "cluster_arc", ignore=shutil.ignore_patterns("__pycache__"))
        if file:
            path = folder / "cluster_arc" / file
            text = path.read_text()
            self.assertIn(before, text)
            path.write_text(text.replace(before, after, 1) if before else text + after)
        return folder

    def call(self, build, *args, code=0):
        environment = dict(os.environ, PYTHONPATH=str(build), PYTHONDONTWRITEBYTECODE="1")
        found = subprocess.run([sys.executable, "-m", "cluster_arc", *args], cwd=self.base, text=True,
                               input="A note.", env=environment, capture_output=True, timeout=60)
        self.assertEqual(found.returncode, code, found.stderr)
        return json.loads(found.stdout if code == 0 else found.stderr.splitlines()[-1])

    def test_update_and_go_back(self):
        self.assertIn("other code", self.call(self.new, "run", "job", code=2)["hold"])
        self.call(self.old, "drain", "job")
        before = self.call(self.old, "verify", "job")
        seen = self.call(self.new, "upgrade", "job", "--check")
        self.assertEqual((seen["checkpoint"], seen["receipt"], seen["release"]),
                         (before["checkpoint"], before["receipt"], before["release"]))
        self.assertNotEqual(seen["installed"], seen["release"])
        self.assertEqual(self.call(self.old, "status", "job")["receipt"], before["receipt"], "only a look")
        after = self.call(self.new, "upgrade", "job", "--expect", seen["receipt"])
        self.assertEqual(after["release"], seen["installed"])
        self.call(self.new, "resume", "job")
        self.assertIn("other code", self.call(self.old, "run", "job", code=2)["hold"])
        self.call(self.new, "run", "job", "--once")
        # Back to the first build, with the work that the second one did.
        self.call(self.new, "drain", "job")
        done = self.call(self.new, "verify", "job")
        self.assertEqual(self.call(self.old, "upgrade", "job", "--check")["checkpoint"], done["checkpoint"])
        self.assertEqual(self.call(self.old, "upgrade", "job")["release"], before["release"])
        self.assertIn("already uses", self.call(self.old, "upgrade", "job", code=2)["hold"])
        self.call(self.old, "resume", "job")
        self.assertEqual(self.call(self.old, "run", "job")["state"], "finished")
        self.assertTrue(self.call(self.old, "verify", "job")["verified"])

    def test_nothing_changes_hands_at_the_wrong_moment(self):
        self.assertIn("Pause", self.call(self.new, "upgrade", "job", code=2)["hold"])
        stale = self.call(self.old, "pause", "job")["receipt"]
        with exclusive(self.base / "job/driver.lock"):
            self.assertTrue(self.call(self.new, "upgrade", "job", "--check")["driver"])
            self.assertIn("driver.lock", self.call(self.new, "upgrade", "job", code=3)["waiting"])
        self.call(self.old, "resume", "job")
        self.call(self.old, "pause", "job")
        self.assertIn("moved on", self.call(self.new, "upgrade", "job", "--expect", stale, code=2)["hold"])
        self.assertIn("other code", self.call(self.new, "run", "job", code=2)["hold"])

    def test_a_new_build_cannot_write_worker_settings_before_upgrade(self):
        sample = plan(TEAM, roles__arbiter=None, worker_efforts={"writer": "high"})
        (self.base / "plan.json").write_text(json.dumps(sample))
        (self.base / "goal.md").write_text("Write a poem.")
        self.call(self.old, "create", "poem", "--plan", "plan.json", "--goal", "goal.md",
                  "--adapter", "demo")
        before = self.call(self.old, "pause", "poem")
        for args in (("effort", "poem", "writer", "low"), ("configure", "poem", "plan.json")):
            self.assertIn("pinned", self.call(self.new, *args, code=2)["hold"])
        self.assertEqual(self.call(self.old, "verify", "poem")["receipt"], before["receipt"])
        self.call(self.new, "upgrade", "poem", "--expect", before["receipt"])
        after = self.call(self.new, "effort", "poem", "writer", "low")
        self.assertEqual(after["worker_efforts"], {"writer": "low"})
        self.assertTrue(self.call(self.new, "verify", "poem")["verified"])

    def test_only_the_reviewed_code_is_accepted(self):
        self.call(self.old, "drain", "job")
        seen = self.call(self.new, "upgrade", "job", "--check")
        self.assertEqual(seen["changes"], ["cluster_arc/__init__.py"])
        path = self.new / "cluster_arc/flow.py"
        text = path.read_text()
        path.write_text(text + "\n# Edited after the review.\n")
        self.assertIn("not what was reviewed", self.call(
            self.new, "upgrade", "job", "--review", seen["review"], code=2)["hold"])
        self.assertEqual(self.call(self.new, "upgrade", "job", "--check")["changes"],
                         ["cluster_arc/__init__.py", "cluster_arc/flow.py"])
        path.write_text(text)
        self.call(self.old, "note", "job", "author")    # The job moved on, so the review is out of date.
        self.assertIn("not what was reviewed", self.call(
            self.new, "upgrade", "job", "--review", seen["review"], code=2)["hold"])
        seen = self.call(self.new, "upgrade", "job", "--check")
        done = self.call(self.new, "upgrade", "job", "--review", seen["review"])
        self.assertEqual(done["release"], seen["installed"])
        again = self.call(self.new, "upgrade", "job", "--review", seen["review"])
        self.assertEqual(again["receipt"], done["receipt"], "a lost answer can be asked for again")
        self.assertIn("cluster_arc/__init__.py", self.call(self.old, "run", "job", code=2)["hold"])
        job = Job(self.base / "job")
        self.assertEqual(job.objects.load(seen["review"])["checkpoint"], seen["checkpoint"])
        self.assertTrue(self.call(self.new, "verify", "job")["verified"])
        # Going back needs a review of its own.
        self.assertIn("not what was reviewed", self.call(
            self.old, "upgrade", "job", "--review", "0" * 64, code=2)["hold"])
        back = self.call(self.old, "upgrade", "job", "--check")
        self.assertEqual(self.call(self.old, "upgrade", "job", "--review", back["review"])["release"], seen["release"])

    def test_a_changed_adapter_is_named(self):
        for name, extra in (("one", ""), ("two", "# Another line.\n")):
            (self.base / name).mkdir()
            for file, text in (("adapter.py", "from .helper import Base\nclass Adapter(Base): pass\n"),
                               ("helper.py", "from cluster_arc.demo import Demo as Base\n" + extra)):
                (self.base / name / file).write_text(text)
                (self.base / name / file).chmod(0o600)
        self.call(self.old, "drain", "job")
        first = self.call(self.old, "upgrade", "job", "--adapter", "one/adapter.py", "--check")
        self.assertEqual(first["changes"], ["adapter demo", "adapter.py", "helper.py"])
        self.call(self.old, "upgrade", "job", "--adapter", "one/adapter.py", "--review", first["review"])
        self.assertEqual(self.call(self.old, "upgrade", "job", "--adapter", "two/adapter.py", "--check")["changes"],
                         ["helper.py"])

    def test_a_job_that_never_listed_its_files_can_still_move(self):
        """Jobs of earlier versions have only the digest of their release."""
        release = self.call(self.old, "drain", "job")["release"]
        (self.base / "job/objects" / release).unlink()
        seen = self.call(self.new, "upgrade", "job", "--check")
        self.assertIsNone(seen["changes"])
        self.assertIn("pinned to other code. Pause", self.call(self.new, "run", "job", code=2)["hold"])
        self.call(self.new, "upgrade", "job", "--review", seen["review"])

    def test_swaps_require_an_upgrade_before_the_new_event(self):
        cut = self.call(self.old, "drain", "job")
        profile = self.base / "target.json"
        profile.write_text(json.dumps({"model": "other"}))
        swap = ("swap", "job", "author", "target.json")
        self.assertIn("pinned", self.call(self.new, *swap, code=2)["hold"])
        self.assertEqual(self.call(self.old, "verify", "job")["receipt"], cut["receipt"])
        review = self.call(self.new, "upgrade", "job", "--check")
        self.call(self.new, "upgrade", "job", "--review", review["review"])
        pending = self.call(self.new, *swap)
        self.assertEqual(pending["replacements"]["author"]["profile"], {"model": "other"})
        self.assertEqual(self.call(self.new, "verify", "job")["receipt"], pending["receipt"])

    def test_a_build_that_sees_another_job_is_noticed_beforehand(self):
        self.call(self.old, "drain", "job")
        before = self.call(self.old, "verify", "job")
        other = self.build("other", "flow.py", "return s | dict(phase=target,",
                           "return s | dict(phase=\"done\",")
        self.assertNotEqual(self.call(other, "upgrade", "job", "--check")["checkpoint"], before["checkpoint"])
        start = "def on_start(self, s, d, at):"
        strict = self.build("strict", "turns.py", start, start + '\n        fields(d, ("role", "id", "more"))')
        self.assertIn("Unexpected or missing", self.call(strict, "upgrade", "job", "--check", code=2)["hold"])
        self.assertEqual(Job(self.base / "job").state()["receipt"], before["receipt"])


if __name__ == "__main__":
    unittest.main()
