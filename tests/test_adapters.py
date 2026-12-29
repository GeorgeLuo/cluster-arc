"""The adapter contract, the built-in adapters and detached programs."""
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

from cluster_arc import Continue, Done, Hold, Job, Limited, Unsent, process, views
from cluster_arc.adapters import load_adapter, outcome, request
from cluster_arc.driver import Driver
from cluster_arc.records import canonical, load
from support import DESK, FLOW, TEAM, JobTest, plan

ONE = plan(FLOW, steps={"only": {"role": "author", "task": "Say hello.", "next": {"ok": "done"}}},
           start="only", roles={"author": {"profile": {"model": "m"}}})


def until(condition, seconds=10):
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("nothing happened")


class Files(JobTest):
    """The files adapter hands a turn to any outside worker, a person included."""

    def setUp(self):
        super().setUp()
        self.held = Job.create(self.base / "job", ONE, adapter="files", poll=0.01)

    def handed_out(self):
        turn = self.leave(self.held)["active"]["author"]
        return turn, self.held.root / "turns" / turn["id"]

    def back(self, turn, **changes):
        return dict(id=turn["id"], session="person", profile=turn["profile"], text="Hello.") | changes

    def test_request_and_return(self):
        turn, folder = self.handed_out()
        sent = load(folder / "request.json")
        self.assertEqual((sent["role"], sent["kind"], sent["work"]),
                         ("author", "step", str(self.held.root / "work")))
        self.assertIn("Say hello.", sent["prompt"])
        self.held.receive(canonical(self.back(turn)))
        self.held.receive(canonical(self.back(turn)))
        self.assertRaises(Hold, self.held.receive, canonical(self.back(turn, text="Other")))
        self.assertEqual(self.held.run()["phase"], "done")
        self.assertRaises(Hold, self.held.receive, canonical(self.back(turn)))
        self.assertTrue(views.verify(self.held)["verified"])

    def test_returns_that_do_not_fit(self):
        turn, folder = self.handed_out()
        for bad in (self.back(turn, id="0" * 64), self.back(turn, command="rm"), {"id": turn["id"]},
                    self.back(turn, status="maybe"), [], "text"):
            with self.subTest(bad=bad):
                self.assertRaises(Hold, self.held.receive, canonical(bad))
        self.assertRaises(Hold, self.held.receive, b'{"id":1,"id":2}')
        self.assertFalse((folder / "return.json").exists())

    def test_another_model_than_requested_is_held(self):
        turn, _ = self.handed_out()
        self.held.receive(canonical(self.back(turn, profile={"model": "cheaper"})))
        self.assertEqual(self.held.run()["active"]["author"]["status"], "held")

    def test_a_lost_request_is_not_written_again(self):
        turn, folder = self.handed_out()
        (folder / "request.json").unlink()
        self.assertEqual(self.held.run()["active"]["author"]["status"], "held")
        self.assertRaises(Hold, self.held.retry, "author")
        self.held.retry("author", confirmed="The worker never saw it")
        again, folder = self.handed_out()
        self.assertEqual(load(folder / "request.json")["prompt"],
                         self.held.objects.read(turn["request"]).decode())
        self.assertEqual(again["attempt"], 2)

    def test_a_paused_job_still_waits_for_what_is_out(self):
        turn, _ = self.handed_out()
        self.held.pause()
        self.held.wait = lambda seconds: self.held.receive(canonical(self.back(turn)))
        s = self.held.run()
        self.assertEqual((s["phase"], s["paused"], s["active"]), ("done", True, {}))

    def test_a_request_that_nobody_will_answer_can_be_withdrawn(self):
        turn, _ = self.handed_out()
        self.assertRaises(Hold, self.held.drop, "author", "No answer")
        self.held.interrupt("author")
        self.assertEqual(self.held.run()["active"]["author"]["status"], "held")
        self.held.receive(canonical(self.back(turn)))
        self.assertEqual(self.held.settle("author")["phase"], "done", "a late answer still counts")

    def test_only_this_adapter_takes_returns(self):
        self.assertRaises(Hold, self.job(FLOW, name="other").receive, b"{}")


class Command(JobTest):
    """The command adapter runs any program that reads and prints JSON."""

    def program(self, body):
        path = self.base / "agent.py"
        path.write_text("import json, sys, time\nturn = json.load(sys.stdin)\n"
                        "def back(**more): print(json.dumps(dict(id=turn['id'], session='s', "
                        "profile=turn['profile'], text='Hello.') | more), flush=True)\n"
                        + textwrap.dedent(body))
        profile = {"command": [sys.executable, str(path)], "model": "m"}
        return Job.create(self.base / "job", plan(ONE, roles__author__profile=profile),
                          adapter="command", poll=0.01)

    def test_progress_and_result(self):
        job = self.program("""
            print(json.dumps({"say": "Thinking about " + turn["role"]}), flush=True)
            back(usage={"scope": "delta", "total": {"input": 5, "output": 2}}, position=4)
        """)
        s = job.run()
        self.assertEqual(s["phase"], "done")
        rows = [json.loads(line) for line in (job.root / "messages/author.jsonl").read_text().splitlines()]
        self.assertEqual([row["text"] for row in rows], ["Thinking about author"])
        self.assertEqual(s["usage"]["author"]["total"]["output"], 2)
        self.assertEqual(job.objects.load(s["sessions"]["author"]["position"]), 4)

    def test_failures_are_held_with_their_evidence(self):
        for name, body, reason in (
                ("exit", "print('noise', file=sys.stderr); sys.exit(3)", "exited 3"),
                ("after", "back(); sys.exit(1)", "exited 1"), ("silent", "pass", "no return"),
                ("prose", "print('All done!')", "Invalid JSON"),
                ("other", "back(id='0' * 64)", "another attempt")):
            with self.subTest(name=name):
                self.setUp()
                job = self.program(body)
                turn = job.run()["active"]["author"]
                self.assertEqual(turn["status"], "held")
                self.assertIn(reason, views.status(job)["waiting_for"][0])
                self.assertTrue((job.root / "turns" / turn["id"] / "errors").exists())
                self.assertRaises(Hold, job.settle, "author")

    def test_a_missing_program_and_a_bad_profile(self):
        for command in (["/no/such/program"], "echo", [], None):
            with self.subTest(command=command):
                self.setUp()
                job = Job.create(self.base / "job", plan(ONE, roles__author__profile={"command": command}),
                                 adapter="command", poll=0.01)
                self.assertEqual(job.run()["active"]["author"]["status"], "held")

    def test_a_launch_that_was_cut_short_is_repeated_on_proof(self):
        job, detach = self.program("back()"), process.detach
        launches = []

        def cut_short(argv, **options):
            launches.append(argv)
            if len(launches) < 3:
                raise SystemExit    # as if the process had been killed here
            detach(argv, **options)

        with patch.object(process, "detach", cut_short), patch.object(threading, "excepthook"):
            self.assertEqual(job.run()["phase"], "done")
        self.assertEqual(len(launches), 3)
        self.assertEqual([row["data"]["proven"] for row in self.events(job, "retry")], [True, True])

    def test_lost_files_are_no_proof_that_nothing_ran(self):
        job = self.program("time.sleep(0.2); back()")
        with patch.object(Driver, "absorb"):
            turn = self.leave(job)["active"]["author"]
        folder = job.root / "turns" / turn["id"]
        until(lambda: process.result(folder) == 0)
        for path in folder.iterdir():
            path.unlink()
        self.assertEqual(job.run()["active"]["author"]["status"], "held")
        self.assertRaises(Hold, job.retry, "author")

    def test_interrupt_ends_the_program_and_holds_the_turn(self):
        job = self.program("time.sleep(60)")
        job.start = None

        def stop_it(event):
            if event.get("event") == "start":
                folder = job.root / "turns"
                threading.Thread(target=lambda: (
                    until(lambda: list(folder.glob("*/pid.json"))), Job(job.root).interrupt("author")),
                    daemon=True).start()

        job.notify = stop_it
        began = time.time()
        self.assertEqual(job.run()["active"]["author"]["status"], "held")
        self.assertLess(time.time() - began, 30)
        self.assertIn(f"exited {-signal.SIGTERM}", views.status(job)["waiting_for"][0])
        job.drop("author", "It hung")


class Detached(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_one_program_per_folder(self):
        process.start(self.folder, ["cat"], stdin=b"one\ntwo")
        self.assertEqual(list(process.lines(self.folder)), [b"one", b"two"])
        self.assertEqual(process.result(self.folder), 0)
        self.assertFalse(process.running(self.folder))
        self.assertRaises(Hold, process.start, self.folder, ["cat"])
        for path in self.folder.iterdir():
            self.assertEqual(path.stat().st_mode & 0o077, 0, path.name)

    def test_a_vanished_program_is_not_a_result(self):
        process.start(self.folder, ["sleep", "60"])
        until((self.folder / "pid.json").exists)
        self.assertTrue(process.running(self.folder))
        os.kill(load(self.folder / "begun.json")["supervisor"], signal.SIGKILL)
        time.sleep(0.05)
        self.assertTrue(process.running(self.folder), "the program itself still runs")
        process.interrupt(self.folder, force=True)
        until(lambda: not process.running(self.folder))
        self.assertIsNone(process.result(self.folder))
        with self.assertRaisesRegex(Hold, "disappeared"):
            list(process.lines(self.folder))
        self.assertRaises(Hold, process.interrupt, self.folder)


class Contract(JobTest):
    def turn(self):
        job = self.job(FLOW)
        job.run(once=True)
        return self.agents.calls[0]

    def test_json_forms(self):
        turn = self.turn()
        sent = request(turn)
        json.dumps(sent)
        self.assertEqual(sent["code"], turn.code)
        base = dict(id=turn.id, session="s", profile={"model": "m"})
        self.assertEqual(outcome(base | dict(text="x", choice="ok"), turn),
                         Done("s", {"model": "m"}, "x", choice="ok"))
        self.assertEqual(outcome(base | dict(status="continue"), turn), Continue("s", {"model": "m"}))
        self.assertEqual(outcome(dict(id=turn.id, status="limited", detected=5, reset=9), turn),
                         Limited(5, reset=9))
        for bad in (base, base | dict(text="x", status="running"), dict(id=turn.id, status="limited"),
                    base | dict(text="x", extra=1), dict(base, id="other", text="x")):
            self.assertRaises(Hold, outcome, bad, turn)

    def test_an_adapter_file_must_be_yours_and_define_the_class(self):
        path = self.base / "mine.py"
        for text, mode in (("x = 1\n", 0o600), ("class Adapter: pass\n", 0o600),
                           ("from cluster_arc import Adapter\n", 0o600),
                           ("from cluster_arc.demo import Demo\nclass Adapter(Demo): pass\n", 0o622)):
            path.write_text(text)
            path.chmod(mode)
            with self.subTest(text=text):
                self.assertRaises(Hold, load_adapter, str(path), self.base)
        path.chmod(0o600)
        found, stored, release = load_adapter(str(path), self.base)
        self.assertEqual((stored, found.storage), (str(path), self.base / "adapter"))
        self.assertFalse((self.base / "__pycache__").exists())
        self.assertRaises(Hold, load_adapter, str(self.base / "absent.py"), self.base)
        path.rename(self.base / "mine.txt")
        with self.assertRaisesRegex(Hold, "not a Python file"):
            load_adapter(str(self.base / "mine.txt"), self.base)
        with self.assertRaisesRegex(Hold, "created from Python"):
            load_adapter("python:Script", self.base)

    def test_helper_files_belong_to_the_release(self):
        path, helper = self.base / "mine.py", self.base / "helper.py"
        path.write_text("from cluster_arc.demo import Demo\nclass Adapter(Demo): files = ('helper.py',)\n")
        path.chmod(0o600)
        self.assertRaises(Hold, load_adapter, str(path), self.base)
        helper.write_text("one")
        first = load_adapter(str(path), self.base)[2]
        helper.write_text("two")
        self.assertNotEqual(load_adapter(str(path), self.base)[2], first)

    def test_a_bad_adapter_leaves_no_job_behind(self):
        self.assertRaises(Hold, Job.create, self.base / "new", DESK, adapter="missing.py")
        self.assertFalse((self.base / "new").exists())
        self.assertRaises(Hold, Job.create, self.base / "new", TEAM, adapter="demo")
        self.assertRaises(Hold, Job.create, self.base / "new", FLOW, adapter="demo", goal=b"x")
        self.assertRaises(Hold, Job.create, self.base / "new", FLOW, adapter="demo", inputs=self.base)
        self.assertFalse((self.base / "new").exists())


if __name__ == "__main__":
    unittest.main()
