"""Notes and interrupts reach exactly the turn they were meant for, once, and say what became of them."""
import json
import threading
import time
import unittest

from cluster_arc import Continue, Hold, Interrupted, Limited, Pending, Refused, Running, Unsent, views
from cluster_arc.messages import JobMessages
from cluster_arc.records import digest
from support import DESK, FLOW, TEAM, JobTest, done, plan, routine
from test_turns import Machine


class Controls(JobTest):
    def start(self, sample, table=None, **options):
        """A job whose agents stop when they are told to, and keep their conversation."""
        self.running = self.job(sample, table, **options)
        self.signals = []
        self.agents.interrupt = lambda turn, force: self.signals.append((turn.role, turn.number, turn.attempt))
        return self.running

    def at(self, role, number, attempt, *steps, then=routine):
        """Do something while one attempt runs."""
        self.agents.table[(role, number, attempt)] = lambda turn: ([step() for step in steps], then(turn))[1]

    @staticmethod
    def stopped(turn):
        return Continue(turn.session or f"{turn.role}-{turn.id[:8]}", turn.profile, position={"at": turn.number})

    def shown(self, key):
        row, = views.notes(self.running, key=key)
        return row


class Notes(Controls):
    def test_a_repeated_note_is_written_once(self):
        job = self.start(FLOW)
        self.at("author", 1, 1, *[lambda: job.note("author", b"Use blue.", key="blue")] * 3)
        job.run()
        self.assertEqual(self.kinds(job).count("note"), 1)
        self.assertEqual(sum(b"[blue] Use blue." in turn.prompt for turn in self.agents.calls), 1)
        before = job.state()
        self.reopen(job).note("author", b"Use blue.", key="blue")
        self.assertEqual(job.state(), before, "even after the job has finished")

    def test_an_id_stands_for_one_note(self):
        job = self.start(FLOW)
        job.note("author", b"Use blue.", key="blue")
        job.run(once=True)
        for role, text, more in (("author", b"Use green.", {}), ("editor", b"Use blue.", {}),
                                 ("author", b"Use blue.", {"turn": 1})):
            with self.subTest(role=role, text=text, **more), self.assertRaisesRegex(Hold, "another note"):
                job.note(role, text, key="blue", **more)
        for key in ("n1", "n12", "../up", ""):
            self.assertRaises(Hold, job.note, "author", b"Use blue.", key=key)
        job.note("author", b"No key.")
        self.assertEqual(sorted(job.state()["notes"]), ["blue", "n2"])

    def test_a_note_to_one_turn_goes_nowhere_else(self):
        job = self.start(FLOW)
        self.at("author", 1, 1, lambda: job.note("author", b"Only the first.", key="one", turn=1))
        self.at("author", 2, 1, lambda: self.assertRaisesRegex(
            Hold, "not at turn 1 but at turn 2", job.note, "author", b"Too late.", turn=1),
            lambda: self.assertRaises(Hold, job.note, "author", b"Too early.", turn=3))
        with self.assertRaisesRegex(Hold, "not at turn 1"):
            job.note("author", b"Not yet.", turn=1)
        job.run()
        self.assertEqual([(turn.number, turn.attempt) for turn in self.agents.of("author")
                          if b"Only the first." in turn.prompt], [(1, 2)])
        self.assertEqual((self.shown("one")["state"], self.shown("one")["about"]), ("read", "in turn 1, which it was for"))
        self.assertEqual(len(job.state()["notes"]), 1)

    def test_a_note_to_a_turn_that_is_given_up_ends_with_it(self):
        job = self.start(FLOW, {("author", 1, 1): OSError("lost")})
        job.run()
        job.note("author", b"For this turn.", key="this", turn=1)
        job.note("author", b"For good.", key="any")
        job.drop("author", "Start over")
        job.run()
        later = self.agents.calls[1]
        self.assertEqual((b"For this turn." in later.prompt, b"For good." in later.prompt), (False, True))
        self.assertEqual((self.shown("this")["state"], self.shown("any")["state"]), ("closed", "read"))

    def test_the_readback_has_a_receipt_for_every_step(self):
        job, seen = self.start(FLOW), []

        def look():
            seen.append(self.shown("blue"))

        self.at("author", 1, 1, lambda: job.note("author", b"Use blue.", key="blue"), look)
        self.at("author", 1, 2, look)
        job.run()
        look()
        self.assertEqual([row["state"] for row in seen], ["waiting", "sent", "read"])
        self.assertEqual([sorted(row["receipts"]) for row in seen],
                         [["recorded"], ["recorded", "sent"], ["read", "recorded", "sent"]])
        kinds = {row["receipt"]: row["event"] for row in views.log(job)}
        self.assertEqual({mark: kinds[receipt] for mark, receipt in seen[-1]["receipts"].items()},
                         {"recorded": "note", "sent": "start", "read": "settle"})

    def test_a_lost_acknowledgement_is_not_taken_for_a_yes(self):
        """The adapter passed the note on, but the agent never confirmed it. So it is read again."""
        job, states = self.start(FLOW), []
        self.at("author", 1, 1, lambda: job.note("author", b"Use blue.", key="blue"),
                then=lambda turn: done("ok", heard=())(turn))
        self.at("author", 1, 2, lambda: states.append(self.shown("blue")["state"]))
        job.run()
        self.assertEqual(states, ["sent"])
        self.assertIn(b"[blue] Use blue.", self.agents.of("author")[1].prompt)


class Interrupts(Controls):
    def test_a_repeated_interrupt_never_reaches_the_next_attempt(self):
        job = self.start(FLOW)
        stop = lambda: self.reopen(job).interrupt("author", key="stop", turn=1)
        self.at("author", 1, 1, lambda: job.note("author", b"Use blue."), stop, stop, then=self.stopped)
        self.at("author", 1, 2, stop)
        self.assertEqual(job.run()["phase"], "done")
        stop()
        self.assertEqual(self.signals, [("author", 1, 1)] * 2, "a repeat goes to the same attempt")
        self.assertEqual(self.kinds(job).count("interrupt"), 1)
        self.assertEqual((self.shown("stop")["state"], self.shown("stop")["verified"]), ("interrupted", True))

    def test_an_id_stands_for_one_interrupt(self):
        job = self.start(FLOW)

        def refuse():
            for role, more in (("editor", {}), ("author", {"turn": 2})):
                self.assertRaisesRegex(Hold, "another interrupt", job.interrupt, role, key="stop", **more)

        self.at("author", 1, 1, lambda: job.interrupt("author", key="stop"), refuse)
        job.run()
        self.assertEqual(len(self.signals), 1)

    def test_a_stale_target_is_refused_before_anything_happens(self):
        job = self.start(FLOW)
        self.at("author", 2, 1, lambda: self.assertRaisesRegex(
            Hold, "not at turn 1 but at turn 2", job.interrupt, "author", turn=1))
        self.assertRaises(Hold, job.interrupt, "author", turn=1)
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual((self.signals, "interrupt" in self.kinds(job)), ([], False))

    def test_what_became_of_it(self):
        for state, verified, outcome, evidence in (
                ("completed first", False, routine, None),
                ("held", True, self.stopped, None),
                ("held", False, OSError("killed"), None),
                ("limited first", False, lambda turn: Limited(int(self.clock()), reset=int(self.clock()) + 60), None),
                ("held", False, Unsent({"program": "never began"}), None)):
            with self.subTest(state=state, verified=verified, outcome=type(outcome).__name__):
                job = self.start(FLOW, name=f"job{len(list(self.base.iterdir()))}")
                self.at("author", 1, 1, lambda: job.interrupt("author", key="stop"),
                        then=outcome if callable(outcome) else lambda turn: outcome)
                job.run()
                row = self.shown("stop")
                self.assertEqual((row["state"], row["verified"], row["turn"]), (state, verified, 1))
                events = {entry["receipt"]: entry["event"] for entry in views.log(job)}
                self.assertEqual(events[row["recorded"]], "interrupt")
                self.assertEqual(events[row["ended"]], self.kinds(job)[self.kinds(job).index("interrupt") + 1])

    def test_what_became_of_it_after_a_hold(self):
        lost, empty = OSError("killed"), Unsent({"program": "never began"})
        for outcome, act, state, verified, event in (
                (self.stopped, lambda job: job.drop("author", "Enough"), "interrupted", True, "cancel"),
                (self.stopped, lambda job: job.settle("author"), "interrupted", True, "continue"),
                (lost, lambda job: job.drop("author", "Enough"), "given up", False, "drop"),
                (lost, lambda job: job.retry("author", confirmed="It did nothing"), "given up", False, "retry"),
                (empty, lambda job: job.retry("author"), "had not begun", False, "retry")):
            with self.subTest(event=event, state=state):
                job = self.start(FLOW, name=f"job{len(list(self.base.iterdir()))}")
                self.agents.evidence[("author", 1, 1)] = outcome
                self.at("author", 1, 1, lambda: job.interrupt("author", key="stop"),
                        then=outcome if callable(outcome) else lambda turn: outcome)
                job.run()
                act(job)
                job.run()
                row = self.shown("stop")
                self.assertEqual((row["state"], row["verified"]), (state, verified))
                self.assertEqual({entry["receipt"]: entry["event"] for entry in views.log(job)}[row["ended"]], event)

    def test_a_result_that_is_taken_back_later_changes_nothing_about_it(self):
        job = self.start(TEAM)
        self.at("writer", 1, 1, lambda: job.interrupt("writer", key="stop"), job.pause)
        job.run()
        job.retry("writer", confirmed="Its tools were broken")
        self.assertEqual(self.shown("stop")["state"], "completed first")

    @staticmethod
    def _raise(exc):
        raise exc

    def test_an_attempt_that_just_ended_needs_no_interruption(self):
        """The program is gone before the signal arrives. Its result counts and nobody gets an error."""
        job = self.start(FLOW)
        self.agents.interrupt = lambda turn, force: self._raise(Hold("The program is not running"))
        self.agents.evidence = {("author", 1): done("ok")}
        self.at("author", 1, 1, lambda: job.interrupt("author", key="stop"))
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual(self.shown("stop")["state"], "completed first")
        for evidence in (None, Running(), OSError("no log"), Unsent({"program": "about to begin"})):
            with self.subTest(evidence=type(evidence).__name__):
                job = self.start(FLOW, name=f"other{type(evidence).__name__}")
                self.agents.evidence = {("author", 1): evidence}
                self.agents.interrupt = lambda turn, force: self._raise(Hold("Nobody listens"))
                self.at("author", 1, 1,
                        lambda: self.assertRaisesRegex(Hold, "Nobody listens", job.interrupt, "author"))
                job.run()

    def test_an_attempt_that_never_began_needs_none_once_its_driver_is_gone(self):
        job = self.start(FLOW, {("author", 1, 1): Running()}, evidence={("author", 1): Running()})
        self.leave(job)
        self.agents.interrupt = lambda turn, force: self._raise(Hold("The program is not running"))
        self.agents.evidence = {("author", 1): Unsent({"program": "never began"})}
        self.assertIn("author", job.interrupt("author", key="stop")["active"])

    def test_the_next_attempt_waits_until_the_interrupt_is_through(self):
        """A slow adapter could otherwise stop the attempt that follows."""
        job, asked, seen = self.start(FLOW), threading.Event(), []

        def interrupt(turn, force):
            asked.set()     # The agent stops at once, so its driver would like to go on now.
            time.sleep(0.1)
            seen.append(job.state()["active"]["author"]["attempt"])

        self.agents.interrupt = interrupt
        self.at("author", 1, 1, lambda: job.note("author", b"Use blue."), lambda: threading.Thread(
            target=self.reopen(job).interrupt, args=("author",)).start(), asked.wait, then=self.stopped)
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual(seen, [1])

    def test_the_inbox_has_notes_and_interrupts_in_order(self):
        job, rows = self.start(FLOW), []
        self.at("author", 1, 1, lambda: job.note("author", b"One.", key="one"),
                lambda: job.interrupt("author", key="stop", force=True), then=lambda turn: (
                    rows.extend(json.loads(line) for line in turn.inbox.read_text().splitlines()), routine(turn))[1])
        job.run()
        self.assertEqual([(row["id"], row.get("text"), row.get("interrupt"), row.get("force")) for row in rows],
                         [("one", "One.", None, None), ("stop", None, True, True)])

    def test_only_force_makes_a_repeat_arrive_again(self):
        job, rows = self.start(FLOW), []
        again = lambda force=False: lambda: job.interrupt("author", key="stop", force=force)
        self.at("author", 1, 1, again(), again(), again(True), then=lambda turn: (
            rows.extend(json.loads(line) for line in turn.inbox.read_text().splitlines()), routine(turn))[1])
        job.run()
        self.assertEqual([row["force"] for row in rows], [False, True])
        self.assertEqual(self.kinds(job).count("interrupt"), 1)


class Questions(Controls):
    """A question that was stopped is over, and the next one does not wait for an operator."""

    def ask(self, *keys):
        for key in keys:
            self.running.ask("reviewer", f"What about {key}?".encode(), key=key)

    def test_the_stopped_question_ends_and_the_next_one_begins(self):
        job = self.start(DESK)
        self.ask("one", "two")
        self.at("reviewer", 1, 1, lambda: job.note("reviewer", b"Late.", key="late"),
                lambda: job.clear("late", "Not needed"),
                lambda: job.interrupt("reviewer", key="stop"), then=self.stopped)
        s = job.run()
        self.assertEqual({key: item["status"] for key, item in s["asks"].items()},
                         {"one": "interrupted", "two": "answered"})
        with self.assertRaisesRegex(Interrupted, "no answer"):
            job.answer("one", wait=True)
        self.assertEqual(job.answer("two"), "From reviewer.")
        first, second = self.agents.calls
        self.assertEqual((second.session, second.position, second.number),
                         (f"reviewer-{first.id[:8]}", {"at": 1}, 2), "the conversation goes on where it was")
        self.assertEqual(self.shown("stop")["state"], "interrupted")
        self.assertTrue(views.verify(job)["verified"])
        self.assertEqual([message.text for message in JobMessages(job)().messages], ["From reviewer."],
                         "nothing pretends to be an answer to the first")

    def test_a_note_that_was_heard_does_not_wait(self):
        """The agent confirmed the note and was stopped afterwards, so both are settled."""
        job = self.start(DESK)
        self.ask("one", "two")
        self.at("reviewer", 1, 1, lambda: job.note("reviewer", b"Mind the date.", key="date", turn=1),
                lambda: job.interrupt("reviewer", key="stop", turn=1),
                then=lambda turn: Continue("r", turn.profile, heard=["date"]))
        s = job.run()
        self.assertEqual([item["status"] for item in s["asks"].values()], ["interrupted", "answered"])
        self.assertEqual((self.shown("date")["state"], self.shown("stop")["state"]), ("read", "interrupted"))
        self.assertEqual(sorted(self.shown("date")["receipts"]), ["closed", "read", "recorded"])
        self.assertNotIn(b"Mind the date.", self.agents.calls[1].prompt)

    def test_a_note_that_waits_is_a_reason_to_go_on(self):
        job = self.start(DESK)
        self.ask("one", "two")
        self.at("reviewer", 1, 1, lambda: job.note("reviewer", b"Only the second half."),
                lambda: job.interrupt("reviewer"), then=self.stopped)
        s = job.run()
        self.assertEqual([item["status"] for item in s["asks"].values()], ["answered", "answered"])
        self.assertIn(b"Only the second half.", self.agents.calls[1].prompt)
        self.assertNotIn(b"Only the second half.", self.agents.calls[2].prompt)

    def test_an_unverified_stop_is_still_held(self):
        job = self.start(DESK, {("reviewer", 1, 1): lambda turn: (self.running.interrupt("reviewer"), None)[1]})
        self.ask("one", "two")
        self.assertEqual(job.run()["active"]["reviewer"]["status"], "held")
        with self.assertRaises(Pending):
            job.answer("two")
        job.drop("reviewer", "Nobody knows")
        job.run()
        self.assertEqual(job.answer("two"), "From reviewer.")
        with self.assertRaisesRegex(Hold, "dropped"):
            job.answer("one")

    def test_the_whole_story_of_one_question(self):
        """Later work of the same member does not mix with it."""
        job = self.start(DESK, {("reviewer", 1, 1): lambda turn: Continue("r", turn.profile),
                                ("reviewer", 1, 2): lambda turn: Limited(int(self.clock()), session="r")})
        self.ask("one", "two")
        self.assertEqual((views.question(job, "one")["status"], views.question(job, "two")),
                         ("issued", dict(id="two", role="reviewer", status="queued", turn=None, attempts=[], answer=None,
                                         asked=views.log(job)[2]["receipt"], receipt=views.log(job)[2]["receipt"])))
        job.run()
        self.ask("three")
        one = views.question(job, "one")
        self.assertEqual((one["status"], one["turn"], one["answer"]), ("answered", 1, "From reviewer."))
        self.assertEqual([(row["attempt"], row["ended"]) for row in one["attempts"]],
                         [(1, "continue"), (2, "limit"), (3, "settle")])
        self.assertEqual(one["receipt"], one["attempts"][-1]["proof"])
        self.assertEqual(views.question(job, "three")["status"], "issued")
        self.assertEqual([(row["event"], row.get("turn"), row.get("attempt")) for row in views.log(job, question="two")],
                         [("ask", None, None), ("start", 2, 1), ("settle", 2, 1)])
        self.assertEqual({row["turn"] for row in views.log(job, role="reviewer", turn=2)}, {2})
        self.assertRaises(Hold, views.question, job, "four")


class Stopped(Controls):
    """Other work is held after a clean stop, because only an operator knows what should happen."""

    def test_giving_it_up_keeps_the_conversation(self):
        job = self.start(TEAM, {("lead", 1): done("assign", workers=("ann", "bob"))})
        self.at("ann", 1, 1, lambda: job.interrupt("ann"), then=self.stopped)
        self.agents.table[("lead", 2)] = done("assign", workers=("ann",))
        job.run()
        self.agents.evidence["ann"] = self.stopped
        with self.assertRaises(Hold):
            job.drop("ann", " ")
        s = job.drop("ann", "Bob does it")
        self.assertEqual((s["missing"], "ann" in s["active"]), (["ann"], False))
        self.assertEqual(self.kinds(job)[-1], "cancel")
        self.assertEqual(job.run()["phase"], "approved")
        first, second = self.agents.of("ann")
        self.assertEqual((second.session, second.position), (f"ann-{first.id[:8]}", {"at": 1}))
        self.assertIn(b"did not finish: ann", self.agents.of("lead")[1].prompt)
        self.assertTrue(views.verify(job)["verified"])

    def test_only_an_interrupted_attempt_can_be_cancelled(self):
        m = Machine(DESK)
        m("ask", key="q", role="reviewer", request=digest("q"), profile="default")
        m.start("reviewer")
        self.assertRaises(Hold, m, "cancel", **m.answer("reviewer"))
        self.assertRaises(Hold, m, "continue", **m.answer("reviewer", request=digest("x"), unreadable=False,
                                                          stopped=True))
        m("interrupt", **m.at("reviewer"), key="stop")
        self.assertRaises(Hold, m, "interrupt", **m.at("reviewer"), key="stop")
        self.assertRaises(Hold, m, "cancel", **m.answer("reviewer", profile={"model": "other"}))
        m("cancel", **m.answer("reviewer"))
        self.assertEqual(m.s["asks"]["q"]["status"], "interrupted")


class Refusals(Controls):
    """A provider that turns the agent away, for example because it is signed out."""

    def refused(self, session=None):
        return lambda turn: Refused("signed out", {"code": 401}, session=session and (turn.session or session))

    def test_nothing_is_sent_again_until_someone_acts(self):
        job = self.start(FLOW, {("author", 1, 1): self.refused()})
        self.assertEqual(job.run()["active"]["author"]["status"], "held")
        self.assertEqual(len(self.agents.calls), 1)
        self.assertIn("The provider refused it: signed out. Solve that, then use retry",
                      views.status(job)["waiting_for"][0])
        with self.assertRaisesRegex(Hold, "Use retry or drop"):
            job.settle("author")
        self.assertEqual(job.retry("author", check=True)["evidence"], "refused")
        job.retry("author")
        self.assertEqual(job.run()["phase"], "done")
        first, second = self.agents.of("author")[:2]
        self.assertEqual((second.prompt, second.session), (first.prompt, None))

    def test_a_request_that_had_arrived_is_not_repeated(self):
        """Its text is in the conversation already, so a second copy would only confuse."""
        job = self.start(FLOW, {("author", 1, 1): self.refused("begun")})
        job.run()
        job.retry("author")
        self.assertEqual(job.run()["phase"], "done")
        first, second = self.agents.of("author")[:2]
        self.assertEqual((second.session, second.number, second.code), ("begun", 1, first.code))
        self.assertIn(b"refused before it began", second.prompt)
        self.assertNotIn(FLOW["steps"]["outline"]["task"].encode(), second.prompt)

    def test_a_refusal_after_real_work_loses_none_of_it(self):
        job = self.start(FLOW, {("author", 1, 1): lambda turn: Continue("a", turn.profile, usage={
            "scope": "delta", "total": {"input": 7, "output": 3}}),
            ("author", 1, 2): self.refused(), ("author", 1, 3): self.refused("a")})
        job.run()
        for _ in range(2):
            self.assertEqual(job.run()["active"]["author"]["status"], "held")
            job.retry("author")
        self.assertEqual(job.run()["phase"], "done")
        first, second, third, fourth = self.agents.of("author")[:4]
        self.assertEqual({turn.session for turn in (second, third, fourth)}, {"a"})
        self.assertEqual(second.prompt, third.prompt)
        rows = views.log(job, role="author", turn=1)
        self.assertEqual([row["event"] for row in rows if row["event"] not in ("issue", "start")],
                         ["continue", "hold", "retry", "hold", "continue", "settle"])

    def test_the_proof_is_looked_at_again_before_anything_is_sent(self):
        for change, reason in (("evidence", "was not over or not empty after all"), ("file", "has changed")):
            with self.subTest(change=change):
                def attempt(turn):
                    (turn.folder / "log").write_text("401")
                    return self.refused()(turn)

                job = self.start(FLOW, {("author", 1, 1): attempt}, name=change)
                job.run()
                job.pause()
                job.retry("author")
                turn = self.agents.calls[0]
                if change == "file":
                    (turn.folder / "log").write_text("200 and a result")
                else:
                    self.agents.evidence[("author", 1, 1)] = done("ok", "It had worked after all.")
                job.resume()
                self.assertEqual(job.run()["active"]["author"]["status"], "held")
                self.assertEqual(len(self.agents.calls), 1, "a doubtful proof sends nothing")
                self.assertIn(reason, views.status(job)["waiting_for"][0])

    def test_an_earlier_proof_is_not_forgotten_after_a_later_one(self):
        def attempt(turn):
            (turn.folder / "log").write_text(f"401 for attempt {turn.attempt}")
            return self.refused()(turn)

        job = self.start(FLOW, {("author", 1, 1): attempt, ("author", 1, 2): attempt})
        job.run()
        job.retry("author")
        job.run()
        job.pause()
        job.retry("author")
        (self.agents.calls[0].folder / "log").unlink()
        job.resume()
        self.assertEqual(job.run()["active"]["author"]["status"], "held")
        self.assertIn("The evidence of attempt 1 has changed", views.status(job)["waiting_for"][0])
        self.assertEqual(len(self.agents.calls), 2)

    def test_a_limit_is_looked_at_again_when_the_wait_is_over(self):
        """The provider had finished the turn after all. Going on would do the work twice."""
        limited = lambda turn: Limited(int(self.clock()), reset=int(self.clock()) + 60, session="a")
        for name, evidence, held in (("same", limited, False), ("silent", None, False),
                                     ("finished", done("ok", "Finished."), True), ("running", Running(), True)):
            with self.subTest(evidence=name):
                job = self.start(FLOW, {("author", 1, 1): limited}, name=name)
                self.agents.evidence[("author", 1, 1)] = evidence
                s = job.run()
                if held:
                    self.assertEqual((s["active"]["author"]["status"], len(self.agents.calls)), ("held", 1))
                else:
                    self.assertEqual(s["phase"], "done")

    def test_the_evidence_of_a_retry_is_verified_later_on(self):
        def attempt(turn):
            (turn.folder / "log").write_text("401")
            return self.refused()(turn)

        job = self.start(FLOW, {("author", 1, 1): attempt})
        job.run()
        job.retry("author")
        job.run()
        self.assertTrue(views.verify(job)["verified"])
        (self.agents.calls[0].folder / "log").write_text("something else")
        with self.assertRaisesRegex(Hold, "evidence of an attempt changed"):
            views.verify(job)


class RefusedQuestion(Controls):
    """The second of three questions is refused. What was sealed then decides whether it goes on."""

    def ask(self, arrived, name="job", evidence=None):
        def refuse(turn):
            (turn.folder / "log").write_text("401")
            return self.refusal(turn, arrived)

        job = self.start(DESK, {("reviewer", 1): done(text="From reviewer.", position={"end": 10}),
                                ("reviewer", 2, 1): refuse}, name=name)
        if evidence:
            self.agents.evidence[("reviewer", 2, 1)] = evidence
        for key in ("one", "two", "three"):
            job.ask("reviewer", f"Question {key}?".encode(), key=key)
        job.run()
        self.assertTrue(views.verify(job)["verified"])
        self.assertEqual(self.where(job), ("held", ["answered", "open", "queued"], 2))
        self.log = self.agents.calls[1].folder / "log"
        return job

    @staticmethod
    def refusal(turn, arrived=True):
        return Refused("signed out", {"code": 401}, session=turn.session if arrived else None,
                       position={"end": 20} if arrived else None)

    def where(self, job):
        s = job.state()
        return s["active"]["reviewer"]["status"], [q["status"] for q in s["asks"].values()], len(self.agents.calls)

    def spoil(self, how):
        self.log.unlink()
        if how == "changed":
            self.log.write_text("200")

    def finish(self, job):
        job.run()
        self.assertEqual([job.answer(key) for key in ("one", "two", "three")], ["From reviewer."] * 3)
        first, second, again, third = self.agents.calls
        self.assertEqual({turn.session for turn in (second, again, third)}, {f"reviewer-{first.id[:8]}"})
        self.assertEqual([(turn.number, turn.attempt) for turn in self.agents.calls], [(1, 1), (2, 1), (2, 2), (3, 1)])
        self.assertEqual((again.code, third.prompt), (second.code, b"Question three?"))
        self.assertTrue(views.verify(job)["verified"])
        return second, again

    def test_a_broken_seal_stops_the_retry_and_its_preview(self):
        for arrived in (False, True):
            for how in ("changed", "deleted"):
                for shown in (None, lambda turn, arrived=arrived: self.refusal(turn, arrived)):
                    with self.subTest(arrived=arrived, how=how, shown=bool(shown)):
                        job = self.ask(arrived, f"{arrived}-{how}-{bool(shown)}", shown)
                        self.assertEqual(job.retry("reviewer", check=True)["evidence"], "refused")
                        self.spoil(how)
                        before, objects = job.state(), set((job.root / "objects").iterdir())
                        for current in (job, self.reopen(job)):
                            for check in (True, False):
                                with self.assertRaisesRegex(Hold, "evidence of attempt 1 has changed"):
                                    current.retry("reviewer", check=check)
                            with self.assertRaisesRegex(Hold, "evidence of an attempt changed"):
                                views.verify(current)
                            current.run()
                        self.assertEqual(job.state(), before)
                        self.assertEqual(objects, set((job.root / "objects").iterdir()))
                        self.assertEqual(self.where(job), ("held", ["answered", "open", "queued"], 2))
                        self.log.unlink(missing_ok=True)
                        self.log.write_text("401")
                        job.retry("reviewer")
                        self.finish(job)

    def test_a_seal_that_breaks_after_the_first_check_still_stops_the_retry(self):
        """The commit compares the very files that it would seal again."""
        for arrived in (False, True):
            with self.subTest(arrived=arrived):
                job = self.ask(arrived, str(arrived))
                before, evidence = job.state(), job.evidence

                def change_at_commit(*args, **kwargs):
                    self.spoil("changed")
                    return evidence(*args, **kwargs)

                job.evidence = change_at_commit
                with self.assertRaisesRegex(Hold, "has changed"):
                    job.retry("reviewer")
                self.assertEqual((job.state(), len(self.agents.calls)), (before, 2))

    def test_verify_keeps_the_initial_seal_even_with_an_old_retry(self):
        """An older writer could have recorded a second scan after the log changed."""
        job = self.ask(False)
        self.spoil("changed")
        with job.change() as (journal, s):
            turn = s["active"]["reviewer"]
            later = job.evidence(turn, proof={"code": 401})
            job.record(journal, s, "retry", role="reviewer", id=turn["id"],
                       evidence=later, proven=True, discard=None)
        with self.assertRaisesRegex(Hold, "evidence of an attempt changed"):
            views.verify(self.reopen(job))

    def test_a_dropped_question_makes_room_for_the_next(self):
        job = self.ask(True)
        self.spoil("changed")
        job.drop("reviewer", "Its log was edited")
        job.run()
        self.assertEqual([q["status"] for q in job.state()["asks"].values()], ["answered", "dropped", "answered"])
        self.assertEqual(self.agents.calls[2].prompt, b"Question three?")

    def test_the_refusal_is_looked_at_again_before_the_conversation_goes_on(self):
        late = done(text="It had worked after all.")
        for how, reason in (("changed", "has changed"), ("deleted", "has changed"),
                            (late, "was not over or not empty"), (Running(), "was not over or not empty")):
            for again in (False, True):
                with self.subTest(how=str(how), reopened=again):
                    job = self.ask(True, f"job-{len(list(self.base.iterdir()))}", self.refusal)
                    job.retry("reviewer")
                    if isinstance(how, str):
                        self.spoil(how)
                    else:
                        self.agents.evidence[("reviewer", 2, 1)] = how
                    job = self.reopen(job) if again else job
                    for _ in range(2):
                        job.run()
                        self.assertEqual(self.where(job), ("held", ["answered", "open", "queued"], 2))
                    self.assertIn(reason, views.status(job)["waiting_for"][0])
                    if isinstance(how, str):
                        with self.assertRaisesRegex(Hold, "evidence of an attempt changed"):
                            views.verify(job)
                    else:
                        self.assertTrue(views.verify(job)["verified"])

    def test_a_retry_of_the_unstarted_follow_up_cannot_hide_a_late_answer(self):
        job = self.ask(True, evidence=self.refusal)
        job.retry("reviewer")
        self.agents.evidence[("reviewer", 2, 1)] = done(text="Already complete.")
        job.run()
        job = self.reopen(job)
        self.agents.evidence[("reviewer", 2, 2)] = Unsent({"started": False})
        before = job.state()
        for check in (True, False):
            with self.assertRaisesRegex(Hold, "not over or not empty"):
                job.retry("reviewer", check=check, confirmed="The follow-up never ran")
        self.assertEqual(job.state(), before)
        self.assertEqual(self.where(job), ("held", ["answered", "open", "queued"], 2))

    def test_a_resolved_pre_send_hold_still_checks_the_original_at_launch(self):
        job = self.ask(True, evidence=self.refusal)
        job.retry("reviewer")
        key = ("reviewer", 2, 1)
        self.agents.evidence[key] = Running()
        job.run()
        self.agents.evidence[key] = self.refusal
        self.agents.evidence[("reviewer", 2, 2)] = Unsent({"started": False})
        job.retry("reviewer")
        self.agents.evidence[key] = done(text="Already complete.")
        self.reopen(job).run()
        self.assertEqual(self.where(job), ("held", ["answered", "open", "queued"], 2))
        self.assertIn("not over or not empty", views.status(job)["waiting_for"][0])

    def test_an_inspection_cannot_invalidate_its_own_evidence(self):
        job = self.ask(True)
        job.retry("reviewer")

        def inspect(turn):
            self.spoil("changed")
            return self.refusal(turn)

        self.agents.evidence[("reviewer", 2, 1)] = inspect
        job.run()
        self.assertEqual(self.where(job), ("held", ["answered", "open", "queued"], 2))

    def test_disputed_delivery_neither_resends_nor_continues(self):
        job = self.ask(True)
        key = ("reviewer", 2, 1)
        self.agents.evidence[key] = Unsent({"empty": True})
        with self.assertRaisesRegex(Hold, "already placed"):
            job.retry("reviewer")
        self.agents.evidence[key] = self.refusal
        job.retry("reviewer")
        self.agents.evidence[key] = Refused("signed out", {"code": 401})
        job.run()
        self.assertEqual(self.where(job), ("held", ["answered", "open", "queued"], 2))
        self.assertIn("conflicting evidence", views.status(job)["waiting_for"][0])

        other = self.ask(False, "resend")
        other.retry("reviewer")
        self.agents.evidence[key] = self.refusal
        self.reopen(other).run()
        self.assertEqual(self.where(other), ("held", ["answered", "open", "queued"], 2))
        self.assertIn("conflicting evidence", views.status(other)["waiting_for"][0])

    def test_a_late_answer_before_retry_can_still_be_settled(self):
        job = self.ask(True)
        self.agents.evidence[("reviewer", 2, 1)] = done(text="Already complete.")
        with self.assertRaisesRegex(Hold, "Use settle"):
            job.retry("reviewer", confirmed="The refusal was resolved")
        job.settle("reviewer")
        job.run()
        self.assertEqual(job.answer("two"), "Already complete.")
        self.assertEqual([t.number for t in self.agents.calls], [1, 2, 3])
        self.assertTrue(views.verify(job)["verified"])

    def test_a_refusal_that_stands_goes_on_exactly_once(self):
        for name, evidence in (("silent", None), ("same", self.refusal), ("lost", OSError("no log"))):
            for again in (False, True):
                with self.subTest(evidence=name, reopened=again):
                    job = self.ask(True, f"{name}-{again}", evidence)
                    job.retry("reviewer")
                    second, went_on = self.finish(self.reopen(job) if again else job)
                    self.assertEqual((second.position, went_on.position), ({"end": 10}, {"end": 20}))
                    self.assertIn(b"refused before it began", went_on.prompt)
                    self.assertNotIn(b"Question two?", went_on.prompt)
                    seen = [turn for turn in self.agents.inspected if turn.id == second.id]
                    self.assertEqual(seen, [second, second], "inspect the original attempt at retry and launch")

    def test_the_first_question_is_looked_at_as_it_was(self):
        """The refused attempt opened the conversation, so it did not have one yet."""
        job = self.start(DESK, {("reviewer", 1, 1): Refused("signed out", {"code": 401}, "r", {"end": 1})})
        job.ask("reviewer", b"Question one?", key="one")
        job.run()
        job.retry("reviewer")
        job.run()
        first, second = self.agents.calls
        self.assertEqual((second.session, second.position), ("r", {"end": 1}))
        self.assertEqual(self.agents.inspected[-1], first)
        self.assertEqual(job.answer("one"), "From reviewer.")


class Races(Controls):
    def test_an_old_turn_cannot_be_reached_through_the_new_one(self):
        """The first question ends while the operator types. The command names a turn that is over."""
        job = self.start(DESK)
        job.ask("reviewer", b"One?", key="one")
        job.ask("reviewer", b"Two?", key="two")
        errors = []

        def late():
            for act in (lambda: job.interrupt("reviewer", turn=1, key="stop-one"),
                        lambda: job.note("reviewer", b"For the first.", turn=1, key="note-one")):
                try:
                    act()
                except Hold as exc:
                    errors.append(str(exc))

        self.at("reviewer", 2, 1, late)
        job.run()
        self.assertEqual((len(errors), self.signals), (2, []))
        self.assertEqual([job.answer(key) for key in ("one", "two")], ["From reviewer."] * 2)
        self.assertEqual((job.state()["notes"], job.state()["interrupts"]), ({}, {}))

    def test_an_interrupt_on_a_paused_job_still_works(self):
        job = self.start(plan(DESK))
        job.ask("reviewer", b"One?", key="one")
        job.ask("reviewer", b"Two?", key="two")
        self.at("reviewer", 1, 1, job.pause, lambda: job.interrupt("reviewer"), then=self.stopped)
        s = job.run()
        self.assertEqual([item["status"] for item in s["asks"].values()], ["interrupted", "open"])
        self.assertEqual(len(self.agents.calls), 1, "the next question waits for the operator")
        job.resume()
        job.run()
        self.assertEqual(job.answer("two"), "From reviewer.")


if __name__ == "__main__":
    unittest.main()
