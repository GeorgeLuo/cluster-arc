"""A lead that goes on after each return, and keeps idle workers busy while others still work."""
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from cluster_arc import Done, Hold, Limited, Pending, Running, views
from cluster_arc.records import digest
from support import FLOW, TEAM, JobTest, done, plan, routine
from test_turns import Machine

BOTH = done("assign", workers=("ann", "bob"))


class Rolling(JobTest):
    """Real threads. Workers wait for events, so the order of returns is up to each test."""

    def setUp(self):
        super().setUp()
        self.gates = {}

    def gate(self, name):
        return self.gates.setdefault(name, threading.Event())

    def works(self, name, text="Done."):
        """A worker that returns when its gate opens."""
        def attempt(turn):
            self.assertTrue(self.gate(name).wait(20), f"{name} was never let go")
            return done(text=text)(turn)
        return attempt

    def opens(self, *names, then=routine):
        """Let workers go, and wait until their results are in before the lead answers."""
        def attempt(turn):
            for name in names:
                self.gate(name).set()
            while set(names) & self.running.state()["active"].keys():
                time.sleep(0.002)
            return then(turn)
        return attempt

    def start(self, lead, workers, **options):
        table = {("lead", number): answer for number, answer in enumerate(lead, 1)}
        self.running = self.job(plan(TEAM, parallel=8), table | workers, **options)
        return self.running

    def test_an_idle_worker_gets_its_next_task_while_another_still_works(self):
        job = self.start([
            done("assign", workers=("ann", "bob"), any_=True),
            lambda turn: (self.gate("ann again").set(), done("assign", workers=("ann",), any_=True)(turn))[1],
            self.opens("bob", then=done("wait", "Bob is still at it."))], {
                ("ann", 1): done(text="First half."), ("ann", 2): self.works("ann again", "Second half."),
                "bob": self.works("bob", "All of mine.")})
        s = job.run()
        self.assertEqual((s["phase"], s["round"]), ("approved", 1))
        first, second, third, last = self.agents.of("lead")
        self.assertEqual([turn.choices for turn in (first, second, third, last)], [
            ("assign", "stop"), ("assign", "wait"), ("assign", "wait"), ("assign", "candidate", "stop")])
        self.assertIn(b"First half.", second.prompt)
        self.assertIn(b"Still at work: bob.", second.prompt)
        self.assertIn(b"Second half.", third.prompt)
        self.assertNotIn(b"First half.", third.prompt)
        self.assertIn(b"All of mine.", last.prompt)
        self.assertNotIn(b"Second half.", last.prompt, "the lead has that report already")
        self.assertIn(b"already seen the last reports of ann (", last.prompt)
        self.assertNotIn(b"Still at work", last.prompt)
        self.assertEqual([turn.number for turn in self.agents.of("ann")], [1, 2])
        self.assertEqual(self.agents.of("ann")[1].session, f"ann-{self.agents.of('ann')[0].id[:8]}")
        self.assertTrue(views.verify(job)["verified"])

    def test_without_the_wish_the_lead_waits_for_all(self):
        self.gate("bob")
        job = self.start([done("assign", workers=("ann", "bob"))], {
            "ann": lambda turn: (threading.Timer(0.05, self.gate("bob").set).start(), routine(turn))[1],
            "bob": self.works("bob")})
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual([len(self.agents.of(role)) for role in ("lead", "ann", "bob")], [2, 1, 1])

    def test_a_worker_that_returns_meanwhile_is_not_overlooked(self):
        """Bob returns while the lead thinks. His report opens the next turn, whatever the lead decided."""
        for name, choice in (("wait", done("wait", "Nothing to do.")),
                             ("assign", done("assign", workers=("cid",), any_=True))):
            with self.subTest(choice=name):
                self.gates.clear()
                job = self.start([done("assign", workers=("ann", "bob"), any_=True), self.opens("bob", then=choice)],
                                 {"bob": self.works("bob", "Bob was faster.")}, name=name)
                self.assertEqual(job.run()["phase"], "approved")
                self.assertEqual(sum(b"Bob was faster." in turn.prompt for turn in self.agents.of("lead")), 1)

    def test_a_busy_worker_cannot_get_a_second_task(self):
        job = self.start([done("assign", workers=("ann", "bob"), any_=True)], {"bob": self.works("bob")})
        self.agents.table |= {
            ("lead", 2, 1): done("assign", workers=("bob", "ann")),
            ("lead", 2, 2): lambda turn: Done(turn.session, turn.profile, "Both.", choice="wait", tasks={"ann": "More."}),
            ("lead", 2, 3): self.opens("bob", then=done("wait", "Then not."))}
        self.assertEqual(job.run()["phase"], "approved")
        _, first, second, third, _ = self.agents.of("lead")
        self.assertIn(b"bob has a task already, and you have not seen the result", second.prompt)
        self.assertIn(b"gives out tasks and waits at the same time", third.prompt)
        self.assertEqual([turn.number for turn in self.agents.of("ann")], [1])

    def test_a_report_that_arrived_late_must_be_read_before_a_new_task(self):
        """Bob is back when the lead answers, but the lead does not know what he found."""
        job = self.start([done("assign", workers=("ann", "bob"), any_=True)],
                         {("bob", 1): self.works("bob", "The plan is wrong.")})
        self.agents.table |= {("lead", 2, 1): self.opens("bob", then=done("assign", workers=("bob",))),
                              ("lead", 2, 2): done("wait", "I wait.")}
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual(len(self.agents.of("bob")), 1)
        self.assertIn(b"The plan is wrong.", self.agents.of("lead")[3].prompt)

    def test_a_stop_ends_the_round_even_while_the_lead_assigns(self):
        job = self.start([done("assign", workers=("ann", "bob", "cid"), any_=True),
                          self.opens("bob", then=done("assign", workers=("ann", "dan"), any_=True)),
                          done("stop", "Bob cannot go on.")],
                         {"bob": lambda turn: self.works("bob")(turn) and done("stop", "It contradicts itself.")(turn),
                          "cid": self.works("cid")})
        waiting = self.clock.wait

        def wait(seconds):
            if self.running.state()["fault"] and "lead" not in self.running.state()["active"]:
                self.gate("cid").set()
            waiting(0)

        job.wait = wait
        job.run()
        self.assertEqual(self.agents.of("dan"), [], "nothing new starts in a stopped round")
        self.assertEqual([turn.number for turn in self.agents.of("ann")][:1], [1])
        third = self.agents.of("lead")[2]
        self.assertEqual(third.choices, ("stop",))
        self.assertIn(b"did not finish: ann, dan.", third.prompt)
        self.assertIn(b"It contradicts itself.", third.prompt)

    def test_the_lead_writes_to_a_worker_at_work(self):
        job = self.start([
            done("assign", workers=("ann", "bob"), any_=True),
            done("wait", "Bob should know.", told={"bob": "Ann found the cause in line 7."})],
            {"ann": done(text="It is line 7.")})
        self.agents.table |= {("bob", 1, 1): self.works("bob", "Still searching."), ("bob", 1, 2): done(text="Fixed line 7.")}
        inbox = []

        def wait(seconds):
            for path in job.root.glob("turns/*/inbox.jsonl"):
                inbox.append(path.read_text())
                self.gate("bob").set()
            time.sleep(0.002)

        job.wait = wait
        self.assertEqual(job.run()["phase"], "approved")
        self.assertIn("Ann found the cause", inbox[0], "a live agent can hear it at once")
        first, second = self.agents.of("bob")
        self.assertIn(b"## Notes from the lead", second.prompt)
        self.assertIn(b"[n1] Ann found the cause in line 7.", second.prompt)
        self.assertIn(b"Fixed line 7.", self.agents.of("lead")[-1].prompt)
        self.assertNotIn(b"Still searching.", self.agents.of("lead")[-1].prompt)
        row, = views.notes(job)
        self.assertEqual((row["by"], row["role"], row["state"], row["turn"]), ("lead", "bob", "read", 1))
        self.assertTrue(views.verify(job)["verified"])

    def test_a_note_that_comes_too_late_for_its_worker_says_so(self):
        job = self.start([done("assign", workers=("ann", "bob"), any_=True),
                          self.opens("bob", then=done("wait", "Tell him.", told={"bob": "Use blue."}))],
                         {"bob": self.works("bob")})
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual([(row["state"], row["about"]) for row in views.notes(job)], [("expired", "its turn ended first")])
        self.assertEqual(views.status(job)["open_notes"], {})

    def test_a_tool_can_decide_it_as_well(self):
        tool = lambda **about: lambda turn: Done(turn.session or "lead-1", turn.profile, "Because.", **about)
        job = self.start([tool(choice="assign", tasks={"ann": "Half.", "bob": "Rest."}, until="any"),
                          tool(choice="wait", told={"bob": "Hurry."})],
                         {"bob": self.works("bob")})
        job.wait = lambda seconds: (self.gate("bob").set() if job.state()["notes"] else None, time.sleep(0.002))
        self.assertEqual(job.run()["phase"], "approved")
        self.assertIn(b"Hurry.", self.agents.of("bob")[1].prompt)
        for name, about in (("odd", dict(until="soon")), ("list", dict(tasks=["ann"]))):
            job = self.start([tool(**(dict(choice="assign", tasks={"ann": "x"}) | about)), routine], {}, name=name)
            self.agents.table[("lead", 1, 2)] = routine
            self.assertEqual(job.run()["phase"], "approved")
            self.assertIn(b"not in the agreed form", self.agents.of("lead")[1].prompt)

    def test_one_worker_at_a_time_leaves_room_for_the_lead(self):
        """Bob only returns once the lead has had its turn, which must not wait for a free place."""
        self.running = self.job(plan(TEAM, parallel=1), {
            ("lead", 1): done("assign", workers=("ann", "bob"), any_=True),
            ("lead", 2): self.opens("bob", then=done("wait", "Go on.")), "bob": self.works("bob")})
        self.assertEqual(self.running.run()["phase"], "approved")

    # A steer. The gates of the workers open only inside a turn of the lead.

    def steers(self, *steps):
        """Take one step for each time the driver rests while both workers run and the lead waits."""
        steps = list(steps)

        def wait(seconds):
            active = self.running.state()["active"]
            if steps and active.keys() == {"ann", "bob"} and all(t["status"] == "running" for t in active.values()):
                steps.pop(0)()
            time.sleep(0.002)
        self.running.wait = wait

    def workers(self):
        return {name: self.works(name, f"From {name}.") for name in ("ann", "bob")}

    def test_a_steer_reaches_the_lead_before_any_worker_returns(self):
        seen = []

        def second(turn):
            seen.append(self.running.state())
            return done("wait", "Bob should know.", told={"bob": "Use blue."})(turn)

        def bob(turn):
            self.assertIn(b"Use blue.", turn.prompt)
            self.gate("ann").set()
            return done(text="It is blue.")(turn)

        job = self.start([BOTH, second], self.workers())
        self.agents.table |= {("bob", 1, 1): self.works("bob"), ("bob", 1, 2): bob}
        turns = []

        def steer():
            for _ in range(2):
                job.steer("lead", b"The colour is blue.", key="colour")

        def later():    # The lead went back to waiting. The same command again wakes nobody.
            job.steer("lead", b"The colour is blue.", key="colour")
            turns.append(len(self.agents.of("lead")))

        self.steers(steer, later, lambda: None, lambda: turns.append(len(self.agents.of("lead"))),
                    self.gate("bob").set)
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual((seen[0]["reports"], sorted(seen[0]["active"])), ({}, ["ann", "bob", "lead"]))
        self.assertEqual(turns, [2, 2])
        first, woken, last = self.agents.of("lead")
        self.assertEqual((woken.session, woken.choices), (f"lead-{first.id[:8]}", ("assign", "wait")))
        self.assertIn(b"[colour] The colour is blue.", woken.prompt)
        self.assertNotIn(b"The colour is blue.", last.prompt)
        self.assertIn(b"It is blue.", last.prompt)
        self.assertIn(b"From ann.", last.prompt)
        self.assertEqual([len(self.agents.of(role)) for role in ("ann", "bob", "arbiter")], [1, 2, 2])
        self.assertEqual(len(self.events(job, "note")), 1)
        self.assertEqual(views.notes(job, key="colour")[0]["state"], "read")
        self.assertTrue(views.verify(job)["verified"])

    def test_returns_during_the_steered_turn_are_reported_once(self):
        job = self.start([BOTH, self.opens("ann", "bob", then=done("wait", "Go on."))], self.workers())
        self.steers(lambda: job.steer("lead", b"Hurry."))
        self.assertEqual(job.run()["phase"], "approved")
        _, woken, last = self.agents.of("lead")
        for report in (b"From ann.", b"From bob."):
            self.assertNotIn(report, woken.prompt)
            self.assertEqual(last.prompt.count(report), 1)

    def test_a_lead_at_work_reads_it_in_that_turn(self):
        job = self.start([], self.workers())

        def thinking(turn):
            job.steer("lead", b"Only two.", key="two", turn=1)
            job.steer("lead", b"Be brief.")
            return BOTH(turn)

        self.agents.table |= {("lead", 1, 1): thinking, ("lead", 1, 2): BOTH}
        rests = []
        self.steers(*[lambda: rests.append(len(self.agents.of("lead")))] * 3,
                    lambda: [self.gate(name).set() for name in ("ann", "bob")])
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual(rests, [2] * 3, "the turn went on once, and no other was opened")
        self.assertEqual([(turn.number, turn.attempt) for turn in self.agents.of("lead")], [(1, 1), (1, 2), (2, 1)])
        self.assertIn(b"Only two.", self.agents.of("lead")[1].prompt)
        self.assertIn(b"Be brief.", self.agents.of("lead")[1].prompt)

    def test_a_usage_limit_of_the_steered_turn_does_not_repeat_it(self):
        job = self.start([BOTH], self.workers())
        self.agents.table |= {("lead", 2, 1): lambda turn: Limited(int(self.clock()), reset=int(self.clock()) + 1),
                              ("lead", 2, 2): self.opens("ann", "bob", then=done("wait", "Go on."))}
        self.steers(lambda: job.steer("lead", b"Hurry."))

        rest = job.wait
        job.wait = lambda seconds: (rest(seconds), setattr(self.clock, "ahead", self.clock.ahead + 5))
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual([(turn.number, turn.attempt) for turn in self.agents.of("lead")],
                         [(1, 1), (2, 1), (2, 2), (3, 1)])

    def test_a_paused_job_keeps_it_for_later(self):
        job = self.start([BOTH, self.opens("ann", "bob", then=done("wait", "Go on."))], self.workers())
        counts = []
        self.steers(job.pause, lambda: job.steer("lead", b"Hurry."), lambda: None,
                    lambda: (counts.append(len(self.agents.of("lead"))), job.resume()))
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual((counts, len(self.agents.of("lead"))), ([1], 3))

    def test_whoever_changes_the_agent_decides_about_a_waiting_steer_first(self):
        job = self.job(TEAM, {("lead", 2): done("wait")})
        job.run(once=True)
        job.run(once=True)
        job.pause()
        before = job.steer("lead", b"Status please.", key="report")
        row, = views.notes(job, key="report")
        self.assertEqual((row["state"], row["about"]), ("waiting", "the job is paused"))
        with self.assertRaisesRegex(Hold, "pending steer"):
            job.swap("lead", {"model": "different"})
        with self.assertRaisesRegex(Hold, "pending steer"):
            job.configure(plan(TEAM, roles__lead__profile={"model": "different"}))
        with self.assertRaises(Hold):
            job.steer("lead", b"Status please.", key="report", turn=True)
        self.assertEqual(job.state(), before)
        job.resume()
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual(views.notes(job, key="report")[0]["state"], "read")
        self.assertTrue(views.verify(job)["verified"])

    def test_a_steer_goes_with_its_turn_to_the_backup(self):
        """Nobody is asked then. The steer must not make the team wait for hours that the backup would save."""
        spare = {"model": "spare"}
        for name, act in (("before", None), ("meanwhile", lambda job: job.steer("lead", b"Hurry.", key="now"))):
            with self.subTest(steered=name):
                job = self.job(plan(TEAM, roles__lead__backup=spare), {
                    "writer": Running(), ("lead", 2, 2): done("wait")}, {"writer": Running()}, name=name)
                self.agents.table["lead", 2, 1] = lambda turn, act=act, job=job: (
                    act and act(job), Limited(int(self.clock()), reset=int(self.clock()) + 18000))[1]
                self.leave(job)
                before = self.clock.ahead
                job.steer("lead", b"Hurry." if act is None else b"Take stock.", key="now" if act is None else "stock")
                self.leave(job)
                first, limited, backup = self.agents.of("lead")
                self.assertEqual((backup.profile, backup.session), (spare, None))
                self.assertIn(b"[now] Hurry.", backup.prompt)
                self.assertEqual(self.clock.ahead, before, "it did not wait for the reset")
                self.assertEqual({row["state"] for row in views.notes(job)}, {"read"})
                self.assertTrue(views.verify(job)["verified"])

    def test_a_steer_whose_turn_is_gone_blocks_nothing(self):
        """Ann waits for her limit when Bob stops the round, so her turn ends without the steer."""
        job = self.start([BOTH], {
            "ann": lambda turn: (job.steer("ann", b"Use blue."), Limited(int(self.clock()), session="ann-1"))[1],
            "bob": lambda turn: (self.gate("bob").wait(20), done("stop", "It contradicts itself.")(turn))[1]})

        def wait(seconds):
            if job.state()["active"].get("ann", {}).get("status") == "limited":
                self.gate("bob").set()
            time.sleep(0.002)

        job.wait = wait
        while not job.state()["fault"]:
            job.run(once=True)
        job.pause()
        self.assertEqual(views.notes(job)[0]["state"], "expired")
        self.assertEqual(views.status(job)["open_notes"], {})
        job.swap("ann", {"model": "different"})
        self.assertTrue(views.verify(job)["verified"])

    def test_a_limit_in_a_stopped_round_ends_the_turn(self):
        """Bob stopped the round. Nobody waits hours for Ann then, and no backup starts paid work."""
        for backup in (None, {"model": "spare"}):
            with self.subTest(backup=backup):
                self.gates.clear()
                sample = plan(TEAM, roles__worker__backup=backup) if backup else TEAM

                def ann(turn):
                    job.note("ann", b"Hurry.", turn=1)
                    self.gate("ann").wait(20)
                    return Limited(int(self.clock()), session="a", reset=int(self.clock()) + 18000)

                self.running = job = self.job(sample, {
                    ("lead", 1): BOTH, ("bob", 1): done("stop", "It contradicts itself."), ("ann", 1): ann},
                    name=str(bool(backup)))
                before = self.clock.ahead
                job.wait = lambda seconds: (job.state()["fault"] and self.gate("ann").set(), time.sleep(0.002))
                self.assertEqual(job.run()["phase"], "approved")
                self.assertEqual((len(self.agents.of("ann")), self.clock.ahead), (1, before))
                self.assertIn(b"did not finish: ann", self.agents.of("lead")[1].prompt)
                self.assertEqual(views.notes(job)[0]["state"], "closed")
                self.assertTrue(views.verify(job)["verified"])

    def test_worker_at_capacity_does_not_hide_a_ready_lead(self):
        job = self.job(TEAM, {"writer": lambda turn: Limited(int(self.clock()), reset=int(self.clock()) + 60)})
        job.wait = None    # Do not advance the clock past reset during run --once.
        for _ in range(3):
            job.run(once=True)
        self.assertEqual(views.status(job)["state"], "limited")
        job.steer("lead", b"Take stock.", key="stock")
        self.assertEqual(views.status(self.reopen(job))["state"], "ready")

    def test_a_job_pinned_to_another_package_is_not_steered(self):
        job = self.start([], {})
        self.agents.table[("arbiter", 1)] = done("dispatch", "Begin.")
        job.run(once=True)
        before = job.state()
        with patch("cluster_arc.job.package_release", return_value={"job.py": digest("newer")}):
            with self.assertRaisesRegex(Hold, "pinned version or upgrade"):
                job.steer("lead", b"Now.")
            self.assertEqual(job.state(), before)
            job.note("lead", b"A plain note is as before.")
        (job.objects.root / before["release"]).unlink()     # Early versions kept no list of their files.
        self.assertRaisesRegex(Hold, "pinned version or upgrade", job.steer, "lead", b"Now.")

    def test_a_waiting_steer_says_what_comes_first(self):
        job = self.job(plan(TEAM, max_turns=4), {("lead", 1): done("assign", workers=("ann", "bob"))} | dict.fromkeys(
            ("ann", "bob"), Running()), dict.fromkeys(("ann", "bob"), Running()))
        self.leave(job)
        job.steer("lead", b"Hurry.", key="now")
        about = lambda: views.notes(job, key="now")[0]["about"]
        self.assertEqual(about(), "max_turns is reached")
        job.pause()
        self.assertEqual(about(), "the job is paused")
        job = self.job(TEAM, {("lead", 1): BOTH, "ann": Running(), "bob": Running()},
                       {"ann": done("stop", "It contradicts itself."), "bob": Running()}, name="other")
        self.leave(job)
        job.steer("lead", b"Hurry.", key="now")
        self.assertEqual(sorted(job.state()["active"]), ["bob"])
        self.assertEqual(about(), "a worker stopped the round, and all return first")
        self.agents.evidence["bob"] = OSError("lost")
        job.run()
        self.assertEqual(about(), "a held turn comes first")

    def test_a_steer_brings_a_background_driver_back_and_a_note_does_not(self):
        job = self.start([], {})
        job.run(once=True)
        (job.root / "background").touch(mode=0o600)
        with patch.object(job, "start") as start:
            job.note("lead", b"Later.")
            start.assert_not_called()
            job.steer("lead", b"Now.", key="act")
            job.steer("lead", b"Now.", key="act")
            start.assert_called_once()

    def test_queued_steer_survives_reentry_and_only_wakes_one_writer(self):
        evidence = {"writer": Running()}
        job = self.job(TEAM, {"writer": Running(), ("lead", 2): done("wait", "Keep going.")}, evidence)
        self.leave(job)
        job.note("lead", b"Later.")
        self.assertIsNone(job.rules.due(job.state()))

        def steer(_):
            return self.reopen(job).steer("lead", b"Act.", key="act")["receipt"]

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(len(set(pool.map(steer, range(2)))), 1)
        before, = views.notes(job, key="act")
        self.assertTrue(before["steer"])
        self.assertEqual((before["state"], list(before["receipts"])), ("waiting", ["recorded"]))
        self.assertEqual((before["about"], views.notes(job, key="n1")[0]["about"]),
                         ("lead gets a turn for it now", "for the next turn"))
        seen = []

        def awake(turn):
            self.assertRaises(Pending, self.reopen(job).run)
            seen.extend(views.notes(job, key="act"))
            return done("wait", "Keep going.")(turn)

        self.agents.table["lead", 2] = awake
        self.leave(self.reopen(job))
        self.assertEqual(seen[0]["state"], "sent")
        self.assertEqual(set(seen[0]["receipts"]), {"recorded", "sent"})
        after, = views.notes(job, key="act")
        self.assertEqual(after["state"], "read")
        self.assertIn("read", after["receipts"])
        self.assertIsNone(job.rules.due(job.state()))
        self.agents.evidence["writer"] = done("return", "Held the line.")
        self.assertEqual(self.reopen(job).run()["phase"], "approved")
        _, steered, final = self.agents.of("lead")
        self.assertEqual(steered.prompt.count(b"[act] Act."), 1)
        self.assertIn(b"Later.", steered.prompt)
        self.assertNotIn(b"[act]", final.prompt)
        self.assertIn(b"Held the line.", final.prompt)
        self.assertEqual(len(self.agents.of("writer")), 1)
        self.assertTrue(views.verify(job)["verified"])

    def test_a_flow_step_between_turns_cannot_be_steered(self):
        job = self.job(FLOW)
        with self.assertRaisesRegex(Hold, "Use note"):
            job.steer("author", b"Now.")


class Rules(unittest.TestCase):
    def setUp(self):
        self.m = Machine(TEAM)
        self.m.play("dispatch")
        self.m.play("assign", workers=["ann", "bob"], until="any")
        for worker in ("ann", "bob"):
            self.m.start(worker)

    def refuse(self, *args, **kwargs):
        before = self.m.s
        self.assertRaises(Hold, self.m.settle, *args, **kwargs)
        self.assertEqual(self.m.s, before)

    def test_what_a_lead_may_do_while_others_work(self):
        m = self.m
        self.assertIsNone(m.rules.due(m.s))
        m.settle("ann", "return")
        self.assertEqual(m.rules.due(m.s), "lead")
        lead = m.start(m.issue())
        for choice, more in (("candidate", {}), ("stop", {}), ("wait", {"until": "all"}), ("wait", {"until": "never"}),
                             ("wait", {"told": {"ann": digest("x")}}), ("assign", {"workers": ["bob"]}),
                             ("wait", {"snapshot": digest("not quiet")}), ("wait", {"tasks": {}})):
            with self.subTest(choice=choice, **more):
                self.refuse(lead, choice, **more)
        m.settle(lead, "wait")
        self.assertIsNone(m.rules.due(m.s), "it waits for all the others now")
        m.settle("bob", "return")
        self.assertEqual(m.rules.choices(m.s, m.turn(m.issue())), ("assign", "candidate", "stop"))

    def test_only_a_lead_that_goes_on_can_say_when(self):
        m = self.m
        self.refuse("ann", "return", until="any")
        m.settle("ann", "return")
        m.settle("bob", "return")
        lead = m.start(m.issue())
        self.refuse(lead, "candidate", until="any")
        self.refuse(lead, "candidate", told={"bob": digest("x")})
        self.refuse(lead, "wait")
        m.settle(lead, "candidate")
        self.assertEqual(m.s["phase"], "review")

    def test_a_held_worker_keeps_the_lead_waiting_too(self):
        m = self.m
        m("hold", **m.at("bob"), evidence=digest("?"))
        m.settle("ann", "return")
        self.assertRaises(Hold, m.issue, "lead")
        m("drop", **m.at("bob"), evidence=digest("gone"))
        self.assertEqual(m.rules.due(m.s), "lead")

    def test_the_wish_ends_with_the_round(self):
        m = self.m
        m.settle("ann", "stop")
        self.assertIsNone(m.rules.due(m.s), "a stopped round ends for everyone first")
        m.settle("bob", "return")
        m.play("stop")
        m.play("dispatch")
        self.assertEqual(m.s["until"], "all")


class Steer(unittest.TestCase):
    """The pure rules."""

    def machine(self, **changes):
        m = self.m = Machine(plan(TEAM, **changes))
        m.play("dispatch")
        m.play("assign", workers=["ann", "bob"])
        for worker in ("ann", "bob"):
            m.start(worker)
        return m

    def steer(self, role="lead", **more):
        self.m("note", role=role, text=digest("steer"), wake=True, **more)

    def due(self):
        return self.m.rules.due(self.m.s)

    def test_only_a_steer_wakes_and_only_the_lead(self):
        m = self.machine()
        m("note", role="lead", text=digest("note"))
        self.steer("ann")
        self.assertIsNone(self.due())
        self.assertNotIn("wake", m.s["notes"]["n1"])
        self.assertRaises(Hold, self.steer, "arbiter")
        self.assertRaises(Hold, m, "note", role="lead", text=digest("x"), wake=False)
        self.steer()
        self.assertEqual(self.due(), "lead")
        m("clear", note="n3", evidence=digest("never mind"))
        self.assertIsNone(self.due())

    def test_a_dropped_turn_does_not_wake_again(self):
        m = self.machine()
        self.steer()
        m("drop", **m.at(m.start(m.issue())), evidence=digest("lost"))
        self.assertIsNone(self.due())
        self.assertFalse(m.s["notes"]["n1"]["read"])

    def test_a_new_conversation_of_the_lead_is_not_woken_again(self):
        m = self.machine()
        self.steer()
        m.play("wait")
        m.s = m.s | dict(sessions={role: kept for role, kept in m.s["sessions"].items() if role != "lead"})
        self.assertIsNone(self.due())

    def test_a_report_that_waits_is_not_lost(self):
        m = self.machine()
        m.settle("ann", "return")
        self.steer()
        m.play("wait")
        self.assertIsNone(self.due())
        m.settle("bob", "return")
        self.assertEqual((self.due(), sorted(m.s["reports"])), ("lead", ["ann", "bob"]))

    def test_whatever_closes_admission_comes_first(self):
        m = self.machine()
        self.steer()
        m("hold", **m.at("bob"), evidence=digest("?"))
        self.assertRaises(Hold, m.issue, "lead")
        m("drop", **m.at("bob"), evidence=digest("gone"))
        self.assertEqual(m.issue(), "lead")
        m = self.machine(max_turns=4)
        self.steer()
        self.assertEqual(m.rules.closed(m.s), "spent")
        self.assertRaises(Hold, m.issue, "lead")

    def test_a_stopped_round_still_ends_for_everyone_first(self):
        m = self.machine()
        m.settle("ann", "stop")
        self.steer()
        self.assertIsNone(self.due())
        m.settle("bob", "return")
        self.assertEqual(self.due(), "lead")


if __name__ == "__main__":
    unittest.main()
