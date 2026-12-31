"""Dispatch, parallel work, stops, corrections and independent approval."""
import threading
import unittest

from cluster_arc import Done, Hold, Job
from cluster_arc.records import digest
from support import TEAM, JobTest, Script, done, plan, routine
from test_turns import Machine


class Rounds(unittest.TestCase):
    """The pure rules of a review team."""

    def setUp(self):
        self.m = Machine(TEAM)

    def refuse(self, call, *args, **kwargs):
        before = self.m.s
        self.assertRaises(Hold, call, *args, **kwargs)
        self.assertEqual(self.m.s, before)

    def dispatched(self, *workers):
        self.m.play("dispatch")
        if workers:
            self.m.play("assign", workers=list(workers))
        return self.m

    def test_a_stop_goes_back_for_a_correction_and_then_passes(self):
        m = self.dispatched("writer")
        m.settle(m.start("writer"), "stop")
        lead = m.start(m.issue())
        self.assertEqual(m.rules.choices(m.s, m.turn(lead)), ("stop",))
        for choice in ("candidate", "assign"):
            self.refuse(m.settle, lead, choice)
        m.settle(lead, "stop")
        arbiter = m.start(m.issue())
        self.refuse(m.settle, arbiter, "approve")
        self.refuse(m.settle, arbiter, "dispatch", report=m.s["dispatches"][0]["report"])
        m.settle(arbiter, "dispatch")
        self.assertEqual((m.s["round"], m.s["fault"], m.s["reports"]), (2, None, {}))
        lead = m.start(m.issue())
        self.refuse(m.settle, lead, "candidate")
        m.settle(lead, "assign")
        self.assertEqual(m.turn("writer")["session"], m.s["sessions"]["writer"]["id"])
        self.assertEqual(m.turn("writer")["number"], 2)
        m.settle(m.start("writer"), "return")
        m.play("candidate")
        m.play("approve")
        self.assertEqual([stop["choice"] for stop in m.s["stops"]], ["stop", "candidate"])
        self.assertEqual(m.s["approval"]["by"], "arbiter")
        self.assertIsNone(m.rules.due(m.s))
        self.refuse(m.issue, "arbiter")

    def test_the_reviewer_can_reject_a_candidate(self):
        m = self.dispatched("writer")
        m.settle(m.start("writer"), "return")
        m.play("candidate")
        m.play("dispatch")
        self.assertEqual((m.s["phase"], m.s["round"]), ("work", 2))

    def test_the_lead_waits_for_every_worker(self):
        m = self.dispatched("one", "two", "three")
        for worker in ("two", "one"):
            m.settle(m.start(worker), "return")
            self.assertIsNone(m.rules.due(m.s))
            self.refuse(m.issue, "lead")
        m.settle(m.start("three"), "return")
        self.assertEqual(m.rules.due(m.s), "lead")
        self.assertEqual(sorted(m.s["reports"]), ["one", "three", "two"])

    def test_a_stop_keeps_waiting_workers_out_of_the_round(self):
        m = self.dispatched("one", "two", "three")
        m.start("one")
        m.start("two")
        m.limit("two")
        m.settle("one", "stop")
        self.assertEqual((m.s["active"], sorted(m.s["missing"])), ({}, ["three", "two"]))
        self.assertEqual(m.rules.due(m.s), "lead")

    def test_a_running_worker_still_settles_after_a_stop(self):
        m = self.dispatched("one", "two")
        m.start("one")
        m.start("two")
        m.settle("one", "stop")
        self.assertIsNone(m.rules.due(m.s))
        m.settle("two", "return")
        self.assertEqual(sorted(m.s["reports"]), ["one", "two"])
        self.assertTrue(m.s["fault"])

    def test_assignments_are_all_or_nothing(self):
        m = self.dispatched()
        lead = m.start(m.issue())
        for workers in ([], ["lead"], ["arbiter"], ["worker"], ["good", "Bad Name"], ["../up"]):
            with self.subTest(workers=workers):
                self.refuse(m.settle, lead, "assign", workers=workers)
        self.refuse(m, "settle", **m.answer(lead, report=digest("r"), choice="assign",
                                            snapshot=digest("w")))
        self.refuse(m.settle, lead, "stop", snapshot=None)
        self.refuse(m, "restore", evidence=digest("the lead still works"))
        self.assertEqual(m.s["turns"], {"arbiter": 1, "lead": 1})

    def test_nobody_acts_out_of_turn(self):
        m = self.m
        self.refuse(m.issue, "lead")
        self.refuse(m.issue, "writer")
        arbiter = m.start(m.issue())
        for choice in ("approve", "assign", "return"):
            self.refuse(m.settle, arbiter, choice)
        m.settle(arbiter, "dispatch")
        self.refuse(m.issue, "arbiter")
        m.play("assign")
        self.refuse(m.settle, m.start("writer"), "approve")

    def test_a_review_must_leave_the_work_alone(self):
        m = self.dispatched("writer")
        m.settle(m.start("writer"), "return")
        m.play("candidate")
        self.refuse(m, "issue", role="arbiter", request=digest("r"), notes=[],
                    snapshot=digest("edited since"))
        arbiter = m.start(m.issue())
        self.refuse(m.settle, arbiter, "approve", snapshot=digest("edited by the reviewer"))
        m.settle(arbiter, "approve")
        self.assertEqual(m.s["approval"]["snapshot"], m.s["stops"][-1]["snapshot"])

    def test_one_unexplained_attempt_closes_the_round(self):
        m = self.dispatched("one", "two", "three")
        m.start("one")
        m.start("two")
        m("hold", **m.at("one"), evidence=digest("?"))
        self.refuse(m.start, "three")
        m.settle("two", "return")
        m.retry("one")
        m.settle(m.start("one"), "return")
        m.settle(m.start("three"), "return")
        self.assertEqual(m.rules.due(m.s), "lead")

    def test_a_dropped_worker_is_reported_as_missing(self):
        m = self.dispatched("one", "two")
        m.start("one")
        m("hold", **m.at("one"), evidence=digest("?"))
        m("drop", **m.at("one"), evidence=digest("gone"))
        m.settle(m.start("two"), "return")
        self.assertEqual(m.s["missing"], ["one"])
        m.play("assign", workers=["one"])
        self.assertEqual(m.s["missing"], [])

    def test_an_unread_result_can_be_taken_back_while_paused(self):
        m = self.dispatched("writer")
        m.settle(m.start("writer"), "return")
        turn = m.s["latest"]["writer"]
        back = dict(role="writer", id=turn["id"], evidence=digest("tools were broken"), proven=False,
                    discard=turn["session"])
        self.refuse(m, "retry", **back)
        m("pause")
        self.refuse(m, "retry", **(back | dict(id=digest("other"))))
        self.refuse(m, "retry", **(back | dict(role="lead")))
        m("retry", **back)
        again = m.turn("writer")
        self.assertEqual((again["request"], again["number"], again["session"]),
                         (turn["request"], 1, None))
        self.assertNotIn("report", again)
        self.assertEqual((m.s["reports"], m.s["unread"]), ({}, []))
        self.assertTrue(m.s["paused"], "a retry never lifts a pause")
        self.refuse(m.start, "writer")
        m("resume")
        self.assertIsNone(m.rules.due(m.s), "the lead must wait for the new result")
        self.refuse(m.settle, m.start("writer"), "return", session=turn["session"])
        m.settle("writer", "return")
        m.issue()
        self.assertEqual(m.s["unread"], [])
        m.start("lead")
        m.settle("lead", "candidate")
        m("pause")
        self.refuse(m, "retry", **(back | dict(id=m.s["latest"]["writer"]["id"])))

    def test_only_members_of_an_approved_team_answer_questions(self):
        m = self.dispatched("writer")
        self.refuse(m, "ask", key="q", role="lead", request=digest("q"), profile="default")
        m.settle(m.start("writer"), "return")
        m.play("candidate")
        m.play("approve")
        approval = m.s["approval"]
        self.refuse(m, "ask", key="q", role="stranger", request=digest("q"), profile="default")
        m("ask", key="q", role="writer", request=digest("q"), profile="default")
        self.refuse(m, "ask", key="q", role="writer", request=digest("other"), profile="default")
        m.settle(m.start("writer"))
        self.assertEqual(m.s["asks"]["q"]["status"], "answered")
        self.assertEqual((m.s["phase"], m.s["approval"]), ("approved", approval))


class OperatorSeat(unittest.TestCase):
    """An empty arbiter seat makes the operator the judge, round after round."""

    def setUp(self):
        self.m = Machine(plan(TEAM, roles__arbiter=None))

    def decide(self, choice, work=None):
        self.m("decide", choice=choice, report=digest(["note", self.m.s["seq"]]),
               snapshot=work or self.m.s["snapshot"])

    def test_dispatch_amend_and_approve(self):
        m = self.m
        self.assertIsNone(m.rules.due(m.s))
        self.assertRaises(Hold, self.decide, "approve")
        self.decide("dispatch")
        m.play("assign")
        self.assertRaises(Hold, self.decide, "dispatch")
        m.settle(m.start("writer"), "stop")
        m.play("stop")
        self.assertRaises(Hold, self.decide, "approve")
        self.decide("dispatch", work=digest("edited by hand between rounds"))
        self.assertEqual((m.s["round"], m.s["snapshot"]),
                         (2, digest("edited by hand between rounds")))
        m.play("assign")
        m.settle(m.start("writer"), "return")
        m.play("candidate")
        self.assertRaises(Hold, self.decide, "approve", digest("not what the lead showed"))
        self.decide("approve")
        self.assertEqual(m.s["approval"]["by"], "operator")

    def test_an_agent_in_the_seat_cannot_be_overruled(self):
        self.m = Machine(TEAM)
        self.assertRaises(Hold, self.decide, "dispatch")


class Origin(unittest.TestCase):
    """What a duplicated team may and may not reuse."""

    def setUp(self):
        self.members = {role: digest(["old", role]) for role in ("arbiter", "lead", "writer")}

    def child(self, *carry, **kept):
        source = dict(job="first", role="any", receipt=digest("head"))
        carried = {role: dict(id=self.members[role], position=None, counter=None, source=source) | kept
                   for role in carry}
        return Machine(TEAM, carry=carried, origin=dict(
            name="first", approval=digest("approved"), members=self.members))

    def test_a_carried_member_must_continue_its_conversation(self):
        m = self.child("arbiter")
        arbiter = m.start(m.issue())
        self.assertEqual(m.turn(arbiter)["session"], self.members["arbiter"])
        with self.assertRaises(Hold):
            m.settle(arbiter, "dispatch", session=digest("replacement"))
        m.settle(arbiter, "dispatch")

    def test_a_fresh_role_cannot_pick_up_an_old_conversation(self):
        m = self.child("arbiter")
        m.play("dispatch")
        lead = m.start(m.issue())
        self.assertIsNone(m.turn(lead)["session"])
        for old in self.members.values():
            with self.assertRaises(Hold):
                m.settle(lead, "assign", session=old)
        m.settle(lead, "assign")

    def test_a_carried_worker_continues_when_the_lead_names_it(self):
        m = self.child("writer")
        m.play("dispatch")
        m.play("assign", workers=["writer", "new"])
        self.assertEqual(m.turn("writer")["session"], self.members["writer"])
        self.assertIsNone(m.turn("new")["session"])

    def test_a_forked_conversation_may_have_a_new_handle(self):
        m = self.child("lead", id=digest("copy of the lead"))
        m.play("dispatch")
        self.assertEqual(m.turn(m.issue())["session"], digest("copy of the lead"))

    def test_names_that_are_no_member_of_a_team(self):
        for role in ("worker", "operator"):
            self.members[role] = digest(role)
            self.assertRaises(Hold, self.child, role)
        self.assertRaises(Hold, self.child, "lead", source=None, extra=1)
        self.assertRaises(Hold, self.child, "lead", "writer", id=digest("one for two"))
        seat = dict(id=digest("a"), position=None, counter=None, source={})
        self.assertRaises(Hold, Machine, plan(TEAM, roles__arbiter=None), carry={"arbiter": seat})


class Plans(unittest.TestCase):
    def test_plans_that_cannot_work(self):
        for changes in (dict(roles__lead=None), dict(roles__worker={}), dict(parallel=0),
                        dict(window="5h"), dict(max_turns=0), dict(ignore=".git"),
                        dict(roles__extra={"profile": {"a": 1}}), dict(roles__lead__profile={}),
                        dict(roles__lead__backup=TEAM["roles"]["lead"]["profile"]),
                        dict(command="sh")):
            with self.subTest(changes=changes), self.assertRaises(Hold):
                Machine(plan(TEAM, **changes))


class Running(JobTest):
    """The same rules with real directories, requests and agents."""

    def test_what_each_role_is_told(self):
        job = self.job(TEAM, {("lead", 1): done("assign", workers=("ann", "bob"))},
                       goal=b"Write a limerick.")
        job.run()
        first, review = self.agents.of("arbiter")
        self.assertIn(b"Write a limerick.", first.prompt)
        self.assertNotIn(b"Write a limerick.", review.prompt, "the conversation has it already")
        self.assertIn(b"From ann.", review.prompt)
        self.assertEqual((first.choices, review.choices), (("dispatch",), ("dispatch", "approve")))
        lead = self.agents.of("lead")[0]
        self.assertIn(b"dispatch 1", lead.prompt)
        self.assertNotIn(b"Write a limerick.", lead.prompt)
        ann, bob = self.agents.of("ann")[0], self.agents.of("bob")[0]
        self.assertIn(b"Work on ann.", ann.prompt)
        self.assertNotIn(b"Work on bob.", ann.prompt)
        self.assertEqual({turn.work for turn in self.agents.calls}, {job.root / "work"})
        self.assertEqual(len({turn.code for turn in self.agents.calls}), 6)

    def test_a_dispatch_is_sent_once_per_conversation_and_round(self):
        job = self.job(TEAM, {("arbiter", 1): done("dispatch", "Long dispatch one."),
                              ("arbiter", 2): done("dispatch", "Long dispatch two."),
                              ("lead", 2): done("assign", workers=("writer", "late"))})
        job.run()
        text = {key: [b"Long dispatch" in turn.prompt for turn in self.agents.of(key)]
                for key in ("lead", "writer", "late")}
        self.assertEqual(text["lead"], [True, False, False, True, False])
        self.assertEqual((text["writer"], text["late"]), ([True, False, True], [True]))
        path = min((job.root / "reports").glob("*arbiter-dispatch.md"))
        self.assertIn(str(path).encode(), self.agents.of("lead")[1].prompt)

    def test_a_stop_as_the_lead_and_the_arbiter_see_it(self):
        both = threading.Barrier(2, timeout=60)
        job = self.job(TEAM, {("lead", 1): done("assign", workers=("ann", "bob")),
                              ("ann", 1): lambda turn: (both.wait(), done(
                                  "stop", "The rules contradict each other.")(turn))[1],
                              ("bob", 1): lambda turn: (both.wait(), OSError("lost"))[1]})
        job.run()
        job.drop("bob", "It hung")
        self.assertEqual(job.run()["phase"], "approved")
        lead, arbiter = self.agents.of("lead")[1], self.agents.of("arbiter")[1]
        for text in ("report of ann (stop)", "The rules contradict each other.", "A worker stopped this round",
                     "did not finish: bob", "Begin your final answer with this line"):
            self.assertIn(text, lead.prompt.decode())
        self.assertEqual((lead.choices, arbiter.choices), (("stop",), ("dispatch",)))
        self.assertIn(b"Round 1 ended with stop", arbiter.prompt)
        self.assertEqual(job.state()["round"], 2)

    def test_the_lead_learns_which_workers_remember_nothing(self):
        """It would go on writing tasks that lean on a conversation which is gone."""
        job = self.job(plan(TEAM, roles__arbiter=None), {
            ("lead", 1): done("assign", workers=("ann", "bob", "cid")), ("lead", 3): done("assign", workers=("ann",))})
        job.decide("dispatch", b"Begin.")
        job.run()
        job.pause()
        job.swap("ann", {"model": "new"}, history=True, include_inputs=True)
        job.swap("bob", {"model": "new"})
        job.resume()
        job.decide("dispatch", b"Go on.")
        job.run()
        _, before, told, after = (turn.prompt.decode() for turn in self.agents.of("lead"))
        self.assertNotIn("remember nothing", before)
        self.assertIn("remember nothing: ann (a new agent, who gets a log of the seat), bob. Give them all", told)
        self.assertIn("remember nothing: bob. Give them all", after)

    def test_a_new_arbiter_reads_what_the_lead_was_asked(self):
        job = self.job(TEAM, {("arbiter", 1): done("dispatch", "Two lines, no rhymes.")})
        while job.state()["phase"] != "review":
            job.run(once=True)
        job.pause()
        job.swap("arbiter", {"model": "new"})
        job.resume()
        self.assertEqual(job.run()["phase"], "approved")
        prompt = self.agents.of("arbiter")[1].prompt
        for part in (b"The goal.", b"What the lead was asked in round 1", b"Two lines, no rhymes.", b"From writer."):
            self.assertIn(part, prompt)

    def test_a_plan_can_change_between_turns(self):
        job = self.job(TEAM)
        job.run(once=True)
        job.pause()
        self.assertRaises(Hold, job.configure, plan(TEAM, parallel=0))
        job.configure(plan(TEAM, roles__lead__profile={"model": "larger"}, parallel=1))
        job.resume()
        job.run()
        self.assertEqual({turn.profile["model"] for turn in self.agents.of("lead")}, {"larger"})

    def test_reports_are_readable_files_in_order(self):
        job = self.job(TEAM)
        job.run()
        names = sorted(path.name for path in (job.root / "reports").iterdir())
        self.assertEqual([name.split("-", 1)[1] for name in names], [
            "arbiter-dispatch.md", "lead-assign.md", "writer-return.md", "lead-candidate.md",
            "arbiter-approve.md"])
        (job.root / "reports" / names[2]).unlink()
        self.reopen(job).run()
        self.assertTrue((job.root / "reports" / names[2]).exists(), "copies can be written again")

    def test_large_reports_are_passed_by_reference(self):
        job = self.job(TEAM, {"writer": done(text="x" * 20_000)})
        job.run()
        lead = self.agents.of("lead")[1]
        self.assertLess(len(lead.prompt), 10_000)
        path = next((job.root / "reports").glob("*writer-return.md"))
        self.assertIn(str(path).encode(), lead.prompt)
        self.assertEqual(path.read_text(), "x" * 20_000)

    def test_inputs_are_copied_and_pinned(self):
        given = self.base / "material"
        given.mkdir()
        (given / "spec.md").write_text("Rule 1")
        job = self.job(TEAM, inputs=given)
        (given / "spec.md").write_text("Rule 2")
        self.assertEqual((job.root / "inputs/spec.md").read_text(), "Rule 1")
        job.run(once=True)
        (job.root / "inputs/spec.md").chmod(0o600)
        (job.root / "inputs/spec.md").write_text("Rule 3")
        with self.assertRaisesRegex(Hold, "inputs changed"):
            job.run()

    def test_work_in_an_existing_directory(self):
        place = self.base / "checkout"
        (place / ".git").mkdir(parents=True)
        (place / "code.py").write_text("one")

        def edit(turn):
            (turn.work / "code.py").write_text("two")
            (turn.work / ".git/index").write_text("touched")
            return routine(turn)

        job = self.job(TEAM, {"writer": edit, ("arbiter", 2): lambda turn: (
            (turn.work / ".git/index").write_text("read by git status"), routine(turn))[1]}, work=place)
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual((place / "code.py").read_text(), "two")
        self.assertFalse((job.root / "work").exists())
        for turn in self.agents.calls:
            self.assertEqual(turn.work, place)
            self.assertIn(f"Working directory: {place}.", turn.prompt.decode())
        for reason, root, options in (
                ("outside its working", place / "nested", dict(work=place)),
                ("does not exist", self.base / "new", dict(work=self.base / "absent")),
                ("Expected bytes", self.base / "new", dict(goal="text"))):
            with self.assertRaisesRegex(Hold, reason):
                Job.create(root, TEAM, adapter=Script(), **(dict(goal=b"x") | options))
            self.assertFalse(root.exists())

    def test_the_operator_seat_from_dispatch_to_approval(self):
        job = self.job(plan(TEAM, roles__arbiter=None))
        self.assertEqual(job.run()["seq"], 1, "nothing is due without a dispatch")
        job.decide("dispatch", b"Round one.")
        s = job.run()
        self.assertEqual(s["phase"], "review")
        self.assertIn(b"Round one.", self.agents.of("lead")[0].prompt)
        job.decide("dispatch", b"Round two, with an amendment.")
        job.run()
        self.assertIn(b"with an amendment", self.agents.of("lead")[2].prompt)
        self.assertEqual(self.agents.of("lead")[2].session, self.agents.of("lead")[0].session or
                         f"lead-{self.agents.of('lead')[0].id[:8]}")
        self.assertEqual(job.decide("approve", b"Good.")["phase"], "approved")
        self.assertEqual(self.agents.of("arbiter"), [])

    def test_decisions_made_through_a_tool_need_no_text_format(self):
        def tool(turn):
            if turn.role == "lead" and "candidate" not in turn.choices:
                return Done("lead-1", turn.profile, "Two people should do this.", choice="assign",
                            tasks={"ann": "First half.", "bob": "Second half."})
            return routine(turn)

        job = self.job(TEAM, {"lead": tool})
        self.assertEqual(job.run()["phase"], "approved")
        self.assertIn(b"Second half.", self.agents.of("bob")[0].prompt)
        for name, answer in (("unknown", dict(choice="merge")), ("empty", dict(choice="assign", tasks={})),
                             ("reserved", dict(choice="assign", tasks={"lead": "x"}))):
            job = self.job(TEAM, {("lead", 1, 1): lambda turn: Done("lead-1", turn.profile, "x", **answer)},
                           name=name)
            self.assertEqual(job.run()["phase"], "approved")
            self.assertIn(b"could not be used", self.agents.of("lead")[1].prompt)


if __name__ == "__main__":
    unittest.main()
