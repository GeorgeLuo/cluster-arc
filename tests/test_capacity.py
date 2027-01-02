"""No blind retries, including when a provider resets before its original estimate."""
from dataclasses import replace
import time
from datetime import datetime, timezone
from unittest.mock import patch

from cluster_arc import Hold, Limited, capacity, views
from cluster_arc.records import digest, put
from support import DESK, JobTest, done


class Capacity(JobTest):
    def stop(self, *, arrived=True):
        job = self.job(DESK)
        job.wait = None
        job.poll = .01
        self.agents.recheck_limits = True
        def limit(turn):
            clock = int(time.time())
            self.limit = Limited(clock, reset=clock + 7200, session="seat" if arrived else None,
                                 position={"offset": 3} if arrived else None,
                                 proof={"result": digest("confirmed")})
            return self.limit
        self.agents.table.update({("reviewer", 1, 1): limit, ("reviewer", 1, 2): done(text="Finished")})
        self.agents.evidence["reviewer"] = lambda _: self.limit
        job.ask("reviewer", b"Keep the original task.", key="question")
        s = job.run(once=True)
        self.assertEqual(s["active"]["reviewer"]["status"], "limited")
        self.assertEqual(len(self.agents.calls), 1)
        job.expect = s["receipt"]
        return job

    def check(self, job, available=True, **edits):
        checked = self.limit.detected + 5
        self.clock.ahead = 6
        def read(turn, receipt):
            self.assertEqual(turn, self.agents.calls[0])
            self.assertEqual(receipt, job.state()["receipt"])
            return dict(available=available, checked=checked, proof=digest("status")) | edits
        self.agents.capacity = read
        with patch("cluster_arc.journal.now", return_value=datetime.fromtimestamp(
                checked, tz=timezone.utc).isoformat()):
            return job.capacity("reviewer")

    def test_changed_position_continues_only_after_fresh_status(self):
        job = self.stop()
        start = job.state()
        check = self.check(job)
        self.assertEqual(check["state"], "available")
        self.assertEqual(len(self.agents.calls), 1)
        state = self.reopen(job).state()
        self.assertEqual(state["sessions"], start["sessions"])
        self.assertEqual(state["receipt"], check["receipt"])
        job.expect = state["receipt"]
        with self.assertRaises(Hold):
            self.check(job)
        job.expect = None
        job.run()
        first, resume = self.agents.calls
        self.assertEqual((resume.session, resume.position), ("seat", {"offset": 3}))
        self.assertNotEqual(first.prompt, resume.prompt)
        self.assertEqual(self.agents.inspected[-1], first)
        self.assertEqual(self.kinds(job).count("capacity_ready"), 1)
        self.assertEqual(self.kinds(job).count("release"), 1)
        views.verify(job)

    def test_before_intake_and_real_reset(self):
        job = self.stop(arrived=False)
        before = job.state()
        self.assertEqual(self.check(job, False)["state"], "exhausted")
        self.assertEqual(before, job.state())
        self.clock.ahead = 7201
        job.run()
        first, second = self.agents.calls
        self.assertIsNone(second.session)
        self.assertEqual(first.prompt, second.prompt)
        self.assertEqual(self.agents.inspected[-1], first)
        views.verify(job)

    def test_stale_or_unknown_cannot_shorten(self):
        job = self.stop()
        state = job.state()
        for edits in (dict(checked=self.limit.detected), dict(available=1), dict(proof="bad"),
                      dict(checked=self.limit.detected + 500)):
            with self.assertRaises(Hold):
                self.check(job, **edits)
        with self.assertRaises(Hold):
            capacity.fresh(120, 241, 10)
        self.agents.capacity = lambda *_: None
        self.assertEqual(job.capacity("reviewer")["state"], "unknown")
        job.expect = digest("stale")
        with self.assertRaises(Hold):
            job.capacity("reviewer")
        self.assertEqual(state, job.state())

    def test_failed_recheck_or_evidence_change_holds_before_resend(self):
        job = self.stop()
        self.check(job)
        self.agents.evidence["reviewer"] = replace(self.limit, position={"offset": 4})
        result = job.run()
        self.assertEqual(result["active"]["reviewer"]["status"], "held")
        self.assertEqual(len(self.agents.calls), 1)

    def test_evidence_changed_at_rest(self):
        job = self.stop()
        put(self.agents.calls[0].folder / "later", b"Changed")
        with self.assertRaises(Hold):
            self.check(job)
        self.assertEqual(len(self.agents.calls), 1)

    def test_race_during_status(self):
        job = self.stop()
        def competing(turn, receipt):
            self.reopen(job).pause()
            return dict(checked=self.limit.detected + 1, available=True, proof=digest("status"))
        self.agents.capacity = competing
        self.clock.ahead = 2
        with self.assertRaises(Hold):
            job.capacity("reviewer")
        self.assertTrue(job.state()["paused"])
        self.assertNotIn("capacity_ready", self.kinds(job))
