"""One turn, one owner, one existing stdio reader.

The caller owns notification validation and the provider's request ID sequence.
A control reply and the independently checked native outcome are separate facts.
"""
from contextlib import contextmanager, ExitStack
import os
import select

from cluster_arc.records import Hold, digest, require


def _buffered(stream):
    # select alone cannot see a frame that readline prefetched.
    if not hasattr(stream, "peek"):
        return False
    fd = stream.fileno()
    require(os.get_blocking(fd), "Unexpected control pipe")
    os.set_blocking(fd, False)
    try:
        return bool(stream.peek(1))
    finally:
        os.set_blocking(fd, True)


@contextmanager
def subscribe(port, factory, stream):
    """Subscribe before taking a snapshot. An unavailable watch disables controls only."""
    with ExitStack() as stack:
        try:
            if not os.get_blocking(stream.fileno()):
                raise OSError()
            watch = stack.enter_context(factory(port.cluster.path))
        except (AttributeError, OSError, ValueError, Hold):
            port.unavailable()
            watch = None
        yield watch


class TurnChannel:
    """Multiplex a local journal notification with the current provider stream."""

    def __init__(self, port, watch, stream, receive, send, next_id, thread, turn):
        require(thread and turn and type(thread) is str and type(turn) is str,
                "Missing active identity")
        self.port, self.watch, self.stream = port, watch, stream
        self.receive, self.send, self.next_id = receive, send, next_id
        self.thread, self.turn = thread, turn
        self.steers = []
        self.awaiting = self.interrupt = None
        self.scan = True
        self.closed = False
        self.can_send = True

    def _issue(self):
        self.scan = False
        cmd = self.port.take(digest(self.turn))
        if cmd is None:
            return
        params = dict(threadId=self.thread)
        if cmd["action"] == "steer":
            params.update(expectedTurnId=self.turn,
                          input=[dict(type="text", text=cmd["body"], text_elements=[])])
        else:
            require(cmd["action"] == "interrupt", "Unknown live command")
            params.update(turnId=self.turn)
        req = self.next_id()
        self.awaiting = (req, cmd)
        self.send(dict(id=req, method="turn/"+cmd["action"], params=params))

    def _resolve(self, accepted):
        _, cmd = self.awaiting
        self.port.resolve(cmd["key"], accepted=accepted)
        if accepted:
            if cmd["action"] == "steer":
                self.steers.append(cmd["body"])
            else:
                self.interrupt = cmd["key"]
        self.awaiting = None
        self.scan = True

    def _reply(self, obj):
        require(self.awaiting and type(obj.get("id")) is int and obj["id"] == self.awaiting[0]
                and "method" not in obj and ("result" in obj) != ("error" in obj),
                "Wrong control response")
        if "error" in obj:
            error = obj["error"]
            require(type(error) is dict and type(error.get("code")) is int,
                    "Malformed control error")
            # Only method/parameter rejection is a definite negative.
            self._resolve(False if error["code"] in (-32601, -32602) else None)
            return
        result = obj["result"]
        require(type(result) is dict, "Malformed control receipt")
        if self.awaiting[1]["action"] == "steer":
            require(result == {"turnId": self.turn}, "Different steer target")
        else:
            require(not result, "Unexpected interruption response")
        self._resolve(True)

    def _ready(self, wait):
        buffered = _buffered(self.stream)
        fds = [self.stream]
        if self.watch is not None:
            fds.append(self.watch.fd)
        ready, _, _ = select.select(fds, [], [], None if wait and not buffered else 0)
        if self.watch is not None and self.watch.fd in ready:
            self.watch.wait()
            self.scan = True
        return buffered or self.stream in ready

    def _terminal(self, event):
        data = event["params"]
        require(data["threadId"] == self.thread and data["turn"]["id"] == self.turn,
                "Terminal target mismatch")
        self.closed = True
        # Do not block the original return waiting for a lost control response.
        # Drain already buffered replies, including a crossing status notification.
        while self.awaiting and self._ready(False):
            response = self.receive()
            if response.get("method") == "thread/status/changed":
                require("id" not in response and response["params"]["threadId"] == self.thread,
                        "Wrong thread after terminal")
            else:
                self._reply(response)
        if self.awaiting:
            self._resolve(None)

    def read(self):
        require(not self.closed, "Reading past a terminal")
        try:
            while True:
                if self.watch is None:
                    event = self.receive()
                else:
                    if self.scan and self.can_send and not self.interrupt and not self.awaiting:
                        self._issue()
                    if not self._ready(True):
                        continue
                    event = self.receive()
                if "method" not in event:
                    self._reply(event)
                    continue
                if event["method"] == "turn/completed":
                    self._terminal(event)
                return event
        except Exception:
            if self.awaiting:
                self._resolve(None)
            raise
