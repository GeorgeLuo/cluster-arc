"""The adapter contract, the built-in adapters and detached programs."""
import contextlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import textwrap
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cluster_arc import Continue, Done, Hold, Job, Limited, process, views
from cluster_arc.adapters import load_adapter, outcome, request
from cluster_arc.driver import Driver
from cluster_arc.messages import JobMessages
from cluster_arc.records import canonical, exclusive, load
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

    def program(self, body, **step):
        path = self.base / "agent.py"
        path.write_text("import json, sys, time\nturn = json.load(sys.stdin)\n"
                        "def back(**more): print(json.dumps(dict(id=turn['id'], session='s', "
                        "profile=turn['profile'], text='Hello.') | more), flush=True)\n"
                        + textwrap.dedent(body))
        profile = {"command": [sys.executable, str(path)], "model": "m"}
        sample = plan(ONE, roles__author__profile=profile)
        sample["steps"]["only"] |= step
        return Job.create(self.base / "job", sample, adapter="command", poll=0.01)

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
            """The start is recorded, but the program may not have begun yet."""
            if event.get("event") == "start":
                threading.Thread(target=insist, daemon=True).start()

        def insist():
            for _ in range(20):
                with contextlib.suppress(Hold):
                    return Job(job.root).interrupt("author", key="stop")

        job.notify = stop_it
        self.assertEqual(job.run()["active"]["author"]["status"], "held")
        self.assertIn(f"exited {-signal.SIGTERM}", views.status(job)["waiting_for"][0])
        self.assertEqual(self.kinds(job).count("interrupt"), 1)
        job.drop("author", "It hung")

    def test_a_program_that_stops_cleanly_goes_on_with_the_note(self):
        job = self.program("""
            import signal
            signal.signal(signal.SIGTERM, lambda *_: (print(json.dumps(dict(
                id=turn["id"], status="continue", session="s", profile=turn["profile"])), flush=True), sys.exit(0)))
            print(json.dumps({"say": "ready"}), flush=True)
            if turn["attempt"] == 1: time.sleep(60)
            back(text="Note seen." if "Stop here." in turn["prompt"] else "No note.")
        """)
        written = []

        def wait(seconds):
            if not written and (job.root / "messages/author.jsonl").exists():
                written.append(job.note("author", b"Stop here."))
                Job(job.root).interrupt("author")
            time.sleep(0.02)

        job.wait = wait
        s = job.run()
        self.assertEqual((s["phase"], job.objects.read(s["latest"]["author"]["report"])), ("done", b"Note seen."))
        self.assertEqual(s["latest"]["author"]["attempt"], 2)

    def test_a_status_message_labelled_as_final_is_progress(self):
        job = self.program("""
            back(text="I am running the tests now.")
            print(json.dumps({"say": "3 of 9"}), flush=True)
            back(text="All nine pass.")
        """)
        s = job.run()
        self.assertEqual(job.objects.read(s["latest"]["author"]["report"]), b"All nine pass.")
        self.assertEqual([(message.phase, message.text) for message in JobMessages(job)().messages], [
            ("progress", "I am running the tests now."), ("progress", "3 of 9"), ("final", "All nine pass.")])
        self.assertEqual(self.kinds(job).count("start"), 1)

    def test_a_status_message_alone_is_no_answer(self):
        """The program ended badly or went on talking, so nobody knows whether that was the end."""
        for name, ending in (("killed", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"),
                             ("failed", "sys.exit(1)"), ("talking", "print(json.dumps({'say': 'Next step'}))")):
            with self.subTest(ending=name):
                self.setUp()
                job = self.program(f"back(text='I am running the tests now.')\n{ending}")
                self.assertEqual(job.run()["active"]["author"]["status"], "held")
                self.assertRaises(Hold, job.settle, "author")
                self.assertNotIn("final", [message.phase for message in JobMessages(job)().messages])

    def test_a_denied_read_stays_denied_and_the_later_answer_counts(self):
        """The refusal is evidence of its own. Only the end of the program decides about the turn."""
        body = """
            try: open(turn["work"] + "/locked").read()
            except OSError as exc:
                print(json.dumps({"say": "Denied: locked"}), flush=True)
                print(type(exc).__name__, file=sys.stderr)
            %s
        """
        for name, ending, status in (("harmless", 'back(proof={"denied": ["locked"]})', "done"),
                                     ("fatal", 'back(proof={"denied": ["locked"]}); sys.exit(4)', "held")):
            with self.subTest(name=name):
                self.setUp()
                job = self.program(body % ending)
                s = job.run()
                turn = s["latest"].get("author") or s["active"]["author"]
                folder = job.root / "turns" / turn["id"]
                self.assertIn((folder / "errors").read_text().strip(), ("FileNotFoundError", "PermissionError"))
                self.assertEqual([m.text for m in JobMessages(job)().messages][0], "Denied: locked")
                if status == "done":
                    self.assertEqual(s["phase"], "done")
                    event, = self.events(job, "settle")
                    self.assertEqual(job.objects.load(event["data"]["evidence"])["proof"], {"denied": ["locked"]})
                else:
                    self.assertEqual(turn["status"], "held")
                    self.assertIn("exited 4", views.status(job)["waiting_for"][0])
                    self.assertRaises(Hold, job.settle, "author")

    def test_what_was_published_is_not_published_again(self):
        """Publishing worked, but the description that belongs to it is still pending when the turn ends."""
        site = self.base / "site"
        site.mkdir()
        job = self.program(f"""
            import os, pathlib
            site, prompt = pathlib.Path({str(site)!r}), turn["prompt"]
            def publish(name):
                with open(site / "log", "a") as log: log.write(name + "\\n")
            if turn["attempt"] == 1: publish("code")
            if "Shorten the description" in prompt: publish("description")
            code = turn["code"]
            ready = "description" in (site / "log").read_text()
            back(text=f"ARC PASS {{code}}\\nPublished with its description." if ready
                 else "The code is published. The description was refused.")
        """, next={"pass": "done", "revise": "only"})
        self.assertEqual(job.run()["active"]["author"]["status"], "held")
        self.assertEqual((site / "log").read_text().split(), ["code"])
        self.assertRaises(Hold, job.settle, "author", check=True)
        with self.assertRaisesRegex(Hold, "Nothing proves"):
            job.retry("author")
        job.note("author", b"Shorten the description to one line.", key="shorter", turn=1)
        self.assertEqual(job.settle("author", check=True)["leads_to"], "continue")
        job.settle("author")
        s = job.run()
        self.assertEqual((s["phase"], s["turns"]), ("done", {"author": 1}))
        self.assertEqual((site / "log").read_text().split(), ["code", "description"], "each took effect once")
        self.assertIn(b"Do not repeat a step that already took effect",
                      job.objects.read(s["latest"]["author"]["request"]))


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

    def test_only_a_complete_folder_proves_that_nothing_ran(self):
        self.assertFalse(process.never_began(self.folder), "its files may be lost")
        (self.folder / "request.json").touch()
        self.assertTrue(process.never_began(self.folder))
        with exclusive(self.folder / "process.lock"):
            self.assertFalse(process.never_began(self.folder), "someone is about to start it")
        self.assertTrue(process.never_began(self.folder))
        (self.folder / "begun.json").touch()
        self.assertFalse(process.never_began(self.folder))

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

    def counting(self):
        """A program that prints a line for every signal and ends after the time to print it."""
        process.start(self.folder, [sys.executable, "-c", "import signal, time\n"
                      "signal.signal(signal.SIGTERM, lambda *_: print('told', flush=True))\n"
                      "print('ready', flush=True)\nwhile True: time.sleep(0.01)"])
        output = self.folder / "output"
        until(lambda: b"ready" in output.read_bytes())
        return lambda: output.read_bytes().count(b"told")

    def test_a_repeated_interrupt_is_heard_once(self):
        """A second signal would tell many programs to quit without an answer."""
        told = self.counting()
        for _ in range(3):
            process.interrupt(self.folder)
        until(told)
        time.sleep(0.1)
        self.assertEqual((told(), process.running(self.folder)), (1, True))
        process.interrupt(self.folder, force=True)
        until(lambda: not process.running(self.folder))
        self.assertEqual((process.result(self.folder), process.interrupted(self.folder)), (-signal.SIGKILL, True))

    def test_an_interrupt_that_was_cut_off_can_be_repeated(self):
        told = self.counting()
        with patch.object(process.os, "killpg", side_effect=SystemExit):
            self.assertRaises(SystemExit, process.interrupt, self.folder)
        self.assertEqual(told(), 0)
        process.interrupt(self.folder)
        until(told)
        process.interrupt(self.folder, force=True)
        until(lambda: not process.running(self.folder))

    def test_a_program_that_ends_at_the_same_moment_is_no_error(self):
        self.counting()
        with patch.object(process.os, "killpg", side_effect=ProcessLookupError):
            process.interrupt(self.folder)
        process.interrupt(self.folder, force=True)
        until(lambda: not process.running(self.folder))

    def test_a_program_that_is_about_to_begin_is_waited_for(self):
        """The turn has started, and its driver is a moment away from starting the program."""
        def driver(seconds):
            process.start(self.folder, ["sleep", "60"])
            until((self.folder / "pid.json").exists, 60)

        with patch.object(process, "time", SimpleNamespace(sleep=driver)):
            process.interrupt(self.folder)
        until(lambda: not process.running(self.folder))
        self.assertEqual(process.result(self.folder), -signal.SIGTERM)

    def test_a_program_that_does_not_begin_is_not_said_to_be_stopped(self):
        waits = []
        with (patch.object(process, "time", SimpleNamespace(sleep=waits.append)),
              self.assertRaisesRegex(Hold, "not begun yet. Repeat")):
            process.interrupt(self.folder)
        self.assertEqual(len(waits), 100)
        self.assertEqual(list(self.folder.iterdir()), [], "nothing claims that it was interrupted")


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
        found, stored, _ = load_adapter(str(path), self.base)
        self.assertEqual((stored, found.storage), (str(path), self.base / "adapter"))
        self.assertFalse((self.base / "__pycache__").exists())
        self.assertRaises(Hold, load_adapter, str(self.base / "absent.py"), self.base)
        path.rename(self.base / "mine.txt")
        with self.assertRaisesRegex(Hold, "not a Python file"):
            load_adapter(str(self.base / "mine.txt"), self.base)
        with self.assertRaisesRegex(Hold, "created from Python"):
            load_adapter("python:Script", self.base)

    def test_an_adapter_can_consist_of_several_files(self):
        for version in ("one", "two"):
            folder = self.base / version
            (folder / "parts").mkdir(parents=True)
            for name, text in {
                    "adapter.py": "from .helper import Base\nclass Adapter(Base): pass\n",
                    "helper.py": "from cluster_arc.demo import Demo\nfrom .parts.name import NAME\n"
                                 "class Base(Demo): name = NAME\n",
                    "parts/name.py": f"NAME = {version!r}\n", "unused.py": "x = 1\n"}.items():
                (folder / name).write_text(text)
                (folder / name).chmod(0o600)
        load = lambda version: load_adapter(str(self.base / version / "adapter.py"), self.base)
        first, _, release = load("one")
        self.assertEqual((first.name, load("two")[0].name), ("one", "two"), "each version has its own helpers")
        (self.base / "one/unused.py").write_text("x = 2\n")
        self.assertEqual(load("one")[2], release)
        (self.base / "one/parts/name.py").write_text("NAME = 'edited'\n")
        again, _, changed = load("one")
        self.assertEqual((again.name, first.name), ("edited", "one"))
        self.assertNotEqual(changed, release, "a helper is pinned as soon as it is imported")
        self.assertFalse(list(self.base.rglob("__pycache__")))
        (self.base / "one/helper.py").chmod(0o622)
        self.assertRaises(Hold, load, "one")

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
