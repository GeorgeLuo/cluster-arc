"""Workers that share one profile can each run at their own effort."""
import copy
import unittest

from cluster_arc import Done, Hold, Job, Limited, views
from cluster_arc.records import digest
from cluster_arc.team import RESERVED, check
from support import DESK, FLOW, TEAM, JobTest, done, plan
from test_turns import RULES, Machine

BASE = {"model": "example-builder", "effort": "medium", "options": {"color": "blue", "steps": [1, 2]}}
SPARE = {"model": "example-spare", "effort": "minimal"}


def team(efforts=None, **changes):
    sample = plan(TEAM, **({"roles__worker__profile": BASE} | changes))
    return sample if efforts is None else sample | dict(worker_efforts=efforts)


def at(level):
    return BASE | dict(effort=level)


class Plans(unittest.TestCase):
    def test_a_plan_can_name_efforts(self):
        for efforts in ({}, {"writer": "high"}, {"writer": "high", "tester": "level-2", "x_1": "low"}):
            with self.subTest(efforts=efforts):
                sample = team(efforts)
                before = copy.deepcopy(sample)
                self.assertIs(check(sample), sample)
                self.assertEqual(sample, before)
        check(team())

    def test_bad_efforts_are_refused(self):
        for efforts in (None, [], ["writer"], "high", 3, True, *({role: "high"} for role in RESERVED),
                        {"Writer": "high"}, {"": "high"}, {"../up": "high"}, {1: "high"}, {"a" * 65: "high"},
                        *({"writer": level} for level in (None, "", "High", "very high", " low", "low\n", 3,
                                                          True, ["high"], {"effort": "high"}, "a" * 65)),
                        {"writer": "high", "tester": None}):
            with self.subTest(efforts=efforts), self.assertRaises(Hold):
                check(team() | dict(worker_efforts=efforts))

    def test_the_resolved_profile_keeps_the_limits_of_any_profile(self):
        # {"model":"..."} takes 12 bytes around its value. The effort needs more than the room left.
        full = {"model": "m" * ((16 << 10) - 20)}
        check(team(roles__worker__profile=full))
        with self.assertRaisesRegex(Hold, "runtime settings"):
            check(team({"writer": "high"}, roles__worker__profile=full))
        with self.assertRaisesRegex(Hold, "backup needs another profile"):
            check(team({"writer": "low"}, roles__worker__backup=at("low")))
        check(team({"writer": "high"}, roles__worker__backup=at("low")))

    def test_only_teams_have_the_field(self):
        for sample in (FLOW, DESK):
            with self.subTest(kind=sample["kind"]), self.assertRaises(Hold):
                RULES[sample["kind"]].check(sample | dict(worker_efforts={"writer": "high"}))


class Resolution(unittest.TestCase):
    """The pure rules."""

    def machine(self, *args, **changes):
        self.m = Machine(team(*args, **changes))
        return self.m

    def resolved(self, role):
        return self.m.rules.worker_profile(self.m.s, role)

    def test_a_name_can_be_declared_before_its_first_task(self):
        m = self.machine({"later": "high"})
        before = copy.deepcopy(m.s)
        self.assertEqual(self.resolved("later"), at("high"))
        self.assertEqual(m.s, before)
        self.assertNotIn("later", {**m.s["turns"], **m.s["sessions"], **m.s["active"]})
        with self.assertRaisesRegex(Hold, "Unknown worker"):
            m.rules.role(m.s, "later")
        for role in ("stranger", *RESERVED):
            with self.subTest(role=role), self.assertRaisesRegex(Hold, "Unknown worker"):
                self.resolved(role)

    def test_one_assignment_gives_each_worker_its_own_profile(self):
        m = self.machine({"one": "high", "two": "low", "unused": "high"})
        opened = copy.deepcopy(m.s["plan"])
        m.play("dispatch")
        m.play("assign", workers=["one", "two", "three"])
        self.assertEqual({role: turn["profile"] for role, turn in m.s["active"].items()},
                         {"one": at("high"), "two": at("low"), "three": BASE})
        self.assertEqual(m.s["plan"], opened)
        self.assertEqual(m.rules.role(m.s, "one")["profile"], BASE)
        self.assertEqual({r: m.s["latest"][r]["profile"] for r in ("arbiter", "lead")},
                         {r: TEAM["roles"][r]["profile"] for r in ("arbiter", "lead")})
        self.assertNotIn("unused", m.s["turns"])

    def test_a_base_without_an_effort_gains_only_that(self):
        self.machine({"writer": "high"}, roles__worker__profile={"model": "plain"})
        self.assertEqual(self.resolved("writer"), {"model": "plain", "effort": "high"})

    def test_a_carried_worker_keeps_its_conversation(self):
        kept = {name: dict(id=digest(name), position=None, counter=None, source="old:" + name)
                for name in ("veteran", "other")}
        m = Machine(team({"veteran": "high"}), carry=kept)
        m.play("dispatch")
        m.play("assign", workers=["veteran", "other"])
        for role, wanted in (("veteran", at("high")), ("other", BASE)):
            turn = m.turn(role)
            self.assertEqual((turn["profile"], turn["session"], turn["fresh"]), (wanted, digest(role), False))

    def test_an_issued_turn_and_its_retries_keep_their_profile(self):
        m = self.machine({"writer": "low"})
        m.play("dispatch")
        m.play("assign")
        m("pause")
        with self.assertRaisesRegex(Hold, "unfinished"):
            m("configure", plan=team({"writer": "high"}))
        m("resume")
        self.assertEqual((m.turn("writer")["profile"], self.resolved("writer")), (at("low"), at("low")))
        m.start("writer")
        m("continue", **m.answer("writer"), request=digest("go on"), unreadable=False)
        m.retry(m.start("writer"))
        self.assertEqual(m.turn("writer")["profile"], at("low"))
        m.settle(m.start("writer"), "return")
        session, settled = m.s["sessions"]["writer"], m.s["latest"]["writer"]
        m("pause")
        m("configure", plan=team())
        m("resume")
        self.assertEqual((m.s["sessions"]["writer"], self.resolved("writer")), (session, BASE))
        m.play("assign")
        self.assertEqual((m.turn("writer")["profile"], m.turn("writer")["session"]), (BASE, session["id"]))
        self.assertEqual(m.s["latest"]["writer"], settled)
        self.assertEqual(settled["profile"], at("low"))

    def test_an_idle_worker_can_change_while_another_works(self):
        m = self.machine({"writer": "low", "later": "high"})
        m.play("dispatch")
        m.play("assign")
        for stage in ("issued", "running", "limited"):
            before = copy.deepcopy(m.s)
            with self.subTest(stage=stage), self.assertRaisesRegex(Hold, "unfinished"):
                m("configure", role="writer", effort="high")
            self.assertEqual(m.s, before)
            if stage == "issued":
                m.start("writer")
            elif stage == "running":
                m("configure", role="later", effort="low")
                self.assertEqual(m.turn("writer"), before["active"]["writer"])
                self.assertEqual(self.resolved("later"), at("low"))
                m.limit("writer")

    def test_a_controller_is_pointed_to_the_right_command(self):
        m = self.machine({"writer": "low"})
        for role in ("lead", "arbiter"):
            with self.assertRaisesRegex(Hold, f"profile of the {role} with swap or configure"):
                m("configure", role=role, effort="high")

    def test_invalid_or_mixed_controls_are_refused(self):
        m = self.machine({"writer": "low"})
        before = copy.deepcopy(m.s)
        for change in [dict(role="unknown"), *(dict(role=r) for r in RESERVED),
                       dict(plan=team()), dict(model="larger"), dict(effort=["high"]),
                       dict(effort=False), dict(effort="high\n")]:
            with self.subTest(change=change), self.assertRaises(Hold):
                m("configure", **(dict(role="writer", effort="high") | change))
        self.assertEqual(m.s, before)

    def test_a_backup_runs_as_written(self):
        m = self.machine({"writer": "high"}, roles__worker__backup=SPARE)
        m.play("dispatch")
        m.play("assign")
        m.limit(m.start("writer"))
        m.release("writer", now=0, backup=True, request=digest("take over"))
        self.assertEqual((m.turn("writer")["profile"], self.resolved("writer")), (SPARE, SPARE))
        m.settle(m.start("writer"), "return")
        with self.assertRaisesRegex(Hold, "backup"):
            m("configure", role="writer", effort="high")
        m.play("assign")
        self.assertEqual(m.turn("writer")["profile"], SPARE)


class Dispatch(JobTest):
    """Real jobs with scripted agents."""

    def test_adopt_four_conversations_and_start_just_the_fifth_on_assignment(self):
        old = ("lead", "ink", "paper", "type")
        workers = (*old[1:], "index")
        original = {r: ({"model": "planner"} if r == "lead" else at("ultra")) for r in old}
        desk = self.job(plan(DESK, members={
            r: dict(session="old-" + r, profiles={"default": original[r]}) for r in old
        }), name="handover")
        self.agents.adopt = lambda r, session: {"end": 7, "last": original[r]}
        self.agents.fork = lambda r, session, pos, target, role: (session, pos)
        for role in old:
            desk.admit(role)
        inherited = desk.state()["sessions"]
        levels = {r: "xhigh" for r in old[1:]} | {"index": "ultra"}
        sample = team(levels, roles__arbiter=None, roles__lead__profile=original["lead"])
        job = Job.create(self.base / "team", sample, adapter=self.agents, goal=b"Make a book.",
                         carry={r: (desk, r) for r in old})
        for role in old:
            desk.retire(role, "Only the team may write now")
        self.assertEqual(job.state()["sessions"], inherited)
        self.assertEqual(self.agents.calls, [])

        def build(turn):
            # A synthetic backend uses its own numeric setting and reports the level used.
            steps = {"high": 2, "xhigh": 3, "ultra": 4}
            used = steps[turn.profile["effort"]]
            level = {v: k for k, v in steps.items()}[used]
            return Done(turn.session or "new-index", at(level), "Ready.", position={"end": 8},
                        usage={"scope": "delta", "total": {"output": used}})

        self.agents.table = {("lead", i): done("assign", workers=workers) for i in (1, 3)}
        self.agents.table.update(dict.fromkeys(workers, build))
        job.decide("dispatch", b"First edition.")
        first = job.run()
        self.assertEqual(first["phase"], "review")
        self.assertEqual(set(first["sessions"]), {*old, "index"})
        self.assertEqual(len(first["seen"]), 5)
        for role in old:
            t = self.agents.of(role)[0]
            self.assertEqual((t.session, t.position), ("old-" + role, {"end": 7, "last": original[role]}))
        self.assertIsNone(self.agents.of("index")[0].session)
        self.assertEqual({r: first["latest"][r]["profile"] for r in workers},
                         {r: at(levels[r]) for r in workers})
        history = self.events(job)
        edited = job.effort("ink", "high")
        for key in ("latest", "sessions", "usage", "carried", "seen", "turns"):
            self.assertEqual(edited[key], first[key])
        again = self.reopen(job)
        again.decide("dispatch", b"Second edition.")
        last = again.run()
        self.assertEqual(last["phase"], "review")
        self.assertEqual(self.events(again)[:len(history)], history)
        self.assertEqual(last["seen"], first["seen"])
        self.assertEqual({r: last["latest"][r]["profile"] for r in workers},
                         {r: at(levels[r]) for r in workers} | {"ink": at("high")})
        self.assertEqual([turn.profile for turn in self.agents.of("lead")], [original["lead"]] * 4)
        self.assertEqual(self.agents.of("index")[1].session, "new-index")
        self.assertEqual({r: last["usage"][r]["total"]["output"] for r in workers},
                         {"ink": 5, "paper": 6, "type": 6, "index": 8})
        self.assertTrue(views.verify(again)["verified"] and views.verify(desk)["verified"])

    def test_workers_run_with_and_without_their_own_effort(self):
        sample = team({"writer": "high", "tester": "low"})
        before = copy.deepcopy(sample)
        job = self.job(sample, {("lead", 1): done("assign", workers=["writer", "tester", "helper"]),
                                ("lead", 2): done("assign", workers=["writer"])})
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual({role: [turn.profile for turn in self.agents.of(role)]
                          for role in ("writer", "tester", "helper")},
                         {"writer": [at("high")] * 2, "tester": [at("low")], "helper": [BASE]})
        first, second = self.agents.of("writer")
        self.assertEqual(second.session, "writer-" + first.id[:8])
        for role in ("arbiter", "lead"):
            for turn in self.agents.of(role):
                self.assertEqual(turn.profile, TEAM["roles"][role]["profile"])
        self.assertEqual((sample, job.state()["plan"]), (before, before))
        self.assertEqual(self.reopen(job).state(), job.state())

    def test_a_limited_worker_moves_to_the_backup(self):
        job = self.job(team({"writer": "high"}, roles__worker__backup=SPARE),
                       {("writer", 1, 1): lambda turn: Limited(int(self.clock()))})
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual([turn.profile for turn in self.agents.of("writer")], [at("high"), SPARE])

    def test_another_effort_than_requested_is_held(self):
        for number, wrong in enumerate((BASE, at("low"), {k: v for k, v in BASE.items() if k != "effort"})):
            with self.subTest(wrong=wrong):
                job = self.job(team({"writer": "high"}), name=f"job-{number}", table={
                    "writer": lambda turn, wrong=wrong: Done("w", wrong, "Report.")})
                job.run()
                s = job.state()
                self.assertEqual((s["active"]["writer"]["status"], s["reports"]), ("held", {}))
                self.assertNotIn("writer", s["sessions"])
                self.assertEqual(len(self.agents.of("writer")), 1)
                with self.assertRaisesRegex(Hold, "unfinished"):
                    job.effort("writer", "low")
                self.assertEqual(job.state(), s)

    def test_adapter_normalization_cannot_rewrite_the_requested_settings(self):
        def meter(profile):
            if "options" in profile:
                profile["options"]["steps"].clear()
            return []

        def fallback(turn):
            turn.profile["effort"] = "low"
            return Done("w", turn.profile, "Report.")

        job = self.job(team({"writer": "high"}), {"writer": fallback})
        self.agents.meter = meter
        job.run()
        views.usage(job, meters=True)
        worker = job.state()["active"]["writer"]
        self.assertEqual((worker["status"], worker["profile"]), ("held", at("high")))
        self.assertTrue(views.verify(job)["verified"])

    def test_retry_of_an_unread_result_keeps_the_original_effort(self):
        job = self.job(team({"writer": "low"}))
        self.agents.table = {("writer", 1, 1): lambda turn: (job.pause(), done()(turn))[1],
                             ("lead", 2): done("assign")}
        job.run()
        job.effort("writer", "high")
        job.retry("writer", confirmed="No effects in the fixture")
        self.assertEqual(self.reopen(job).state()["active"]["writer"]["profile"], at("low"))
        job.resume()
        job.run()
        self.assertEqual([t.profile for t in self.agents.of("writer")], [at("low"), at("low"), at("high")])
        self.assertTrue(views.verify(job)["verified"])

    def test_a_new_question_uses_the_current_effort_and_keeps_the_approval(self):
        job = self.job(team({"writer": "low"}))
        approved = job.run()
        for level, profile in (("high", at("high")), (None, BASE)):
            job.effort("writer", level)
            job.ask("writer", b"One more question")
            with self.assertRaisesRegex(Hold, "unfinished"):
                job.effort("writer", "low")
            s = job.run()
            self.assertEqual(s["latest"]["writer"]["profile"], profile)
            self.assertEqual(s["approval"], approved["approval"])
            self.assertEqual(s["sessions"]["writer"]["id"], approved["sessions"]["writer"]["id"])
        self.assertTrue(views.verify(self.reopen(job))["verified"])


if __name__ == "__main__":
    unittest.main()
