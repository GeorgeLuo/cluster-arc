"""A lead that goes on after each return, and keeps idle workers busy while others still work."""
import threading
import time
import unittest

from cluster_arc import Done, Hold, views
from cluster_arc.records import digest
from support import TEAM, JobTest, done, plan, routine
from test_turns import Machine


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
        self.assertEqual((row["by"], row["role"], row["state"], row["turn"]), ("lead", "bob", "closed", 1))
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


if __name__ == "__main__":
    unittest.main()
