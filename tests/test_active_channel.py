"""A pipe and synthetic events exercise the shared turn transport, without a provider."""
from contextlib import contextmanager
import json
import os
import unittest
from unittest.mock import Mock

from cluster_arc.records import Hold, digest
from cluster_arc_team.channel import TurnChannel, subscribe


class Channel(unittest.TestCase):
    def setUp(self):
        r, w = os.pipe()
        self.stream = os.fdopen(r, "rb")
        self.addCleanup(self.stream.close)
        self.out = os.fdopen(w, "wb", buffering=0)
        self.addCleanup(self.out.close)
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        self.port = Mock()
        self.watch = Mock(fd=r)
        self.watch.wait.side_effect = lambda: os.read(r, 1)
        self.wake = lambda: os.write(w, b"!")
        self.tasks = []
        self.frames = []
        self.line = TurnChannel(self.port, self.watch, self.stream, self.read, self.write,
                                lambda: 1 + len(self.frames), "sample", "current")
        self.port.take.side_effect = self.take

    def take(self, key):
        self.assertEqual(key, digest("current"))
        return self.tasks.pop(0) if self.tasks else None

    def enqueue(self, kind="steer", key="a"):
        self.tasks.append(dict(action=kind, key=key, body="note" if kind=="steer" else None))

    def write(self, frame):
        self.frames.append(frame)

    def feed(self, *values):
        self.out.write(b"".join(json.dumps(value).encode() + b"\n" for value in values))

    def read(self):
        raw = self.stream.readline()
        if not raw:
            raise EOFError
        return json.loads(raw)

    def end(self, status="completed", thread="sample"):
        return dict(method="turn/completed",
                    params=dict(threadId=thread, turn=dict(id="current", status=status)))

    def test_one_reply_per_claim(self):
        self.enqueue()
        self.enqueue("interrupt", "b")
        self.feed(dict(id=1, result=dict(turnId="current")), dict(id=2, result={}),
                  self.end("interrupted"))
        self.assertEqual(self.line.read(), self.end("interrupted"))
        self.assertEqual(self.line.interrupt, "b")
        self.assertEqual(self.line.steers, ["note"])
        self.assertEqual(self.frames[0]["params"]["expectedTurnId"], "current")
        self.assertEqual(self.frames[1]["params"], dict(threadId="sample", turnId="current"))
        self.assertEqual(self.port.resolve.call_count, 2)
        self.assertRaises(Hold, self.line.read)

    def test_wrong_thread(self):
        self.feed(self.end(thread="old"))
        self.assertRaises(Hold, self.line.read)

    def test_old_id(self):
        self.enqueue()
        self.feed(dict(id=0, result=dict(turnId="current")))
        self.assertRaises(Hold, self.line.read)
        self.port.resolve.assert_called_once_with("a", accepted=None)

    def test_wrong_result(self):
        self.enqueue()
        self.feed(dict(id=1, result={"turnId":"another"}))
        self.assertRaises(Hold, self.line.read)
        self.port.resolve.assert_called_once_with("a", accepted=None)

    def test_mixed_error(self):
        self.enqueue()
        self.feed(dict(id=1, error=dict(code=-32602), result={"turnId":"current"}))
        self.assertRaises(Hold, self.line.read)
        self.port.resolve.assert_called_once_with("a", accepted=None)

    def test_no_terminal_credit_without_ack(self):
        self.enqueue("interrupt")
        self.feed(self.end())
        self.assertEqual(self.line.read(), self.end())
        self.port.resolve.assert_called_once_with("a", accepted=None)
        self.assertIsNone(self.line.interrupt)

    def test_no_more_sends_after_terminal(self):
        self.enqueue("interrupt")
        self.enqueue("steer", "b")
        self.feed(self.end(), dict(method="thread/status/changed", params=dict(threadId="sample")),
                  dict(id=1, result={}))
        self.assertEqual(self.line.read(), self.end())
        self.assertEqual(len(self.frames), 1)
        self.assertRaises(Hold, self.line.read)

    def test_invalid_method(self):
        self.enqueue("interrupt")
        self.feed(dict(id=1, error=dict(code=-32601)), self.end())
        self.assertEqual(self.line.read(), self.end())
        self.port.resolve.assert_called_once_with("a", accepted=False)

    def test_unclassified_failure(self):
        self.enqueue()
        self.feed(dict(id=1, error=dict(code=-32000)), self.end())
        self.assertEqual(self.line.read(), self.end())
        self.port.resolve.assert_called_once_with("a", accepted=None)
        self.assertFalse(self.line.steers)

    def test_transport_ended(self):
        self.enqueue()
        self.out.close()
        self.assertRaises(EOFError, self.line.read)
        self.port.resolve.assert_called_once_with("a", accepted=None)

    def test_watch_unavailable_preserves_read(self):
        @contextmanager
        def missing(_):
            raise PermissionError
            yield
        with subscribe(self.port, missing, self.stream) as watch:
            self.assertIsNone(watch)
            self.line.watch = watch
            self.feed(self.end())
            self.assertEqual(self.line.read(), self.end())
        self.port.unavailable.assert_called_once_with()
        self.port.take.assert_not_called()

    def test_notification_kept_during_tool(self):
        self.line.can_send = False
        self.enqueue()
        self.wake()
        self.feed(dict(method="item/completed"))
        self.assertEqual(self.line.read()["method"], "item/completed")
        self.assertFalse(self.frames)
        self.line.can_send = True
        self.feed(dict(id=1, result=dict(turnId="current")), self.end())
        self.line.read()
        self.assertEqual(len(self.frames), 1)
