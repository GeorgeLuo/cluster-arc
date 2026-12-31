"""Replacement keeps the seat, never the old handle. All agents here are local scripts."""
import sys
from unittest.mock import patch

from cluster_arc import Continue, Done, Hold, Job, Pending, Refused, Unsent, views
from cluster_arc.records import exclusive, sha
from support import DESK, FLOW, TEAM, JobTest, done, plan

TARGET = {"provider": "other", "model": "artist", "effort": "high", "options": {"cache": False}}
HEADER = b"Resume from your predecessor's session log"
OLD = b"From reviewer."


class Seats(JobTest):
    def test_independent_named_worker_swaps_between_operator_rounds(self):
        sample = plan(TEAM, roles__arbiter=None, worker_efforts={"writer": "low", "tester": "high"},
                      roles__worker__backup={"model": "spare"})
        two = done("assign", workers=("writer", "tester"))
        job = self.job(sample, {("lead", 1): two, ("lead", 3): two, ("lead", 5): two,
                               "tester": done("return", "Independent evidence.")})
        job.decide("dispatch", b"First round.")
        job.run()
        job.pause()
        old = job.state()
        prior = self.events(job)
        job.swap("writer", TARGET, resume=True)
        job = self.reopen(job)
        pending = job.state()
        self.assertEqual(self.events(job)[:-1], prior)
        for key in ("latest", "seen", "usage", "notes", "reports", "snapshot", "stops", "turns"):
            self.assertEqual(pending[key], old[key])
        self.assertEqual(pending["sessions"], {r: v for r, v in old["sessions"].items() if r != "writer"})
        self.assertEqual(job.rules.worker_profile(pending, "writer"), TARGET)
        self.assertNotIn("backup", job.rules.role(pending, "writer"))
        self.assertIn("backup", job.rules.role(pending, "tester"))
        self.assertEqual(pending["plan"]["worker_efforts"], {"tester": "high"})
        self.assertEqual(views.status(job)["replacements"]["writer"]["profile"], TARGET)
        for change in (lambda: job.swap("writer", TARGET), lambda: job.effort("writer", "low"),
                       lambda: job.configure(sample)):
            with self.assertRaises(Hold):
                change()
        self.assertEqual(len(self.agents.of("writer")), 1)
        job.resume()
        job.decide("dispatch", b"Second round.")
        job.run()
        job.effort("writer", "medium")
        job.decide("dispatch", b"Third round.")
        job.run()
        first, second, third = self.agents.of("writer")
        self.assertEqual(first.profile["effort"], "low")
        self.assertIsNone(second.session)
        self.assertIsNone(second.position)
        self.assertEqual(second.profile, TARGET)
        self.assertIn(HEADER, second.prompt)
        self.assertIn(b'"text":"Work on writer."', second.prompt)
        self.assertIn(b'"text":"From writer."', second.prompt)
        self.assertNotIn(b"Independent evidence.", second.prompt)
        self.assertIn(b"Second round.", second.prompt)
        self.assertNotIn(b"First round.", second.prompt)
        self.assertNotIn(HEADER, third.prompt)
        self.assertEqual(third.profile, TARGET | dict(effort="medium"))
        self.assertNotEqual(sha(third.session.encode()), old["sessions"]["writer"]["id"])
        for role in ("lead", "tester"):
            for turn in self.agents.of(role)[1:]:
                self.assertEqual(sha(turn.session.encode()), old["sessions"][role]["id"])
                self.assertNotIn(HEADER, turn.prompt)
        job.effort("writer", None)
        self.assertEqual(job.rules.worker_profile(job.state(), "writer"), TARGET)
        self.assertTrue(views.verify(self.reopen(job))["verified"])

    def test_swapping_a_controller_keeps_instructions_and_unread_work(self):
        job = self.job(plan(TEAM, roles__arbiter=None))
        job.decide("dispatch", b"Work here.")
        job.run(once=True)
        job.run(once=True)
        self.assertEqual(job.pause()["unread"], ["writer"])
        job.swap("lead", TARGET)
        self.assertEqual(job.state()["unread"], ["writer"])
        job.resume()
        self.assertEqual(job.run()["phase"], "review")
        turn = self.agents.of("lead")[-1]
        self.assertIsNone(turn.session)
        self.assertIn(b"From writer.", turn.prompt)
        self.assertIn(TEAM["roles"]["lead"]["instructions"].encode(), turn.prompt)
        self.assertNotIn(HEADER, turn.prompt)
        self.assertEqual(turn.profile, TARGET)

    def test_unread_result_cannot_restore_a_replaced_worker(self):
        job = self.job(TEAM)
        for _ in range(3):
            job.run(once=True)
        job.pause()
        job.swap("writer", TARGET)
        with self.assertRaises(Hold):
            job.retry("writer", confirmed="Operator request")
        job.resume()
        approved = job.run()["approval"]
        job.ask("writer", b"How did it go?")
        job.run()
        self.assertIsNone(self.agents.of("writer")[-1].session)
        self.assertEqual(self.agents.of("writer")[-1].profile, TARGET)
        self.assertEqual(job.state()["approval"], approved)
        views.verify(job)

    def test_flow_chronology_repeated_replacement_and_fresh_step_guard(self):
        job = self.job(FLOW, {("author", 1): done("ok", "Outline."), ("author", 2): done("ok", "Draft.")})
        job.run()
        job.pause()
        with self.assertRaises(Hold):
            job.swap("editor", TARGET)
        for i in (1, 2):
            job.swap("author", TARGET, resume=True, include_inputs=True)
            job.resume()
            job.ask("author", b"What remains?")
            job.run()
            job.pause()
        first, second = self.agents.of("author")[-2:]
        self.assertLess(first.prompt.index(b"Outline."), first.prompt.index(b"Draft."))
        self.assertIn(FLOW["steps"]["draft"]["task"].encode(), first.prompt)
        self.assertNotIn(b"Outline.", second.prompt)
        self.assertIn(b"From author.", second.prompt)
        self.assertIsNone(second.session)
        views.verify(job)


class Handoff(JobTest):
    def seat(self, table=None, name="job"):
        job = self.job(DESK, table, name=name)
        job.ask("reviewer", b"Earlier instruction.", key="prior")
        job.run()
        return job

    def ready(self, table=None, name="job"):
        job = self.seat(table, name)
        job.pause()
        job.swap("reviewer", TARGET, resume=True, include_inputs=True)
        job.resume()
        job.ask("reviewer", b"Next question.", key="next")
        job.ask("reviewer", b"Final question.", key="final")
        return job

    def test_unsent_then_continuation_then_second_question(self):
        job = self.ready({("reviewer", 2, 1): Unsent({"verified": "empty"}),
                          ("reviewer", 2, 2): lambda t: Continue("new", t.profile, position={"end": 7})})
        self.agents.empty = [[dict(name="period", remaining=0, reset=int(self.clock()) + 60)]]
        job.run(once=True)
        self.assertEqual(len(self.agents.calls), 1)
        self.assertIn("reviewer", job.state()["replacements"])
        self.clock.ahead += 120
        job = self.reopen(job)
        job.run()
        _, unsent, sent, continued, final = self.agents.calls
        self.assertEqual(unsent.prompt, sent.prompt)
        self.assertEqual(sent.prompt.count(HEADER), 1)
        self.assertIn(b"Earlier instruction.", sent.prompt)
        self.assertIn(OLD, sent.prompt)
        self.assertTrue(sent.prompt.endswith(b"Next question."))
        self.assertEqual(continued.position, {"end": 7})
        self.assertEqual(continued.session, "new")
        self.assertNotIn(HEADER, continued.prompt)
        self.assertEqual(final.prompt, b"Final question.")
        self.assertEqual(final.session, "new")
        self.assertEqual(job.answer("prior"), OLD.decode())
        self.assertEqual(job.ask("reviewer", b"Next question.", key="next")[0], "next")
        self.assertFalse(job.state()["active"])
        self.assertTrue(views.verify(job)["verified"])

    def test_retry_with_and_without_a_received_prompt(self):
        for received in (None, "new"):
            with self.subTest(received=received):
                refusal = Refused("offline", proof={"reason": "known"}, session=received)
                job = self.ready({("reviewer", 2, 1): refusal}, name=str(received))
                job.run()
                self.assertEqual(job.state()["active"]["reviewer"]["status"], "held")
                first = self.agents.calls[-1]
                self.assertIn(OLD, first.prompt)
                job = self.reopen(job)
                job.retry("reviewer", check=True)
                job.retry("reviewer")
                job.run()
                retry, last = self.agents.calls[-2:]
                self.assertEqual(retry.session, received)
                if received:
                    self.assertNotIn(HEADER, retry.prompt)
                    self.assertNotIn(b"Next question.", retry.prompt)
                else:
                    self.assertEqual(retry.prompt, first.prompt)
                self.assertNotIn(HEADER, last.prompt)
                views.verify(job)

    def test_no_old_or_wrong_session_no_unverified_profile(self):
        for failure in ("reuse", "profile"):
            job = self.ready(name=failure)
            old = job.objects.read(self.events(job, "swap")[0]["data"]["session"]).decode()
            self.agents.table["reviewer"] = (Done(old, TARGET, "Impossible") if failure == "reuse" else
                                             Done("new", TARGET | {"model": "wrong"}, "Wrong"))
            job.run()
            self.assertEqual(job.state()["active"]["reviewer"]["status"], "held")
            self.assertNotIn("reviewer", job.state()["sessions"])
            self.assertEqual(job.state()["asks"]["final"]["status"], "queued")
            self.assertIn("reviewer", job.state()["replacements"])
            views.verify(job)

    def test_reject_without_changing_the_journal(self):
        job = self.seat()
        with self.assertRaises(Hold):
            job.swap("reviewer", TARGET)
        paused = job.pause()
        with exclusive(job.root / "driver.lock"), self.assertRaises(Pending):
            job.swap("reviewer", TARGET)
        for profile in (None, {}, {"effort": "high"}, {"model": ""}, TARGET | {"session": "old"},
                        TARGET | {"effort": []}, TARGET | {"provider": 1}, TARGET | {"huge": "a" * 17000}):
            with self.assertRaises(Hold):
                job.swap("reviewer", profile)
        with self.assertRaises(Hold):
            job.swap("reviewer", TARGET, resume=1)
        with self.assertRaises(Hold):
            job.swap("nobody", TARGET)
        with patch.object(self.agents, "check_profile", side_effect=Hold("Unsupported target")):
            with self.assertRaisesRegex(Hold, "Unsupported target"):
                job.swap("reviewer", TARGET)
        self.assertEqual(job.state(), paused)
        job.ask("reviewer", b"Waiting.")
        with self.assertRaises(Hold):
            job.swap("reviewer", TARGET)
        with self.assertRaises(Hold):
            Job(job.root, adapter=self.agents, expect=paused["receipt"]).swap("reviewer", TARGET)

    def test_failed_commit_leaves_original_custody_and_no_send(self):
        job = self.seat()
        before = job.pause()
        with patch.object(job, "record", side_effect=OSError("disk full")), self.assertRaises(OSError):
            job.swap("reviewer", TARGET, resume=True, include_inputs=True)
        self.assertEqual(self.reopen(job).state(), before)
        self.assertEqual(len(self.agents.calls), 1)
        views.verify(job)

    def test_fail_closed_for_imported_session_and_bad_export(self):
        job = self.job(plan(DESK, members__reviewer__session="earlier"))
        self.agents.adopt = lambda *_: {"end": 1}
        job.admit("reviewer")
        paused = job.pause()
        good = dict(session="earlier", position={"end": 1}, messages=[
            dict(speaker="user", kind="input", text="Prior request"), dict(speaker="agent", kind="answer", text="First result.")])
        for export in (None, good | dict(session="elsewhere"), good | dict(position={"end": True}),
                       good | dict(messages=[]), good | dict(messages=None),
                       good | dict(messages=good["messages"][::-1]),
                       good | dict(messages=[*good["messages"], dict(speaker="agent", kind="answer",
                                                                    text="access_token=example")]),
                       good | dict(messages=[dict(speaker=[], kind="answer", text="reply")]),
                       good | dict(messages=[dict(speaker="tool", kind="answer", text="reply")]),
                       good | dict(messages=[dict(speaker="agent", kind="answer", text="access_token=example")])):
            self.agents.session_log = lambda *_: export
            with self.assertRaises(Hold):
                job.swap("reviewer", TARGET, resume=True, include_inputs=True)
            self.assertEqual(job.state(), paused)
        self.agents.session_log = lambda *_: good
        job.swap("reviewer", TARGET, resume=True, include_inputs=True)
        good["messages"].clear()
        job.resume()
        job.ask("reviewer", b"Current")
        job.run()
        first = self.agents.calls[0]
        self.assertIsNone(first.session)
        self.assertIsNone(first.position)
        self.assertLess(first.prompt.index(b"Prior request"), first.prompt.index(b"First result."))
        self.assertTrue(first.prompt.endswith(b"Current"))
        views.verify(job)

    def test_missing_or_unavailable_log_never_starts_without_it(self):
        job = self.seat({"reviewer": done(text="A" * 20000)})
        paused = job.pause()
        with self.assertRaisesRegex(Hold, "long session log"):
            job.swap("reviewer", TARGET, resume=True, include_inputs=True)
        self.assertEqual(job.state(), paused)
        self.agents.history_path = lambda *args: "/read-only/previous.jsonl"
        after = job.swap("reviewer", TARGET, resume=True, include_inputs=True)
        key = after["replacements"]["reviewer"]["sha256"]
        job.resume()
        job.ask("reviewer", b"Next question.")
        self.agents.history_path = lambda *args: "/elsewhere/log"
        with self.assertRaisesRegex(Hold, "original location"):
            job.run()
        self.agents.history_path = lambda *args: "/read-only/previous.jsonl"
        path = job.objects.root / key
        raw = path.read_bytes()
        path.unlink()
        path.write_bytes(raw + b"!")
        with self.assertRaises(Hold):
            self.reopen(job).run()
        with self.assertRaises(Hold):
            views.verify(job)
        self.assertEqual(len(self.agents.calls), 1)
        self.assertEqual(len(self.events(job, "start")), 1)
        path.unlink()
        self.assertEqual(job.objects.save(raw), key)
        self.reopen(job).run()
        turn = self.agents.calls[-1]
        self.assertEqual(turn.history["location"], "/read-only/previous.jsonl")
        self.assertIn(b"/read-only/previous.jsonl", turn.prompt)
        self.assertNotIn(str(path).encode(), turn.prompt)
        path.unlink()
        with self.assertRaises(Hold):
            views.verify(job)

    def test_local_program_reads_both_ends_of_long_log_through_first_prompt_only(self):
        tool = self.base / "client.py"
        tool.write_text("""
import hashlib, json, pathlib, sys
request = json.load(sys.stdin)
prompt, session, n = request["prompt"], request["session"], request["number"]
if n <= 2:
    assert "history" not in request
    session = "first"
    result = str(n) + "x" * 32000
elif n == 3:
    assert session is None and not request["position"]
    assert len(prompt) < 1024 and prompt.endswith("Continue.")
    log = request["history"]
    path = pathlib.Path(log["location"])
    assert str(path) in prompt and path.is_absolute() and not path.stat().st_mode & 0o222
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == log["sha256"] and log["sha256"] in prompt
    assert [json.loads(line)["text"] for line in raw.splitlines() if json.loads(line)["speaker"] == "agent"] == ["1" + 32000*"x", "2" + 32000*"x"]
    session, result = "second", "Read the complete log."
else:
    assert session == "second" and prompt == "Then?" and "history" not in request
    result = "Kept going."
print(json.dumps(dict(id=request["id"], session=session, text=result, profile=request["profile"])))
""")
        command = [sys.executable, "-BS", str(tool)]
        old = {"model": "first", "command": command}
        sample = plan(DESK, members__reviewer__profiles__default=old)
        job = Job.create(self.base / "local", sample, adapter="command")
        job.ask("reviewer", b"First.")
        job.ask("reviewer", b"Second.")
        job.run()
        job.pause()
        job.swap("reviewer", TARGET | dict(command=command), resume=True, include_inputs=True)
        job = Job(job.root)
        job.resume()
        first, _ = job.ask("reviewer", b"Continue.")
        second, _ = job.ask("reviewer", b"Then?")
        job.run()
        self.assertEqual(job.answer(first), "Read the complete log.")
        self.assertEqual(job.answer(second), "Kept going.")
        self.assertTrue(views.verify(job)["verified"])


class Conversation(JobTest):
    def test_context_controls_meaning_across_turns_and_other_seats_stay_private(self):
        sample = plan(DESK, members__peer={"profiles": {"default": {"model": "different"}}})
        job = self.job(sample, {("reviewer", 1): done(text="B."), ("reviewer", 2): done(text="Yes."),
                                "peer": done(text="Unrelated reply.")})
        scripted = self.agents.run

        def working(turn, say):
            if turn.role == "reviewer":
                say("Checking row " + str(turn.number))
                say("Checked row " + str(turn.number))
            else:
                say("Unrelated progress.")
            return scripted(turn, say)

        with patch.object(self.agents, "run", working):
            job.ask("reviewer", b"Use alphabetical labels. Which label means skip?")
            job.ask("peer", b"Unrelated instruction.")
            job.ask("reviewer", b"Do we omit B on the final pass?")
            job.run()
        paused = job.pause()
        with self.assertRaisesRegex(Hold, "include-inputs"):
            job.swap("reviewer", TARGET, resume=True)
        with self.assertRaises(Hold):
            job.swap("reviewer", TARGET, include_inputs=True)
        self.assertEqual(job.state(), paused)
        job.swap("reviewer", TARGET, resume=True, include_inputs=True)
        status = views.status(job)["replacements"]["reviewer"]
        self.assertTrue(status["include_inputs"] and status["partial"])
        job.resume()
        job.ask("reviewer", b"Now apply that rule.")
        job.run()
        prompt = self.agents.of("reviewer")[-1].prompt
        self.assertIn(b"partial projection", prompt)
        self.assertNotIn(b"Unrelated", prompt)
        cursor = -1
        for part in (b"alphabetical", b"Checking row 1", b"Checked row 1", b'"B."',
                     b"omit B", b"Checking row 2", b"Checked row 2", b'"Yes."',
                     b"Current assignment", b"Now apply that rule."):
            cursor = prompt.index(part, cursor + 1)
        self.assertEqual(views.log(job, role="reviewer")[-4]["event"], "swap")
        views.verify(job)

    def test_broken_progress_fails_before_commit_and_later_append_is_irrelevant(self):
        job = self.job(DESK)
        answer = done(text="Blue.")
        with patch.object(self.agents, "run", lambda t, say: (say("Reading."), answer(t))[1]):
            job.ask("reviewer", b"Which color?")
            job.run()
        paused = job.pause()
        spool = job.root / "messages" / "reviewer.jsonl"
        original = spool.read_bytes()
        spool.write_bytes(original.replace(b"Reading.", b"Changed."))
        with self.assertRaisesRegex(Hold, "progress changed"):
            job.swap("reviewer", TARGET, resume=True, include_inputs=True)
        self.assertEqual(job.state(), paused)
        spool.write_bytes(original + original.replace(b"Reading.", b"Foreign."))
        job.swap("reviewer", TARGET, resume=True, include_inputs=True)
        spool.write_bytes(b"Changed after swap.")
        job.resume()
        job.ask("reviewer", b"Repeat.")
        self.reopen(job).run()
        prompt = self.agents.of("reviewer")[-1].prompt
        self.assertIn(b"Reading.", prompt)
        self.assertNotIn(b"Foreign.", prompt)
        views.verify(job)

    def test_controller_starts_from_its_dispatch_and_its_submitted_work(self):
        def assign(turn):
            return Done("original", turn.profile, "I chose a writer.", choice="assign",
                        tasks={"writer": "Apply the revised rule."})

        job = self.job(TEAM, {("lead", 1): assign, "writer": done("return", "Rule applied.")})
        job.run()
        job.ask("lead", b"Private follow-up.")
        job.run()
        job.pause()
        job.swap("lead", TARGET, resume=True)
        job.resume()
        job.ask("lead", b"Reread your decision.")
        job.run()
        prompt = self.agents.of("lead")[-1].prompt
        self.assertIn(b"dispatch 1", prompt)
        self.assertIn(b"Apply the revised rule.", prompt)
        self.assertIn(b"Rule applied.", prompt)
        self.assertIn(b"Private operator input withheld.", prompt)
        self.assertNotIn(b"Private follow-up.", prompt)
        self.assertNotIn(b"Working directory", prompt)
        self.assertNotIn(b"ARC TASK", prompt)
        views.verify(job)

    def test_staged_answers_and_acknowledged_steering_stay_with_their_turn(self):
        job = self.job(DESK, {("reviewer", 1, 1): done(text="Provisional choice."),
                              ("reviewer", 1, 2): done(text="Revised choice.")})
        job.ask("reviewer", b"Select one.")
        job.note("reviewer", b"Exclude red.")
        job.run()
        job.pause()
        job.swap("reviewer", TARGET, resume=True, include_inputs=True)
        job.resume()
        job.ask("reviewer", b"What's next?")
        job.run()
        prompt = self.agents.calls[-1].prompt
        self.assertLess(prompt.index(b"Provisional choice."), prompt.index(b"Exclude red."))
        self.assertLess(prompt.index(b"Exclude red."), prompt.index(b"Revised choice."))
        self.assertEqual(prompt.count(b"Select one."), 1)
        views.verify(job)
