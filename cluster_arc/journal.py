"""A small replayable state machine over an append-only SQLite journal."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
from typing import Callable, Mapping

from .records import canonical, decode, digest, now, require, sha


def initial():
    return dict(phase="empty", paused=True, rev=None, step=0, test=0, review=0,
                intent=None, progress={})


def action_id(state):
    return digest([state["rev"], state["phase"], state["step"], state["receipt"]])


@dataclass(frozen=True)
class Workflow:
    """The host declares legal edges. Guards validate evidence before consumption.

    Hooks receive plain data only and must replay without external I/O.
    """
    edges: Mapping
    manual: frozenset = frozenset({"adopt"})
    reset: frozenset = frozenset({"adopt"})
    increments: Mapping = field(default_factory=dict)
    forget: Mapping = field(default_factory=dict)
    validate: Callable | None = None
    apply: Callable | None = None
    check_intent: Callable | None = None
    reconcile: Callable | None = None

    def transition(self, state, kind, data):
        s = dict(state)
        require(isinstance(data, dict), "Event data must be a mapping")
        if kind in ("pause", "resume"):
            s["paused"] = kind == "pause"
            return s
        if kind == "intent":
            require(not s["paused"] and s["intent"] is None
                    and data.get("phase") == s["phase"]
                    and any(p == s["phase"] and e not in self.manual for p, e in self.edges)
                    and data.get("id") == action_id(s), "Stale or duplicate intent")
            if self.check_intent:
                self.check_intent(state, data)
            s["intent"] = data
            return s
        if kind == "retry":
            # Compatibility with an explicitly reconciled attempt. Drivers never
            # generate this event when an acknowledgement is missing.
            require(s["intent"] and data.get("id") == s["intent"]["id"], "Wrong attempt")
            require(self.reconcile is not None, "No retry policy")
            self.reconcile(state, data)
            s.update(intent=None, step=s["step"] + 1)
            return s

        edge = (s["phase"], kind)
        require(edge in self.edges, f"Illegal transition {edge}")
        if kind in self.manual:
            require(not s["intent"], "An action is outstanding")
        else:
            require(not s["paused"] and s["intent"]
                    and s["intent"]["phase"] == s["phase"], "No active intent")
        if self.validate:
            self.validate(state, kind, data)
        if kind in self.reset:
            s.update(rev=data["rev"], test=0, review=0, progress={})
        s.update(phase=self.edges[edge], intent=None, step=s["step"] + 1)
        s["progress"] = {**s["progress"], kind: data}
        for old in self.forget.get(kind, ()):
            s["progress"].pop(old, None)
        for counter in self.increments.get(kind, ()):
            s[counter] += 1
        if self.apply:
            self.apply(s, kind, data)
        return s


class Ledger:
    """Keep state reconstructible. The last verified receipt fences stale writers."""

    def __init__(self, path, workflow, *, readonly=False):
        self.workflow = workflow
        self.path = Path(path).absolute()
        require(self.path == self.path.resolve() and (not self.path.exists() or self.path.is_file()),
                "Invalid journal path")
        if readonly:
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True,
                                      isolation_level=None)
        else:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            self.db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
            self.db.execute("pragma synchronous=FULL")
            self.db.execute("create table if not exists events("
                            "seq integer primary key, raw blob not null, "
                            "digest text not null unique)")

    def close(self):
        self.db.close()

    def events(self):
        prior = "0" * 64
        for i, (seq, raw, checksum) in enumerate(
            self.db.execute("select seq,raw,digest from events order by seq"), 1
        ):
            require(isinstance(raw, bytes) and sha(raw) == checksum, "Damaged event")
            row = decode(raw)
            require(isinstance(row, dict) and seq == i and row.get("seq") == seq
                    and type(row.get("seq")) is int and row.get("parent") == prior
                    and isinstance(row.get("kind"), str)
                    and isinstance(row.get("data"), dict), "Broken event chain")
            yield row, checksum
            prior = checksum

    def replay(self):
        state = initial()
        for row, checksum in self.events():
            state = self.workflow.transition(state, row["kind"], row["data"])
            state.update(seq=row["seq"], receipt=checksum)
        return state

    def record(self, kind, data, release, *, expected=None):
        self.db.execute("begin immediate")
        try:
            require(isinstance(kind, str), "Invalid event")
            state = self.replay()
            if expected is not None:
                require(expected == state.get("receipt"), "Journal advanced")
            # Validate the exact encoding that a future reader will see.
            seq = state.get("seq", 0) + 1
            raw = canonical(dict(seq=seq, utc=now(), kind=kind, data=data, release=release,
                                 parent=state.get("receipt", "0" * 64)))
            successor = self.workflow.transition(state, kind, json.loads(raw)["data"])
            checksum = sha(raw)
            self.db.execute("insert into events(seq,raw,digest) values(?,?,?)",
                            (seq, raw, checksum))
            self.db.execute("commit")
        except BaseException:
            self.db.execute("rollback")
            raise
        successor.update(seq=seq, receipt=checksum)
        return successor
