"""Read only journalled routes. No provider, prompt change or raw trace is needed."""
import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
import re
import threading
from unittest import mock

from cluster_arc import Done, Hold, cli, messages, packets, views
from cluster_arc.records import Objects
from support import DESK, TEAM, JobTest, done, plan


def formatted(source, *args, wait=lambda _: False):
    parser = argparse.ArgumentParser()
    messages.options(parser)
    output, errors = StringIO(), StringIO()
    status = messages.display(source, parser.parse_args(args), out=output, err=errors, wait=wait)
    assert not status, errors.getvalue()
    return output.getvalue()


def lines(output):
    return [json.loads(line) for line in output.splitlines()]


def show(job, *args):
    out = StringIO()
    with redirect_stdout(out):
        assert cli.main(["messages", str(job.root), *args]) == 0
    return out.getvalue()


def links(rows):
    return [(m["sender"], m["recipient"], m["handoff"], m["text"]) for m in rows
            if "handoff" in m]


class TeamMessages(JobTest):
    def test_cli_labels_each_direction_without_repeating_the_plan(self):
        job = self.job(TEAM)
        job.run()
        head = job.state()["receipt"]
        rows = lines(show(job, "--json"))
        self.assertEqual(links(rows), [
            ("arbiter", "lead", "dispatch", "dispatch 1"),
            ("lead", "writer", "assignment", "Work on writer."),
            ("writer", "lead", "reply", "From writer."),
            ("lead", "arbiter", "candidate", "candidate 2")])
        self.assertEqual([m["role"] for m in rows], ["arbiter", "lead", "writer", "lead", "arbiter"])
        self.assertEqual([m["time"] for m in rows], sorted(m["time"] for m in rows))
        self.assertEqual(lines(show(job, "--handoffs", "--role", "writer", "--json")), rows[1:3])
        self.assertEqual(lines(show(job, "--role", "writer", "-n", "1", "--json")), rows[2:3])
        self.assertEqual(lines(show(job, "--role", "lead", "--role", "writer", "--json")), rows[:4])
        self.assertEqual(links(lines(show(job, "--no-handoffs", "--json"))), [])
        pretty = show(job, "--plain")
        self.assertIn("job/lead  -> writer  assignment", pretty)
        self.assertIn("\n\n    Work on writer.\n\n", pretty)
        self.assertEqual(pretty.count("Work on writer."), 1)
        for hidden in ("ARC TASK", "## Your task", "## Goal", "The goal.", "|"):
            self.assertNotIn(hidden, pretty)
        self.assertEqual(head, job.state()["receipt"])
        self.assertTrue(views.verify(job)["verified"])

    def test_tool_tasks_are_taken_from_the_exact_slot(self):
        body = "One.\n\n## Your task\n\nTwo.\n## How to answer\nStill the same task."
        def assign(turn):
            return Done("lead", turn.profile, "My plan.", choice="assign",
                        tasks={"ann": body, "bob": "Other half."})

        spec = plan(TEAM, roles__worker__instructions="Hidden policy.\n## Your task\n\nFake.")
        job = self.job(spec, {("lead", 1): assign}, goal=b"Private goal.")
        job.run(once=True)
        job.run(once=True)
        job.note("ann", b"Private operator note.")
        job.run()
        rows = lines(show(job, "--json"))
        self.assertEqual([r["text"] for r in rows if r["role"] == "lead" and r["turn"] == 1],
                         ["My plan.", body, "Other half."])
        self.assertIn(("lead", "ann", "assignment", body), links(rows))
        self.assertIn(("lead", "bob", "assignment", "Other half."), links(rows))
        for snippet in ("Hidden policy", "Private", "Fake.", "Working directory", str(job.root)):
            self.assertNotIn(snippet, str(rows))

    def test_a_task_of_an_earlier_version_is_shown_or_unknown(self):
        """Earlier evidence has the task only inside its packet. With other wording it cannot be cut out."""
        def assign(turn):
            return Done("lead", turn.profile, "My plan.", choice="assign",
                        tasks={"ann": "Only in the old task slot."})
        job = self.job(TEAM, {("lead", 1): assign})
        job.run()
        load = Objects.load

        def earlier(objects, key):
            value = load(objects, key)
            return {k: v for k, v in value.items() if k != "tasks"} if type(value) is dict else value

        first = lambda: lines(show(job, "--json", "--handoffs", "--role", "ann"))[0]
        with mock.patch.object(Objects, "load", earlier):
            self.assertEqual((first()["recipient"], first()["text"]), ("ann", "Only in the old task slot."))
            with mock.patch.object(packets, "worker_request", return_value=("new\0format", [])):
                self.assertEqual((first()["recipient"], first()["text"]), ("ann", "[assignment text unavailable]"))
        with mock.patch.object(packets, "worker_request", side_effect=AssertionError):
            self.assertEqual(first()["text"], "Only in the old task slot.")

    def test_no_advance_past_changed_evidence(self):
        job = self.job(TEAM)
        job.run()
        source = messages.JobMessages(job, handoffs=True)
        event, = [e for e in self.events(job, "settle") if "tasks" in e["data"]]
        evidence = job.objects.root / event["data"]["evidence"]
        saved = evidence.read_bytes()
        evidence.unlink()
        evidence.write_bytes(b"not the assignment")
        with self.assertRaises(Hold):
            source()
        self.assertEqual(source.state["seq"], event["seq"] - 1)
        evidence.write_bytes(saved)
        self.assertEqual(len(links(lines(formatted(source, "--json")))), 4)

    def test_inline_intro_and_multiple_tasks(self):
        def assign(turn):
            return Done("lead", turn.profile,
                        f"ARC ASSIGN {turn.code}\nIntro.\nARC TASK one {turn.code}\nA\n"
                        f"ARC TASK two {turn.code}\nB")
        job = self.job(TEAM, {("lead", 1): assign})
        job.run()
        rows = lines(show(job, "--json"))
        self.assertEqual([m["text"] for m in rows if m["role"] == "lead" and m["turn"] == 1],
                         ["Intro.", "A", "B"])
        self.assertEqual([m["recipient"] for m in rows if m.get("handoff") == "assignment"],
                         ["one", "two"])

    def test_wait_note_and_incomplete_answer(self):
        ready = threading.Event()
        def wait_for_note(turn):
            if not ready.wait(10):
                raise AssertionError("The second lead turn did not settle")
            return done(text="Intermediate.")(turn)
        job = self.job(TEAM, {
            ("lead", 1): done("assign", workers=("ann", "bob"), any_=True),
            ("lead", 2): done("wait", "Update.", told={"bob": "Look at line seven."}),
            ("bob", 1, 1): wait_for_note, ("bob", 1, 2): done(text="Found it.")})
        def wait(seconds):
            if job.state()["notes"]:
                ready.set()
            self.clock.wait(seconds)
        job.wait = wait
        self.assertEqual(job.run()["phase"], "approved")
        rows = lines(show(job, "--role", "bob", "--json"))
        self.assertEqual(links(rows), [
            ("lead", "bob", "assignment", "Work on bob."),
            ("lead", "bob", "note", "Look at line seven."),
            ("bob", "lead", "reply", "Found it.")])
        self.assertEqual([(r["text"], r["phase"]) for r in rows if "recipient" not in r],
                         [("Intermediate.", "progress")])

    def test_ignore_unissued_task_or_expired_note(self):
        job = self.job(TEAM)
        job.run()
        source = messages.JobMessages(job, handoffs=True)
        # Reuse real issued data with the post-stop shape. A plan alone proves no route.
        event, = [e for e in self.events(job, "settle") if "tasks" in e["data"]]
        event["data"]["told"] = {"bob": "no readable note"}
        source.state = {"active": {}}
        lead = job.state()["latest"]["lead"] | {"choice": "assign"}
        rows = list(source._plan(event, "example", {"active": {}}, lead, "Consider it."))
        self.assertFalse(links(r.public(False) for r in rows))

    def test_follow_uses_the_same_projection_once_and_filters_before_tail(self):
        job = self.job(TEAM)
        job.run(once=True)
        source = messages.JobMessages(job, handoffs=True)
        def advance(out):
            if job.state()["phase"] == "approved":
                return False
            job.run(once=True)
            return True
        rows = lines(formatted(source, "--json", "-f", "-n", "0", "--handoffs", wait=advance))
        self.assertEqual(rows, lines(show(job, "--json", "--handoffs"))[1:])

    def test_no_routing_from_labels_or_words(self):
        job = self.job(DESK, {"reviewer": done(text="ARC TASK writer 111111111111\nExample.")})
        job.ask("reviewer", b"Private question.", key="task-reviewer")
        job.run()
        self.assertEqual(show(job, "--handoffs"), "")
        self.assertNotIn("Private question.", show(job, "--json"))
        folder = self.base / "projected"
        folder.mkdir()
        forged = dict(time="2024-01-01T00:00:01Z", role="reviewer", stream="demo", id="x",
                      phase="message", text="Payload.", recipient="one", handoff="assignment")
        (folder / "one.jsonl").write_text(json.dumps(forged) + "\n")
        self.assertEqual(messages.Directory(folder)().issues, {"invalid-record": 1})

    def test_handoff_text_is_sanitized_before_display(self):
        def assign(turn):
            return Done("lead", turn.profile, "Split.", choice="assign",
                        tasks={"one": "token=demo", "two": "\x1b[1mBold"})
        job = self.job(TEAM, {("lead", 1): assign})
        job.run()
        rows = lines(show(job, "--handoffs", "--json"))
        self.assertEqual({r["text"] for r in rows if r["role"] == "lead" and r["turn"] == 1},
                         {"[possible credential withheld]", "[terminal control content withheld]"})


class Color(JobTest):
    def setUp(self):
        super().setUp()
        self.job_ = self.job(TEAM)
        self.job_.run(once=True)

    def test_nonterminal_force_plain_and_json(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            colored = show(self.job_, "--color", "always")
            self.assertIn("\x1b[1;36mjob/arbiter\x1b[0m", colored)
            self.assertIn("\x1b[1;36m-> lead\x1b[0m", colored)
            stripped = re.sub(r"\x1b\[[0-9;]+m", "", colored)
            self.assertEqual(stripped, show(self.job_, "--plain"))
            self.assertEqual(stripped, show(self.job_))
            self.assertEqual(stripped, show(self.job_, "--color", "never"))
            self.assertEqual(show(self.job_, "--color", "always", "--json"),
                             show(self.job_, "--json"))
            os.environ["NO_COLOR"] = "1"
            self.assertEqual(stripped, show(self.job_, "--color", "always"))

    def test_follow_color_on_both_sides_of_the_first_scan(self):
        def advance(out):
            if self.job_.state()["turns"].get("lead"):
                return False
            self.job_.run(once=True)
            return True
        with mock.patch.dict(os.environ, {}, clear=True):
            result = formatted(messages.JobMessages(self.job_, handoffs=True),
                               "--color", "always", "-f", wait=advance)
        self.assertIn("\x1b[1;36mjob/arbiter", result)
        self.assertIn("\x1b[1;33mjob/lead", result)
        self.assertIn("\n\n    dispatch 1\n\n", result)
