"""Addressed inquiries with separate custody from the workflow being discussed.

The adapter proves identity, visibility and settlement. This module binds those
observations to a request, checks transitions, and prevents duplicate effects.
"""
from contextlib import closing, contextmanager
import fcntl
import os
from pathlib import Path
import re
import sqlite3
import stat

from cluster_arc.journal import Ledger
from cluster_arc.plan import fields, name, text
from cluster_arc.records import Pending, decode, digest, put, read, require, sha, syncdir
from .messages import visible_text
from .receipts import pin
from .rounds import reset_at


LIMIT = 64 << 10
ANSWER_LIMIT = 2 << 20
TERMINAL = ("answered", "held")
REASONS = ("ambiguous", "source", "identity", "transport", "evidence", "privacy", "capacity")


def identifier(value):
    require(type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value),
            "Use a short request ID with letters, digits, hyphens or underscores")


def question(raw):
    require(type(raw) is bytes and 0 < len(raw) <= LIMIT and b"\0" not in raw,
            "Expected a nonempty UTF-8 question of at most 64 KiB")
    text(raw.decode("utf-8"), LIMIT)
    return sha(raw)


def answer(raw):
    require(type(raw) is bytes and 0 < len(raw) <= ANSWER_LIMIT, "Missing or oversized answer")
    value = raw.decode("utf-8")
    text(value, ANSWER_LIMIT)
    require(visible_text(value) == value and not re.search(
        r"(?i)<\s*/?\s*(?:analysis|thoughts?|think(?:ing)?|reasoning|system|developer)\b"
        r"|<\|(?:im_start|channel|start)\|>", value), "Reply failed the visible text check")
    return value


def roster(state):
    """Extract immutable member bindings from an already verified, closed round log."""
    require(state["phase"] == "succeeded" and state["approval"] and state["paused"] is True
            and not state["active"] and not state["stalls"] and not state["capacity"],
            "Source has no settled approval")
    result = {}
    for role, session in state["sessions"].items():
        entry = state["latest"][role]
        require(entry["status"] == "delivered" and entry["session"] == session
                and entry["role"] == role and entry["verified"] is True,
                "Unverified terminal member")
        result[role] = dict(session=session, profile=entry["profile"], last=entry["id"])
    return result


def _start(plan):
    fields(plan, ("team", "approval", "members", "window"))
    pin(plan["team"])
    pin(plan["approval"])
    require(type(plan["window"]) is int and plan["window"] > 0, "Invalid capacity window")
    members = plan["members"]
    require(type(members) is dict and members, "Missing roster")
    seen = set()
    for role, member in members.items():
        name(role)
        fields(member, ("session", "profile", "last"))
        pin(member["session"])
        pin(member["last"])
        fields(member["profile"], ("model", "effort"))
        text(member["profile"]["model"], 256)
        if member["profile"]["effort"] is not None:
            text(member["profile"]["effort"], 256)
        require(member["session"] not in seen, "Ambiguous member identity")
        seen.add(member["session"])
    return plan | dict(phase="inquiries", items={}, active={}, last={}, responses=[])


def address(state, key, role, content):
    """Bind the exact input to the selected member and the approved work."""
    identifier(key)
    name(role)
    pin(content)
    require(role in state["members"], "Unknown team member")
    member = state["members"][role]
    return digest(["inquiry", 1, state["team"], state["approval"], key, role, member, content])


def admission(state, key, role, content):
    ref = address(state, key, role, content)
    existing = state["items"].get(key)
    if existing is not None:
        require(existing["request"] == ref, "Request ID already bound to different input")
        return existing, False
    if role in state["active"]:
        raise Pending("This conversation is busy or held")
    return dict(key=key, role=role, content=content, request=ref), True


def cursor(state, role):
    """The last settled request on this conversation fences stale senders."""
    last = state["last"].get(role)
    return state["items"][last]["request"] if last else state["approval"]


def active_key(state, key=None):
    if key is None:
        require(len(state["active"]) == 1, "Specify the active request")
        key = next(iter(state["active"].values()))
    require(key in state["active"].values(), "No matching active inquiry")
    return key


def attempt(state, key=None):
    item = state["items"][active_key(state, key)]
    prior = state["receipt"] if state["legacy"] else cursor(state, item["role"])
    return digest([item["request"], prior, item["number"] + 1])


def _update(state, entry, **changes):
    item = entry | changes
    return state | dict(items={**state["items"], item["key"]: item})


class InquiryRules:
    def transition(self, s, kind, d):
        require(type(d) is dict, "Invalid record")
        if kind == "initialize":
            require(s["phase"] == "empty", "Already initialized")
            # Read the original release's receipts in place. New channels have
            # only a roster. No member permissions or counts survive migration.
            legacy = {"allowed", "limit"} <= d.keys()
            plan = {k: v for k, v in d.items() if k not in ("allowed", "limit")} if legacy else d
            return _start(plan) | dict(legacy=legacy)
        require(s["phase"] == "inquiries", "Channel missing")
        if kind == "upgrade":
            fields(d, ("source", "target"))
            pin(d["target"])
            require(not s["active"] and d["source"] != d["target"], "Unsettled upgrade")
            return s | dict(legacy=False)
        if kind == "accept":
            fields(d, ("key", "role", "content", "request"))
            item, fresh = admission(s, d["key"], d["role"], d["content"])
            require(fresh and d == item, "Duplicate or misaddressed request")
            active = {**s["active"], item["role"]: item["key"]}
            return _update(s | dict(active=active), item, status="accepted", number=0,
                           attempt=None, until=None)
        identifier(d.get("key"))
        entry = s["items"][active_key(s, d["key"])]
        require(entry["status"] not in TERMINAL and d.get("request") == entry["request"],
                "Closed or wrong request")
        common = ("key", "request", "attempt")
        if kind == "claim":
            fields(d, common + ("prompt",))
            pin(d["prompt"])
            require(entry["status"] == "accepted" and d["attempt"] == attempt(s, d["key"]),
                    "Unresolved claim or stale launch")
            return _update(s, entry, status="claimed", attempt=d["attempt"], prompt=d["prompt"],
                           number=entry["number"] + 1)
        require(d.get("attempt") == entry["attempt"], "Wrong delivery attempt")
        if kind == "release":
            fields(d, common + ("now",))
            require(entry["status"] == "capacity" and type(d["now"]) is int
                    and d["now"] >= entry["until"], "Capacity boundary still in force")
            return _update(s, entry, status="accepted", attempt=None, until=None)
        pin(d.get("evidence"))
        if kind == "capacity":
            fields(d, common + ("evidence", "detected", "started", "reset", "unsubmitted"))
            require(entry["status"] in ("accepted", "claimed") and d["unsubmitted"] is True,
                    "Cannot retry uncertain delivery")
            until = reset_at(d["detected"], s["window"], started=d["started"], reset=d["reset"])
            return _update(s, entry, status="capacity", until=until, evidence=d["evidence"])
        if kind == "hold":
            fields(d, common + ("evidence", "reason"))
            require(d["reason"] in REASONS, "Unknown hold")
            return _update(s, entry, status="held", reason=d["reason"], evidence=d["evidence"])
        require(kind == "answer" and entry["status"] == "claimed", "No matching claim")
        fields(d, common + ("evidence", "role", "session", "profile", "prompt", "phase",
                            "verified", "exit", "message", "output"))
        member = s["members"][entry["role"]]
        require(d["role"] == entry["role"] and d["session"] == member["session"]
                and d["profile"] == member["profile"] and d["prompt"] == entry["prompt"],
                "Wrong recipient, session, model or input")
        require(d["phase"] == "final" and d["verified"] is True
                and type(d["exit"]) is int and d["exit"] == 0, "Unverified final response")
        pin(d["message"])
        pin(d["output"])
        require(d["message"] not in s["responses"], "Repeated response identity")
        active = {k: v for k, v in s["active"].items() if k != entry["role"]}
        last = {**s["last"], entry["role"]: entry["key"]}
        return _update(s | dict(active=active, last=last, responses=s["responses"] + [d["message"]]),
                       entry, status="answered", output=d["output"], evidence=d["evidence"])


def _private(path):
    info = path.lstat()
    require(path.resolve() == path and info.st_uid == os.getuid() and not info.st_mode & 0o077
            and stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Invalid private record")


class Inquiries(Ledger):
    """An append-only journal rooted in an independent, private directory."""

    def __init__(self, folder, release, *, readonly=False):
        pin(release)
        self.folder = Path(folder).absolute()
        self.release = release
        self.path = self.folder / "inquiries.sqlite"
        _private(self.path)
        self.workflow = InquiryRules()
        mode = "ro" if readonly else "rw"
        self.db = sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True,
                                  isolation_level=None)
        self.db.execute("pragma trusted_schema=off")
        if not readonly:
            self.db.execute("pragma synchronous=FULL")

    @classmethod
    def create(cls, folder, release, plan):
        pin(release)
        _start(plan)
        root = Path(folder).absolute()
        require(root.resolve() == root, "Unsafe channel directory")
        root.mkdir(mode=0o700)
        (root / "objects").mkdir(mode=0o700)
        cls.locks(root, plan["members"])
        with closing(Ledger(root / "inquiries.sqlite", InquiryRules())) as db:
            db.record("initialize", plan, release)
        syncdir(root)
        syncdir(root.parent)
        return cls(root, release)

    @staticmethod
    def locks(root, members):
        put(root / "commit", b"", mode=0o600, create_only=True)
        for role in members:
            name(role)
            for which in ("owner", "submit"):
                put(root / f"{which}-{role}", b"", mode=0o600, create_only=True)

    def events(self):
        release = None
        for row, receipt in super().events():
            if release is None:
                release = row["release"]
                pin(release)
            require(row["release"] == release and digest(row) == receipt, "Release mismatch")
            if row["kind"] == "upgrade":
                require(row["data"]["source"] == release, "Wrong predecessor")
                release = row["data"]["target"]
                pin(release)
            yield row, receipt
        require(release == self.release, "Different installed release")

    def replay(self):
        state = super().replay()
        require(state["phase"] == "inquiries", "Missing channel")
        return state

    def receipt_for(self, key, head):
        """Stable per-request receipt, including when a later request has settled."""
        receipt = None
        for row, checksum in self.events():
            if row["data"].get("key") == key:
                receipt = checksum
            if checksum == head:
                pin(receipt)
                return receipt
        require(False, "Missing inquiry head")

    def record(self, kind, data, release, *, expected=None):
        pin(expected)
        require(release == self.release, "Release mismatch")
        if kind == "upgrade":
            require(data["source"] == release, "Wrong predecessor")
        return super().record(kind, data, release, expected=expected)

    def append(self, state, kind, **event):
        # Only the short commit is shared. Calls and waits on other members
        # may finish while this adapter is receiving its own reply.
        with self.lock("commit", wait=True):
            current = self.replay()
            if current["receipt"] != state["receipt"]:
                key = event.get("key")
                old = state["items"].get(key)
                role = old["role"] if old else event.get("role")
                require(role in state["members"] and old == current["items"].get(key)
                        and cursor(state, role) == cursor(current, role)
                        and state["active"].get(role) == current["active"].get(role),
                        "Conversation advanced")
            return self.record(kind, event, self.release, expected=current["receipt"])

    def save(self, raw):
        ref = sha(raw)
        put(self.folder / "objects" / ref, raw)
        return ref

    def get(self, ref, bound=ANSWER_LIMIT):
        pin(ref)
        path = self.folder / "objects" / ref
        _private(path)
        raw = read(path, bound)
        require(sha(raw) == ref, "Changed inquiry artifact")
        return raw

    def verify(self):
        state = self.replay()
        for item in state["items"].values():
            question(self.get(item["content"], LIMIT))
            if item["status"] == "answered":
                answer(self.get(item["output"]))
        for row, _ in self.events():
            d = row["data"]
            if row["kind"] == "claim":
                require(self.get(d["prompt"]), "Missing outgoing message")
            if "evidence" in d:
                record = decode(self.get(d["evidence"]))
                fields(record, ("binding", "proof"))
                require(record["binding"] == {k: d[k] for k in ("key", "request", "attempt")}
                        and type(record["proof"]) is dict and record["proof"], "Unbound evidence")
        return state

    @contextmanager
    def lock(self, which="owner", *, role=None, reader=False, wait=False):
        """The owner holds this from before acceptance through durable settlement."""
        require(which in ("owner", "submit", "commit"), "Unknown lock")
        if which != "commit":
            name(role)
            which += "-" + role
        path = self.folder / which
        _private(path)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            require(os.path.samestat(path.stat(), os.fstat(stream.fileno())), "Lock changed")
            op = fcntl.LOCK_SH if reader else fcntl.LOCK_EX
            try:
                fcntl.flock(stream, op if wait else op | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Pending("Another caller owns this conversation") from exc
            yield
