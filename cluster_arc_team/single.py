"""Exclusive transfer of a retained member at a committed source boundary.

The site owns the authenticated inbox, the original writer fence and the
native binding. This ledger owns admission, single-use effects, visible
answers and operator controls. Only an admitted driver may call the site.
"""
from contextlib import closing, contextmanager
import os
from pathlib import Path

from cluster_arc.journal import Ledger
from cluster_arc.plan import fields, name, text
from cluster_arc.records import digest, exclusive, Hold, Pending, require, syncdir
from .messages import Message, Snapshot, visible_text
from .receipts import pin
from .active import (ActiveTurn, CONTROL_EVENTS, DirectControls, _private,
                     change_control, settled_controls)


def _count(value):
    require(type(value) is int and value >= 0, "Invalid position")


def _pins(data, *keys):
    for key in keys:
        pin(data[key])


def proposal(data):
    fields(data, ("name", "role", "identity", "source", "profiles", "previous",
                  "prior_through", "parent", "opening", "through"))
    name(data["name"])
    name(data["role"])
    _pins(data, "identity", "source", "parent", "opening")
    require(type(data["profiles"]) is dict and data["profiles"], "Missing profiles")
    for label, value in data["profiles"].items():
        name(label)
        pin(value)
    for key in ("previous", "prior_through", "through"):
        _count(data[key])
    require(data["previous"] and data["through"] >= data["prior_through"], "Invalid source")


def validate_cut(state, cut):
    """One specific in-flight request must now be the last committed one."""
    fields(cut, ("identity", "source", "number", "through", "parent", "opening",
                 "chain", "custody"))
    _count(cut["number"])
    _count(cut["through"])
    _pins(cut, "chain", "custody")
    plan = state["plan"]
    require(all(cut[k] == plan[k] for k in ("identity", "source")), "Different member")
    if state["phase"] == "registered":
        require(cut["number"] == plan["previous"] + 1 and
                all(cut[k] == plan[k] for k in ("parent", "opening", "through")) and
                cut["chain"] != plan["parent"], "Unverified source checkpoint")
    else:
        require(state["phase"] == "stopped" and cut == state["cut"],
                "A stopped owner can only resume at its own last checkpoint")


def ticket(s):
    return digest([s["receipt"], s["owner"], s["cut"]["chain"], s["cut"]["number"] + 1])


def acknowledgment(s):
    """A unique inbox-independent challenge bound to the final source return."""
    return digest(["takeover", s["registration"], s["cut"]])


def _admit(s, d):
    fields(d, ("id", "reference", "input", "through", "profile", "proof"))
    _pins(d, "id", "reference", "input")
    _count(d["through"])
    require(s["phase"] == "running" and not s["paused"] and not s["active"]
            and d["id"] == ticket(s) and d["profile"] in s["plan"]["profiles"]
            and d["reference"] not in s["answers"], "Repeated or invalid reservation")
    require(d["proof"] is (not s["proved"]), "Wrong activation")
    if d["proof"]:
        require(d["input"] == acknowledgment(s) and d["reference"] == digest("takeover")
                and d["through"] == s["cut"]["through"], "Changed proof challenge")
    else:
        require(d["through"] > s["cut"]["through"] and d["reference"] != digest("takeover"),
                "Stale or duplicate input")
    return s | dict(active=d | dict(number=s["cut"]["number"] + 1, progress=0))


def _finish(s, d, *, interrupted=False):
    terminal = ("interrupt", "evidence") if interrupted else ("reply",)
    fields(d, ("id", "identity", "source", "profile", "turn", "number", "parent", "through",
               "input", "opening", "chain", "custody", "confirmed", *terminal))
    _pins(d, "turn", "chain", "custody", "opening")
    _count(d["number"])
    _count(d["through"])
    if not interrupted:
        text(d["reply"], 1 << 20)
    a = s["active"]
    require(d["confirmed"] is True and d["parent"] == s["cut"]["chain"] and
            d["chain"] != d["parent"] and d["custody"] != s["cut"]["custody"] and
            all(d[k] == s["plan"][k] for k in ("identity", "source")) and
            all(d[k] == a[k] for k in ("id", "number", "input", "through", "profile")) and
            d["turn"] not in s["turns"], "Mismatched or repeated return")
    cut = {k: d[k] for k in s["cut"]}
    result = s | dict(active=None, proved=True, cut=cut, turns=s["turns"] + [d["turn"]],
                      answers={**s["answers"], a["reference"]: d["number"]})
    if interrupted:
        _pins(d, "interrupt", "evidence")
        require(not a["proof"] and a.get("interrupt") == d["interrupt"] and
                s["controls"][d["interrupt"]]["status"] == "accepted", "No accepted interrupt")
    if a.get("controls"):
        result["controls"] = settled_controls(s, d["turn"], interrupted)
    return result


class Rules:
    def transition(self, s, kind, d):
        phase = s["phase"]
        if kind == "register":
            require(phase == "empty", "Name already registered")
            proposal(d)
            return dict(phase="registered", plan=d, registration=digest(d), proved=False,
                        owner=None, active=None, paused=True, cut=None, turns=[], answers={},
                        grants=[])
        if kind == "authorize":
            fields(d, ("cut", "grant", "before"))
            pin(d["grant"])
            require(d["before"] == s.get("receipt") and not s["active"]
                    and d["grant"] not in s["grants"], "Stale authorization")
            validate_cut(s, d["cut"])
            return s | dict(phase="authorized", grant=d["grant"], cut=d["cut"],
                            grants=s["grants"] + [d["grant"]])
        if kind == "acquire":
            fields(d, ("grant", "owner"))
            pin(d["owner"])
            require(phase == "authorized" and d["grant"] == s["grant"], "Wrong ownership grant")
            return s | dict(phase="running", owner=d["owner"], paused=False)
        if kind == "reserve":
            return _admit(s, d)
        if kind in CONTROL_EVENTS:
            return change_control(s, kind, d)
        if kind in ("progress", "return", "interrupted"):
            require(phase in ("running", "draining") and s["active"], "No pending return")
            if kind != "progress":
                return _finish(s, d, interrupted=kind == "interrupted")
            fields(d, ("id", "step", "text"))
            a = s["active"]
            text(d["text"], 1 << 20)
            _count(d["step"])
            require(d["id"] == a["id"] and d["step"] == a["progress"] + 1,
                    "Wrong progress binding")
            return s | dict(active=a | dict(progress=d["step"]))
        require(d == {}, "Unexpected control fields")
        if kind in ("pause", "resume"):
            require(phase == "running" and s["paused"] == (kind == "resume"),
                    "Invalid admission control")
            return s | dict(paused=kind == "pause")
        if kind == "stop":
            require(phase == "running", "Stop requires a running owner")
            return s | dict(phase="draining", paused=True)
        if kind == "release":
            require(phase == "draining" and not s["active"], "Outstanding turn")
            return s | dict(phase="stopped", owner=None)
        if kind == "withdraw":
            require(phase in ("registered", "stopped") and not s["active"], "Stop before withdrawal")
            return s | dict(phase="withdrawn")
        if kind == "hold":
            require(phase in ("authorized", "running", "draining"), "Invalid hold")
            stage = "admission" if phase == "authorized" else ("turn" if s["active"] else "inbox")
            return s | dict(phase="held", paused=True, held_at=stage)
        raise Hold("Unknown single-member event")


def summary(s):
    """A public projection. No native IDs, input bodies, command offers or session keys."""
    cut, plan = s["cut"], s["plan"]
    return dict(name=plan["name"], members=[plan["role"]], profiles=sorted(plan["profiles"]),
                phase=s["phase"], seq=s["seq"], receipt=s["receipt"], paused=s["paused"],
                predecessor=plan["previous"] + 1, acknowledged=s["proved"],
                proof_turn=s["answers"].get(digest("takeover")), held_at=s.get("held_at"),
                committed=cut and cut["number"], through=cut and cut["through"],
                active=s["active"] and s["active"]["number"],
                controls_unavailable=bool(s["active"] and s["active"].get("unavailable")),
                returns=len(s["answers"]))


class Cluster(DirectControls):
    """A single site-selected store, member and immutable release.

    The site holds the *original* exclusive writer fence during admission
    and throughout service. The short gate serializes controls with each
    reservation. It is never held over a model call or a client wait.
    """

    def __init__(self, host):
        self.host = host
        pin(host.release)
        self.root = Path(host.store).absolute()
        _private(self.root, directory=True)
        self.path = self.root / "membership.sqlite"
        self.gate = self.root / "control.lock"

    @contextmanager
    def _lock(self):
        _private(self.gate)
        with exclusive(self.gate, wait=True):
            yield

    def _snapshot(self):
        _private(self.path)
        with closing(Ledger(self.path, Rules(), readonly=True)) as journal:
            journal.db.execute("begin")
            events = list(journal.events())
            require(events and all(e["release"] == self.host.release for e, _ in events),
                    "Wrong transfer release")
            return journal.replay(), events

    def _record(self, s, kind, **data):
        _private(self.path)
        with closing(Ledger(self.path, Rules())) as journal:
            return journal.record(kind, data, self.host.release, expected=s["receipt"])

    def register(self):
        """Register a specific opening without acquiring the old writer or starting anything."""
        plan = self.host.registration()
        proposal(plan)
        require(not os.path.lexists(self.gate) and not os.path.lexists(self.path),
                "Existing transfer")
        fd = os.open(self.gate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self._lock():
            require(not os.path.lexists(self.path), "Existing transfer")
            with closing(Ledger(self.path, Rules())) as journal:
                s = journal.record("register", plan, self.host.release)
            syncdir(self.root)
        return summary(s)

    def inspect(self, *, verify=False):
        s, events = self._snapshot()
        report = summary(s)
        report["site"] = self.host.inspect(s, events, verify=verify)
        report["release"] = self.host.release
        return report

    def takeover(self, expected, *, check=False):
        """The operator performs the final transaction after the source commits and exits."""
        pin(expected)
        with self.host.transition(), self._lock():
            s, _ = self._snapshot()
            require(s["receipt"] == expected and s["phase"] in ("registered", "stopped"),
                    "Stale or already used takeover")
            with self.host.fence(), self.host.writer():
                cut, grant = self.host.boundary(s)
                event = dict(cut=cut, grant=grant, before=expected)
                Rules().transition(s, "authorize", event)
                if check:
                    return dict(summary(s), eligible=True, source_turn=cut["number"])
                admitted = self._record(s, "authorize", **event)
                try:
                    self.host.approve(admitted)
                except Exception:
                    self._record(admitted, "hold")
                    raise
            # The launcher must return on process creation, without waiting
            # for the admission lock or an answer. Failure is never retried.
            try:
                self.host.launch(grant)
            except Exception:
                # A launched driver still has to pass this gate. It cannot
                # consume an approval after the launcher's failure to confirm.
                self._record(admitted, "hold")
                raise
            return summary(admitted)

    def control(self, action, *, expected=None):
        require(action in ("pause", "resume", "stop", "withdraw"), "Unknown control")
        with self._lock():
            s, _ = self._snapshot()
            if action == "withdraw":
                require(expected == s["receipt"], "Stale withdrawal")
                if s["phase"] != "registered":
                    self.host.detached()
            return summary(self._record(s, action))

    def submit(self, reference, body, profile):
        text(reference, 256)
        require(reference.isprintable() and reference != "takeover", "Reserved or invalid reference")
        require(type(body) is bytes and body.strip() and b"\0" not in body, "Invalid request")
        with self._lock():
            s, _ = self._snapshot()
            require(s["phase"] == "running" and s["proved"] and not s["paused"]
                    and profile in s["plan"]["profiles"], "Admission closed or unknown profile")
            require(digest(reference) not in s.get("controls", {}), "ID already used for a control")
            return self.host.submit(s, reference, body, profile)

    def _emit(self, key, content):
        with self._lock():
            s, _ = self._snapshot()
            require(s["active"] and s["active"]["id"] == key, "Stale progress")
            self._record(s, "progress", id=key, step=s["active"]["progress"] + 1,
                         text=visible_text(content))

    def _step(self, owner):
        with self._lock():
            s, _ = self._snapshot()
            require(s["owner"] == owner and not s["active"], "Lost owner or ambiguous delivery")
            if s["phase"] == "draining":
                self._record(s, "release")
                return "released"
            require(s["phase"] == "running", "Owner held")
            if s["paused"]:
                return "idle"
            if not s["proved"]:
                job = dict(reference=digest("takeover"), input=acknowledgment(s),
                           profile=self.host.proof_profile, through=s["cut"]["through"])
            else:
                job = self.host.next_request(s)
                if job is None:
                    return "idle"
            key = ticket(s)
            reserved = self._record(s, "reserve", id=key, proof=not s["proved"], **job)

        def emit(content):
            self._emit(key, content)

        activate = getattr(self.host, "activate_controlled", None)
        if activate and not reserved["active"]["proof"]:
            result = activate(reserved, emit, ActiveTurn(self, reserved))
        else:
            result = self.host.activate(reserved, emit)
        with self._lock():
            current, _ = self._snapshot()
            require(current["owner"] == owner and current["active"] and
                    current["active"]["id"] == key, "Changed reservation")
            self._record(current, "interrupted" if "interrupt" in result else "return", **result)
        return "completed"

    def serve(self, grant):
        """Internal service entry. No recovery path issues an uncertain turn again."""
        pin(grant)
        with self.host.fence(), self.host.watch() as watch:
            with self._lock():
                s, _ = self._snapshot()
                require(s["phase"] == "authorized" and s["grant"] == grant, "No matching approval")
                try:
                    with self.host.writer():
                        owner = self.host.admit(s)
                        self._record(s, "acquire", grant=grant, owner=owner)
                except Exception:
                    self._record(s, "hold")
                    raise
            try:
                while True:
                    status = self._step(owner)
                    if status == "released":
                        return
                    if status == "idle":
                        watch.wait()
            except Exception:
                with self._lock():
                    s, _ = self._snapshot()
                    if s["owner"] == owner and s["phase"] in ("running", "draining"):
                        self._record(s, "hold")
                raise

    def answer(self, reference):
        s, events = self._snapshot()
        number = s["answers"].get(digest(reference))
        if number is None:
            require(s["phase"] in ("authorized", "running", "draining"), "No pending owner")
            require(reference == "takeover" or self.host.known(reference), "Unknown request")
            raise Pending("No committed answer")
        row, receipt = next((e, h) for e, h in events
                            if e["kind"] in ("return", "interrupted") and e["data"]["number"] == number)
        if row["kind"] == "interrupted":
            return dict(turn=number, receipt=receipt, terminal="interrupted",
                        native_completed=False, evidence=row["data"]["evidence"])
        return dict(turn=number, receipt=receipt, text=visible_text(row["data"]["reply"]))

    def wait(self, reference):
        # Subscribe before reading, so a completion crossing the read is never lost.
        with self.host.watch() as watch:
            while True:
                try:
                    return self.answer(reference)
                except Pending:
                    watch.wait()

    def messages(self):
        s, events = self._snapshot()
        plan = s["plan"]
        number = plan["previous"] + 1
        result = Snapshot()
        for row, checksum in events:
            kind, d = row["kind"], row["data"]
            if kind == "reserve":
                number += 1
            if kind in ("progress", "return"):
                result.messages.append(Message(
                    checksum, row["utc"], plan["name"], plan["role"],
                    "progress" if kind == "progress" else "final",
                    d["text"] if kind == "progress" else d["reply"], turn=number, step=row["seq"]))
        return result
