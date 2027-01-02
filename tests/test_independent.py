"""Independent seats make progress without opening a second writer for either."""
from datetime import datetime, timezone
from threading import Event

from cluster_arc import Hold, scheduling, views
from cluster_arc.team import check
from support import JobTest, TEAM, done, plan
from test_turns import Machine

SAMPLE = plan(TEAM, independent=["reader", "builder"],
              worker_profiles={name: {"model": "same", "effort": "high"} for name in ("reader", "builder")})


class Independent(JobTest):
    def test_normal_and_opportunistic(self):
        for sample, free in ((TEAM, False), (SAMPLE, True)):
            m = Machine(sample)
            m.play("dispatch")
            m.play("assign", workers=["reader"])
            self.assertIsNone(m.rules.due(m.s))
            m.start("reader")
            self.assertEqual(m.rules.due(m.s), "lead" if free else None)
            if free:
                m.play("wait")
                self.assertIsNone(m.rules.due(m.s))
                m.limit("reader")
                self.assertIsNone(m.rules.due(m.s))

    def test_complete_in_either_order_and_separate_results(self):
        for first, other in (("builder", "reader"), ("reader", "builder")):
            m = Machine(SAMPLE)
            m.play("dispatch")
            m.play("assign", workers=[first])
            m.start(first)
            m.play("assign", workers=[other])
            m.start(other)
            self.assertIsNone(m.rules.due(m.s))
            m.settle(first, "return")
            self.assertEqual(m.rules.due(m.s), "lead")
            m.start(m.issue())
            a = m.turn("lead")
            m.settle(other, "return")
            self.assertIsNone(scheduling.last_return(m.s, other, before=a["opened"]))
            self.assertEqual(scheduling.available(m.s, a, SAMPLE["independent"]), [first])
            with self.assertRaises(Hold):
                m.settle("lead", "assign", workers=[other])
            m.settle("lead", "assign", workers=[first])
            self.assertEqual(m.s["unread"], [other])
            self.assertEqual(m.rules.due(m.s), "lead")
            self.assertEqual(scheduling.last_return(m.s, first)["role"], first)
            self.assertNotIn(first, m.s["reports"])
            m.play("wait")
            m.start(first)
            self.assertIsNone(m.rules.due(m.s))
            m.settle(first, "return")
            m.play("candidate")
            m.play("approve")

    def test_one_paused_wait_does_not_poll_and_limits_do_not_trigger_checks(self):
        m = Machine(SAMPLE | dict(lead_check_seconds=60))
        m.play("dispatch")
        m.play("assign", workers=["reader", "builder"])
        m.start("reader")
        m.start("builder")
        when = m.rules.check_at(m.s)
        with self.assertRaises(Hold):
            m.issue("lead")
        m("pause")
        self.assertIsNone(m.rules.check_at(m.s))
        m("resume")
        at = datetime.fromtimestamp(when, timezone.utc).isoformat()
        request = dict(role="lead", request=m.s["goal"], notes=[], snapshot=None)
        state = m.rules.on_issue(m.s, request, at)
        self.assertCountEqual(state["active"]["lead"]["busy"], ["reader", "builder"])
        self.assertIsNone(m.rules.check_at(state))
        m.limit("reader")
        self.assertGreaterEqual(m.rules.check_at(m.s), when)
        m.limit("builder")
        self.assertIsNone(m.rules.check_at(m.s))

    def test_named_workers_and_real_driver(self):
        peer, start = Event(), Event()
        def read(turn):
            start.set()
            if not peer.wait(8):
                raise Hold("The peer did not start")
            return done("return")(turn)
        def build(turn):
            peer.set()
            return done("return")(turn)
        def lead(turn):
            if turn.number == 1:
                self.assertIn(b"Independent seats", turn.prompt)
                return done("assign", workers=["reader"])(turn)
            if turn.number == 2:
                self.assertTrue(start.wait(8))
                return done("assign", workers=["builder"])(turn)
            return done("wait" if "wait" in turn.choices else "candidate")(turn)
        job = self.job(SAMPLE, {"reader": read, "builder": build, "lead": lead})
        self.assertEqual(views.status(job)["resolved_workers"], SAMPLE["worker_profiles"])
        job.wait = None
        job.poll = .01
        s = job.run()
        self.assertEqual(s["phase"], "approved")
        self.assertEqual(s["turns"]["reader"], 1)
        self.assertEqual(s["turns"]["builder"], 1)
        self.assertNotEqual(s["sessions"]["reader"]["id"], s["sessions"]["builder"]["id"])
        self.assertEqual(self.reopen(job).state(), s)
        views.verify(job)

    def test_bad_names_and_periods(self):
        for value in (["lead"], ["one", "one"], ["../two"], "abc", None):
            with self.assertRaises(Hold):
                check(TEAM | dict(independent=value))
        for value in (0, False, 3.5):
            with self.assertRaises(Hold):
                check(TEAM | dict(lead_check_seconds=value))
