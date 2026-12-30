"""Targeted commands for a single reserved native turn.

Both a member journal and a site-specific driver can use the same transitions.
The host supplies the authenticated writer, storage gate and verified terminal.
A receipt is never a request to launch a conversation.
"""
import os
import re
import stat

from cluster_arc.records import digest, put, read, require, sha


RESPONSES = {"accept_control": "accepted", "reject_control": "rejected",
             "uncertain_control": "uncertain"}
CONTROL_EVENTS = frozenset({"control", "claim_control", "unavailable", *RESPONSES})


def pin(value):
    require(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)
            and value != "0" * 64, "Invalid control digest")


def settled_controls(s, turn, interrupted):
    """Only call after validating the native input and terminal evidence."""
    a = s["active"]
    controls = s.get("controls", {}).copy()
    if a.get("controls"):
        for ref in a["controls"]:
            command = controls[ref]
            status = command["status"]
            require(status != "claimed" and command.get("turn", turn) == turn,
                    "Unresolved or mismatched control")
            if status == "accepted":
                if command["action"] == "steer":
                    status = "delivered"
                else:
                    status = "interrupted" if interrupted else "completed_first"
            elif status == "queued":
                status = "expired"
            controls[ref] = command | dict(status=status)
    return controls


def change_control(s, kind, d):
    """Only the fenced owner claims a control. A claim is never retried."""
    require(kind in CONTROL_EVENTS, "Unknown active control")
    a = s["active"]
    require(s["phase"] in ("running", "draining") and a and not a["proof"]
            and d.get("id") == a["id"], "No matching active task")
    require(not a.get("unavailable"), "Active transport unavailable")
    if kind == "unavailable":
        require(set(d) == {"id", "owner"} and d["owner"] == s["owner"], "Wrong controller")
        return s | dict(active=a | dict(unavailable=True))
    controls = s.get("controls", {})
    key = d.get("key")
    pin(key)
    if kind == "control":
        require(set(d) == {"id", "key", "action", "content"}, "Unexpected control fields")
        require(key not in controls and not a.get("interrupt"), "Repeated or closing control")
        if d["action"] == "steer":
            pin(d["content"])
            require(not s["paused"] and s["phase"] == "running", "Admission closed")
        else:
            require(d["action"] == "interrupt" and d["content"] is None, "Unknown control")
            a = a | dict(interrupt=key)
        a = a | dict(controls=[*a.get("controls", []), key])
        entry = d | dict(number=a["number"], status="queued")
    else:
        require(set(d) == {"id", "key", "turn", "owner"}, "Unexpected response fields")
        pin(d["owner"])
        pin(d["turn"])
        require(d["owner"] == s["owner"] and key in a.get("controls", []), "Wrong controller")
        entry = controls[key]
        if kind == "claim_control":
            first = next((k for k in a["controls"]
                          if controls[k]["status"] in ("queued", "claimed")), None)
            require(first == key and entry["status"] == "queued" and d["turn"] not in s["turns"]
                    and d["turn"] == a.get("bound_turn", d["turn"]), "Control unavailable")
            a = a | dict(bound_turn=d["turn"])
            entry = entry | dict(status="claimed", turn=d["turn"])
        else:
            require(entry["status"] == "claimed" and entry["turn"] == d["turn"],
                    "Control response mismatch")
            status = RESPONSES[kind]
            entry = entry | dict(status=status)
            if status == "rejected" and entry["action"] == "interrupt":
                a = {k: v for k, v in a.items() if k != "interrupt"}
    return s | dict(active=a, controls={**controls, key: entry})


def _private(path, directory=False):
    entry = path.lstat()
    kind = stat.S_ISDIR(entry.st_mode) if directory else (
        stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1)
    require(kind and path.resolve(strict=True) == path and entry.st_uid == os.geteuid()
            and not entry.st_mode & 0o7077, "Unsafe transfer store")


class ActiveTurn:
    """Private adapter handle. Only the current activation receives one."""

    def __init__(self, cluster, state):
        self.cluster = cluster
        self.owner = state["owner"]
        self.reservation = state["active"]["id"]
        self.turn = self.claim = None

    def take(self, turn):
        """Pass the digest of the actual native turn after the start response."""
        pin(turn)
        require(self.turn in (None, turn) and self.claim is None, "Control already in flight")
        self.turn = turn
        with self.cluster._lock():
            s, _ = self.cluster._snapshot()
            a = s["active"]
            require(a and a["id"] == self.reservation and s["owner"] == self.owner, "Stale owner")
            for key in a.get("controls", []):
                cmd = s["controls"][key]
                require(cmd["status"] != "claimed", "Unresolved control")
                if cmd["status"] != "queued":
                    continue
                body = None
                if cmd["action"] == "steer":
                    path = self.cluster.root / ("steer-" + cmd["content"])
                    _private(path)
                    data = read(path, self.cluster.host.input_limit)
                    require(sha(data) == cmd["content"], "Changed steering input")
                    body = data.decode()
                self.claim = dict(id=a["id"], owner=self.owner, key=key, turn=turn)
                self.cluster._record(s, "claim_control", **self.claim)
                return dict(action=cmd["action"], key=key, body=body)
        return None

    def unavailable(self):
        """A control transport was unavailable before any submission."""
        require(self.claim is None, "Control in flight")
        with self.cluster._lock():
            s, _ = self.cluster._snapshot()
            self.cluster._record(s, "unavailable", owner=self.owner, id=self.reservation)

    def resolve(self, key, *, accepted):
        """None records a lost response. No outcome releases a claim for replay."""
        require((type(accepted) is bool or accepted is None) and self.claim
                and self.claim["key"] == key, "Wrong control")
        with self.cluster._lock():
            s, _ = self.cluster._snapshot()
            kind = {True: "accept_control", False: "reject_control", None: "uncertain_control"}
            self.cluster._record(s, kind[accepted], **self.claim)
            self.claim = None


class DirectControls:
    """Operators never write provider frames. Only the bound reader can claim one."""

    def direct(self, action, number, reference, body=None):
        """A targeted control can never become an ordinary inbox request."""
        require(isinstance(reference, str) and reference.strip() and len(reference.encode()) <= 256
                and type(number) is int and number > 0, "Invalid control target")
        require(reference.isprintable() and action in ("steer", "interrupt"), "Invalid control")
        if action == "steer":
            require(type(body) is bytes and len(body) <= self.host.input_limit and
                    b"\0" not in body and body.decode().strip(), "Invalid steering input")
        else:
            require(body is None, "Unexpected interrupt input")
        key, content = digest(reference), sha(body) if body is not None else None
        with self._lock():
            s, _ = self._snapshot()
            old = s.get("controls", {}).get(key)
            if old:
                require((old["number"], old["action"], old["content"]) == (number, action, content),
                        "Control ID reused for a different request")
            else:
                a = s["active"]
                require(a and a["number"] == number, "Turn already ended or changed")
                require(callable(getattr(self.host, "activate_controlled", None)) and
                        callable(getattr(self.host, "authorize_control", None)),
                        "Adapter does not support active controls")
                require(key not in s.get("notes", {}) and key not in s.get("answers", {})
                        and key != a.get("reference"), "ID already used for ordinary work")
                data = dict(id=a["id"], key=key, action=action, content=content)
                change_control(s, "control", data)
                self.host.authorize_control(s, action)
                if "answers" in s:
                    require(not self.host.known(reference), "ID already used for queued work")
                if body is not None:
                    put(self.root / ("steer-" + content), body)
                self._record(s, "control", **data)
            return self.control_status(reference) | dict(duplicate=old is not None)

    def control_status(self, reference):
        s, events = self._snapshot()
        key = digest(reference)
        cmd = s.get("controls", {}).get(key)
        require(cmd, "Unknown control")
        history = [(e, h) for e, h in events if e["data"].get("key") == key or
                   (e["kind"] in ("interrupted", "return", "settle") and
                    e["data"]["id"] == cmd["id"])]
        event, receipt = history[-1]
        response_receipt = next((h for e, h in history if e["kind"] in RESPONSES), None)
        state = cmd["status"]
        response = {"accepted": True, "rejected": False, "delivered": True,
                    "interrupted": True, "completed_first": True}.get(state)
        return dict(turn=cmd["number"], action=cmd["action"], status=state,
                    registration=history[0][1], response=response_receipt,
                    acknowledged=response, seq=event["seq"], receipt=receipt,
                    phase=s["phase"], verified_interrupt=state == "interrupted")
