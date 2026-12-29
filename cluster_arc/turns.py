"""The life of one paid turn. Every kind of job shares these rules.

    issued -> running -> settled
      ^          |--- continued   same conversation, next segment
      |          |--- limited     usage limit, waits for the reset or a backup
      |          |--- held        nobody knows yet, waits for settle, retry or drop
      +----------+

`start` is recorded before the effect. A turn that is only issued has reached
nobody. A running turn without a live driver may have reached a model, so it is
never sent again unless evidence shows that it did not.
"""
from .checks import count, fields, name, pin, settings, text
from .records import Hold, digest, require
from .usage import aggregate, normalize

CORRECTIONS = 2     # times that an unreadable answer goes back to its author
RESENDS = 2         # times that an attempt which provably did nothing is sent again unasked


def ticket(s, role):
    """A one-use ID for the next attempt, tied to the exact journal head."""
    return digest([s["run"], s["receipt"], role])


def code(turn):
    """The reply code. Every attempt at the same logical turn keeps it."""
    return turn["logical"][:12]


def reset_at(detected, window, *, started=None, reset=None):
    """Use an observed window start or reset. With neither, wait a full window."""
    limits = []
    if started is not None:
        require(count(started) <= detected, "The usage window starts in the future")
        if started + window > detected:
            limits.append(started + window)
    if reset is not None and count(reset) > detected:
        limits.append(reset)
    return max(limits, default=count(detected) + window)


def role_settings(value, optional=()):
    """Check one role. Only the adapter gives the profile any meaning."""
    fields(value, ("profile",), ("instructions", "backup", *optional))
    settings(value["profile"])
    if value.get("instructions") is not None:
        text(value["instructions"], 256 << 10)
    if value.get("backup") is not None:
        require(settings(value["backup"]) != value["profile"], "A backup needs another profile")


def plan_limits(plan):
    """Check the settings every kind of plan accepts."""
    count(plan.get("window", 1), 1)
    if plan.get("max_turns") is not None:
        count(plan["max_turns"], 1)


def open_notes(s, role):
    return [key for key, note in s["notes"].items() if note["role"] == role and not note["closed"]]


def filename(s, role, choice):
    """Name the readable copy of a report after the event that settles it."""
    return f"{s['seq'] + 1:04d}-{role}-{choice or 'answer'}.md"


def without(mapping, *keys):
    return {k: v for k, v in mapping.items() if k not in keys}


class Rules:
    """Pure transitions. A job kind decides who is due and what a result means."""

    # Supplied by each kind of job.
    def open(self, d): raise NotImplementedError
    def role(self, s, role): raise NotImplementedError
    def settled(self, s, turn, d): raise NotImplementedError

    def accepts(self, plan, role):
        """Whether this role can begin with a conversation from another job."""
        raise NotImplementedError

    def due(self, s):
        """The role that needs a new turn now, if any."""

    def choices(self, s, turn):
        """The decisions this turn may return. Empty means plain text."""
        return ()

    def closed(self, s, turn=None):
        """Why no attempt may start. None means that admission is open.

        A plan can cap the attempts of an unattended job. Questions do not count.
        """
        if s["paused"]:
            return "paused"
        limit = s["plan"].get("max_turns")
        if limit is not None and s["started"] >= limit and (turn is None or turn["kind"] != "ask"):
            return "spent"
        return None

    def withdraw(self, s, role):
        """Take back a settled result that nobody has used, so it can be retried."""
        require(False, "This role has no unfinished turn")

    def dropped(self, s, turn):
        """React to a turn the operator gave up on."""
        return s

    def apply(self, s, kind, d, at):
        if kind == "open":
            require(s["phase"] == "empty", "Already created")
            return self.open(d)
        require(s["phase"] != "empty", "Missing opening event")
        handler = getattr(self, "on_" + kind, None)
        require(handler, f"This kind of job has no {kind}")
        return handler(s, d, at)

    def begin(self, d, **about):
        """The state every job starts with. A carried role already has a conversation."""
        plan, carry = d["plan"], d.get("carry", {})
        pin(d["run"])
        text(d["adapter"], 4096)
        text(d["work"], 4096)
        plan_limits(plan)
        sessions = {}
        for role, kept in carry.items():
            fields(kept, ("id", "position", "counter", "source"))
            pin(kept["id"])
            require(self.accepts(plan, name(role)), f"{role} cannot begin with a conversation here")
            sessions[role] = without(kept, "source")
        seen = {kept["id"]: role for role, kept in sessions.items()}
        require(len(seen) == len(sessions), "Two roles cannot share one conversation")
        return dict(run=d["run"], plan=plan, adapter=d["adapter"], work=d["work"], paused=False,
                    started=0, active={}, latest={}, turns={}, sessions=sessions, seen=seen,
                    carried={role: kept["source"] for role, kept in carry.items()}, switched=[],
                    usage={}, notes={}, approval=None) | about

    # Issuing a turn

    def issue(self, s, role, kind, request, *, notes=(), profile=None, fresh=False, **about):
        name(role)
        require(role not in s["active"], "This role has an unfinished turn")
        settings_ = self.role(s, role)
        if profile is None:
            profile = settings_["backup" if role in s["switched"] else "profile"]
        known = None if fresh else s["sessions"].get(role)
        key, number = ticket(s, role), s["turns"].get(role, 0) + 1
        require(kind == "ask" or list(notes) == open_notes(s, role),
                "A request must carry every open note")
        carried = {n: s["notes"][n] | dict(carried=s["notes"][n]["carried"] + [key]) for n in notes}
        turn = about | dict(id=key, logical=key, role=role, kind=kind, number=number, attempt=1,
                            corrections=0, unsent=0, status="issued", request=pin(request), profile=profile,
                            session=known and known["id"], fresh=known is None)
        return s | dict(active=s["active"] | {role: turn}, turns=s["turns"] | {role: number},
                        notes=s["notes"] | carried)

    @staticmethod
    def again(s, turn, request, **changes):
        """Give the same logical turn a new one-use attempt."""
        turn = without(turn, "started", "settled", "choice", "report", "file", "held", "until",
                       "ran", "arrived")
        turn |= dict(id=ticket(s, turn["role"]), attempt=turn["attempt"] + 1, status="issued",
                     request=pin(request)) | changes
        return s | dict(active=s["active"] | {turn["role"]: turn})

    @staticmethod
    def active(s, d, *allowed):
        turn = s["active"].get(d.get("role"))
        require(turn and turn["id"] == d.get("id") and turn["status"] in allowed,
                "That attempt is no longer current")
        return turn

    @staticmethod
    def update(s, turn, **changes):
        return s | dict(active=s["active"] | {turn["role"]: turn | changes})

    def bind(self, s, turn, d):
        """A conversation belongs to one role, and a role keeps its conversation."""
        session, role = pin(d["session"]), turn["role"]
        if turn["session"]:
            require(session == turn["session"], "The answer came from another conversation")
        else:
            require(session not in s["seen"], "A fresh turn reused a known conversation")
        if d.get("position") is not None:
            pin(d["position"])
        report = d.get("usage")
        prior = (s["sessions"].get(role) or {}).get("counter")
        if turn["session"] is None and type(report) is dict and report.get("scope") == "cumulative":
            # A conversation that starts with this turn starts its counters at zero.
            prior = report | dict(total=dict.fromkeys(report.get("total") or {}, 0))
        used = normalize(report, prior)
        total = s["usage"].get(role) or dict(total=None, segments=0, unmeasured=0)
        known = [row for row in (total["total"], None if report is None else used) if row]
        total = dict(total=aggregate(known) if known else None, segments=total["segments"] + 1,
                     unmeasured=total["unmeasured"] + (report is None))
        kept = dict(id=session, position=d.get("position"),
                    counter=report if report and report["scope"] == "cumulative" else None)
        return s | dict(sessions=s["sessions"] | {role: kept}, seen=s["seen"] | {session: role},
                        usage=s["usage"] | {role: total})

    # Events shared by every job

    def on_start(self, s, d, at):
        fields(d, ("role", "id"))
        turn = self.active(s, d, "issued")
        require(not self.closed(s, turn), "Admission is closed")
        s = s | dict(started=s["started"] + (turn["kind"] != "ask"))
        return self.update(s, turn, status="running", started=at)

    def on_settle(self, s, d, at):
        """Accept a verified result once, from its driver or after a hold."""
        shared = ("role", "id", "session", "profile", "report", "evidence", "position", "usage")
        require(set(shared) <= d.keys(), "Incomplete result")
        turn = self.active(s, d, "running", "held")
        require(d["profile"] == turn["profile"], "The turn ran with other settings than requested")
        pin(d["evidence"])
        s = self.bind(s, turn, d)
        choice = d.get("choice")
        turn = turn | dict(status="settled", settled=at, session=d["session"], choice=choice,
                           report=pin(d["report"]), file=filename(s, turn["role"], choice))
        notes = dict(s["notes"])
        for key, evidence in (d.get("resolved") or {}).items():
            require(key in notes and turn["logical"] in notes[key]["carried"]
                    and not notes[key]["closed"], "That note was not part of this turn")
            notes[key] = notes[key] | dict(closed=dict(by=turn["role"], evidence=pin(evidence)))
        s = s | dict(active=without(s["active"], turn["role"]), notes=notes,
                     latest=s["latest"] | {turn["role"]: turn})
        return self.settled(s, turn, without(d, *shared, "resolved"))

    def on_continue(self, s, d, at):
        """Go on in the same conversation, for a next segment or a readable reply."""
        fields(d, ("role", "id", "session", "profile", "evidence", "position", "usage",
                   "request", "unreadable"))
        turn = self.active(s, d, "running", "held")
        require(d["profile"] == turn["profile"], "The turn ran with other settings than requested")
        pin(d["evidence"])
        corrections = turn["corrections"] + bool(d["unreadable"])
        require(corrections <= CORRECTIONS, "The reply is still unreadable")
        return self.again(self.bind(s, turn, d), turn, d["request"], session=d["session"],
                          corrections=corrections)

    def on_limit(self, s, d, at):
        """Record a verified usage limit. The turn keeps its place."""
        fields(d, ("role", "id", "detected", "started", "reset", "evidence",
                   "session", "position", "usage"))
        turn = self.active(s, d, "issued", "running", "held")
        pin(d["evidence"])
        ran = turn["status"] != "issued"
        if d["session"] is not None:
            require(ran, "Nothing was sent yet")
            s = self.bind(s, turn, d)
            turn = turn | dict(session=d["session"])
        until = reset_at(d["detected"], s["plan"].get("window", 18000), started=d["started"],
                         reset=d["reset"])
        return self.update(s, turn, status="limited", until=until, ran=ran,
                           arrived=d["session"] is not None)

    def on_release(self, s, d, at):
        """Reissue a limited turn after the reset, or at once on the backup profile."""
        fields(d, ("role", "id", "now", "request", "backup"))
        turn, role = self.active(s, d, "limited"), d["role"]
        require(not self.closed(s, turn), "Admission is closed")
        request = pin(d["request"])
        if d["backup"]:
            backup = self.role(s, role).get("backup")
            require(backup and role not in s["switched"] and turn["kind"] != "ask",
                    "No unused backup for this turn")
            s = s | dict(switched=s["switched"] + [role], sessions=without(s["sessions"], role))
            return self.again(s, turn, request, profile=backup, session=None, fresh=True)
        require(count(d["now"]) >= turn["until"], "The usage limit has not reset")
        require(turn["arrived"] or request == turn["request"], "An unsent request cannot change")
        if not turn["ran"]:
            return self.update(s, turn, status="issued")
        return self.again(s, turn, request)

    def on_hold(self, s, d, at):
        """Keep an uncertain attempt exactly as it is until someone can explain it."""
        fields(d, ("role", "id", "evidence"))
        turn = self.active(s, d, "issued", "running")
        return self.update(s, turn, status="held", held=pin(d["evidence"]))

    @staticmethod
    def moved(s, role):
        """The conversation may hold more than the harness knows. Accept where it is now."""
        if role not in s["sessions"]:
            return s
        return s | dict(sessions=s["sessions"] | {role: s["sessions"][role] | dict(position=None)})

    def on_retry(self, s, d, at):
        """Reissue the original request. The caller showed that nothing came of it.

        A proven attempt did nothing at all. When an operator vouches for it
        instead, the conversation may have moved.
        """
        fields(d, ("role", "id", "evidence", "proven", "discard"))
        pin(d["evidence"])
        role = name(d["role"])
        if role in s["active"]:
            turn = self.active(s, d, "held", "running")
        else:
            s, turn = self.withdraw(s, role)
            require(turn["id"] == d["id"], "That attempt is no longer current")
        if d["discard"] is not None:
            require(s["seen"].get(pin(d["discard"]), role) == role, "Another role's conversation")
            s = s | dict(seen=s["seen"] | {d["discard"]: role})
            if turn["session"] == d["discard"]:
                require(turn["fresh"], "This conversation is older than the attempt")
                s, turn = s | dict(sessions=without(s["sessions"], role)), turn | dict(session=None)
        if d["proven"] is not True:
            return self.again(self.moved(s, role), turn, turn["request"])
        return self.again(s, turn, turn["request"], unsent=turn["unsent"] + 1)

    def on_drop(self, s, d, at):
        """Give up on an attempt. Whatever is due next starts from the current state."""
        fields(d, ("role", "id", "evidence"))
        turn = self.active(s, d, "held", "running", "limited")
        pin(d["evidence"])
        s = self.moved(s | dict(active=without(s["active"], turn["role"])), turn["role"])
        return self.dropped(s, turn)

    def on_pause(self, s, d, at):
        fields(d, ())
        require(not s["paused"], "Already paused")
        return s | dict(paused=True)

    def on_resume(self, s, d, at):
        fields(d, ())
        require(s["paused"], "Not paused")
        return s | dict(paused=False)

    def on_upgrade(self, s, d, at):
        """Move the job to other code. The journal checks and advances the release.

        An attempt whose driver died may still be open. The new code explains it.
        """
        fields(d, ("source", "target", "adapter"))
        require(s["paused"], "Pause the job first")
        require(d["source"] != d["target"], "The job already uses this release")
        return s | dict(adapter=text(d["adapter"], 4096))

    def on_note(self, s, d, at):
        """Steer a role. The note goes into every new request until it is closed."""
        fields(d, ("role", "text"))
        self.role(s, name(d["role"]))
        key = f"n{len(s['notes']) + 1}"
        note = dict(role=d["role"], text=pin(d["text"]), at=at, carried=[], closed=None)
        return s | dict(notes=s["notes"] | {key: note})

    def on_clear(self, s, d, at):
        fields(d, ("note", "evidence"))
        note = s["notes"].get(d["note"])
        require(note and not note["closed"], "No open note with this ID")
        closed = note | dict(closed=dict(by="operator", evidence=pin(d["evidence"])))
        return s | dict(notes=s["notes"] | {d["note"]: closed})

    def on_configure(self, s, d, at):
        """Replace the plan for future turns. A changed profile starts a new conversation."""
        fields(d, ("plan",))
        require(s["paused"], "Pause the job first")
        require(all(turn["status"] != "running" for turn in s["active"].values()),
                "Wait for running turns to settle")
        require(d["plan"].get("kind") == s["plan"]["kind"], "A job keeps its kind")
        after = self.reconfigure(s, d["plan"])
        plan_limits(d["plan"])
        after = after | dict(plan=d["plan"])

        def profile(state, role):
            try:
                return self.role(state, role)["profile"]
            except Hold:
                return None

        changed = [r for r in {**s["sessions"], **s["active"]} if profile(s, r) != profile(after, r)]
        require(not set(changed) & s["active"].keys(),
                "A role with an unfinished turn keeps its profile")
        return after | dict(sessions=without(s["sessions"], *changed),
                            switched=[r for r in s["switched"] if r not in changed])

    def reconfigure(self, s, plan):
        require(False, "This kind of job has a fixed plan")
