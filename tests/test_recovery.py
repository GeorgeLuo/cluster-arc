"""An operator settles, retries or drops an attempt that nobody can explain."""
import unittest
from unittest.mock import patch

from cluster_arc import Continue, Done, Hold, Limited, Pending, Running, Unsent, views
from cluster_arc.records import exclusive
from support import DESK, FLOW, TEAM, JobTest, done, routine


class Held(JobTest):
    """A team whose first worker attempt ended without a trace."""

    def setUp(self):
        super().setUp()
        self.held = self.job(TEAM, {("writer", 1, 1): OSError("connection reset")})
        self.held.run()

    def evidence(self, outcome):
        self.agents.evidence["writer"] = outcome

    def test_the_status_says_who_is_held_and_what_to_do(self):
        view = views.status(self.held)
        self.assertEqual(view["state"], "held")
        self.assertRegex(view["waiting_for"][0], "writer turn 1 is held: OSError at .*settle, retry or drop")
        self.held.run()
        self.assertEqual(len(self.agents.of("writer")), 1, "driving again changes nothing")

    def test_settle_accepts_only_what_the_evidence_shows(self):
        for outcome in (None, Unsent({"log": "empty"}), Running(), OSError("unreadable log")):
            self.evidence(outcome)
            self.assertRaises(Hold, self.held.settle, "writer")
        self.evidence(done(text="Finished after all."))
        before = self.held.state()
        self.assertEqual(self.held.settle("writer", check=True)["evidence"], "done")
        self.assertEqual(self.held.state(), before)
        s = self.held.settle("writer")
        self.assertEqual(s["latest"]["writer"]["choice"], "return")
        self.assertRaises(Hold, self.held.settle, "writer")
        self.assertEqual(self.held.run()["phase"], "approved")
        self.assertIn(b"Finished after all.", self.agents.of("lead")[1].prompt)

    def test_settling_keeps_every_check_of_a_normal_result(self):
        self.evidence(lambda turn: Done("w", {"model": "other"}, "text"))
        with self.assertRaisesRegex(Hold, "other settings"):
            self.held.settle("writer")
        lead = self.held.state()["sessions"]["lead"]["id"]
        self.evidence(lambda turn: Done(self.held.objects.read(lead).decode(), turn.profile, "text"))
        self.assertRaises(Hold, self.held.settle, "writer")
        self.assertEqual(self.held.state()["active"]["writer"]["status"], "held")

    def test_settling_can_also_find_a_limit_or_a_segment(self):
        for outcome in (lambda turn: Limited(int(self.clock()), session="w"),
                        lambda turn: Continue("w", turn.profile)):
            self.evidence(outcome)
            self.held.settle("writer")
            self.assertEqual(self.held.run()["phase"], "approved")
            self.assertEqual(self.agents.of("writer")[1].session, "w")
            self.setUp()

    def test_retry_needs_proof_or_your_word(self):
        with self.assertRaisesRegex(Hold, "Nothing proves"):
            self.held.retry("writer")
        self.evidence(done(text="Finished."))
        with self.assertRaisesRegex(Hold, "Use settle"):
            self.held.retry("writer", confirmed="It did nothing")
        self.evidence(Running())
        with self.assertRaisesRegex(Hold, "still runs"):
            self.held.retry("writer", confirmed="It did nothing")
        self.evidence(Unsent({"log": "no input arrived"}))
        self.assertEqual(self.held.retry("writer", check=True)["evidence"], "unsent")
        self.held.retry("writer")
        self.assertRaises(Hold, self.held.retry, "writer")
        self.assertEqual(self.held.run()["phase"], "approved")
        first, second = self.agents.of("writer")
        self.assertEqual((first.prompt, first.code, first.number), (second.prompt, second.code, second.number))
        self.assertNotEqual(first.id, second.id)

    def test_a_retry_never_reaches_the_decision_makers(self):
        self.held.retry("writer", confirmed="The machine was rebooted before the agent began")
        self.held.run()
        for role in ("arbiter", "lead"):
            for turn in self.agents.of(role):
                self.assertNotIn(b"reboot", turn.prompt)
                self.assertNotIn(b"attempt", turn.prompt)
        event, = self.events(self.held, "retry")
        self.assertIn(b"rebooted", self.held.objects.read(event["data"]["evidence"]))

    def test_any_role_and_any_turn_can_be_retried(self):
        for role, number in (("arbiter", 1), ("arbiter", 2), ("lead", 1), ("lead", 2), ("writer", 2)):
            with self.subTest(role=role, number=number):
                job = self.job(TEAM, {(role, number, 1): OSError("never launched"),
                                      ("lead", 2): done("assign") if role == "writer" else routine},
                               {role: Unsent({"process": "none"})}, name=f"{role}-{number}")
                self.assertEqual(job.run()["active"][role]["status"], "held")
                job.retry(role)
                self.assertEqual(job.run()["phase"], "approved")
                attempts = [turn for turn in self.agents.of(role) if turn.number == number]
                self.assertEqual([turn.attempt for turn in attempts], [1, 2])
                self.assertEqual(attempts[0].session, attempts[1].session)

    def test_a_check_is_a_rehearsal(self):
        wrong = lambda turn: Done("w", {"model": "other"}, "text")
        job = self.job(TEAM, {("writer", 1, 1): wrong}, name="wrong")
        job.run()
        for check in (True, False):
            with self.assertRaisesRegex(Hold, "other settings"):
                job.settle("writer", check=check)
        self.assertEqual(self.kinds(job)[-1], "hold")
        with self.assertRaisesRegex(Hold, "Nothing proves"):
            job.retry("writer")
        job.retry("writer", confirmed="It ran on the wrong model, which is fixed now")
        self.assertEqual(job.run()["phase"], "approved")

    def test_a_hold_keeps_the_result_that_it_refused(self):
        job = self.job(TEAM, {("arbiter", 2): done(text="Approved, I think.", position={"end": 7})}, name="kept")
        job.run()
        with self.assertRaisesRegex(Hold, "no decision line"):
            job.settle("arbiter")
        for shown in (None, OSError("the log is gone")):
            self.agents.evidence["arbiter"] = shown
            found = job.explain(job.state(), job.state()["active"]["arbiter"])
            self.assertEqual((found.text, found.position), ("Approved, I think.", {"end": 7}))
        self.agents.evidence["arbiter"] = done("approve", "A better reading of the same log.")
        self.assertEqual(job.settle("arbiter")["phase"], "approved")

    def test_drop_goes_on_without_the_answer(self):
        self.evidence(Running())
        self.assertRaises(Hold, self.held.drop, "writer", "Not needed")
        self.evidence(None)
        self.assertRaises(Hold, self.held.drop, "writer", " ")
        self.held.drop("writer", "The task was a mistake")
        self.held.run(once=True)
        lead = self.agents.of("lead")[1]
        self.assertIn(b"did not finish: writer", lead.prompt)
        self.assertNotIn(b"mistake", lead.prompt)

    def test_a_result_nobody_read_can_be_taken_back(self):
        job = self.job(TEAM, {("writer", 1, 1): lambda turn: (
            job.pause(), done(text="My tools do not start.")(turn))[1]}, name="unread")
        job.run()
        with self.assertRaisesRegex(Hold, "Nothing proves"):
            job.retry("writer")
        s = job.retry("writer", confirmed="No command ran, the helper was missing")
        self.assertTrue(s["paused"])
        job.resume()
        self.assertEqual(job.run()["phase"], "approved")
        first, second = self.agents.of("writer")
        self.assertEqual((second.prompt, second.session), (first.prompt, None))
        self.assertNotIn(b"tools do not start", b"".join(turn.prompt for turn in self.agents.calls))
        self.assertRaises(Hold, job.retry, "writer", confirmed="Too late, it was read")

    def test_a_living_driver_explains_its_own_turns(self):
        job = self.job(FLOW, name="alive")

        def ask_for_help(turn):
            other = self.reopen(job)
            self.assertRaises(Pending, other.settle, "author")
            self.assertRaises(Pending, other.retry, "author", confirmed="x")
            self.assertRaises(Pending, other.drop, "author", "x")
            return routine(turn)

        self.agents.table = {("author", 1): ask_for_help}
        self.assertEqual(job.run()["phase"], "done")

    def test_a_limited_turn_can_be_dropped_but_not_retried(self):
        job = self.job(FLOW, {("author", 1, 1): lambda turn: (job.pause(), Limited(int(self.clock())))[1]},
                       name="limited")
        job.run()
        for call in (lambda: job.settle("author"), lambda: job.retry("author", confirmed="x")):
            with self.assertRaisesRegex(Hold, "usage limit"):
                call()
        job.drop("author", "Start over with a new request")
        job.resume()
        self.assertEqual(job.run()["phase"], "done")

    def test_a_flow_step_can_be_retried_or_dropped(self):
        job = self.job(FLOW, {("author", 1, 1): OSError("exit 1")}, name="flow")
        job.run()
        with self.assertRaisesRegex(Hold, "no unfinished turn"):
            job.retry("editor", confirmed="It never began")
        job.retry("author", confirmed="The process ended and changed nothing")
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual([t.attempt for t in self.agents.of("author")], [1, 2, 1])

    def test_a_held_question_does_not_follow_the_member_forever(self):
        job = self.job(DESK, {("reviewer", 1, 1): OSError("lost")}, name="desk")
        key, _ = job.ask("reviewer", b"Anyone there?")
        job.run()
        job.retry("reviewer", confirmed="Asking twice is harmless here")
        job.run()
        self.assertEqual(job.answer(key), "From reviewer.")


class NotSentYet(JobTest):
    def test_a_turn_that_has_not_started_can_be_dropped(self):
        """The cheapest moment to change your mind. It used to need a paid attempt first."""
        job = self.job(TEAM, {("lead", 1): lambda turn: (job.pause(), done("assign", workers=("ann", "bob"))(turn))[1],
                              ("lead", 2): done("assign", workers=("ann",))})
        self.assertEqual(job.run()["active"]["ann"]["status"], "issued")
        job.note("ann", b"For this one.", key="this", turn=1)
        s = job.drop("ann", "The task is wrong")
        self.assertEqual((s["missing"], sorted(s["active"]), s["notes"]["this"]["closed"]["by"]),
                         (["ann"], ["bob"], "operator"))
        job.resume()
        self.assertEqual(job.run()["phase"], "approved")
        self.assertIn(b"did not finish: ann", self.agents.of("lead")[1].prompt)
        self.assertEqual(len(self.agents.of("ann")), 1)
        self.assertTrue(views.verify(job)["verified"])

    def test_its_conversation_is_where_it_was(self):
        job = self.job(DESK, {"reviewer": done(position={"end": 7})})
        job.ask("reviewer", b"One?")
        job.run()
        job.pause()
        key, _ = job.ask("reviewer", b"Two?")
        job.drop("reviewer", "Never mind")
        self.assertRaisesRegex(Hold, "dropped", job.answer, key)
        job.resume()
        job.ask("reviewer", b"Three?")
        job.run()
        self.assertEqual([turn.position for turn in self.agents.calls], [None, {"end": 7}])

    def test_drop_before_start_loses_to_a_driver_that_got_there_first(self):
        job = self.job(DESK, {"reviewer": Running()}, {"reviewer": Running()})
        job.ask("reviewer", b"One?")
        driver, change = self.reopen(job), job.change

        def start_first():
            self.assertEqual(self.leave(driver)["active"]["reviewer"]["status"], "running")
            return change()

        with patch.object(job, "change", start_first), self.assertRaisesRegex(Hold, "changed"):
            job.drop("reviewer", "Cancel before sending")
        self.assertEqual(self.reopen(job).state()["active"]["reviewer"]["status"], "running")
        self.assertNotIn("drop", self.kinds(job))

    def test_a_driver_that_is_about_to_start_it_lets_it_go(self):
        job = self.job(FLOW)

        def meter(profile):     # This runs after the launch and before the start.
            if not self.agents.calls and not dropped:
                dropped.append(job.drop("author", "Too early"))

        dropped, self.agents.meter = [], meter
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual([turn.number for turn in self.agents.of("author")], [2, 3])


class BeforeTheSend(JobTest):
    """An attempt can be held before it went out. Then the journal itself proves that it did nothing."""

    def limited(self, turn):
        return Limited(int(self.clock()), reset=int(self.clock()) + 60, session="a")

    def test_a_retry_needs_no_word_once_the_reason_is_gone(self):
        job = self.job(FLOW, {("author", 1, 1): self.limited}, {("author", 1, 1): Running()})
        job.run()
        self.assertIn("Attempt 1 was not over", views.status(job)["waiting_for"][0])
        for confirmed in (None, "I looked"):
            with self.assertRaisesRegex(Hold, "Attempt 1 was not over"):
                job.retry("author", confirmed=confirmed)
        self.assertRaisesRegex(Hold, "Use retry or drop", job.settle, "author")
        self.agents.evidence[("author", 1, 1)] = self.limited
        self.assertEqual(job.retry("author", check=True), dict(
            role="author", attempt=job.state()["active"]["author"]["id"], evidence="unsent"))
        job.retry("author")
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual([turn.attempt for turn in self.agents.of("author")], [1, 3, 1])
        self.assertTrue(views.verify(job)["verified"])

    def test_the_attempt_before_it_is_still_looked_at(self):
        """The second attempt never went out. The first one ends after all, right before the third."""
        job = self.job(FLOW, {("author", 1, 1): self.limited}, {("author", 1, 1): Running()})
        job.run()
        self.agents.evidence[("author", 1, 1)] = self.limited
        job.retry("author")
        self.agents.evidence[("author", 1, 1)] = done("ok", "It had worked.")
        self.assertEqual(job.run()["active"]["author"]["status"], "held")
        self.assertIn("Attempt 1 was not over", views.status(job)["waiting_for"][0])
        self.assertEqual(len(self.agents.calls), 1)


class Interrupt(JobTest):
    def test_only_a_running_attempt_can_be_interrupted(self):
        job = self.job(FLOW)
        self.assertRaises(Hold, job.interrupt, "author")
        stopped = []
        self.agents.interrupt = lambda turn, force: stopped.append((turn.role, force))

        def hang(turn):
            self.reopen(job).interrupt("author", force=True)
            raise OSError("terminated")

        self.agents.table = {("author", 1): hang}
        self.assertEqual(job.run()["active"]["author"]["status"], "held")
        self.assertEqual(stopped, [("author", True)])


class Restore(JobTest):
    def test_the_work_goes_back_and_nothing_is_lost(self):
        def spoil(turn):
            (turn.work / "draft.txt").write_text("half finished")
            (turn.work / "scrap").write_text("junk")
            raise OSError("exit 1")

        place = self.base / "place"
        place.mkdir()
        (place / "draft.txt").write_text("accepted")
        job = self.job(TEAM, {("writer", 1, 1): spoil}, work=place)
        job.run()
        with exclusive(job.root / "driver.lock"):
            self.assertRaises(Pending, job.restore)
        job.restore()
        self.assertEqual({p.name: p.read_text() for p in place.iterdir()}, {"draft.txt": "accepted"})
        kept, = job.root.glob("replaced-*")
        self.assertEqual((kept / "draft.txt").read_text(), "half finished")
        with self.assertRaisesRegex(Hold, "already matches"):
            job.restore()
        job.retry("writer", confirmed="The files are back")
        self.assertEqual(job.run()["phase"], "approved")

    def test_a_review_does_not_begin_on_changed_files(self):
        job = self.job(TEAM)
        while job.state()["phase"] != "review":
            job.run(once=True)
        (job.root / "work/late.txt").write_text("edited by hand")
        with self.assertRaisesRegex(Hold, "Run restore"):
            job.run()
        self.assertEqual(len(self.agents.of("arbiter")), 1)
        job.restore()
        self.assertEqual(job.run()["phase"], "approved")

    def test_only_a_team_records_its_files(self):
        self.assertRaises(Hold, self.job(FLOW).restore)

    def test_files_stay_while_an_attempt_may_still_use_them(self):
        job = self.job(TEAM, {"writer": lambda turn: (
            (turn.work / "partial").write_text("x"), Running())[1]}, {"writer": Running()})
        self.assertEqual(self.leave(job)["active"]["writer"]["status"], "running")
        with self.assertRaisesRegex(Hold, "running turns"):
            job.restore()
        self.assertTrue((job.root / "work/partial").exists())


if __name__ == "__main__":
    unittest.main()
