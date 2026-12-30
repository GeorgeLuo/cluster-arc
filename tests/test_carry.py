"""A conversation can take a seat in any new job. The original stays where it was."""
import unittest

from cluster_arc import Hold, Job, Pending, views
from cluster_arc.records import exclusive, scan
from support import DESK, FLOW, TEAM, JobTest, done, plan, routine


class Carry(JobTest):
    def setUp(self):
        super().setUp()
        self.desk = self.job(DESK, {"reviewer": done(text="Noted.", position={"end": 4})}, name="office")
        self.desk.ask("reviewer", b"Remember the number seven.")
        self.desk.run()
        self.known = self.agents.calls[0].id[:8]
        self.source, self.forks = self.desk, []
        self.fork = lambda *about: ("copy-" + about[-1], {"end": 9})
        self.agents.fork = self._fork

    def _fork(self, *about):
        self.forks.append(about)
        with self.assertRaises(Pending), exclusive(self.source.root / "control.lock"):
            pass    # Nobody can ask the member while its conversation is copied.
        return self.fork(*about)

    def seat(self, sample, name="next", member="reviewer", source=None, role="arbiter", **options):
        self.source = source or self.desk
        self.agents.calls.clear()
        self.agents.table.clear()
        if sample["kind"] == "team":
            options.setdefault("goal", b"The goal.")
        return Job.create(self.base / name, sample, adapter=self.agents, clock=self.clock,
                          wait=self.clock.wait, carry={role: (self.source, member)}, **options)

    def test_a_retained_member_becomes_the_arbiter_of_a_new_team(self):
        before = scan(self.desk.root)
        team = self.seat(TEAM)
        self.assertEqual(self.forks, [("reviewer", "reviewer-" + self.known, {"end": 4}, team.root,
                                       "arbiter")])
        self.assertEqual((self.agents.calls, scan(self.desk.root)), ([], before))
        self.assertEqual(views.status(team)["carried"], {"arbiter": "office:reviewer"})
        self.assertEqual(team.run()["phase"], "approved")
        first, second = self.agents.of("arbiter")
        self.assertEqual((first.session, first.position), ("copy-arbiter", {"end": 9}))
        self.assertIn(b"What follows is a new assignment", first.prompt)
        self.assertNotIn(b"What follows is a new assignment", second.prompt)
        for role in ("lead", "writer"):
            self.assertIsNone(self.agents.of(role)[0].session)
            self.assertNotIn(b"earlier work", self.agents.of(role)[0].prompt)
        self.assertTrue(views.verify(team)["verified"])
        # Both go on, independent of each other.
        self.agents.table["reviewer"] = done(text="Seven.")
        for job, role, session in ((self.desk, "reviewer", "reviewer-" + self.known),
                                   (team, "arbiter", "copy-arbiter")):
            job.ask(role, b"Which number?")
            job.run()
            self.assertEqual(self.agents.calls[-1].session, session)

    def test_the_lead_learns_which_workers_bring_a_conversation(self):
        team = self.seat(TEAM, role="writer")
        team.run()
        first, second = self.agents.of("lead")
        self.assertIn(b"bring a conversation from earlier work: writer.", first.prompt)
        self.assertNotIn(b"bring a conversation", second.prompt)
        self.assertEqual(self.agents.of("writer")[0].session, "copy-writer")

    def test_a_whole_cluster_moves_in_from_another_controller(self):
        """Its conversations are admitted to a desk, then take their seats around the same checkout."""
        place = self.base / "checkout"
        (place / ".git").mkdir(parents=True)
        (place / "model.py").write_text("half done")
        names = ("lead", "dynamics", "survey", "runs")
        sample = plan(DESK, members={name: {"session": f"native-{name}", "profiles": {
            "default": {"model": "example"}}} for name in names})
        desk = self.job(sample, name="arrivals")
        self.source = desk
        self.agents.fork, owners = self._fork, {"lead", "runs"}

        def adopt(role, session):
            if role in owners:
                raise Hold("The old writer still runs")
            return {"end": session}

        self.agents.adopt = adopt
        for name in names:
            if name in owners:
                with self.assertRaisesRegex(Hold, "still runs"):
                    desk.admit(name)
                owners.discard(name)
            desk.admit(name)
        team = Job.create(self.base / "team", TEAM, adapter=self.agents, clock=self.clock, wait=self.clock.wait,
                          goal=b"Finish the model.", work=place, carry={name: (desk, name) for name in names})
        self.agents.table[("lead", 1)] = done("assign", workers=names[1:])
        self.assertEqual(team.run()["phase"], "approved")
        self.assertEqual({turn.role: (turn.session, turn.work) for turn in self.agents.calls if turn.number == 1},
                         {"arbiter": (None, place)} | {name: (f"copy-{name}", place) for name in names})
        self.assertIn(b"earlier work: dynamics, runs, survey.", self.agents.of("lead")[0].prompt)
        self.assertEqual([fork[:3] for fork in self.forks], [
            (name, f"native-{name}", {"end": f"native-{name}"}) for name in sorted(names)])
        self.assertEqual((place / "model.py").read_text(), "half done")
        self.assertTrue(views.verify(team)["verified"] and views.verify(desk)["verified"])

    def test_flows_and_desks_take_members_too(self):
        flow = self.seat(FLOW, name="flow", role="author")
        self.assertEqual(flow.run()["phase"], "done")
        self.assertEqual(self.agents.of("author")[0].session, "copy-author")
        with self.assertRaisesRegex(Hold, "cannot begin with a conversation"):
            self.seat(FLOW, name="fresh", role="editor")
        self.fork = lambda *about: ("back", None)
        desk = self.seat(DESK, name="desk", source=flow, member="author", role="reviewer")
        desk.ask("reviewer", b"What did you write?")
        desk.run()
        self.assertEqual((self.agents.calls[0].session, self.agents.calls[0].prompt),
                         ("back", b"What did you write?"))

    def test_a_carried_member_that_had_no_turn_can_still_be_asked(self):
        team = self.seat(TEAM, role="spare")
        self.assertEqual(team.run()["phase"], "approved")
        self.assertEqual(self.agents.of("spare"), [])
        team.ask("spare", b"Were you needed?")
        team.run()
        self.assertEqual(self.agents.calls[-1].session, "copy-spare")
        steps = dict(FLOW["steps"], spare={"role": "spare", "task": "Never reached.", "next": {"ok": "done"}})
        flow = self.seat(plan(FLOW, steps=steps, roles__spare=FLOW["roles"]["author"]), name="flow",
                         role="spare")
        self.assertEqual(flow.run()["phase"], "done")
        self.assertIn("spare", views.status(flow)["members"])

    def test_refusals_happen_before_anything_is_written(self):
        unfinished = self.job(TEAM, {"writer": OSError("lost")}, name="unfinished")
        unfinished.run()
        self.agents.fork = self._fork
        pending = self.job(plan(DESK, members__reviewer__session="native"), name="pending")
        silent = self.job(DESK, name="silent")
        self.desk.ask("reviewer", b"One more thing")
        for reason, options in (
                ("no conversation", dict(source=unfinished, member="lead")),
                ("no conversation", dict(source=pending)),
                ("no conversation", dict(source=silent)),
                ("no conversation", dict(member="ghost")),
                ("open question", dict()),
                ("cannot begin", dict(role="worker")),
                ("cannot begin", dict(role="operator")),
                ("lowercase", dict(role="../up"))):
            with self.subTest(options=options), self.assertRaisesRegex(Hold, reason):
                self.seat(TEAM, **options)
            self.assertFalse((self.base / "next").exists())
        with self.assertRaisesRegex(Hold, "cannot begin"):
            self.seat(plan(TEAM, roles__arbiter=None))
        self.assertEqual(self.forks, [])

    def test_a_retired_member_has_left(self):
        self.desk.retire("reviewer", "Moved away")
        with self.assertRaisesRegex(Hold, "no conversation"):
            self.seat(TEAM)

    def test_one_conversation_cannot_fill_two_seats(self):
        self.fork = lambda *about: ("the same", None)
        with self.assertRaisesRegex(Hold, "cannot share"):
            Job.create(self.base / "two", TEAM, adapter=self.agents, goal=b"Goal.", carry={
                "arbiter": (self.desk, "reviewer"), "lead": (self.desk, "reviewer")})
        self.assertRaises(Hold, Job, self.base / "two")
        self.agents.table["lead"] = routine
        self.fork = lambda *about: ("copy-" + about[-1], None)
        two = Job.create(self.base / "both", TEAM, adapter=self.agents, goal=b"Goal.", carry={
            "arbiter": (self.desk, "reviewer"), "lead": (self.desk, "reviewer")})
        self.assertEqual(sorted(two.state()["sessions"]), ["arbiter", "lead"])


if __name__ == "__main__":
    unittest.main()
