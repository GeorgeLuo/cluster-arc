"""The approved export, this installation and the current selection must agree."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from cluster_arc import Hold, Job, adapters, views
from cluster_arc.records import hashfile, load, put
from support import DESK, JobTest, plan
from test_docs import blocks

PAGE = Path(__file__).resolve().parents[1] / "docs/deploying.md"


class Deployment(JobTest):
    def setUp(self):
        super().setUp()
        self.source = self.base / "source"
        self.package = self.source / "cluster_arc"
        shutil.copytree(adapters.PACKAGE, self.package, ignore=shutil.ignore_patterns("__pycache__"))
        self.record = self.base / "selection.json"
        self.guard = self.base / "guarded.py"
        for name in ("select_build.py", "guarded.py"):
            code, = (s for s in blocks(PAGE, "python") if s.startswith(f"# {name}\n"))
            (self.base / name).write_text(code)
        self.env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(adapters.PACKAGE.parent))
        self.approved = self.select(adapters.PACKAGE)
        self.guard.write_text(self.guard.read_text().replace("APPROVED_SHA256", self.approved))
        self.guard.chmod(0o600)

    def select(self, package):
        self.record.unlink(missing_ok=True)
        cmd = [sys.executable, "-BS", "select_build.py", self.source, package, self.record]
        return subprocess.check_output(cmd, cwd=self.base, env=self.env, text=True).strip()

    def check(self):
        return adapters.check_deployment(self.record, self.approved)

    def test_requires_the_exact_reviewed_record(self):
        self.assertEqual(self.check(), hashfile(self.record))
        self.assertRaises(Hold, adapters.check_deployment, None, self.approved)
        self.assertRaises(Hold, adapters.check_deployment, self.record.name, self.approved)
        self.assertRaises(Hold, adapters.check_deployment, self.record, None)
        data = load(self.record)
        put(self.record, data | {"source": str(self.base)}, change=True)
        self.assertRaisesRegex(Hold, "selection changed", self.check)
        self.record.unlink()
        self.assertRaises(Hold, self.check)

    def test_reject_an_incomplete_or_linked_export_even_with_its_own_pin(self):
        (self.package / "__init__.py").unlink()
        self.approved = self.select(adapters.PACKAGE)
        self.assertRaises(Hold, self.check)
        (self.package / "__init__.py").symlink_to(adapters.PACKAGE / "__init__.py")
        self.approved = self.select(adapters.PACKAGE)
        self.assertRaisesRegex(Hold, "without links", self.check)

    def test_even_identical_code_at_another_import_path_is_a_fallback(self):
        self.check()
        cmd = [sys.executable, "-BS", "-c", "import guarded; guarded.check()"]
        result = subprocess.run(cmd, cwd=self.base, env=self.env | {"PYTHONPATH": str(self.source)},
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("different Cluster Arc installation", result.stderr)
        self.approved = self.select(self.package)
        self.assertRaisesRegex(Hold, "different Cluster Arc installation", self.check)

    def test_the_approved_source_must_also_match_the_runtime(self):
        (self.package / "driver.py").write_text("# another release\n")
        self.assertRaisesRegex(Hold, "source changed", self.check)
        self.approved = self.select(adapters.PACKAGE)
        self.assertRaisesRegex(Hold, "installed package differs", self.check)
        self.package.rename(self.base / "missing")
        self.source.rmdir()
        self.assertRaises(Hold, self.check)

    def test_a_change_during_verification_blocks_launch(self):
        read_package = adapters.package_release

        def moved():
            files = read_package()
            put(target, b"changed", change=True)
            return files

        for target in (self.source / "README.md", self.record):
            with self.subTest(name=target.name), patch.object(adapters, "package_release", moved):
                self.assertRaisesRegex(Hold, "changed during", self.check)
                target.unlink()

    def test_runtime_change_during_verification_blocks_launch(self):
        files = adapters.package_release()
        with patch.object(adapters, "package_release", side_effect=[files, files | {"extra.py": "0" * 64}]):
            self.assertRaisesRegex(Hold, "changed during", self.check)

    def desk(self):
        command = [sys.executable, "-IBS", "-c", """
import json, sys
t = json.load(sys.stdin)
with open("sent", "a") as log:
    log.write("x")
print(json.dumps(dict(id=t["id"], session=t["session"] or "one", profile=t["profile"], text="Sent.")))
"""]
        sample = plan(DESK, members__reviewer__profiles__default={"command": command})
        return Job.create(self.base / "desk", sample, adapter=str(self.guard), poll=0.01)

    def test_the_documented_guard_checks_before_start(self):
        job = self.desk()
        self.check()
        self.record.unlink()
        with patch("cluster_arc.process.detach") as launch:
            self.assertRaises(Hold, job.start)
            launch.assert_not_called()

    def test_recheck_before_resumed_send_even_with_cached_adapter(self):
        job = self.desk()
        first, _ = job.ask("reviewer", b"Ready?")
        job.run()
        self.assertEqual(job.answer(first), "Sent.")
        second, _ = job.ask("reviewer", b"Again?")
        extra = self.source / "changed"
        extra.touch()
        self.assertEqual(job.run()["active"]["reviewer"]["status"], "held")
        self.assertEqual((job.root / "work/sent").read_bytes(), b"x")
        extra.unlink()
        job.retry("reviewer")     # Command can still prove no program started.
        job.run()
        self.assertEqual(job.answer(second), "Sent.")
        self.assertEqual((job.root / "work/sent").read_bytes(), b"xx")
        self.assertTrue(views.verify(job)["verified"])


if __name__ == "__main__":
    unittest.main()
