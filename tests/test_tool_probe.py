"""Exercise the adapter in the guide against a real noninteractive, offline client."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest

from cluster_arc import Hold, Job, checks, views
from cluster_arc.records import load, sha
from support import DESK, JobTest, plan
from test_docs import blocks

PAGE = Path(__file__).resolve().parents[1] / "docs/adapters.md"
CLIENT = '''
import hashlib, json, pathlib, signal, sys

here = pathlib.Path.cwd()
assert not sys.stdin.isatty() and sys.argv[1] == "--batch"
if sys.argv[2:] == ["--list"]:
    print('["checksum"]')
    sys.exit()
request = json.load(sys.stdin)
tool = sys.argv[2:] == ["--tool", "checksum"]
assert tool or len(sys.argv) == 2
assert request["profile"]["command"][1:] == sys.argv[:2]
session = request["session"]
with open("calls", "a") as log:
    print("tool" if tool else "send", session, file=log)
if not tool:
    print(json.dumps(dict(id=request["id"], session=session or "first",
                          profile=request["profile"], text="Sent.")))
    sys.exit()

assert set(request) == {"input", "profile", "session"}
value = request["input"]
mode = (here / "mode").read_text()
answer = hashlib.sha256(value.encode()).hexdigest()
row = dict(tool="checksum", input=value, output=answer, profile=request["profile"],
           session=session, interactive=False, status="completed")
if mode == "prompt":
    print("Proceed?", flush=True)
    signal.pause()
if mode == "replay":
    previous = json.loads((here / "prior").read_text())
    row.update(input=previous["input"], output=previous["output"])
if mode == "denied":
    row["status"] = "denied"
if mode == "stderr":
    print("Proceed?", file=sys.stderr)
if mode == "ok":
    (here / "prior").write_text(json.dumps(row))
if mode != "silent":
    print({"prose": answer, "advertised": '["checksum"]'}.get(mode, json.dumps(row)))
sys.exit(3 if mode == "failed" else 0)
'''


class Lifecycle(JobTest):
    def setUp(self):
        super().setUp()
        self.command = [sys.executable, str(self.base / "client.py"), "--batch"]
        Path(self.command[1]).write_text(CLIENT)
        self.path = self.base / "probed.py"
        code, = (s for s in blocks(PAGE, "python") if s.startswith("# probed.py\n"))
        self.path.write_text(code)
        self.path.chmod(0o600)
        listed = subprocess.check_output([*self.command, "--list"], stdin=subprocess.DEVNULL)
        self.assertEqual(json.loads(listed), ["checksum"])

    def desk(self, name):
        sample = plan(DESK, members__reviewer__profiles__default={"command": self.command})
        return Job.create(self.base / name, sample, adapter=str(self.path), poll=0.01)

    def attempt(self, job, mode):
        (job.root / "work/mode").write_text(mode)
        return job.run()

    def calls(self, job):
        return (job.root / "work/calls").read_text().splitlines()

    def test_client_disappeared_after_listing(self):
        job = self.desk("unavailable")
        job.ask("reviewer", b"Ready?")
        Path(self.command[1]).unlink()
        turn = self.attempt(job, "ok")["active"]["reviewer"]
        self.assertEqual(turn["status"], "held")
        self.assertFalse((job.root / "turns" / turn["id"] / "process.json").exists())
        self.assertFalse((job.root / "work/calls").exists())

    def test_advertised_but_unavailable(self):
        for mode in ("denied", "failed", "silent", "prose", "advertised", "stderr", "prompt"):
            with self.subTest(mode=mode):
                job = self.desk(mode)
                if mode == "prompt":
                    job.adapter.probe_timeout = 1
                job.ask("reviewer", b"Ready?")
                turn = self.attempt(job, mode)["active"]["reviewer"]
                self.assertEqual(turn["status"], "held")
                folder = job.root / "turns" / turn["id"]
                self.assertFalse((folder / "process.json").exists())
                if mode == "prompt":
                    self.assertEqual(job.objects.load(turn["held"])["error"]["type"], "TimeoutExpired")
                Job(job.root).run()
                self.assertEqual(self.calls(job), ["tool None"])
                self.assertTrue(views.verify(job)["verified"])

    def test_resume_rechecks_and_retry_needs_fresh_evidence(self):
        job = self.desk("office")
        first, _ = job.ask("reviewer", b"Ready?")
        self.attempt(job, "ok")
        self.assertEqual(job.answer(first), "Sent.")
        job = Job(job.root, poll=0.01)
        second, _ = job.ask("reviewer", b"Continue?")
        for mode in ("denied", "replay"):
            self.assertEqual(self.attempt(job, mode)["active"]["reviewer"]["status"], "held")
            job.retry("reviewer")
        self.attempt(job, "ok")
        self.assertEqual(job.answer(second), "Sent.")
        self.assertEqual(self.calls(job), ["tool None", "send None", "tool first", "tool first",
                                         "tool first", "send first"])
        proofs = {load(f)["checksum"] for f in (job.root / "turns").glob("*/probe.json")}
        self.assertEqual(len(proofs), 2)
        self.assertTrue(views.verify(job)["verified"])


class Exercise(unittest.TestCase):
    turn = SimpleNamespace(profile={"quiet": 1}, session=None)

    def exercise(self, **changes):
        def call(key):
            return dict(tool="checksum", input=key, output=sha(key.encode()), profile={"quiet": 1},
                        session=None, interactive=False, status="completed") | changes
        return checks.exercise(self.turn, "checksum", call, lambda key: sha(key.encode()))

    def test_require_exact_type_and_bound_response(self):
        seen = self.exercise()
        self.assertEqual(seen["output"], sha(seen["input"].encode()))
        for key, bad in dict(input="old", output="wrong", tool="other", interactive=0, session="other",
                             profile=dict(quiet=True), status="denied", prompt=True).items():
            with self.subTest(key=key), self.assertRaises(Hold):
                self.exercise(**{key: bad})


if __name__ == "__main__":
    unittest.main()
