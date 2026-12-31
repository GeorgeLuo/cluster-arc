"""The life of a turn, checked on the pure rules. No files, clocks or agents."""
import random
import unittest

from cluster_arc.desk import Desk
from cluster_arc.flow import Flow
from cluster_arc.journal import EMPTY
from cluster_arc.records import Hold, digest
from cluster_arc.team import Team
from cluster_arc.turns import CORRECTIONS, code, late_notes, outgoing, reset_at, standing
from support import DESK, FLOW, TEAM, plan

RULES = {"flow": Flow, "team": Team, "desk": Desk}


class Machine:
    """Apply events the way the journal does."""

    def __init__(self, sample, **more):
        self.rules, self.s, self.log = RULES[sample["kind"]](), dict(EMPTY), []
        opening = dict(run=digest("run"), adapter="demo", work="/work", plan=sample, **more)
        if sample["kind"] == "team":
            opening |= dict(goal=digest("goal"), inputs=digest("inputs"), snapshot=digest("empty"))
        self("open", **opening)

    def __call__(self, kind, **data):
        seq = self.s.get("seq", 0) + 1
        after = self.rules.apply(self.s, kind, data, f"2030-01-01T00:00:{seq % 60:02d}+00:00")
        self.s = after | dict(seq=seq, receipt=digest([seq, kind, data]), release=digest("code"))
        self.log.append((kind, data))
        return self.s

    def turn(self, role):
        return self.s["active"][role]

    def at(self, role):
        return dict(role=role, id=self.turn(role)["id"])

    def issue(self, role=None):
        role = role or self.rules.due(self.s)
        about = dict(snapshot=self.s["snapshot"] if role == "arbiter" else None) if (
            self.rules.kind == "team") else {}
        self("issue", role=role, request=digest(["request", self.s["seq"]]),
             notes=standing(self.s, role, None), **about)
        return role

    def start(self, role):
        self("start", **self.at(role))
        return role

    def launch(self, role):
        """Start like the driver does, with late notes and with the history of a new agent."""
        turn = self.turn(role)
        late = late_notes(self.s, turn)
        first = self.s.get("replacements", {}).get(role) is not None and "history" not in turn
        self("start", **self.at(role), **(dict(notes=late) if late else {}),
             **(dict(request=digest(["launch", self.s["seq"]])) if late or first else {}))
        return role

    def swap(self, role, profile, history=False):
        kept = outgoing(self.s, role) or dict(id=digest("none"), position=None)
        self("swap", role=role, profile=profile, session=kept["id"], position=kept["position"],
             history=dict(sha256=digest("log"), source="journal", location=None, partial=True,
                          include_inputs=True) if history else None)

    def answer(self, role, **changes):
        turn = self.turn(role)
        return dict(self.at(role), session=turn["session"] or digest(["session", turn["id"]]),
                    profile=turn["profile"], position=None, usage=None,
                    evidence=digest("evidence")) | changes

    def settle(self, role, choice=None, **changes):
        turn, data = self.turn(role), self.answer(role, report=digest(["report", self.s["seq"]]))
        if choice:
            data["choice"] = choice
        if turn["kind"] in ("decision", "work"):
            ended = self.rules.idle(self.s) if turn["kind"] == "work" and choice == "stop" else ()
            data["snapshot"] = None if self.s["active"].keys() - {role, *ended} else (
                self.s["snapshot"] if role == "arbiter" else digest(["work", self.s["seq"]]))
        if choice == "assign":
            data["tasks"] = {w: dict(request=digest(["task", w]), notes=standing(self.s, w, None))
                             for w in changes.pop("workers", ["writer"])}
        self("settle", **(data | changes))

    def play(self, choice=None, role=None, **changes):
        self.settle(self.start(self.issue(role)), choice, **changes)

    def limit(self, role, **changes):
        self("limit", **(dict(self.at(role), detected=1000, started=None, reset=None, session=None,
                              position=None, usage=None, evidence=digest("limit")) | changes))

    def release(self, role, now=10**6, **changes):
        self("release", **(dict(self.at(role), now=now, request=self.turn(role)["request"],
                                backup=False) | changes))

    def retry(self, role, **changes):
        self("retry", **(dict(self.at(role), evidence=digest("proof"), proven=True, discard=None)
                         | changes))


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.m = Machine(FLOW)

    def refuse(self, call, *args, **kwargs):
        before = self.m.s
        self.assertRaises(Hold, call, *args, **kwargs)
        self.assertEqual(self.m.s, before)

    def test_an_attempt_starts_and_settles_once(self):
        m, role = self.m, self.m.issue()
        self.refuse(m.settle, role, "ok")
        first = m.at(role)
        m.start(role)
        self.refuse(m.start, role)
        self.refuse(m.issue, role)
        m.settle(role, "ok")
        self.refuse(m, "settle", **first)
        self.assertEqual(m.s["phase"], "draft")

    def test_the_answer_must_match_what_was_asked(self):
        m, role = self.m, self.m.start(self.m.issue())
        for wrong in (dict(profile={"model": "smaller"}), dict(profile=None), dict(id=digest("other")),
                      dict(session="raw-handle"), dict(evidence=None), dict(report="text"),
                      dict(usage={"scope": "delta", "total": {"input": -1}}), dict(extra=1)):
            with self.subTest(wrong=wrong):
                self.refuse(m.settle, role, "ok", **wrong)
        self.refuse(m.settle, role, "unknown")
        self.refuse(m.settle, role)
        m.settle(role, "ok")

    def test_a_role_keeps_its_conversation(self):
        m = self.m
        m.play("ok")
        session = m.s["sessions"]["author"]["id"]
        role = m.start(m.issue())
        self.assertEqual(m.turn(role)["session"], session)
        self.refuse(m.settle, role, "ok", session=digest("another"))
        m.settle(role, "ok")
        editor = m.start(m.issue())
        self.assertIsNone(m.turn(editor)["session"])
        self.refuse(m.settle, editor, "pass", session=session)

    def test_a_segment_continues_with_the_same_code_and_a_new_attempt(self):
        m, role = self.m, self.m.start(self.m.issue())
        before = m.turn(role)
        self.refuse(m, "continue", **m.answer(role, profile={"model": "other"}), request=digest("x"),
                    unreadable=False)
        m("continue", **m.answer(role), request=digest("go on"), unreadable=False)
        after = m.turn(role)
        self.assertEqual((after["status"], after["attempt"], after["number"]), ("issued", 2, 1))
        self.assertNotEqual(after["id"], before["id"])
        self.assertEqual(code(after), code(before))
        self.assertTrue(after["session"])
        m.start(role)
        self.refuse(m.settle, role, "ok", session=digest("lost the thread"))
        m.settle(role, "ok")

    def test_unreadable_answers_are_sent_back_a_limited_number_of_times(self):
        m, role = self.m, self.m.issue()
        for _ in range(CORRECTIONS):
            m("continue", **m.answer(m.start(role)), request=digest("again"), unreadable=True)
        m.start(role)
        self.refuse(m, "continue", **m.answer(role), request=digest("again"), unreadable=True)

    def test_a_limit_waits_for_its_reset(self):
        m, role = self.m, self.m.start(self.m.issue())
        request = m.turn(role)["request"]
        m.limit(role, session=digest("begun"), reset=5000)
        self.assertEqual(m.turn(role)["until"], 5000)
        self.refuse(m.start, role)
        self.refuse(m.release, role, 4999)
        m("pause")
        self.refuse(m.release, role, 5000)
        m("resume")
        m.release(role, 5000, request=digest("continue where you were"))
        self.assertEqual(m.turn(role)["session"], digest("begun"))
        self.assertNotEqual(m.turn(role)["request"], request)
        m.settle(m.start(role), "ok")

    def test_an_undelivered_request_is_repeated_unchanged(self):
        m, role = self.m, self.m.issue()
        before = m.at(role)
        m.limit(role)
        self.refuse(m.release, role, request=digest("something else"))
        m.release(role)
        self.assertEqual(m.at(role), before, "a turn that never started keeps its attempt")
        m.limit(m.start(role))
        self.refuse(m.release, role, request=digest("something else"))
        m.release(role)
        self.assertNotEqual(m.at(role), before)
        self.refuse(m.limit, role, session=digest("nothing was sent"))

    def test_a_backup_takes_over_once_with_its_own_conversation(self):
        m = Machine(plan(FLOW, roles__author__backup={"model": "other"}))
        role = m.start(m.issue())
        m.limit(role, session=digest("primary"))
        m.release(role, now=0, backup=True, request=digest("take over"))
        self.assertEqual(m.turn(role)["profile"], {"model": "other"})
        self.assertIsNone(m.turn(role)["session"])
        m.start(role)
        with self.assertRaises(Hold):
            m.settle(role, "ok", session=digest("primary"))
        m.limit(role)
        with self.assertRaises(Hold):
            m.release(role, now=0, backup=True)
        m.release(role)
        m.settle(m.start(role), "ok")
        self.assertEqual(m.turn(m.issue())["profile"], {"model": "other"}, "the role stays there")

    def test_nothing_else_starts_a_backup(self):
        m = Machine(plan(FLOW, roles__author__backup={"model": "other"}))
        role = m.start(m.issue())
        for call in (lambda: m.release(role, backup=True),):
            self.assertRaises(Hold, call)
        m("hold", **m.at(role), evidence=digest("failure"))
        self.assertRaises(Hold, m.release, role, backup=True)
        m.retry(role)
        self.assertEqual(m.turn(role)["profile"], FLOW["roles"]["author"]["profile"])

    def test_three_ways_out_of_a_hold(self):
        for way in ("settle", "retry", "drop"):
            with self.subTest(way=way):
                m = self.m = Machine(FLOW)
                role = m.start(m.issue())
                before = m.turn(role)
                m("hold", **m.at(role), evidence=digest("who knows"))
                self.refuse(m.start, role)
                self.refuse(m.issue)
                if way == "settle":
                    m.settle(role, "ok")
                    self.assertEqual(m.s["phase"], "draft")
                elif way == "retry":
                    m.retry(role)
                    after = m.turn(role)
                    self.assertEqual((after["request"], code(after)), (before["request"], code(before)))
                    self.assertNotEqual(after["id"], before["id"])
                else:
                    m("drop", **m.at(role), evidence=digest("give up"))
                    self.assertEqual(m.rules.due(m.s), role)
                    self.assertNotEqual(code(m.turn(m.issue())), code(before))

    def test_a_vouched_retry_accepts_that_the_conversation_moved(self):
        m = self.m
        m.play("ok", position=digest("end of turn 1"))
        for proven in (True, False):
            m = self.m
            role = m.start(m.issue())
            m("hold", **m.at(role), evidence=digest("unknown"))
            m.retry(role, proven=proven)
            self.assertEqual(m.s["sessions"][role]["position"],
                             digest("end of turn 1") if proven else None)
            m("hold", **m.at(role), evidence=digest("unknown"))
            m("drop", **m.at(role), evidence=digest("reset the test"))
            m.s["sessions"][role]["position"] = digest("end of turn 1")

    def test_a_discarded_conversation_cannot_return(self):
        m, role = self.m, self.m.start(self.m.issue())
        m("hold", **m.at(role), evidence=digest("no actions ran"))
        m.retry(role, discard=digest("empty conversation"))
        m.start(role)
        self.refuse(m.settle, role, "ok", session=digest("empty conversation"))
        m.settle(role, "ok")
        m.play("ok")
        editor = m.start(m.issue())
        m("hold", **m.at(editor), evidence=digest("?"))
        self.refuse(m.retry, editor, discard=m.s["sessions"][role]["id"])

    def test_pause_stops_starts_but_not_results(self):
        m, role = self.m, self.m.issue()
        m("pause")
        self.refuse(m, "pause")
        self.refuse(m.start, role)
        m("resume")
        self.refuse(m, "resume")
        m.start(role)
        m("pause")
        m.settle(role, "ok")
        self.refuse(m.issue)
        m("resume")
        m.issue()

    def test_notes_reach_the_next_request_until_they_are_closed(self):
        m = self.m
        role = m.start(m.issue())
        m("note", role=role, text=digest("mention the date"))
        self.assertEqual(m.s["notes"]["n1"]["carried"], [])
        m.settle(role, "ok")
        with self.assertRaises(Hold):
            m("issue", role=role, request=digest("forgot the note"), notes=[])
        m.start(m.issue())
        self.assertEqual(m.s["notes"]["n1"]["carried"], [m.turn(role)["logical"]])
        self.refuse(m.settle, role, "ok", resolved={"n2": digest("no such note")})
        m.settle(role, "ok", resolved={"n1": digest("the first line has the date")})
        self.assertEqual(m.s["notes"]["n1"]["closed"]["by"], role)
        self.refuse(m, "note", role="nobody", text=digest("x"))
        m("note", role="editor", text=digest("y"))
        m("clear", note="n2", evidence=digest("handled"))
        self.refuse(m, "clear", note="n2", evidence=digest("handled"))
        m.issue()
        self.assertEqual(m.s["notes"]["n2"]["carried"], [])

    def test_a_note_cannot_be_resolved_by_a_turn_that_never_saw_it(self):
        m, role = self.m, self.m.start(self.m.issue())
        m("note", role=role, text=digest("late"))
        self.refuse(m.settle, role, "ok", resolved={"n1": digest("done")})

    def test_the_plan_can_cap_paid_attempts(self):
        m = Machine(plan(FLOW, max_turns=2))
        role = m.start(m.issue())
        m("continue", **m.answer(role), request=digest("more"), unreadable=False)
        m.start(role)
        m("continue", **m.answer(role), request=digest("more"), unreadable=False)
        self.assertEqual(m.rules.closed(m.s, m.turn(role)), "spent")
        self.assertRaises(Hold, m.start, role)
        m("pause")
        m("configure", plan=plan(FLOW, max_turns=3))
        m("resume")
        m.start(role)

    def test_a_changed_profile_starts_a_new_conversation(self):
        m = self.m
        m.play("ok")
        m("pause")
        changed = plan(FLOW, roles__author__profile={"model": "larger"})
        self.refuse(m, "configure", plan=plan(changed, kind="team"))
        self.refuse(m, "configure", plan={k: v for k, v in changed.items() if k != "steps"})
        m("configure", plan=changed)
        m("resume")
        role = m.issue()
        self.assertIsNone(m.turn(role)["session"])
        self.assertEqual(m.turn(role)["profile"], {"model": "larger"})
        m("pause")
        self.refuse(m, "configure", plan=FLOW)

    def test_a_new_plan_keeps_the_step_that_is_under_way(self):
        m = self.m
        m.play("ok")
        m("pause")
        renamed = plan(FLOW, start="other", steps={"other": FLOW["steps"]["outline"] | {
            "next": {"ok": "check"}}, "check": FLOW["steps"]["check"] | {"next": {"pass": "done"}}})
        self.refuse(m, "configure", plan=renamed)
        m("resume")
        m.issue()
        m("pause")
        self.refuse(m, "configure", plan=plan(FLOW, steps__draft__next={"ok": "done"}))
        m("configure", plan=plan(FLOW, steps__check__next={"pass": "done"}))

    def test_a_finished_flow_can_change_its_plan_around_a_question(self):
        m = Machine(FLOW)
        for choice in ("ok", "ok", "pass"):
            m.play(choice)
        m("ask", key="q", role="author", request=digest("q"), profile="default")
        m("pause")
        m("configure", plan=plan(FLOW, max_turns=99))
        self.assertEqual((m.s["plan"]["max_turns"], sorted(m.s["active"])), (99, ["author"]))

    def test_a_question_id_is_used_once(self):
        """Job.ask recognizes a repeated question before this. The journal refuses it in any case."""
        m = Machine(DESK)
        question = dict(key="q", role="reviewer", request=digest("q"), profile="default")
        m("ask", **question)
        self.assertRaises(Hold, m, "ask", **question)

    def test_a_job_opens_once(self):
        self.refuse(self.m, "open", run=digest("again"), adapter="demo", work="/work", plan=FLOW)
        self.refuse(self.m, "invent", role="author")
        rules = Flow()
        self.assertRaises(Hold, rules.apply, dict(EMPTY), "pause", {}, "now")

    def test_usage_adds_up_and_admits_what_it_does_not_know(self):
        m = Machine(plan(FLOW, steps__outline__next={"ok": "outline", "out": "draft"}))
        count = lambda n: dict(scope="cumulative", session="x", total={"input": n, "output": 1})
        m.play("ok", usage=count(100))
        self.assertEqual(m.s["usage"]["author"]["total"]["input"], 100, "a new conversation began at 0")
        m.play("ok", usage=count(130))
        self.assertEqual(m.s["usage"]["author"]["total"]["input"], 130)
        m.play("ok")
        m.play("ok", usage=count(200))
        found = m.s["usage"]["author"]
        self.assertEqual((found["segments"], found["unmeasured"]), (4, 1))
        self.assertIsNone(found["total"]["input"], "the gap has no baseline")

    def test_reset_times(self):
        self.assertEqual(reset_at(120, 300, started=100, reset=500), 500)
        self.assertEqual(reset_at(120, 300, started=100, reset=150), 400)
        self.assertEqual(reset_at(120, 300, reset=150), 150)
        self.assertEqual(reset_at(400, 300, started=100, reset=399), 700)
        for options in (dict(reset=-1), dict(reset="100"), dict(started=130), dict(reset=1.5)):
            self.assertRaises(Hold, reset_at, 120, 300, **options)


class Walk(unittest.TestCase):
    """Random but repeatable histories. Refused events must leave no trace."""

    def useful(self, m, rng):
        """Propose the events of a job that goes well."""
        s, due = m.s, m.rules.due(m.s)
        if s["paused"]:
            yield lambda: m("resume")
        if due:
            yield lambda: m.issue(due)
        for role, turn in s["active"].items():
            choices = m.rules.choices(s, turn)
            choice = rng.choice(choices) if choices else None
            if turn["status"] == "issued":
                yield lambda role=role: m.launch(role)
            if turn["status"] in ("running", "held"):
                more = {}
                if choice in ("assign", "wait"):
                    more = dict(until="any") if rng.random() < .6 else {}
                    more |= dict(told={turn["busy"][0]: digest(rng.random())}) if turn["busy"] else {}
                if choice == "assign":
                    more["workers"] = rng.sample(["ann", "bob", "cy"], 2)
                yield lambda role=role, c=choice, more=more: m.settle(role, c, **more)
            if turn["status"] == "limited":
                yield lambda role=role: m.release(role, 2000)
            if turn.get("interrupted"):
                yield lambda role=role: m("cancel", **m.answer(role))

    def options(self, m, rng):
        """Propose any event that might be legal now, and some that never are."""
        rules, s = m.rules, m.s
        yield lambda: m("pause")
        yield lambda: m("resume")
        due = rules.due(s)
        if due:
            yield lambda: m.issue(due)
        if s["plan"]["kind"] == "desk" or s["phase"] in ("done", "approved"):
            role = rng.choice(sorted(rules.members(s)) or ["nobody"])
            yield lambda: m("ask", key=f"q{rng.randrange(40)}", role=role, request=digest(rng.random()),
                            profile="default")
        if s["turns"]:
            yield lambda: m("note", role=rng.choice(sorted(s["turns"])), text=digest(rng.random()))
            yield lambda: m("note", role=rng.choice(sorted(s["turns"])), text=digest(rng.random()),
                            key=f"note-{rng.randrange(30)}", only=True)
            yield lambda: m("note", role=rng.choice(["lead", *sorted(s["turns"])]),
                            text=digest(rng.random()), wake=True)
            for note in s["notes"]:
                yield lambda note=note: m("clear", note=note, evidence=digest("x"))
        if s["paused"]:
            for role in sorted({*s["turns"], *s.get("replacements", {})}):
                yield lambda role=role: m.swap(role, {"model": f"m{rng.randrange(9)}"}, rng.random() < .5)
            yield lambda: m("configure", plan=self.replan(s, rng))
        if s["plan"]["kind"] == "team":
            yield lambda: m("configure", role=rng.choice(["ann", "bob", "cy", "lead"]),
                            effort=rng.choice([None, "low", "high"]))
        if s["plan"]["kind"] == "desk":
            name = rng.choice(["reviewer", "second", "third"])
            member = {"profiles": {"default": {"model": rng.choice("xy")}}}
            if rng.random() < .5:
                member["session"] = digest(["native", name])
            yield lambda: m("enroll", role=name, member=member)
            yield lambda: m("admit", role=name, evidence=digest("x"), position=None)
            yield lambda: m("retire", role=name, evidence=digest("x"))
        for role in sorted(s["active"]):
            choices = rules.choices(s, m.turn(role))
            choice = rng.choice(choices) if choices else None
            workers = rng.sample(["ann", "bob", "cy"], rng.randint(1, 3))
            stolen = rng.choice(sorted(s["seen"]) or [digest("none")])
            yield lambda role=role: m.start(role)
            yield lambda role=role: m.launch(role)
            yield lambda role=role, c=choice, w=workers: m.settle(role, c, **(
                dict(workers=w) if c == "assign" else {}))
            if role == "lead":
                busy = m.turn(role).get("busy") or ["nobody"]
                more = dict(until="any") if rng.random() < .7 else {}
                if rng.random() < .5:
                    more["told"] = {rng.choice(busy): digest(rng.random())}
                yield lambda c=choice, w=workers, more=more: m.settle("lead", c, **(
                    dict(workers=w) if c == "assign" else {}), **more)
            yield lambda role=role: m("cancel", **m.answer(role))
            yield lambda role=role: m("interrupt", **m.at(role), key=f"stop-{rng.randrange(20)}")
            late = late_notes(s, m.turn(role))
            some = rng.sample(late, rng.randint(0, len(late)))
            rest = [key for key in late if key not in some]
            yield lambda role=role: m("interrupt", **m.at(role))
            yield lambda role=role, c=choice, heard=some: m.settle(role, c, heard=heard)
            yield lambda role=role, heard=some, notes=rest: m(
                "continue", **m.answer(role), request=digest(rng.random()), unreadable=False,
                notes=notes, heard=heard)
            yield lambda role=role, notes=late: m.release(role, 2000, request=digest(rng.random()), notes=notes)
            yield lambda role=role: m.retry(role, proven=False, discard=m.turn(role)["session"], anew=True)
            yield lambda role=role, c=choice: m.settle(role, c, session=stolen)
            yield lambda role=role: m("continue", **m.answer(role), request=digest(rng.random()),
                                      unreadable=rng.random() < .5)
            yield lambda role=role: m.limit(role, reset=2000,
                                            session=m.turn(role)["session"] or rng.choice(
                                                [None, digest(rng.random())]))
            yield lambda role=role: m.release(role, rng.choice([0, 2000]), backup=rng.random() < .3)
            yield lambda role=role: m("hold", **m.at(role), evidence=digest("?"))
            yield lambda role=role: m.retry(role, proven=rng.random() < .5)
            yield lambda role=role: m("drop", **m.at(role), evidence=digest("x"))
        for role in s.get("unread", ()):
            yield lambda role=role: m("retry", role=role, id=s["latest"][role]["id"],
                                      evidence=digest("x"), proven=False, discard=None)

    @staticmethod
    def replan(s, rng):
        """Change something in the plan in force, the way an operator would."""
        result = plan(s["plan"], **rng.choice([{"max_turns": 10**6}, {"window": rng.randrange(1, 9)}]))
        seats = [spec for spec in (result.get("roles") or {}).values() if spec]
        if seats and rng.random() < .3:
            rng.choice(seats)["profile"] = {"model": f"p{rng.randrange(9)}"}
        return result

    def finish(self, m):
        """Whatever has happened, an operator who only drops, waits and resumes gets to the end."""
        wanted = ("approve", "candidate", "dispatch", "assign", "wait", "return", "stop", "pass", "ok")
        if m.s.get("replacements") and "running" not in {turn["status"] for turn in m.s["active"].values()}:
            # A profile that never works must not block the seat, whatever stage its first turn is at.
            if not m.s["paused"]:
                m("pause")
            for note in [key for key, note in m.s["notes"].items() if note.get("wake") and not note["closed"]]:
                m("clear", note=note, evidence=digest("x"))
            for role in m.s["replacements"]:
                if role in m.s["active"]:
                    m("drop", **m.at(role), evidence=digest("x"))
                if role not in m.s["active"]:   # The next question of a member opens at once.
                    m.swap(role, {"model": "corrected"})
        for _ in range(200):
            s = m.s
            if s["paused"]:
                m("resume")
            elif s["active"]:
                role, turn = min(s["active"].items(), key=lambda pair: (pair[1]["status"] != "held", pair[0]))
                if turn["status"] == "held":        # It comes before anything else.
                    m("drop", **m.at(role), evidence=digest("x"))
                elif turn["status"] == "limited":
                    m.release(role, 10**9)
                elif turn["status"] == "issued":
                    m.launch(role)
                else:
                    choices = m.rules.choices(s, turn)
                    m.settle(role, next((c for c in wanted if c in choices), None))
            elif m.rules.due(s):
                m.issue()
            else:
                break
        self.assertIn(m.s["phase"], ("approved", "done", "open"))
        for role, profiles in m.rules.members(m.s).items():
            m("ask", key=f"last-{role}", role=role, request=digest(role), profile="default")
            turn = m.turn(role)
            if m.s["plan"]["kind"] == "desk" or role in m.s.get("replacements", {}):
                self.assertEqual(turn["profile"], profiles["default"])
            m.settle(m.launch(role))
            self.assertEqual(m.s["asks"][f"last-{role}"]["status"], "answered")
        self.assertFalse(m.s["active"])
        self.assertFalse(m.s.get("replacements"), "a new agent never got a turn")

    def walk(self, sample, seed, steps=150):
        rng, m = random.Random(seed), Machine(sample)
        ids, started, owners = set(), set(), {}
        for _ in range(steps):
            before, size = m.s, len(m.log)
            moves = list(self.useful(m, rng)) if rng.random() < 0.6 else []
            try:
                rng.choice(moves or list(self.options(m, rng)))()
            except Hold:
                self.assertIs(m.s, before)
                self.assertEqual(len(m.log), size)
                continue
            kind, data = m.log[-1]
            for turn in m.s["active"].values():
                if before["active"].get(turn["role"], {}).get("id") != turn["id"]:
                    self.assertNotIn(turn["id"], ids, "an attempt ID came back")
                    ids.add(turn["id"])
            if kind == "start":
                self.assertNotIn(data["id"], started, "one attempt was sent twice")
                started.add(data["id"])
                self.assertFalse(before["paused"])
                if sample["kind"] == "team" and before["phase"] != "approved":
                    self.assertFalse([t for t in before["active"].values() if t["status"] == "held"])
            for role, kept in m.s["sessions"].items():
                self.assertEqual(owners.setdefault(kept["id"], role), role, "a conversation moved")
            for key, note in m.s["notes"].items():
                self.assertLessEqual({owners[session] for session in note["read"]}, {note["role"]}, "read by another")
                self.assertEqual(len(set(note["carried"])), len(note["carried"]), "one turn got it twice")
                gone = set(before["notes"].get(key, {"read": ()})["read"]) - set(note["read"])
                self.assertFalse(gone, "a conversation forgot it")
                if note["only"]:
                    self.assertLessEqual(set(note["carried"]), {note["turn"]}, "it went to another turn")
            if data.get("tasks"):
                lead = before["active"]["lead"]
                for last in filter(None, map(before["latest"].get, data["tasks"])):
                    self.assertTrue(last["round"] < lead["round"] or last["ended"] < lead["opened"],
                                    "a report was replaced before the lead saw it")
            if m.s["approval"] and not before["approval"]:
                stop = m.s["stops"][-1]
                self.assertEqual((stop["choice"], stop["fault"]), ("candidate", None))
                self.assertTrue(stop["reports"])
                self.assertEqual(m.s["approval"]["snapshot"], stop["snapshot"])
            for role in m.s.get("replacements", {}):
                self.assertNotIn(role, m.s["sessions"])
                self.assertIn(m.s["former"][role]["id"], m.s["seen"], "the old conversation could come back")
        # The walk itself is judged as it ended. The way out of it is tried on a copy.
        out = Machine.__new__(Machine)
        out.rules, out.s, out.log = m.rules, m.s, list(m.log)
        self.finish(out)
        return m

    def test_teams(self):
        sample = plan(TEAM, roles__worker__backup={"model": "other"}, max_turns=None)
        walks = [self.walk(sample, seed) for seed in range(200)]
        self.assertGreater(sum(bool(m.s["approval"]) for m in walks), 5, "the walks never reach an approval")
        log = [(kind, data) for m in walks for kind, data in m.log]
        for what in ("until", "told"):
            self.assertGreater(sum(bool(data.get(what)) for _, data in log), 20, what)
        self.assertGreater(sum(data.get("choice") == "wait" for _, data in log), 20)
        for kind, field in (("swap", "history"), ("start", "notes"), ("start", "request"), ("note", "wake"),
                            ("configure", "plan"), ("configure", "role")):
            self.assertGreater(sum(k == kind and bool(data.get(field)) for k, data in log), 20, (kind, field))

    def test_flows(self):
        phases = [self.walk(plan(FLOW, max_turns=None), seed).s["phase"] for seed in range(80)]
        self.assertIn("done", phases)

    def test_desks(self):
        sample = plan(DESK, members__second={"profiles": {"default": {"model": "x"}}})
        walks = [self.walk(sample, seed) for seed in range(80)]
        answered = [item["status"] == "answered" for m in walks for item in m.s["asks"].values()]
        self.assertGreater(sum(answered), 80)
        kinds = {kind for m in walks for kind, _ in m.log}
        self.assertLessEqual({"enroll", "admit", "retire", "retry", "drop", "release", "note",
                              "interrupt", "cancel", "continue"}, kinds)


if __name__ == "__main__":
    unittest.main()
