"""Exercise the adapter boundary with an offline, gated tool and a real inbox."""
import threading
import time

from cluster_arc import Continue, Done, Inbox, Interrupted, views
from support import DESK, JobTest


class LiveControls(JobTest):
    def attempt(self, end):
        job = self.job(DESK)
        job.ask("reviewer", b"First.", key="first")
        job.run()
        job.ask("reviewer", b"Use the tool.", key="tool")
        busy, release = threading.Event(), threading.Event()
        evidence = []

        def tool(turn):
            inbox = Inbox(turn)
            busy.set()
            self.assertTrue(release.wait(20))
            rows = inbox.new()
            self.assertFalse(inbox.new())
            self.assertEqual([r["id"] for r in rows], ["guide"] + (["stop"] if end != "done" else []))
            self.assertEqual(rows[0]["text"], "Use blue.")
            if end == "unknown":
                raise OSError("lost acknowledgment")
            if end == "stop":
                self.assertTrue(rows[1]["interrupt"])
                return Continue(turn.session, turn.profile, position=7, heard=("guide",),
                                proof={"terminal": "interrupted"})
            return Done(turn.session, turn.profile, "Used blue.", heard=("guide",))

        self.agents.table["reviewer", 2] = tool
        self.agents.interrupt = lambda turn, force: None

        def wait(seconds):
            if busy.is_set() and not release.is_set():
                other = self.reopen(job)
                try:
                    for _ in range(2):
                        other.steer("reviewer", b"Use blue.", key="guide")
                    evidence.extend(views.notes(other, key="guide"))
                    if end != "done":
                        for _ in range(2):
                            other.interrupt("reviewer", turn=2, key="stop")
                        evidence.extend(views.notes(other, key="stop"))
                finally:
                    release.set()
            time.sleep(0.002)

        job.wait = wait
        job.run()
        self.assertEqual((evidence[0]["state"], evidence[0]["steer"]), ("waiting", True))
        self.assertNotIn("read", evidence[0]["receipts"])
        if end != "done":
            self.assertEqual(evidence[1]["state"], "requested")
            self.assertFalse(evidence[1]["verified"])
        self.assertEqual(len(self.agents.calls), 2)
        self.assertTrue(views.verify(job)["verified"])
        return self.reopen(job)

    def test_a_verified_delivery_needs_no_second_turn(self):
        job = self.attempt("done")
        self.assertEqual(job.answer("tool"), "Used blue.")
        self.assertEqual(views.notes(job, key="guide")[0]["state"], "read")

    def test_cooperative_interrupt_then_resume_from_the_verified_position(self):
        job = self.attempt("stop")
        self.assertRaises(Interrupted, job.answer, "tool")
        stop, = views.notes(job, key="stop")
        self.assertEqual((stop["state"], stop["verified"]), ("interrupted", True))
        job.ask("reviewer", b"Another question.")
        job.run()
        _, stopped, next_turn = self.agents.calls
        self.assertEqual((next_turn.session, next_turn.position), (stopped.session, 7))
        self.assertEqual(next_turn.prompt, b"Another question.")

    def test_lost_control_delivery_stays_unconfirmed(self):
        job = self.attempt("unknown")
        self.assertFalse(views.notes(job, key="stop")[0]["verified"])
        self.assertNotIn("read", views.notes(job, key="guide")[0]["receipts"])
        self.assertEqual(job.run()["active"]["reviewer"]["status"], "held")
        self.assertEqual(len(self.agents.calls), 2)
