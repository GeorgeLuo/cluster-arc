"""Adapters keep their evidence but share sender exclusion and command ordering."""
import fcntl
import json
import io
import os
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from cluster_arc import Hold, Inbox, Running, controls, foreground, views
from cluster_arc.records import digest
from support import DESK, JobTest


class Channels(JobTest):
    def test_withdraw_before_claim_only_and_no_disclosure(self):
        job = self.job(DESK, {"reviewer": Running()}, {"reviewer": Running()})
        job.ask("reviewer", b"Question")
        self.leave(job)
        t = self.agents.calls[0]
        message = b"A synthetic private direction"
        job.steer(t.role, message, turn=1, key="instruction")
        row, = Inbox(t).new()
        s = job.state()
        self.assertEqual(controls.action(s, t, row), "steer")
        with self.assertRaises(Hold):
            controls.action(s, t, row | dict(text="changed"))
        with self.assertRaises(Hold):
            controls.action(s, SimpleNamespace(role=t.role, id="old"), row)
        with self.assertRaises(Hold):
            controls.withdraw(job, row["id"], "wait", lambda *_: True)
        job.pause()
        for claimed in (False, None, 1):
            with self.assertRaises(Hold):
                controls.withdraw(job, row["id"], "wait", lambda *_: claimed)
        s = controls.withdraw(job, row["id"], "wait", lambda _, turn, key: turn == t and key == row["id"])
        self.assertIsNone(controls.action(s, t, row))
        with patch.object(job.objects, "read", side_effect=AssertionError("read sealed data")):
            self.assertEqual(views.notes(job)[0]["text"], "[withdrawn]")
        with self.assertRaises(Hold):
            controls.withdraw(job, row["id"], "wait", lambda *_: True)

    def test_command_order_is_separate_from_acceptance(self):
        def step(state, index, primary=True, cancelled=False, **add):
            row = dict(state=state, at=index) | add
            return controls.command_step(chain, index, row, primary=primary, cancelled=cancelled,
                                         timestamp=lambda r: r["at"])
        chain = []
        with self.assertRaises(Hold):
            step("started", 1)
        for n, phase in enumerate(("queued", "started"), 1):
            chain.append((n, dict(state=phase, at=step(phase, n))))
        for bad in (dict(state="started"), dict(state="completed", idle=False), dict(state="cancelled"),
                    dict(state="completed", at=0)):
            with self.assertRaises(Hold):
                step(index=3, **bad)
        self.assertEqual(step("cancelled", 3, idle=True, cancelled=True), 3)
        self.assertEqual(step("completed", 4, primary=False, idle=False), 4)
        self.assertEqual(step("completed", 5), 5)

    def test_runtime_is_identified_separately_from_adapter(self):
        s = self.job(DESK)
        self.assertTrue(views.status(s)["build"]["matched"])
        with patch("cluster_arc.adapters.package_release", return_value={"example.py": digest(1)}):
            info = views.build(s)
        self.assertFalse(info["matched"])
        self.assertNotEqual(info["runtime"], info["pinned"])

    def test_bounded_output_counts_all_bytes_and_drains(self):
        for n in (0, 1, 10, 25, 40, 100, 300000):
            source = io.BytesIO(bytes(i % 256 for i in range(n)))
            total, head, tail = foreground.drain(source, 25, 15)
            self.assertEqual(source.tell(), n)
            self.assertEqual((total, head, tail), (n, source.getvalue()[:25], source.getvalue()[25:][-15:]))

    def test_incident_is_a_typed_immutable_reference(self):
        s = self.job(DESK).state()
        policy = dict(adapter="demo", roles=["reviewer"], phases=["start"], codes=["busy"])
        def ticket(code):
            return controls.incident(s, "reviewer", "start", code, **policy)
        value = ticket("busy")
        self.assertEqual(digest(value), digest(ticket("busy")))
        self.assertEqual(value["receipt"], s["receipt"])
        self.assertFalse({"message", "work", "session"} & value.keys())
        with self.assertRaises(Hold):
            ticket("private details")

    def test_immediate_rejection_while_busy_and_eof_drains(self):
        output = io.StringIO()
        started, release = Event(), Event()
        calls = []
        def dispatch(request):
            calls.append(request["id"])
            if request["id"] == 1:
                started.set()
                if not release.wait(5):
                    raise TimeoutError()
            return dict(id=request["id"], result={})
        def source():
            yield '{"id":1,"method":"tools/call"}'
            self.assertTrue(started.wait(5))
            yield '{"id":2,"method":"tools/call"}'
            yield '{"id":3,"method":"ping"}'
            self.assertTrue(json.loads(output.getvalue().splitlines()[0])["result"]["isError"])
            release.set()
        foreground.serve(dispatch, self.base, source=source(), output=output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [2, 3, 1])
        self.assertIn("result", replies[-1])
        self.assertEqual(calls, [1, 3])

    def test_second_client_and_uncertain_result_are_different(self):
        calls = []
        def failed(message):
            calls.append(message["id"])
            raise BlockingIOError("transport loss")
        def reply():
            data = io.StringIO()
            foreground.serve(failed, self.base, source=['{"method":"tools/call","id":1}'], output=data)
            return json.loads(data.getvalue())
        fd = os.open(self.base, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertTrue(reply()["result"]["isError"])
            self.assertFalse(calls)
        finally:
            os.close(fd)
        self.assertEqual(reply()["error"]["code"], -32603)
        self.assertEqual(calls, [1])
