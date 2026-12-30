"""Attach an independently addressed conversation to an existing owner.

The parent retains its inbox and lease. The attached member has a separate
journal and can advance only on a directed request, a checked continuation
of that request or an explicit provider reset.
"""
import re
import time
from contextlib import closing

from cluster_arc.journal import Ledger
from cluster_arc.records import (Pending, digest, exclusive, put, read,
                                 require, sha)
from .messages import Message, Snapshot, visible_text


def label(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z][\w.-]{0,63}", value, re.ASCII),
            "Invalid member or request name")
    return value


def pin(value):
    require(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value),
            "Expected an evidence digest")
    return value


class MemberLedger(Ledger):
    def record(self, kind, data, release, *, expected=None):
        require(release == self.workflow.binding["release"], "Wrong enrollment release")
        return super().record(kind, data, release, expected=expected)

    def events(self):
        for row, receipt in super().events():
            require(row["release"] == self.workflow.binding["release"], "Wrong enrollment release")
            yield row, receipt


class Rules:
    def __init__(self, binding):
        self.binding = binding

    def transition(self, state, kind, data):
        s = state.copy()
        if kind == "enroll":
            require(s["phase"] == "empty" and data == self.binding, "Wrong registration")
            require(label(data["owner"]) != label(data["member"]), "Duplicate address")
            for key in ("identity", "source", "release"):
                pin(data[key])
            require(data["name"] and data["profile"], "Missing membership evidence")
            s.update(phase="idle", paused=False, active=None, jobs={}, ordinal=0,
                     attempt=0, verified=0, wake=0, latest=None, previous=None)
            return s
        require(s["phase"] != "empty", "Register first")
        if kind in ("pause", "resume"):
            require(not data and s["paused"] == (kind == "resume"), "No change")
            s["paused"] = kind == "pause"
            return s
        key = label(data["id"])
        if kind == "request":
            require(not s["paused"] and s["phase"] == "idle" and key not in s["jobs"],
                    "Member busy, paused or request already reserved")
            s["ordinal"] += 1
            s.update(active=key, latest=key, phase="ready", wake=0, diagnostic=None,
                     recovery=None, opening=None)
            job = dict(body=pin(data["body"]), turn=s["ordinal"], verified=0, attempt=None)
            s["jobs"] = {**s["jobs"], key: job}
            return s
        require(key == s["active"], "No matching request")
        job = s["jobs"][key]
        require(type(data["attempt"]) is int, "Invalid attempt")
        if kind == "recover":
            require(s["phase"] == "held" and not s["paused"] and data["hold"] == s["receipt"]
                    and data["attempt"] == job["attempt"] == s["attempt"]
                    and data["identity"] == self.binding["identity"]
                    and data["body"] == job["body"] and data["reason"] == "refused"
                    and isinstance(data["evidence"], dict) and data["evidence"]
                    and data["proof"] == digest(data["evidence"]), "Not a settled refusal")
            s.update(phase="ready", recovery=data, diagnostic=None, previous=data, opening=None)
            return s
        if kind == "start":
            require(not s["paused"] and s["phase"] in ("ready", "capacity") and type(data["at"]) is int
                    and data["at"] >= s["wake"] and data["attempt"] == s["attempt"] + 1
                    and data["identity"] == self.binding["identity"], "Unsafe activation")
            s.update(phase="running", attempt=data["attempt"], wake=0, started=data["at"],
                     opening=data, jobs={**s["jobs"], key: job | {"attempt": data["attempt"]}})
            return s
        require(s["phase"] == "running" and data["attempt"] == s["attempt"],
                "No outstanding delivery")
        if kind == "hold":
            s.update(phase="held", diagnostic=label(data["diagnostic"]))
            return s
        require(data["identity"] == self.binding["identity"] and "reason" not in data,
                "Wrong conversation or settlement")
        pin(data["proof"])
        s["previous"] = data
        if kind == "capacity":
            require(type(data["wake"]) is int and data["wake"] > data["at"] >= s["started"],
                    "Invalid reset")
            s.update(phase="capacity", wake=data["wake"])
            return s
        require(kind in ("continue", "answer") and data["profile"] == self.binding["profile"],
                "Unverified delivery")
        s.update(verified=s["verified"] + 1)
        job = job | {"verified": job["verified"] + 1}
        s["jobs"] = {**s["jobs"], key: job}
        if kind == "answer":
            job["answer"] = pin(data["answer"])
            s.update(phase="idle", active=None)
        else:
            s.update(phase="ready")
        return s


class Team:
    def __init__(self, host):
        self.host = host
        self.binding = host.binding
        self.path = host.root / "member.sqlite"
        self.rules = Rules(self.binding)
        self.release = self.binding["release"]

    def ledger(self, readonly=True):
        return closing(MemberLedger(self.path, self.rules, readonly=readonly))

    def state(self):
        with self.ledger() as db:
            s = db.replay()
        require(s["phase"] != "empty", "No registration")
        return s

    def history(self):
        """Take both the state and the events from one read transaction."""
        with self.ledger() as db:
            db.db.execute("begin")
            state, events = db.replay(), list(db.events())
        require(events and events[-1][1] == state["receipt"], "Missing registration")
        return state, events

    def enroll(self):
        with self.ledger(False) as db:
            if not db.replay().get("seq"):
                db.record("enroll", self.binding, self.release)
        return self.status()

    def _segment(self, data):
        result = self.host.verify(data)
        require(result is None or isinstance(result, dict), "Unverified segment")
        counts = {field: (result or {}).get(field, 0) for field in ("tools", "messages")}
        require(all(type(n) is int and n >= 0 for n in counts.values()), "Invalid segment counters")
        return counts

    def _verify_refusal(self, data):
        result = self.host.verify_refusal(data)
        require(result is None or result is True, "Refusal verification failed")

    def _verify(self, s, events):
        for key, job in s["jobs"].items():
            self.body(key, job)
            if "answer" in job:
                self._reply(key, s)
        self._verify_segments(events)

    def _verify_segments(self, events, *, key=None):
        for event, _ in events:
            if key is not None and event["data"].get("id") != key:
                continue
            if event["kind"] in ("continue", "capacity", "answer"):
                self._segment(event["data"])
            elif event["kind"] == "recover":
                self._verify_refusal(event["data"])

    def status(self, verify=False):
        s, events = self.history()
        if verify:
            self._verify(s, events)
        site = self.host.status(verify)
        require(self.state()["receipt"] == s["receipt"], "Member advanced during inspection")
        b = self.binding
        job = s["jobs"].get(s["latest"], {})
        return dict(name=b["name"], members=[b["owner"], b["member"]],
                    owner=b["owner"], retained=b["member"], profile=b["profile"],
                    request=s["latest"], verified_turns=job.get("verified", 0),
                    lifetime_verified_turns=s["verified"], receipt=s["receipt"], seq=s["seq"],
                    active=s["active"], phase=s["phase"], paused=s["paused"],
                    attempt=job.get("attempt"), wake=s["wake"], diagnostic=s.get("diagnostic"),
                    site=site)

    def progress(self, key=None, admission=None):
        """Only committed evidence for this request counts. In-flight activity is separate."""
        s, events = self.history()
        key = s["latest"] if key is None else label(key)
        require(key in s["jobs"], "Unknown request")
        job = s["jobs"][key]
        body = self.body(key, job)
        answered = "answer" in job
        if answered:
            self._reply(key, s)
        out = dict(request=key, turn=job["turn"], seq=s["seq"], receipt=s["receipt"],
                   attempt=job["attempt"], phase="answered" if answered else s["phase"],
                   answer_committed=answered, verified_segments=0, tools=0, messages=0,
                   served=False, served_since_recovery=False, current_attempt=None)
        for row, receipt in events:
            kind, data = row["kind"], row["data"]
            if data.get("id") != key:
                continue
            if kind == "request":
                out["admission"] = receipt
                require(admission is None or receipt == pin(admission), "Wrong admission")
            elif kind == "start":
                out["current_attempt"] = dict(attempt=data["attempt"], verified=False)
            elif kind == "hold":
                out["hold"] = receipt
            elif kind == "recover":
                self._verify_refusal(data)
                out.update(reconciled=receipt, served_since_recovery=False, current_attempt=None,
                           recovered_attempt=data["attempt"])
            elif kind in ("continue", "answer", "capacity"):
                counts = self._segment(data)
                if kind == "capacity":
                    continue
                current = out["current_attempt"]
                for field, count in counts.items():
                    current[field] = count
                    out[field] += count
                current.update(verified=True, proof=data["proof"])
                out.update(served=True, served_since_recovery="reconciled" in out, segment_receipt=receipt,
                           proof=data["proof"],
                           last_attempt=data["attempt"], profile=data["profile"])
                out["verified_segments"] += 1
        require(out["verified_segments"] == job["verified"], "Request accounting mismatch")
        if s["active"] == key and s["phase"] == "running" and hasattr(self.host, "inflight"):
            out["in_flight"] = self.host.inflight(s, body)
        require(s["receipt"] == self.state()["receipt"], "Member advanced during inspection")
        return out

    def body(self, key, job):
        raw = read(self.host.root / (label(key) + ".request"))
        require(sha(raw) == job["body"], "Changed request")
        return raw

    def submit(self, key, body):
        label(key)
        require(body.decode("utf-8").strip(), "Empty task")
        with exclusive(self.host.root / "inbox.lock"), self.ledger(False) as db:
            s = db.replay()
            if key in s["jobs"]:
                require(body == self.body(key, s["jobs"][key]), "Request ID conflict")
                admission = next(h for e, h in db.events()
                                 if e["kind"] == "request" and e["data"]["id"] == key)
                return dict(id=key, accepted=False, receipt=admission)
            require(not s["paused"] and s["phase"] == "idle", "Busy or paused")
            self.host.admit(key, body, s)
            put(self.host.root / (key + ".request"), body)
            s = db.record("request", dict(id=key, body=sha(body)), self.release,
                          expected=s["receipt"])
            self.host.start(key)
            return dict(id=key, accepted=True, receipt=s["receipt"])

    def recover(self, receipt, check_only=False, *, key=None, admission=None, evidence=None):
        """Validate one refused attempt under both leases. Never resubmit a request."""
        require(type(check_only) is bool and (check_only or evidence is not None),
                "Supply the evidence digest from recover --check")
        with exclusive(self.host.root / "inbox.lock"):
            with exclusive(self.host.root / "writer.lock"), self.ledger(check_only) as db:
                s, rows = self.history()
                require(s["phase"] == "held" and s["receipt"] == pin(receipt)
                        and not s["paused"] and self.host.available(), "Wrong hold or closed admission")
                require(key is None or label(key) == s["active"], "Wrong request")
                key = s["active"]
                issued = next(h for e, h in rows if e["kind"] == "request" and e["data"]["id"] == key)
                require(admission is None or pin(admission) == issued, "Wrong admission")
                self._verify(s, rows)
                body = self.body(key, s["jobs"][key])
                require(callable(getattr(self.host, "refusal", None))
                        and callable(getattr(self.host, "verify_refusal", None)),
                        "Adapter does not support refusal recovery")
                proof = self.host.refusal(s, body)
                require(isinstance(proof, dict) and proof, "No refusal evidence")
                data = dict(id=key, hold=receipt, attempt=s["attempt"], identity=self.binding["identity"],
                            body=sha(body), reason="refused", proof=digest(proof), evidence=proof)
                self._verify_refusal(data)
                token = digest(dict(admission=issued, recovery=data))
                require(evidence is None or pin(evidence) == token, "Changed recovery evidence")
                require(self.host.available() and self.state()["receipt"] == receipt
                        and self.body(key, s["jobs"][key]) == body, "Changed recovery boundary")
                if not check_only:
                    s = db.record("recover", data, self.release, expected=receipt)
            if not check_only:
                self.host.start(key)
        return dict(id=key, admission=issued, hold=receipt, evidence=token, receipt=s["receipt"],
                    refused_attempt=data["attempt"], recovered=not check_only,
                    verified_turns=s["jobs"][key]["verified"])

    def control(self, action):
        require(action in ("pause", "resume"), "Invalid control")
        with exclusive(self.host.root / "inbox.lock"), self.ledger(False) as db:
            expected = None
            if action == "resume":
                require(self.host.available(), "Owner has closed admission")
                s = db.replay()
                expected = s["receipt"]
                if s["paused"] and s["phase"] in ("ready", "capacity"):
                    key = s["active"]
                    self.body(key, s["jobs"][key])
                    self._verify_segments(db.events(), key=key)
            s = db.record(action, {}, self.release, expected=expected)
            if action == "resume" and s["phase"] in ("ready", "capacity"):
                self.host.start(s["active"])
        return self.status()

    def serve(self, key, clock=time.time):
        """A lost start receipt requires reconciliation, never another submission."""
        with exclusive(self.host.root / "writer.lock"), self.ledger(False) as db:
            entering = True
            while True:
                with exclusive(self.host.root / "inbox.lock", wait=True):
                    s = db.replay()
                    if s["paused"] or s["active"] != key:
                        return
                    require(s["phase"] in ("ready", "capacity"), "Unresolved attempt")
                    if not self.host.available():
                        db.record("pause", {}, self.release, expected=s["receipt"])
                        return
                    body = self.body(key, s["jobs"][key])
                    prior = s["previous"]
                    if prior and prior.get("reason") == "refused":
                        require(prior["id"] == key and prior["body"] == sha(body)
                                and prior["attempt"] == s["attempt"], "Wrong recovery boundary")
                    start = dict(id=key, attempt=s["attempt"] + 1, at=int(clock()),
                                 identity=self.binding["identity"])
                    delay = s["wake"] - start["at"]
                    # After a restart or capacity wait, replay this admission from
                    # its first receipt before reserving another attempt. A later
                    # continuation cannot establish intake of the original task.
                    if s["jobs"][key]["attempt"] is not None and (
                            entering or (s["phase"] == "capacity" and delay <= 0)):
                        self._verify_segments(db.events(), key=key)
                    entering = False
                    if delay <= 0:
                        reserved = db.record("start", start, self.release, expected=s["receipt"])
                if delay > 0:
                    self.host.delay(delay)
                    continue
                try:
                    kind, evidence = self.host.activate(start.copy(), body, s)
                    require(kind in ("continue", "answer", "capacity"), "Invalid outcome")
                    require(all(evidence[k] == start[k] for k in ("id", "attempt", "identity")),
                            "Wrong delivery")
                    self._segment(evidence)
                    if kind == "answer":
                        text = visible_text(evidence.pop("text"))
                        evidence["answer"] = sha(text.encode())
                        self.rules.transition(reserved, kind, evidence)
                        put(self.host.root / (key + ".reply"), text.encode(), create_only=True)
                    db.record(kind, evidence, self.release)
                except Exception as exc:
                    db.record("hold", dict(id=key, attempt=start["attempt"],
                                           diagnostic=type(exc).__name__), self.release)
                    raise
                if kind == "answer":
                    return

    def _reply(self, key, s):
        require(label(key) in s["jobs"], "Unknown request")
        job = s["jobs"][key]
        if "answer" not in job:
            require(s["phase"] != "held", "Needs reconciliation")
            raise Pending("No committed answer yet")
        body = read(self.host.root / (key + ".reply"))
        require(sha(body) == job["answer"], "Changed answer")
        return body.decode()

    def answer(self, key, state=None):
        """Read an answer only after rechecking its own delivery history."""
        s, events = self.history()
        if state is not None:
            require(state["receipt"] == s["receipt"], "Stale answer boundary")
        reply = self._reply(key, s)
        self.body(key, s["jobs"][key])
        self._verify_segments(events, key=key)
        return reply

    def wait(self, key):
        with self.host.changes(self.path) as watch:
            while True:
                try:
                    return self.answer(key)
                except Pending:
                    watch.wait()

    def messages(self):
        return Snapshot([Message(**record) for record in self.host.visible()])
