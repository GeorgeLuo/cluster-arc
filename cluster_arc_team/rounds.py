"""Alternating authored dispatches, bounded implementation and independent review.

Only evidence digests go in this ledger. The adapter holds the actual bytes,
authenticates callers, verifies effects and enforces the dispatch lock.
"""
from pathlib import Path
import os
import sqlite3
import stat

from cluster_arc.journal import Ledger
from cluster_arc.plan import fields, name, text
from cluster_arc.records import digest, require
from .receipts import pin

CONTROLLERS = ("arbiter", "lead")


def _seconds(value):
    require(type(value) is int and value > 0, "Positive epoch seconds or interval required")
    return value


def reset_at(detected, window, *, started=None, reset=None):
    """Use an observed start or reset. If neither is usable, hold a full window."""
    _seconds(detected)
    _seconds(window)
    limits = []
    if started is not None:
        require(_seconds(started) <= detected, "Window starts in the future")
        if started + window > detected:
            limits.append(started + window)
    if reset is not None and _seconds(reset) > detected:
        limits.append(reset)
    return max(limits, default=detected + window)


def due(state):
    """Which decision is needed? No worker, timer, or paid call is initiated here."""
    if (state["paused"] or state["stalls"] or state["capacity"] or
            state["active"] or state["phase"] == "succeeded"):
        return None
    return "lead" if state["phase"] == "work" else "arbiter"


def ticket(state, role):
    """A one-use key, tied to the exact next effect and the current head."""
    return digest([state["run"], state["receipt"], state["round"], role])


def session_for(state, role):
    """An explicitly inherited identity is reserved even before its first turn."""
    if role in state["sessions"]:
        return state["sessions"][role]
    origin = state.get("origin")
    if origin and role in origin["carry"]:
        return origin["members"][role]
    return None


def _origin(origin):
    fields(origin, ("plan", "approval", "inquiry", "members", "carry"))
    _pins(origin, "plan", "approval", "inquiry")
    members, carry = origin["members"], origin["carry"]
    require(type(members) is dict and all(k in members for k in CONTROLLERS),
            "Missing source roles")
    for role, session in members.items():
        name(role)
        pin(session)
    require(len(set(members.values())) == len(members), "Shared source conversation")
    require(type(carry) is list and all(type(k) is str and k in members for k in carry)
            and carry == sorted(set(carry)), "Invalid carry selection")


def _pins(data, *keys):
    for key in keys:
        pin(data[key])


def _actor(state, data, *allowed):
    role = data["role"]
    active = state["active"].get(role)
    require(active and active["id"] == data["id"] and active["status"] in allowed,
            "Stale or inactive turn")
    return active


def _update(s, role, turn):
    return s | dict(active={**s["active"], role: turn})


def _settle(s, role, turn):
    return s | dict(active={k: v for k, v in s["active"].items() if k != role},
                    latest={**s["latest"], role: turn})


def _open(s):
    require(not s["paused"] and not s["stalls"] and not s["capacity"], "Admission closed")


def _plan(s, data):
    require(s["phase"] == "empty", "Already initialized")
    fields(data, ("run", "profiles", "context", "snapshot", "window"), ("origin",))
    if "origin" in data:
        _origin(data["origin"])
    _pins(data, "run", "context", "snapshot")
    fields(data["profiles"], (*CONTROLLERS, "worker"))
    for profile in data["profiles"].values():
        fields(profile, ("model", "effort"))
        text(profile["model"], 256)
        if profile["effort"] is not None:
            text(profile["effort"], 256)
    _seconds(data["window"])
    return s | data | dict(phase="draft", round=0, paused=False, active={}, latest={},
                           sessions={}, turns={}, reports={}, stops=[], dispatches=[],
                           basis=data["context"], capacity=None, stalls={}, notes=[],
                           fault=None, approval=None, joined=None)


def _claim(s, d):
    fields(d, ("role", "id", "request", "basis", "session", "by", "after"))
    _open(s)
    role = d["role"]
    name(role)
    _pins(d, "request", "basis")
    require(role not in s["active"] and d["id"] == ticket(s, role), "Already claimed")
    require(d["session"] == session_for(s, role), "Wrong or missing session")
    previous = s["latest"].get(role)
    require(d["after"] == (previous["id"] if previous else None), "Wrong prior turn")
    if role in CONTROLLERS:
        require(d["by"] is None and due(s) == role and d["basis"] == s["basis"],
                "Wrong decision or stale input")
    else:
        lead = s["active"].get("lead")
        require(s["phase"] == "work" and not s["fault"] and lead and
                lead["status"] == "acknowledged" and lead["id"] == d["by"] and
                d["basis"] == s["dispatches"][-1]["report"], "No authorizing lead")
        require(not previous or previous["session"], "Missing previous delivery")
        s = _update(s, "lead", lead | dict(assigned=True))
        s = s | dict(joined=None)
    number = 1 + s["turns"].get(role, 0)
    turn = d | dict(number=number, round=s["round"], status="claimed", assigned=False)
    return _update(s | dict(turns={**s["turns"], role: number}), role, turn)


def _bind(s, role, session):
    pin(session)
    if "origin" in s:
        inherited = session_for(s, role)
        require(session == inherited if inherited else session not in s["origin"]["members"].values(),
                "Unselected or replaced source conversation")
    require(s["sessions"].get(role, session) == session and
            all(k == role or v != session for k, v in s["sessions"].items()),
            "Session mismatch or reuse across roles")
    return s | dict(sessions={**s["sessions"], role: session})


def _deliver(s, d):
    fields(d, ("role", "id", "request", "exit", "verified", "session", "action",
               "report", "evidence", "snapshot", "join"))
    role, action = d["role"], d["action"]
    active = _actor(s, d, "acknowledged")
    require(active["id"] not in s["stalls"], "Explicit reconciliation required")
    _pins(d, "report", "evidence", "snapshot")
    require(d["request"] == active["request"] and d["session"] == active["session"] and
            type(d["exit"]) is int and d["exit"] == 0 and d["verified"] is True,
            "Unsettled or mismatched return")
    entry = active | d | dict(status="delivered")
    s = _settle(s, role, entry)
    if action != "candidate":
        require(d["join"] is None, "Unexpected join")
    if action == "checkpoint":
        require(role in CONTROLLERS and s["paused"], "Operator pause required")
        if role == "arbiter":
            require(d["snapshot"] == s["snapshot"], "Review altered the workspace")
        return s
    if role not in CONTROLLERS:
        require(action in ("return", "stop"), "Worker cannot decide a round")
        return s | dict(reports={**s["reports"], role: d["report"]},
                        fault=s["fault"] or (d["report"] if action == "stop" else None))
    if role == "arbiter":
        require(d["snapshot"] == s["snapshot"], "Review altered the workspace")
        if action == "approve":
            require(s["phase"] == "review" and s["stops"][-1]["action"] == "candidate"
                    and s["joined"] and not s["fault"], "Only a reviewed candidate can pass")
            return s | dict(phase="succeeded", approval=entry, paused=True)
        require(action == "dispatch" and s["phase"] in ("draft", "review") and
                d["report"] not in {v["report"] for v in s["dispatches"]},
                "Missing or repeated dispatch")
        return s | dict(phase="work", round=s["round"] + 1, dispatches=s["dispatches"] + [entry],
                        basis=d["report"], fault=None, reports={}, joined=None)
    require(s["phase"] == "work", "No open round")
    if action == "yield":
        require(active["assigned"], "No assignment to wait for")
        return s | dict(basis=d["report"])
    require(not s["active"] and action in ("candidate", "stop"), "Incomplete round")
    if action == "candidate":
        require(not s["fault"] and s["joined"] and d["join"] == s["joined"] and
                s["joined"] == digest([s["round"], s["reports"], d["snapshot"]]),
                "Missing join or work changed after joining")
    return s | dict(phase="review", snapshot=d["snapshot"], basis=d["report"],
                    stops=s["stops"] + [entry])


class RoundRules:
    def transition(self, s, kind, d):
        require(type(d) is dict, "Event object required")
        if kind == "initialize":
            return _plan(s, d)
        require(s["phase"] not in ("empty", "succeeded"), "Closed journal")
        if kind in ("pause", "resume"):
            require(not d and s["paused"] == (kind == "resume"), "Invalid pause control")
            return s | dict(paused=kind == "pause")
        if kind == "upgrade":
            fields(d, ("source", "target", "evidence"))
            _pins(d, "source", "target", "evidence")
            require(s["paused"] and d["source"] != d["target"]
                    and all(t["id"] in s["stalls"] for t in s["active"].values()),
                    "Pause and reconcile active processes before changing adapters")
            return s | dict(upgrades=s.get("upgrades", []) + [d])
        if kind == "note":
            fields(d, ("role", "message", "by"))
            pin(d["message"])
            role = d["role"]
            require(role in CONTROLLERS or role in s["active"], "Unknown recipient")
            if d["by"] is not None:
                lead = s["active"].get("lead")
                require(lead and lead["id"] == d["by"] and lead["status"] == "acknowledged"
                        and role not in CONTROLLERS, "Only lead can direct a worker")
            return s | dict(notes=s["notes"] + [d])
        if kind == "claim":
            return _claim(s, d)
        if kind == "started":
            _open(s)
            fields(d, ("role", "id", "launch", "profile"))
            active = _actor(s, d, "claimed")
            pin(d["launch"])
            key = d["role"] if d["role"] in CONTROLLERS else "worker"
            require(d["profile"] == s["profiles"][key], "Wrong role configuration")
            return _update(s, d["role"], active | d | dict(status="running"))
        if kind == "acknowledge":
            fields(d, ("role", "id", "request", "basis", "session", "evidence"))
            active = _actor(s, d, "running")
            pin(d["evidence"])
            require(d["request"] == active["request"] and d["basis"] == active["basis"],
                    "Different input received")
            s = _bind(s, d["role"], d["session"])
            return _update(s, d["role"], active | dict(session=d["session"],
                           acknowledgement=d["evidence"], status="acknowledged"))
        if kind == "fault":
            fields(d, ("role", "id", "evidence"))
            _actor(s, d, "running", "acknowledged")
            pin(d["evidence"])
            require(s["phase"] == "work" and not s["fault"], "Already stopped")
            return s | dict(fault=d["evidence"])
        if kind == "join":
            fields(d, ("role", "id", "reports", "snapshot"))
            _open(s)
            _actor(s, d, "acknowledged")
            pin(d["snapshot"])
            require(d["role"] == "lead" and not s["fault"] and len(s["active"]) == 1
                    and d["reports"] and d["reports"] == s["reports"], "Incomplete evidence")
            return s | dict(joined=digest([s["round"], d["reports"], d["snapshot"]]))
        if kind == "deliver":
            return _deliver(s, d)
        if kind == "reconcile":
            fields(d, ("held", "evidence", "delivery"))
            _pins(d, "held", "evidence")
            entry = d["delivery"]
            require(s["paused"] and type(entry) is dict and
                    s["stalls"].get(entry.get("id")) == d["held"],
                    "No matching paused hold")
            remaining = {k: v for k, v in s["stalls"].items() if k != entry["id"]}
            return _deliver(s | dict(stalls=remaining), entry)
        if kind == "defer":
            fields(d, ("role", "id", "evidence", "detected", "started", "reset"))
            require(d["role"] in CONTROLLERS and d["role"] == due(s)
                    and d["id"] == ticket(s, d["role"]), "Not the pending decision")
            pin(d["evidence"])
            until = reset_at(d["detected"], s["window"], started=d["started"], reset=d["reset"])
            return s | dict(capacity=d | dict(until=until))
        if kind == "capacity":
            fields(d, ("role", "id", "evidence", "session", "detected", "started", "reset"))
            active = _actor(s, d, "running", "acknowledged")
            pin(d["evidence"])
            require(d["role"] in CONTROLLERS and not s["capacity"]
                    and active["id"] not in s["stalls"], "Unexpected capacity event")
            if d["session"] is not None:
                s = _bind(s, d["role"], d["session"])
            else:
                require(not active["session"], "Missing prior session")
            until = reset_at(d["detected"], s["window"], started=d["started"], reset=d["reset"])
            s = _settle(s, d["role"], active | d | dict(status="interrupted"))
            return s | dict(capacity=d | dict(until=until))
        if kind == "release":
            fields(d, ("now", "id"))
            require(s["capacity"] and d["id"] == s["capacity"]["id"] and
                    not s["paused"] and _seconds(d["now"]) >= s["capacity"]["until"],
                    "Reset unconfirmed or paused")
            return s | dict(capacity=None)
        if kind == "stall":
            fields(d, ("role", "id", "evidence"))
            _actor(s, d, "claimed", "running", "acknowledged")
            pin(d["evidence"])
            require(d["id"] not in s["stalls"], "Already stalled")
            return s | dict(stalls={**s["stalls"], d["id"]: d["evidence"]})
        require(False, "Unknown review control")


class Rounds(Ledger):
    """Open an exact release. Writes require a prior head, including operator controls."""

    def __init__(self, path, release, *, create=False, readonly=False):
        pin(release)
        self.release = release
        self.path = Path(path).absolute()
        self.workflow = RoundRules()
        require(self.path == self.path.resolve(), "Unsafe journal path")
        if create:
            require(not readonly, "Cannot initialize a read-only journal")
            with self.path.open("xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
            super().__init__(self.path, self.workflow)
        else:
            st = self.path.lstat()
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size and
                    not st.st_mode & 0o077, "Invalid private journal")
            mode = "ro" if readonly else "rw"
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True,
                                      isolation_level=None)
            if not readonly:
                self.db.execute("pragma synchronous=FULL")

    def events(self):
        expected = None
        for row, receipt in super().events():
            if expected is None:
                expected = row["release"]
                pin(expected)
            require(row["release"] == expected and digest(row) == receipt, "Release mismatch")
            if row["kind"] == "upgrade":
                require(row["data"]["source"] == expected, "Missing predecessor")
                expected = row["data"]["target"]
                pin(expected)
            yield row, receipt
        require(expected in (None, self.release), "Different installed release")

    def record(self, kind, data, release, *, expected=None):
        require(release == self.release, "Release mismatch")
        if kind == "upgrade":
            require(data.get("source") == release, "Wrong predecessor")
        if kind != "initialize":
            pin(expected)
        return super().record(kind, data, release, expected=expected)

    def append(self, head, kind, **data):
        pin(head)
        return self.record(kind, data, self.release, expected=head)
