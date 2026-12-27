from contextlib import contextmanager, redirect_stdout
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from cluster_arc import Hold, Pending, cli
from cluster_arc.plan import example
from cluster_arc.records import canonical, digest, exclusive, load
from cluster_arc.runtime import Run, initialize, open_run


def file_plan():
    plan = example()
    plan["staff"]["profiles"]["author"].update(
        adapter="file", model="medium", effort="careful", limit_mib=128,
    )
    return plan


def returned(intent, **changes):
    binding = intent["assignment"]
    profile = binding["profile"]
    identity = dict(role=binding["role"], model=profile["model"], effort=profile["effort"],
                    session=binding["resume"] or intent["id"], limit_mib=profile["limit_mib"])
    result = dict(id=intent["id"], assignment=digest(binding), identity=identity,
                  outcome="ok", summary="Finished this part", artifacts=["ref:large-input"],
                  log=["detail"] * 1000)
    return result | changes


class Runtime(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "job"

    def opened(self, plan=None):
        initialize(self.root, plan)
        job = self.enterContext(open_run(self.root))
        job.control("resume")
        return job

    def pending(self, plan=None):
        job = self.opened(plan or file_plan())
        self.assertTrue(job.execute(once=True)["pending"])
        return job, job.db.replay()["intent"]

    def test_step_and_continuous_share_a_journal(self):
        job = self.opened()
        self.assertEqual(job.execute(once=True)["phase"], "edit")
        self.assertTrue(job.execute()["finished"])
        self.assertEqual(job.execute()["seq"], 8)
        self.assertTrue(job.verify()["verified"])
        history = job.history()["recent"]
        first, second, third = (load(self.root / "work" / r["id"] / "request.json") for r in history)
        self.assertIsNone(first["resume"])
        self.assertIsNone(second["resume"])
        self.assertEqual(third["resume"], first["id"])
        prefix, suffix = first["prompt"].split("\n", 1)
        self.assertTrue(third["prompt"].startswith(prefix + "\n"))
        self.assertNotEqual(suffix, third["prompt"].split("\n", 1)[1])

    @patch("cluster_arc.journal.now", return_value="fixed")
    def test_simultaneous_independent_runs_cannot_share_receipts(self, mock):
        job, first = self.pending()
        other = self.root.parent / "other"
        initialize(other, file_plan())
        with open_run(other) as second:
            second.control("resume")
            status = second.execute(once=True)
            self.assertNotEqual(status["run"], job.status()["run"])
            self.assertNotEqual(status["intent"]["id"], first["id"])
            with self.assertRaises(Hold):
                second.receive(canonical(returned(first)))
        self.assertEqual(initialize(other, file_plan())["run"], status["run"])

    def test_pause_reopen_and_receive_exactly_once(self):
        job, intent = self.pending()
        key = intent["id"]
        request = self.root / "work" / key / "request.json"
        original = request.stat()
        self.assertTrue(job.drain()["paused"])
        self.assertTrue(job.status()["pending"])
        with open_run(self.root) as reopened:
            reopened.control("resume")
            self.assertEqual(reopened.execute(once=True)["intent"]["id"], key)
            self.assertEqual(request.stat().st_ino, original.st_ino)
            self.assertEqual(request.stat().st_mtime_ns, original.st_mtime_ns)
            raw = canonical(returned(intent))
            reopened.receive(raw)
            reopened.receive(raw)
            with self.assertRaises(Hold):
                reopened.receive(canonical(returned(intent, summary="replaced")))
            self.assertEqual(reopened.execute(once=True)["phase"], "edit")
            self.assertEqual(reopened.history()["recent"][0]["id"], key)
            self.assertEqual((request.parent / "return.json").read_bytes(), raw)
            self.assertTrue(reopened.verify()["verified"])

    @contextmanager
    def competing_control(self, boundary, *events):
        """Insert an independent control exactly once after a real lock release."""
        fired = False

        @contextmanager
        def interleave(path, *, wait=False):
            nonlocal fired
            with exclusive(path, wait=wait):
                yield
            if path.name == boundary and not fired:
                fired = True
                with open_run(self.root) as other:
                    for kind in events:
                        other.control(kind)

        with patch("cluster_arc.runtime.exclusive", interleave):
            yield
        self.assertTrue(fired)

    def test_drain_rejects_a_replacement_pause(self):
        job, pending = self.pending()
        with self.competing_control("advance.lock", "resume", "pause"):
            with self.assertRaisesRegex(Hold, "Control changed during drain"):
                job.drain()
        self.assertTrue(job.status()["paused"])
        self.assertEqual(job.db.replay()["intent"], pending)

    def test_drain_rejects_a_replacement_of_an_existing_pause(self):
        job = self.opened()
        job.control("pause")
        with self.competing_control("advance.lock", "resume", "pause"):
            with self.assertRaisesRegex(Hold, "Control changed during drain"):
                job.drain()

    def test_drain_conflict_reports_one_hold(self):
        job = self.opened()
        out = io.StringIO()
        with self.competing_control("advance.lock", "resume"), redirect_stdout(out), \
                patch.object(cli.os, "umask"):
            self.assertEqual(cli.main(["drain", str(self.root)]), 2)
        self.assertEqual(json.loads(out.getvalue()), {"hold": "Run was resumed during drain"})
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertFalse(job.status()["paused"])

    def test_drain_describes_the_verified_pause_before_a_later_resume(self):
        job, pending = self.pending()
        with self.competing_control("driver.lock", "resume"):
            result = job.drain()
        self.assertTrue(result["paused"])
        self.assertFalse(result["running"])
        self.assertTrue(result["pending"])
        self.assertEqual(result["intent"]["id"], pending["id"])
        self.assertNotIn("assignment", result["intent"])
        self.assertFalse(job.status()["paused"])
        self.assertEqual(result["seq"] + 1, job.status()["seq"])
        self.assertEqual(list(job.db.events())[-2][1], result["receipt"])

    def test_control_returns_the_receipt_it_recorded(self):
        job = self.opened()
        with self.competing_control("advance.lock", "resume"):
            result = job.control("pause")
        self.assertTrue(result["paused"])
        self.assertEqual(list(job.db.events())[-2][1], result["receipt"])
        self.assertFalse(job.status()["paused"])

    def test_repeated_drain_keeps_the_exact_status_and_receipt(self):
        job, _ = self.pending()
        status = job.control("pause")
        self.assertEqual(job.drain(), status)
        self.assertEqual(job.drain(), status)
        self.assertEqual(job.status(), status)

    def test_crash_before_publication_needs_positive_reconciliation(self):
        job = self.opened(file_plan())
        with patch.object(Run, "_publish", side_effect=OSError), self.assertRaises(OSError):
            job.execute(once=True)
        key = job.status()["intent"]["id"]
        with self.assertRaises(Hold):
            job.execute(once=True)
        with self.assertRaises(Hold):
            job.restore(key, "verified missing")
        job.control("pause")
        with self.assertRaises(Hold):
            job.restore("wrong", "verified missing")
        job.restore(key, "verified absent in external inventory")
        with self.assertRaises(Hold):
            job.restore(key, "again")
        job.control("resume")
        self.assertEqual(job.execute(once=True)["intent"]["id"], key)
        self.assertEqual(sum(e["kind"] == "intent" for e, _ in job.db.events()), 1)

    def test_only_paused_future_assignments_can_change(self):
        job, intent = self.pending()
        staff = example()["staff"]
        job.control("pause")
        with self.assertRaises(Hold):
            job.control("configure", staff)
        job.receive(canonical(returned(intent)))
        job.control("resume")
        job.execute(once=True)
        with self.assertRaises(Hold):
            job.control("configure", staff)
        job.control("pause")
        staff["roles"]["finish"] = "editor"
        job.control("configure", staff)
        job.control("resume")
        self.assertTrue(job.execute()["finished"])
        self.assertEqual([r["role"] for r in job.history()["recent"]], ["author", "editor", "editor"])
        self.assertEqual(next(e for e, _ in job.db.events() if e["kind"] == "intent")["data"], intent)

    def test_untrusted_return_never_selects_a_runtime_or_route(self):
        job, intent = self.pending()
        actor = returned(intent)["identity"]
        for changes in (
            {"id": "other"}, {"assignment": "other"}, {"outcome": "unapproved"},
            {"identity": dict(actor, role="other")}, {"identity": dict(actor, model=None)},
            {"identity": dict(actor, effort=None)}, {"identity": dict(actor, limit_mib=None)},
            {"command": "not permitted"}, {"summary": "x" * 3000},
            {"usage": {"scope": "cumulative", "session": "other", "total": {"input": 9}}},
        ):
            with self.subTest(changes=changes), self.assertRaises(Hold):
                job.receive(canonical(returned(intent, **changes)))
        self.assertFalse((self.root / "work" / intent["id"] / "return.json").exists())

    def test_fresh_sessions_cannot_reuse_any_previous_identity(self):
        plan = file_plan()
        plan["staff"]["profiles"]["author"]["session"] = "fresh"
        job, first = self.pending(plan)
        job.receive(canonical(returned(first)))
        job.execute(once=True)
        job.execute(once=True)
        job.execute(once=True)
        last = job.db.replay()["intent"]
        self.assertIsNone(last["assignment"]["resume"])
        with self.assertRaises(Hold):
            job.receive(canonical(returned(last, identity=returned(first)["identity"])))

    def test_regained_session_and_missing_interval_break_baseline(self):
        plan = file_plan()
        plan["steps"]["outline"]["routes"]["ok"] = "outline"
        job, first = self.pending(plan)
        session = first["id"]
        for current, expected in ((100, None), (137, 37), (None, None), (200, None), (225, 25)):
            intent = job.db.replay()["intent"]
            if intent != first:
                self.assertEqual(intent["assignment"]["resume"], session)
                bad = dict(returned(intent)["identity"], session="changed")
                with self.assertRaises(Hold):
                    job.receive(canonical(returned(intent, identity=bad)))
            usage = None if current is None else dict(scope="cumulative", session=session,
                                                      total={"input": current})
            job.receive(canonical(returned(intent, usage=usage)))
            job.execute(once=True)
            self.assertEqual(job.history(1)["window_usage"]["input"], expected)
            job.execute(once=True)
        self.assertIsNone(job.history()["window_usage"]["input"])
        self.assertTrue(job.verify()["verified"])


    def test_private_logs_and_bounded_context(self):
        plan = file_plan()
        profile = plan["staff"]["profiles"]["editor"]
        profile.update(history=1, memory_bytes=1024)
        job, intent = self.pending(plan)
        raw = canonical(returned(intent))
        job.receive(raw)
        job.execute(once=True)
        job.execute(once=True)
        request = self.root / "work" / job.history(1)["recent"][0]["id"] / "request.json"
        prompt = load(request)["prompt"]
        self.assertIn("ref:large-input", prompt)
        self.assertNotIn("detail", prompt)
        self.assertNotIn("detail", json.dumps(job.history()))
        self.assertNotIn("prefix", json.dumps(job.status()))
        self.assertNotIn("summary", json.dumps(job.status()))
        for path in self.root.rglob("*"):
            self.assertFalse(stat.S_IMODE(path.stat().st_mode) & 0o077, path.name)
        private = self.root / "work" / intent["id"] / "return.json"
        self.assertEqual(private.read_bytes(), raw)
        private.chmod(0o600)
        private.write_bytes(canonical(returned(intent, log=["changed"])))
        with self.assertRaises(Hold):
            job.verify()

    def test_tiny_context_budget_and_changed_profile_start_clean(self):
        job, intent = self.pending()
        job.receive(canonical(returned(intent)))
        job.execute(once=True)
        job.control("pause")
        staff = file_plan()["staff"]
        staff["profiles"]["author"].update(prefix="Other instructions", memory_bytes=1)
        job.control("configure", staff)
        job.control("resume")
        job.execute(once=True)
        job.execute(once=True)
        binding = job.db.replay()["intent"]["assignment"]
        self.assertIsNone(binding["resume"])
        self.assertEqual(binding["suffix"]["history"], [])

    def test_rejects_broad_permissions_and_unsafe_plans(self):
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o750)
        with self.assertRaises(Hold):
            initialize(self.root)
        self.root.chmod(0o700)
        for option in ({"adapter": "custom"}, {"history": -1}, {"model": "unexpected"},
                       {"command": "arbitrary shell"}, {"session": "unmanaged"}):
            plan = example()
            plan["staff"]["profiles"]["author"].update(option)
            with self.subTest(option=option), self.assertRaises(Hold):
                initialize(self.root, plan)
        plan = example()
        plan["steps"]["finish"]["routes"]["ok"] = "outline"
        with self.assertRaises(Hold):
            initialize(self.root, plan)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_driver_lease_and_cooperative_drain_across_processes(self):
        job = self.opened(file_plan())
        with exclusive(self.root / "driver.lock"), self.assertRaises(Pending):
            job.execute(once=True)
        args = [sys.executable, "-BS", "-m", "cluster_arc", "run", str(self.root)]
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as driver:
            try:
                for _ in range(300):
                    if job.status()["pending"] or driver.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertTrue(job.status()["running"])
                self.assertTrue(job.status()["pending"])
                with self.assertRaises(Pending):
                    job.execute(once=True)
                paused = subprocess.run(
                    [*args[:-2], "drain", str(self.root)], capture_output=True,
                    timeout=10, check=True,
                )
                self.assertTrue(json.loads(paused.stdout)["paused"])
                out, error = driver.communicate(timeout=5)
                self.assertEqual(driver.returncode, 0, error)
                self.assertTrue(json.loads(out)["pending"])
                self.assertFalse(job.status()["running"])
            finally:
                if driver.poll() is None:
                    driver.terminate()
                    driver.wait(timeout=5)
