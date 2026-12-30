"""Questions to retained conversations: idempotent, ordered and independent."""
import threading
import time
import unittest

from cluster_arc import Continue, Hold, Limited, Pending, views
from cluster_arc.records import digest
from support import DESK, FLOW, TEAM, JobTest, done, plan
from test_turns import Machine

PAIR = plan(DESK, members__second={"profiles": {"default": {"model": "x"}}})


def echo(turn):
    return done(text=f"{turn.role} heard: {turn.prompt.decode()}", position={"turns": turn.number})(turn)


class Questions(JobTest):
    def desk(self, sample=DESK, table=None, **options):
        return self.job(sample, {"reviewer": echo, "second": echo} | (table or {}), **options)

    def ask(self, job, role, text, **options):
        key, _ = job.ask(role, text.encode(), **options)
        job.run()
        return job.answer(key)

    def test_follow_ups_continue_the_same_conversation(self):
        job = self.desk()
        self.assertEqual(self.ask(job, "reviewer", "First?"), "reviewer heard: First?")
        self.assertEqual(self.ask(self.reopen(job), "reviewer", "Second?"), "reviewer heard: Second?")
        one, two = self.agents.calls
        self.assertIsNone(one.session)
        self.assertEqual((two.session, two.position), (f"reviewer-{one.id[:8]}", {"turns": 1}))
        self.assertEqual(two.prompt, b"Second?", "a question is delivered word for word")

    def test_the_same_request_is_never_paid_for_twice(self):
        job = self.desk()
        for _ in range(3):
            self.assertEqual(self.ask(job, "reviewer", "Once?", key="q1"), "reviewer heard: Once?")
        self.assertEqual(len(self.agents.calls), 1)
        for role, text, more in (("reviewer", b"Changed?", {}), ("reviewer", b"Once?", {"profile": "careful"})):
            self.assertRaises(Hold, job.ask, role, text, key="q1", **more)
        self.assertRaises(Hold, job.ask, "reviewer", b"x", key="../q")

    def test_questions_queue_in_order_for_one_member(self):
        job = self.desk()
        for index in range(3):
            job.ask("reviewer", f"Number {index}".encode(), key=f"q{index}")
        self.assertRaises(Pending, job.answer, "q0")
        self.assertEqual([item["status"] for item in job.state()["asks"].values()],
                         ["open", "queued", "queued"])
        job.run()
        self.assertEqual([turn.prompt for turn in self.agents.calls],
                         [b"Number 0", b"Number 1", b"Number 2"])

    def test_a_held_member_does_not_block_another(self):
        job = self.desk(PAIR, {("reviewer", 1): OSError("lost connection")})
        job.ask("reviewer", b"First?", key="a")
        job.ask("reviewer", b"Next?", key="b")
        job.ask("second", b"Hello?", key="c")
        job.run()
        self.assertEqual(job.answer("c"), "second heard: Hello?")
        with self.assertRaisesRegex(Hold, "settle, retry or drop"):
            job.answer("a", wait=True)
        job.drop("reviewer", "The answer is no longer needed")
        job.run()
        self.assertEqual(job.answer("b"), "reviewer heard: Next?")
        self.assertRaises(Hold, job.answer, "a")
        self.assertRaises(Hold, job.answer, "unknown")

    def test_any_number_of_members_answers_at_the_same_time(self):
        names = [f"m{i}" for i in range(7)]
        together = threading.Barrier(len(names))    # Nobody gets past it alone.
        job = self.job(plan(DESK, members={name: DESK["members"]["reviewer"] for name in names}),
                       {name: lambda turn: (together.wait(10), echo(turn))[1] for name in names})
        for name in names:
            job.ask(name, b"All here?", key=name)
        job.run()
        self.assertEqual([job.answer(name) for name in names], [f"{name} heard: All here?" for name in names])

    def test_named_profiles_share_one_conversation(self):
        job = self.desk()
        self.ask(job, "reviewer", "Quick?")
        self.ask(job, "reviewer", "Hard?", profile="careful")
        profiles = DESK["members"]["reviewer"]["profiles"]
        self.assertEqual([turn.profile for turn in self.agents.calls],
                         [profiles["default"], profiles["careful"]])
        self.assertIsNotNone(self.agents.calls[1].session)
        self.assertRaises(Hold, job.ask, "reviewer", b"x", profile="reckless")

    def test_long_answers_come_in_segments(self):
        job = self.desk(table={("reviewer", 1, 1): lambda turn: Continue("r", turn.profile)})
        key, _ = job.ask("reviewer", b"Write a long review.")
        job.run()
        self.assertEqual(len(self.agents.calls), 2)
        self.assertIn(b"same assignment", self.agents.calls[1].prompt)
        self.assertEqual(self.agents.calls[1].session, "r")
        self.assertIn("reviewer heard", job.answer(key))

    def test_input_limits(self):
        job = self.desk()
        for bad in (b"", b"  \n", b"\xff", b"a\0b", b"x" * (256 * 1024 + 1)):
            self.assertRaises(Hold, job.ask, "reviewer", bad)
        for role in ("nobody", "../reviewer", ""):
            self.assertRaises(Hold, job.ask, role, b"Hello?")
        self.assertEqual(job.state()["seq"], 1)

    def test_a_paused_desk_keeps_the_question(self):
        job = self.desk()
        job.pause()
        key, _ = job.ask("reviewer", b"Later?")
        job.run()
        self.assertEqual(self.agents.calls, [])
        with self.assertRaisesRegex(Pending, "stays queued"):
            job.answer(key, wait=True)
        job.resume()
        job.run()
        self.assertEqual(job.answer(key), "reviewer heard: Later?")

    def test_waiting_through_a_usage_limit_says_so(self):
        job = self.desk(table={("reviewer", 1, 1): lambda turn: Limited(int(self.clock()), reset=int(
            self.clock()) + 60)})
        key, _ = job.ask("reviewer", b"Patience?")
        events, waits = [], []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 1:
                job.run(once=True)
            if len(waits) == 3:
                self.clock.ahead += 60
                job.run()

        client = self.reopen(job)
        client.wait, client.notify = wait, events.append
        job.wait = lambda seconds: time.sleep(0.001)
        self.assertEqual(client.answer(key, wait=True), "reviewer heard: Patience?")
        self.assertEqual(sum(event["event"] == "usage limit" for event in events), 1)

    def test_the_status_lists_only_what_is_still_waiting(self):
        job = self.desk()
        self.ask(job, "reviewer", "Done?")
        for key in ("one", "two"):
            job.ask("reviewer", key.encode(), key=key)
        self.assertEqual(views.status(job)["questions"],
                         {"answered": 1, "waiting": {"one": "reviewer", "two": "reviewer"}})
        self.agents.table["reviewer"] = OSError("lost")
        job.run()
        job.drop("reviewer", "Never mind")
        self.assertEqual(views.status(job)["questions"], {"answered": 1, "waiting": {"two": "reviewer"}})

    def test_waiting_without_a_driver_gives_up(self):
        job = self.desk()
        key, _ = job.ask("reviewer", b"Anyone?")
        with self.assertRaisesRegex(Hold, "Nobody drives"):
            job.answer(key, wait=True)

    def test_a_finished_flow_or_team_answers_too(self):
        for sample, role in ((FLOW, "author"), (TEAM, "writer")):
            with self.subTest(kind=sample["kind"]):
                job = self.job(sample, name=sample["kind"])
                self.assertRaises(Hold, job.ask, role, b"Too early?")
                s = job.run()
                key, _ = job.ask(role, b"What did you do?")
                job.run()
                self.assertEqual(job.answer(key), f"From {role}.")
                self.assertEqual(self.agents.calls[-1].session, self.agents.of(role)[-2].session or
                                 f"{role}-{self.agents.of(role)[-2].id[:8]}")
                self.assertEqual(job.state()["approval"], s["approval"])
        self.assertRaises(Hold, self.job(FLOW, name="again").ask, "editor", b"I start fresh")


class Membership(JobTest):
    """Adding members, taking over existing conversations, and giving them up."""

    def test_an_existing_conversation_waits_for_its_old_writer(self):
        sample = plan(DESK, members__reviewer__session="native-7")
        job = self.job(sample, {"reviewer": echo})
        self.assertNotIn(b"native-7", job.path.read_bytes(), "the journal has only a digest")
        self.assertRaises(Hold, job.ask, "reviewer", b"Ready?")
        self.assertRaises(Hold, job.admit, "reviewer")
        self.agents.adopt = lambda role, session: self.fail("wrong") if session != "native-7" else {"at": 9}
        job.admit("reviewer")
        self.assertRaises(Hold, job.admit, "reviewer")
        job.ask("reviewer", b"Ready?")
        job.run()
        turn, = self.agents.calls
        self.assertEqual((turn.session, turn.position), ("native-7", {"at": 9}))

    def test_a_busy_old_writer_keeps_the_member_pending(self):
        job = self.job(plan(DESK, members__reviewer__session="native-7"))

        def busy(role, session):
            raise Hold("The other controller still runs")

        self.agents.adopt = busy
        with self.assertRaisesRegex(Hold, "still runs"):
            job.admit("reviewer")
        self.assertEqual(job.state()["roster"]["reviewer"]["status"], "pending")

    def test_enroll_and_retire(self):
        job = self.job(DESK, {"late": echo})
        job.enroll("late", {"profiles": {"default": {"model": "y"}}})
        self.assertRaises(Hold, job.enroll, "odd", {"profiles": {}})
        self.assertRaises(Hold, job.admit, "late")
        key, _ = job.ask("late", b"Hello?")
        self.assertRaises(Hold, job.retire, "late", "Too early")
        job.run()
        job.retire("late", "Moved to another desk")
        self.assertEqual(job.answer(key), "late heard: Hello?")
        self.assertRaises(Hold, job.ask, "late", b"Still there?")
        self.assertRaises(Hold, job.retire, "late", "Twice")

    def test_a_present_member_can_get_other_profiles(self):
        job = self.job(DESK, {"reviewer": echo})
        job.ask("reviewer", b"One")
        self.assertRaises(Hold, job.enroll, "reviewer", {"profiles": {"default": {"model": "new"}}})
        job.run()
        self.assertRaises(Hold, job.enroll, "reviewer", {
            "session": "another", "profiles": {"default": {"model": "new"}}})
        job.enroll("reviewer", {"profiles": {"default": {"model": "new"}}})
        self.assertRaises(Hold, job.ask, "reviewer", b"Two", profile="careful")
        job.ask("reviewer", b"Two")
        job.run()
        first, second = self.agents.calls
        self.assertEqual((second.profile, second.session), ({"model": "new"}, f"reviewer-{first.id[:8]}"))

    def test_a_member_can_leave_and_return(self):
        job = self.job(DESK, {"reviewer": echo})
        job.ask("reviewer", b"One")
        job.run()
        session = f"reviewer-{self.agents.calls[0].id[:8]}"
        member = {"session": session, "profiles": {"default": {"model": "m"}}}
        self.assertRaises(Hold, job.enroll, "other", member)
        job.retire("reviewer", "Works elsewhere for a while")
        job.enroll("reviewer", member)
        self.assertRaises(Hold, job.ask, "reviewer", b"Not admitted yet")
        self.agents.adopt = lambda role, session: {"end": 5}
        job.admit("reviewer")
        job.ask("reviewer", b"Two")
        job.run()
        self.assertEqual((self.agents.calls[1].session, self.agents.calls[1].position), (session, {"end": 5}))
        job.retire("reviewer", "Gone for good")
        job.enroll("reviewer", {"profiles": {"default": {"model": "m"}}})
        job.ask("reviewer", b"Who are you?")
        job.run()
        self.assertIsNone(self.agents.calls[2].session, "a new member under an old name starts fresh")
        self.assertTrue(views.verify(job)["verified"])

    def test_two_members_never_share_a_conversation(self):
        sample = plan(PAIR, members__reviewer__session=digest("a"), members__second__session=digest("a"))
        self.assertRaises(Hold, Machine, sample)
        m = Machine(plan(PAIR, members__reviewer__session=digest("a")))
        for role in ("reviewer",):
            m("admit", role=role, evidence=digest("free"), position=None)
        m("ask", key="q", role="second", request=digest("q"), profile="default")
        m.start("second")
        self.assertRaises(Hold, m.settle, "second", session=digest("a"))
        self.assertRaises(Hold, m, "note", role="reviewer", text=digest("has no question"))
        self.assertRaises(Hold, m.rules.role, m.s, "nobody")
        self.assertRaises(Hold, Machine, plan(DESK, members=["reviewer"]))


if __name__ == "__main__":
    unittest.main()
