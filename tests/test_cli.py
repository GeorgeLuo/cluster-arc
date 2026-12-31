"""Every command, run the way a person or a script runs it."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from cluster_arc import cli
from cluster_arc.records import digest
from support import DESK, FLOW, TEAM, plan

ROOT = Path(__file__).resolve().parents[1]


class Terminal(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(contextlib.chdir(self.base))
        self.enterContext(patch.object(cli.os, "umask"))
        previous = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        for name, sample in dict(flow=FLOW, team=TEAM, desk=DESK, manual=plan(
                TEAM, roles__arbiter=None)).items():
            Path(name + ".json").write_text(json.dumps(sample))
        Path("goal.md").write_text("A poem about the sea.\n")

    def run_cli(self, *args, stdin=b"", code=0):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin") as source, contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            source.buffer = io.BytesIO(stdin)
            found = cli.main([str(arg) for arg in args])
        self.error = err.getvalue()
        self.assertEqual(found, code, (args, out.getvalue(), self.error))
        return out.getvalue()

    def json(self, *args, **options):
        return json.loads(self.run_cli(*args, **options))

    def create(self, name, *more, adapter="demo", sample=None):
        return self.json("create", name, "--plan", (sample or name) + ".json", "--adapter", adapter, *more)

    def refused(self, *args, code=2, **options):
        """A refusal is one JSON object on standard error and nothing on standard output."""
        self.assertEqual(self.run_cli(*args, code=code, **options), "")
        lines = self.error.splitlines()
        self.assertEqual(len(lines), 1, self.error)
        return json.loads(lines[0])["hold" if code == 2 else "waiting"]

    def test_samples_are_complete_plans(self):
        for kind in ("flow", "team", "desk"):
            self.assertEqual(self.json("example", kind)["kind"], kind)
            Path("sample.json").write_text(self.run_cli("example", kind))
            more = ["--goal", "goal.md"] if kind == "team" else []
            self.create(kind + "-job", *more, sample="sample")

    def test_a_team_from_goal_to_the_next_team(self):
        self.assertEqual(self.create("team", "--goal", "goal.md")["state"], "ready")
        self.assertEqual(self.json("run", "team")["state"], "finished")
        self.assertIn('"event": "settle"', self.error)
        self.assertEqual(len(Path("team/work/poem.txt").read_text().splitlines()), 4)
        said = [json.loads(line) for line in self.run_cli("messages", "team", "--json").splitlines()]
        self.assertEqual(said[-1]["role"], "arbiter")
        self.assertEqual(len(self.run_cli("messages", "team", "-n", "2", "--json").splitlines()), 2)
        events = [json.loads(line) for line in self.run_cli("log", "team").splitlines()]
        self.assertEqual((events[0]["event"], events[-1]["choice"]), ("open", "approve"))
        self.assertEqual(len(self.run_cli("log", "team", "-n", "3").splitlines()), 3)
        self.assertTrue(self.json("verify", "team")["verified"])
        self.assertGreater(self.json("usage", "team", "--meters")["roles"]["lead"]["input"], 0)
        copy = self.json("duplicate", "team", "next", "--goal", "goal.md", "--carry", "arbiter",
                         "--carry", "writer")
        self.assertEqual((copy["origin"], copy["carried"]),
                         ("team", {"arbiter": "team:arbiter", "writer": "team:writer"}))
        self.assertEqual(self.json("run", "next")["state"], "finished")
        jobs = [json.loads(line) for line in self.run_cli("jobs").splitlines()]
        self.assertEqual([(job["job"], job["state"]) for job in jobs],
                         [("next", "finished"), ("team", "finished")])

    def test_a_retained_member_takes_a_seat(self):
        self.create("desk")
        self.run_cli("ask", "desk", "reviewer", stdin=b"Remember seven.")
        seat = self.create("team", "--goal", "goal.md", "--carry", "arbiter=desk:reviewer")
        self.assertEqual(seat["carried"], {"arbiter": "desk:reviewer"})
        self.assertEqual(self.json("run", "team")["state"], "finished")
        self.assertIn("I remember 4 earlier turns, 1 of them", self.run_cli(
            "ask", "team", "arbiter", stdin=b"What do you know?"))
        plan = ("--plan", "team.json", "--adapter", "demo", "--goal", "goal.md")
        for wrong in ("arbiter", "arbiter=desk", "arbiter=:reviewer", "arbiter=desk:"):
            self.assertIn("ROLE=JOB:MEMBER", self.refused("create", "x", *plan, "--carry", wrong))
        self.assertIn("once", self.refused("create", "x", *plan, "--carry", "lead=desk:reviewer",
                                           "--carry", "lead=desk:reviewer"))
        self.assertIn("ROLE=JOB:MEMBER", self.refused("duplicate", "team", "x", "--goal", "goal.md",
                                                      "--carry", "lead="))
        self.assertFalse(Path("x").exists())

    def test_a_question_starts_its_own_background_driver(self):
        self.create("desk")
        first = self.run_cli("ask", "desk", "reviewer", "--id", "q1", stdin=b"Remember seven.")
        self.assertIn("You asked: Remember seven.", first)
        self.assertIn('"id": "q1"', self.error)
        self.assertEqual(self.run_cli("answer", "desk", "q1"), first)
        self.assertEqual(self.run_cli("ask", "desk", "reviewer", "--id", "q1", stdin=b"Remember seven."),
                         first)
        second = self.run_cli("ask", "desk", "reviewer", "--profile", "careful", stdin=b"Which number?")
        self.assertIn("I remember 1 earlier turns", second)
        self.assertEqual(self.json("ask", "desk", "reviewer", "--id", "q3", "--no-wait",
                                   stdin=b"Later")["status"], "recorded")
        self.assertIn("Later", self.run_cli("answer", "desk", "q3", "--wait"))
        self.assertIn("another question", self.refused("ask", "desk", "reviewer", "--id", "q1", stdin=b"New"))
        self.assertIn("No question", self.refused("answer", "desk", "q9"))
        self.assertEqual(self.json("wait", "desk")["state"], "idle")

    def test_start_runs_in_the_background_until_something_is_needed(self):
        self.create("team", "--goal", "goal.md")
        self.json("start", "team")
        self.assertEqual(self.json("wait", "team")["state"], "finished")
        self.assertIn("settle", Path("team/driver.log").read_text())

    def test_the_demo_lead_can_wait_without_assigning_its_writer_twice(self):
        self.create("team", "--goal", "goal.md")
        self.json("run", "team", "--once")
        waiting = self.json("run", "team", "--once")
        self.assertEqual(waiting["active"]["writer"]["status"], "issued")
        self.json("steer", "team", "lead", "--id", "update", stdin=b"How is it going?")
        self.assertEqual(self.json("run", "team")["state"], "finished")
        self.assertEqual(self.json("notes", "team", "--id", "update")["state"], "read")
        events = [json.loads(row) for row in self.run_cli("log", "team").splitlines()]
        self.assertEqual([e["choice"] for e in events if e["event"] == "settle" and e["role"] == "lead"],
                         ["assign", "wait", "candidate", "assign", "candidate"])
        self.assertTrue(self.json("verify", "team")["verified"])

    def test_the_command_wakes_a_lead_in_the_background(self):
        """The worker ends only after the lead, in another process, has received the steer."""
        Path("agents.py").write_text(
            "import time\n"
            "from cluster_arc import Adapter as Base, Done\n"
            "class Adapter(Base):\n"
            "    def run(self, turn, say):\n"
            "        heard, prompt = turn.work / 'heard', turn.prompt.decode()\n"
            "        choice, text = None, 'Finished.'\n"
            "        if turn.kind == 'work':\n"
            "            for _ in range(3000):\n"
            "                if heard.exists(): break\n"
            "                time.sleep(0.01)\n"
            "            else: raise RuntimeError('never let go')\n"
            "        elif turn.role == 'arbiter':\n"
            "            choice = 'approve' if 'approve' in turn.choices else 'dispatch'\n"
            "        elif 'Finish now' in prompt:\n"
            "            heard.write_text('yes')\n"
            "            choice = 'wait'\n"
            "        elif 'candidate' in turn.choices: choice = 'candidate'\n"
            "        else: choice, text = 'assign', f'ARC TASK ann {turn.code}\\nWork.'\n"
            "        text = f'ARC {choice.upper()} {turn.code}\\n{text}' if choice else text\n"
            "        return Done(turn.session or 's-' + turn.id[:8], turn.profile, text)\n")
        Path("agents.py").chmod(0o600)
        self.create("team", "--goal", "goal.md", adapter="agents.py")
        self.json("start", "team")
        for _ in range(1000):
            view = self.json("status", "team")
            if view["active"].get("ann", {}).get("status") == "running":
                break
            time.sleep(0.02)
        self.assertEqual(list(view["active"]), ["ann"])
        self.assertIn("lead is not at turn 1", self.refused("steer", "team", "lead", "--turn", "1", stdin=b"x"))
        self.assertIn("moved on", self.refused("steer", "team", "lead", "--expect", digest("old"), stdin=b"x"))
        self.assertIn("cannot begin one", self.refused("steer", "team", "arbiter", stdin=b"x"))
        self.assertEqual(self.json("status", "team")["receipt"], view["receipt"])
        self.json("steer", "team", "lead", "--id", "now", "--expect", view["receipt"], stdin=b"Finish now.")
        self.json("steer", "team", "lead", "--id", "now", stdin=b"Finish now.")
        self.assertEqual(self.json("wait", "team")["state"], "finished")
        self.json("steer", "team", "lead", "--id", "now", stdin=b"Finish now.")
        self.assertIn("another note", self.refused("steer", "team", "lead", "--id", "now", stdin=b"Other."))
        self.assertIn("another note", self.refused("note", "team", "lead", "--id", "now", stdin=b"Finish now."))
        rows = [json.loads(line) for line in self.run_cli("log", "team", "--role", "lead").splitlines()]
        self.assertEqual([row["event"] for row in rows].count("note"), 1)
        self.assertEqual([row["choice"] for row in rows if row["event"] == "settle"], ["assign", "wait", "candidate"])
        self.assertTrue(self.json("verify", "team")["verified"])

    def test_waiting_for_a_job_that_nobody_drives(self):
        self.create("flow")
        with patch.object(cli.time, "sleep"):
            self.assertIn("Nobody drives", self.refused("wait", "flow"))

    def test_resume_brings_a_background_driver_back(self):
        self.create("team", "--goal", "goal.md")
        self.json("pause", "team")
        self.json("start", "team")
        for _ in range(500):
            if not self.json("status", "team")["driver"] and Path("team/driver.log").stat().st_size:
                break
            time.sleep(0.02)
        self.assertEqual(self.json("status", "team")["state"], "paused")
        self.json("resume", "team")
        self.assertEqual(self.json("wait", "team")["state"], "finished")

    def test_the_operator_seat(self):
        self.create("manual", "--goal", "goal.md")
        view = self.json("status", "manual")
        self.assertEqual((view["state"], view["waiting_for"]), ("operator", ["your decision: dispatch"]))
        self.assertIn("nothing to decide", self.refused("approve", "manual", stdin=b"Fine"))
        self.json("dispatch", "manual", stdin=b"Write two lines.")
        view = self.json("run", "manual")
        self.assertEqual(view["waiting_for"], ["your decision: dispatch or approve"])
        self.assertEqual(self.json("approve", "manual", stdin=b"Good enough.")["approval"]["by"], "operator")

    def test_controls_and_notes(self):
        self.create("flow")
        self.json("note", "flow", "editor", stdin=b"Be strict.")
        self.assertEqual(self.json("notes", "flow", "editor")["text"], "Be strict.")
        self.assertEqual(self.run_cli("notes", "flow", "author"), "")
        self.json("clear", "flow", "n1", "Changed my mind")
        self.assertEqual((self.json("notes", "flow")["state"], self.json("notes", "flow")["about"]),
                         ("closed", "by operator"))
        self.assertTrue(self.json("drain", "flow")["paused"])
        changed = plan(FLOW, max_turns=1)
        Path("changed.json").write_text(json.dumps(changed))
        self.json("configure", "flow", "changed.json")
        self.assertFalse(self.json("resume", "flow")["paused"])
        self.assertEqual(self.json("run", "flow")["state"], "spent")
        self.assertIn("already uses", (self.json("pause", "flow"), self.refused("upgrade", "flow"))[1])

    def test_the_plan_in_force_can_be_printed_and_edited(self):
        """After a swap or an effort, the file that the job was created from is out of date."""
        self.create("team", "--goal", "goal.md")
        self.json("run", "team")
        self.json("effort", "team", "writer", "high")
        self.json("pause", "team")
        Path("new.json").write_text('{"model": "other"}')
        self.json("swap", "team", "lead", "new.json")
        self.assertIn("lead waits for the first turn", self.refused("configure", "team", "team.json"))
        text = self.run_cli("configure", "team")
        self.assertGreater(len(text.splitlines()), 10, "it is meant for an editor")
        current = json.loads(text)
        self.assertEqual((current["roles"]["lead"]["profile"], current["worker_efforts"]),
                         ({"model": "other"}, {"writer": "high"}))
        Path("current.json").write_text(json.dumps(current | dict(max_turns=99)))
        self.json("configure", "team", "current.json")
        self.assertEqual(json.loads(self.run_cli("configure", "team"))["max_turns"], 99)
        self.create("desk")
        self.assertIn("Use enroll or swap", self.refused("configure", "desk"))

    def test_effort_changes_one_workers_future_turns(self):
        sample = plan(TEAM, roles__arbiter=None, roles__worker__profile__effort="high",
                      worker_efforts={"writer": "low"})
        Path("levels.json").write_text(json.dumps(sample))
        start = self.create("levels", "--goal", "goal.md")
        change = "effort", "levels", "writer"
        first = self.json(*change, "xhigh", "--expect", start["receipt"])
        self.assertEqual(first["worker_efforts"], {"writer": "xhigh"})
        self.assertIn("moved on", self.refused(*change, "low", "--expect", start["receipt"]))
        self.assertIn("Unknown worker", self.refused("effort", "levels", "stranger", "low"))
        self.refused(*change, "bad level")
        self.assertEqual(self.json("status", "levels")["receipt"], first["receipt"])
        self.json("dispatch", "levels", stdin=b"Write two lines.")
        issued = self.json("run", "levels", "--once")
        self.assertEqual(issued["active"]["writer"]["profile"]["effort"], "xhigh")
        self.assertIn("unfinished", self.refused(*change, "--reset"))
        self.json("run", "levels")
        reset = self.json(*change, "--reset")
        self.assertEqual(reset["worker_efforts"], {})
        self.assertEqual(reset["last"]["writer"]["profile"]["effort"], "xhigh")
        self.json("dispatch", "levels", stdin=b"Finish the poem.")
        again = self.json("run", "levels")
        self.assertEqual(again["last"]["writer"]["profile"]["effort"], "high")
        rows = self.run_cli("log", "levels", "--role", "writer").splitlines()
        self.assertEqual([r["effort"] for r in map(json.loads, rows) if "effort" in r], ["xhigh", None])
        self.assertTrue(self.json("verify", "levels")["verified"])

    def test_recovery_commands(self):
        Path("broken.py").write_text(
            "from cluster_arc import Adapter, Unsent\nclass Adapter(Adapter):\n"
            "    def run(self, turn, say): raise OSError('gone')\n"
            "    def inspect(self, turn): return Unsent({'log': 'empty'})\n")
        Path("broken.py").chmod(0o600)
        self.create("flow", adapter="broken.py")
        self.assertEqual(self.json("run", "flow", code=2)["state"], "held")
        self.assertEqual(self.json("wait", "flow", code=2)["state"], "held")
        self.assertIn("Use retry", self.refused("settle", "flow", "author"))
        self.assertEqual(self.json("retry", "flow", "author", "--check")["evidence"], "unsent")
        self.assertEqual(self.json("retry", "flow", "author")["state"], "ready")
        self.json("run", "flow", code=2)
        self.json("drop", "flow", "author", "Broken adapter")
        self.assertIn("no running attempt", self.refused("interrupt", "flow", "author"))
        self.assertIn("Only a team", self.refused("restore", "flow"))
        self.json("pause", "flow")
        self.json("upgrade", "flow", "--adapter", "demo")
        self.json("resume", "flow")
        self.assertEqual(self.json("run", "flow")["state"], "finished")

    def test_steering_and_stopping_one_turn(self):
        """The agent waits until it is told to stop, and then says that it did."""
        Path("agent.py").write_text(
            "import json, signal, sys, time\n"
            "turn = json.load(sys.stdin)\n"
            "back = dict(id=turn['id'], session=turn['session'] or 's', profile=turn['profile'])\n"
            "def stop(*_): print(json.dumps(back | dict(status='continue')), flush=True); sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "print(json.dumps({'say': 'ready'}), flush=True)\n"
            "if 'Wait' in turn['prompt'] and 'Enough' not in turn['prompt']: time.sleep(60)\n"
            "print(json.dumps(back | dict(text='I read: ' + turn['prompt'].splitlines()[-1 if 'Enough' in turn['prompt'] "
            "else 0])))\n")
        member = {"profiles": {"default": {"command": [sys.executable, str(self.base / "agent.py")]}}}
        Path("live.json").write_text(json.dumps({"kind": "desk", "members": {"reviewer": member}}))
        self.create("live", adapter="command")

        def begun(count):
            for _ in range(1000):
                rows = [json.loads(line) for line in self.run_cli("messages", "live", "--json").splitlines()]
                if sum(row["text"] == "ready" for row in rows) >= count:
                    return
                time.sleep(0.02)
            self.fail("the agent did not begin")

        for key, text in (("one", b"Wait here."), ("two", b"Then this.")):
            self.json("ask", "live", "reviewer", "--id", key, "--no-wait", stdin=text)
        begun(1)
        self.assertEqual(self.json("status", "live")["active"]["reviewer"]["number"], 1)
        self.assertIn("not at turn 2 but at turn 1", self.refused("interrupt", "live", "reviewer", "--turn", "2"))
        self.assertIn("not at turn 7", self.refused("note", "live", "reviewer", "--turn", "7", stdin=b"x"))
        self.assertEqual(self.json("answer", "live", "one", "--json", code=3)["status"], "running")
        for _ in range(2):
            self.json("interrupt", "live", "reviewer", "--turn", "1", "--id", "stop-one")
        self.assertIn("I read: Then this.", self.run_cli("answer", "live", "two", "--wait"))
        self.assertEqual(self.run_cli("answer", "live", "one", code=4), "")
        self.assertIn("interrupted", json.loads(self.error))
        story = self.json("answer", "live", "one", "--json", code=4)
        self.assertEqual((story["status"], story["answer"], [row["ended"] for row in story["attempts"]]),
                         ("interrupted", None, ["cancel"]))
        row = self.json("notes", "live", "--id", "stop-one")
        self.assertEqual((row["state"], row["verified"], row["turn"]), ("interrupted", True, 1))
        # A note and an interrupt together change the course of the turn that runs.
        self.json("ask", "live", "reviewer", "--id", "three", "--no-wait", stdin=b"Wait again.")
        begun(3)
        for _ in range(2):
            self.json("note", "live", "reviewer", "--turn", "3", "--id", "enough", stdin=b"Enough.")
            self.json("interrupt", "live", "reviewer", "--turn", "3", "--id", "stop-three")
        self.assertIn("I read: ", self.run_cli("answer", "live", "three", "--wait"))
        self.assertEqual(self.json("notes", "live", "--id", "enough")["state"], "read")
        events = [json.loads(line)["event"] for line in self.run_cli("log", "live", "--id", "three").splitlines()]
        self.assertEqual(events, ["ask", "start", "note", "interrupt", "continue", "start", "settle"])
        self.assertEqual({json.loads(line)["turn"] for line in self.run_cli(
            "log", "live", "--role", "reviewer", "--turn", "3").splitlines()}, {3})
        self.assertTrue(self.json("verify", "live")["verified"])

    def test_a_decision_can_be_tied_to_what_you_saw(self):
        seen = self.create("flow")["receipt"]
        self.json("note", "flow", "author", stdin=b"Someone else was faster.")
        for command in (["pause", "flow"], ["note", "flow", "editor"], ["resume", "flow"]):
            self.assertIn("moved on", self.refused(*command, "--expect", seen, stdin=b"x"))
        now = self.json("status", "flow")["receipt"]
        self.assertTrue(self.json("pause", "flow", "--expect", now)["paused"])

    def test_desk_membership(self):
        self.create("desk")
        Path("member.json").write_text(json.dumps(
            {"session": "native-1", "profiles": {"default": {"model": "x"}}}))
        self.json("enroll", "desk", "second", "member.json")
        self.assertEqual(self.json("status", "desk")["members"], {"reviewer": ["careful", "default"]})
        self.assertIn("cannot confirm", self.refused("admit", "desk", "second"))
        self.json("retire", "desk", "second", "Not needed")
        self.assertIn("own returns", self.refused("receive", "desk", "member.json"))
        self.create("flow")
        for command in (["enroll", "flow", "x", "member.json"], ["retire", "flow", "x", "y"]):
            self.assertIn("This kind of job has no", self.refused(*command))
        self.assertIn("brings no conversation", self.refused("admit", "flow", "author"))

    def test_refusals_are_short_and_have_exit_codes(self):
        self.assertIn("no job", self.refused("status", self.base))
        self.assertIn("Missing", self.refused("status", "nowhere"))
        self.assertIn("Missing", self.refused("messages", "nowhere"))
        self.assertIn("not empty", (self.create("flow"), self.refused(
            "create", "flow", "--plan", "flow.json", "--adapter", "demo"))[1])
        self.assertIn("Invalid record", self.refused("create", "x", "--plan", "none.json", "--adapter", "demo"))
        self.assertEqual(self.refused("ask", "flow", "author", stdin=b"Early?"),
                         "This member cannot be asked now")
        with open("flow/driver.lock", "wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertIn("driver.lock", self.refused("run", "flow", code=3))
        Path("junk").mkdir(mode=0o700)
        (Path("junk") / "journal.sqlite").write_bytes(b"not a database, but long enough to look at")
        (Path("junk") / "journal.sqlite").chmod(0o600)
        rows = [json.loads(line) for line in self.run_cli("jobs", ".").splitlines()]
        self.assertEqual([row["state"] for row in rows], ["ready", "unreadable"])

    def test_system_errors_are_refusals_too(self):
        self.create("flow")
        with patch.object(cli, "Job", side_effect=OSError(28, "ignored")):
            self.assertIn("No space left", self.refused("status", "flow"))
        with patch.object(cli, "Job", side_effect=KeyboardInterrupt):
            self.run_cli("status", "flow", code=130)

    def test_usage_errors(self):
        for args in ([], ["unknown"], ["ask", "x"], ["example", "party"], ["log", "x", "-n", "y"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as failure:
                cli.main(args)
            self.assertEqual(failure.exception.code, 2)


class Installed(unittest.TestCase):
    def shell(self, *args, **options):
        environment = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(args, env=environment, capture_output=True, text=True, timeout=120, **options)

    def test_the_help_lists_every_command(self):
        text = self.shell(sys.executable, "-W", "error", "-m", "cluster_arc", "--help").stdout
        for verb in cli.parser()._subparsers._group_actions[0].choices:
            self.assertRegex(text, rf"(?m)(^|\s){verb}\b", verb)

    def test_a_closed_pipe_is_not_an_error_message(self):
        with tempfile.TemporaryDirectory() as folder:
            run = f"{sys.executable} -m cluster_arc"
            script = (f"cd {folder} && {run} example flow > p.json && {run} create j --plan p.json --adapter "
                      f"demo > /dev/null && {run} run j > /dev/null 2>&1 && {run} messages j | head -n 1")
            found = self.shell("bash", "-c", script)
        self.assertEqual((found.stderr, len(found.stdout.splitlines())), ("", 1))


if __name__ == "__main__":
    unittest.main()
