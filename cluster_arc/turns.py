"""The life of one paid turn. Every kind of job shares these rules.

    issued -> running -> settled
      ^          |--- continued   same conversation, next segment
      |          |--- limited     usage limit, waits for the reset or a backup
      |          |--- held        nobody knows yet, waits for settle, retry or drop
      +----------+--- cancelled   stopped on request, with the conversation intact

`start` is recorded before the effect. A turn that is only issued has reached
nobody. A running turn without a live driver may have reached a model, so it is
never sent again unless evidence shows that it did not.

These rules give recorded events their meaning, so they must never get stricter
or decide differently for an event that an earlier version wrote. New behaviour
comes with a new event or a new optional field. tests/journals keeps examples.
"""
import re

from .checks import count, fields, label, name, pin, settings, text
from .records import Hold, canonical, digest, require
from .usage import aggregate, normalize

CORRECTIONS = 2     # times that an unreadable answer goes back to its author
RESENDS = 2         # times that an attempt which provably did nothing is sent again unasked
SWAPPED = "{} waits for the first turn of a new agent. Use swap to choose another"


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


def target(profile):
    """Check the settings of a seat that has a profile of its own. They have to be complete."""
    settings(profile)
    require(profile.keys() & {"model", "command"},
            "Give the complete profile, with its model or command, not only what changes")
    for key in ("model", "provider", "effort"):
        require(key not in profile or type(profile[key]) is str and profile[key].strip(),
                f"The {key} in a profile is a name")
    require(not profile.keys() & {"session", "position"}, "A profile does not name a conversation")
    return profile


def plan_limits(plan):
    """Check the settings every kind of plan accepts."""
    count(plan.get("window", 1), 1)
    if plan.get("max_turns") is not None:
        count(plan["max_turns"], 1)


def open_notes(s, role):
    return [key for key, note in s["notes"].items() if note["role"] == role and not note["closed"]]


def steered(s, role):
    """Whether a steer waits for the next turn of this role. The turn that takes it up keeps it."""
    return any(s["notes"][key].get("wake") and not s["notes"][key]["turn"] for key in open_notes(s, role))


def unread(s, role, session):
    """Open notes that a conversation has not received. A new one has received none."""
    return [key for key in open_notes(s, role) if session not in s["notes"][key]["read"]]


def standing(s, role, session):
    """Unread notes for the next turn of a role. A note to one turn is not for another."""
    return [key for key in unread(s, role, session) if not s["notes"][key]["only"]]


def late_notes(s, turn):
    """Notes that came after the last request of this turn was written.

    A question only takes notes that came while it was open. Other work takes all
    that were not meant for one particular turn.
    """
    return [key for key in unread(s, turn["role"], turn["session"])
            if turn["logical"] not in s["notes"][key]["carried"]
            and (s["notes"][key]["turn"] == turn["logical"]
                 or turn["kind"] != "ask" and not s["notes"][key]["only"])]


def bound_notes(s, turn):
    """Open notes that end with this turn: all that came during a question, or named the turn."""
    return [key for key in open_notes(s, turn["role"]) if s["notes"][key]["turn"] == turn["logical"]
            and (turn["kind"] == "ask" or s["notes"][key]["only"])]


def outgoing(s, role):
    """The conversation that a swap ends. Until a new agent has one, that is still the old one."""
    return s["former"][role] if role in s.get("replacements", {}) else s["sessions"].get(role)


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

    def wakes(self, s, role):
        """Whether a steer can give this role a turn of its own, if it has none now."""
        return False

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
                    usage={}, notes={}, interrupts={}, reviewed=None, approval=None) | about

    # Issuing a turn

    def issue(self, s, role, kind, request, *, notes=(), profile=None, fresh=False, **about):
        name(role)
        require(role not in s["active"], "This role has an unfinished turn")
        settings_ = self.role(s, role)
        if profile is None:
            profile = settings_["backup" if role in s["switched"] else "profile"]
        known = None if fresh else s["sessions"].get(role)
        key, number = ticket(s, role), s["turns"].get(role, 0) + 1
        require(kind == "ask" or set(standing(s, role, known and known["id"])) <= set(notes)
                and list(notes) == [n for n in standing(s, role, None) if n in notes],
                "A request must carry every note that its conversation has not received")
        turn = about | dict(id=key, logical=key, role=role, kind=kind, number=number, attempt=1,
                            corrections=0, unsent=0, status="issued", request=pin(request),
                            task=request, noted=[], grounds=[], opened=s["seq"] + 1, profile=profile,
                            session=known and known["id"], fresh=known is None)
        return self.carry(s | dict(active=s["active"] | {role: turn},
                                   turns=s["turns"] | {role: number}), turn, notes)

    @staticmethod
    def carry(s, turn, keys):
        """Bind a waiting steer to exactly the turn that picks it up, even if later dropped."""
        notes = {}
        for key in keys:
            note = s["notes"][key]
            if note.get("wake") and not note["only"]:
                note = note | dict(only=True, turn=turn["logical"], number=turn["number"])
            notes[key] = note | dict(carried=note["carried"] + [turn["logical"]])
        return s | dict(notes=s["notes"] | notes)

    def take_in(self, s, turn, keys):
        """Give an unfinished turn some of the notes that came late for it."""
        require(len(set(keys)) == len(keys) and set(keys) <= set(late_notes(s, turn)),
                "That note does not wait for this turn")
        return self.carry(s, turn, keys), turn | dict(noted=[*turn["noted"], *keys])

    @staticmethod
    def again(s, turn, request, **changes):
        """Give the same logical turn a new one-use attempt."""
        turn = without(turn, "started", "settled", "ended", "choice", "report", "file", "held", "until",
                       "ran", "arrived", "interrupted", "shown", "limit_detected")
        turn |= dict(id=ticket(s, turn["role"]), attempt=turn["attempt"] + 1, status="issued",
                     request=pin(request)) | changes
        return s | dict(active=s["active"] | {turn["role"]: turn})

    @staticmethod
    def ground(turn, evidence, empty):
        """Remember what justifies another attempt, so that it can be looked at again before that."""
        return dict(grounds=[*turn["grounds"], dict(
            id=turn["id"], attempt=turn["attempt"], evidence=evidence, empty=empty)])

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
        if role in s.get("replacements", {}):
            require("profile" not in d or canonical(d["profile"]) == canonical(turn["profile"]),
                    "The replacement ran with other settings than requested")
            s = s | dict(replacements=without(s["replacements"], role))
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
        read = {key: note | dict(read=[*note["read"], session]) for key, note in s["notes"].items()
                if turn["logical"] in note["carried"] and session not in note["read"]}
        return s | dict(sessions=s["sessions"] | {role: kept}, seen=s["seen"] | {session: role},
                        usage=s["usage"] | {role: total}, notes=s["notes"] | read)

    # Events shared by every job

    def replace(self, s, role, profile):
        """Give a role another profile. It keeps its instructions, but not the backup of the old one."""
        spec = self.role(s, role)
        require(spec.get("session") != "fresh", "This role starts fresh on every step")
        roles = s["plan"]["roles"] | {role: without(spec, "backup") | dict(profile=profile)}
        return s | dict(plan=self.check(s["plan"] | dict(roles=roles)))

    def on_swap(self, s, d, at):
        """Give the seat of a role to a new agent. Its next turn starts a new conversation.

        Until then the choice is open. Another swap takes its place and names the same old
        conversation. Otherwise a profile that turns out not to work would block the seat for good.
        """
        fields(d, ("role", "profile", "session", "position", "history"))
        role = name(d["role"])
        require(s["paused"], "Pause the job first")
        require(not any(t["status"] == "running" for t in s["active"].values()),
                "Wait for running turns to settle")
        require(role not in s["active"], "This role has an unfinished turn. Settle or drop it first")
        kept = outgoing(s, role)
        require(not steered(s, role), "Deliver or clear the pending steer first")
        require(kept and (kept["id"], kept["position"]) == (d["session"], d["position"]),
                "This role needs its current retained conversation")
        if d["history"] is not None:
            history = fields(d["history"], ("sha256", "source", "location", "partial", "include_inputs"))
            pin(history["sha256"])
            require(history["source"] in ("journal", "adapter"), "Unknown history source")
            require(type(history["partial"]) is bool and type(history["include_inputs"]) is bool
                    and (history["partial"] or history["source"] == "adapter"), "Invalid history scope")
            if history["location"] is not None:
                require(text(history["location"], 4096).startswith("/") and
                        history["location"].isprintable(), "Expected an absolute session log path")
        after = self.replace(s, role, target(d["profile"]))
        return after | dict(sessions=without(s["sessions"], role),
                            switched=[r for r in s["switched"] if r != role],
                            swaps=s.get("swaps", {}) | {role: s["seq"] + 1},
                            former=s.get("former", {}) | {role: dict(id=kept["id"], position=kept["position"])},
                            replacements=s.get("replacements", {}) | {role: d["history"]})

    def on_start(self, s, d, at):
        """The attempt goes out now, with its request or a new one.

        A request changes for the first turn of a new agent, which gets the history of its seat,
        and for notes that came while the turn was waiting.
        """
        fields(d, ("role", "id"), ("request", "notes"))
        turn = self.active(s, d, "issued")
        history = s.get("replacements", {}).get(turn["role"])
        first = history is not None and "history" not in turn
        require(("request" in d) == (first or bool(d.get("notes"))), "Nothing changes this request")
        if "request" in d:
            whole = turn["request"] == turn["task"]
            require(pin(d["request"]) != turn["request"] and (whole and not turn["session"] or not first),
                    "Start a new agent with the history and its original task")
            s, noted = self.take_in(s, turn, d.get("notes", ()))
            # The assignment itself takes notes in, as if they had come before it was written.
            turn = (turn | dict(task=d["request"]) if whole else noted) | dict(request=d["request"])
            turn |= dict(history=history) if first else {}
        require(not self.closed(s, turn), "Admission is closed")
        s = s | dict(started=s["started"] + (turn["kind"] != "ask"))
        return self.update(s, without(turn, "refusal"), status="running", started=at)

    def on_settle(self, s, d, at):
        """Accept a verified result once, from its driver or after a hold."""
        shared = ("role", "id", "session", "profile", "report", "evidence", "position", "usage")
        require(set(shared) <= d.keys(), "Incomplete result")
        turn = self.active(s, d, "running", "held")
        require(d["profile"] == turn["profile"], "The turn ran with other settings than requested")
        pin(d["evidence"])
        s, turn = self.take_in(s, turn, d.get("heard", ()))
        s = self.bind(s, turn, d)
        choice = d.get("choice")
        turn = turn | dict(status="settled", settled=at, ended=s["seq"] + 1, session=d["session"], choice=choice,
                           report=pin(d["report"]), file=filename(s, turn["role"], choice))
        notes = dict(s["notes"])
        for key, evidence in (d.get("resolved") or {}).items():
            require(key in notes and turn["logical"] in notes[key]["carried"]
                    and not notes[key]["closed"], "That note was not part of this turn")
            notes[key] = notes[key] | dict(closed=dict(by=turn["role"], evidence=pin(evidence)))
        s = s | dict(active=without(s["active"], turn["role"]), notes=notes,
                     latest=s["latest"] | {turn["role"]: turn})
        return self.settled(s, turn, without(d, *shared, "resolved", "heard"))

    def on_continue(self, s, d, at):
        """Go on in the same conversation, for a next segment, a readable reply or late notes."""
        fields(d, ("role", "id", "session", "profile", "evidence", "position", "usage",
                   "request", "unreadable"), ("notes", "heard", "stopped", "refused"))
        turn = self.active(s, d, "running", "held")
        require(not d.get("stopped") or turn.get("interrupted"), "Nobody interrupted this attempt")
        require(d["profile"] == turn["profile"], "The turn ran with other settings than requested")
        pin(d["evidence"])
        corrections = turn["corrections"] + bool(d["unreadable"])
        require(corrections <= CORRECTIONS, "The reply is still unreadable")
        ground = {}
        if "refused" in d:
            require(d["refused"] is True and not d["unreadable"] and d["usage"] is None
                    and not d.get("stopped") and not d.get("heard"), "Inconsistent refusal")
            # Keep the old input until the follow-up actually starts, including across a pre-send hold.
            kept = s["sessions"].get(turn["role"]) if turn["session"] else None
            ground = self.ground(turn, d["evidence"], True)
            ground["refusal"] = dict(id=turn["id"], request=turn["request"], session=turn["session"],
                                     position=kept and kept["position"])
        s, turn = self.take_in(s, turn, d.get("heard", ()))
        s, turn = self.take_in(self.bind(s, turn, d), turn, d.get("notes", ()))
        return self.again(s, turn, d["request"], session=d["session"], corrections=corrections, **ground)

    def on_limit(self, s, d, at):
        """Record a verified usage limit. The turn keeps its place."""
        fields(d, ("role", "id", "detected", "started", "reset", "evidence",
                   "session", "position", "usage"), ("heard",))
        turn = self.active(s, d, "issued", "running", "held")
        pin(d["evidence"])
        ran = turn["status"] != "issued"
        require(d["session"] is not None or not d.get("heard"), "Notes need a conversation to reach")
        s, turn = self.take_in(s, turn, d.get("heard", ()))
        if d["session"] is not None:
            require(ran, "Nothing was sent yet")
            s = self.bind(s, turn, d)
            turn = turn | dict(session=d["session"])
        until = reset_at(d["detected"], s["plan"].get("window", 18000), started=d["started"],
                         reset=d["reset"])
        return self.update(s, turn, status="limited", until=until, ran=ran, shown=d["evidence"],
                           arrived=d["session"] is not None, limit_detected=d["detected"])

    def on_capacity_ready(self, s, d, at):
        """Only shorten the wait. The driver still owns the normal release and start."""
        from .capacity import advance
        fields(d, ("role", "id", "basis", "observation"))
        turn = self.active(s, d, "limited")
        require(d["basis"] == turn["shown"], "A different limit was checked")
        return self.update(s, turn, until=advance(s, turn, d["observation"], at))

    def on_release(self, s, d, at):
        """Reissue a limited turn after the reset, or at once on the backup profile."""
        fields(d, ("role", "id", "now", "request", "backup"), ("notes",))
        turn, role = self.active(s, d, "limited"), d["role"]
        require(not self.closed(s, turn), "Admission is closed")
        request = pin(d["request"])
        if d.get("notes"):
            require(request != turn["request"], "A repeated request cannot have new notes")
            s, turn = self.take_in(s, turn, d["notes"])
        if d["backup"]:
            backup = self.role(s, role).get("backup")
            require(backup and role not in s["switched"] and turn["kind"] != "ask",
                    "No unused backup for this turn")
            s = s | dict(switched=s["switched"] + [role], sessions=without(s["sessions"], role))
            return self.again(s, turn, request, profile=backup, session=None, fresh=True, grounds=[])
        require(count(d["now"]) >= turn["until"], "The usage limit has not reset")
        require(turn["arrived"] or request == turn["request"], "An unsent request cannot change")
        if not turn["ran"]:
            return self.update(s, turn, status="issued")
        return self.again(s, turn, request, **self.ground(turn, turn["shown"], False))

    def on_interrupt(self, s, d, at):
        """The operator is about to stop this attempt. A key makes the command repeatable."""
        fields(d, ("role", "id"), ("key",))
        turn = self.active(s, d, "running")
        if d.get("key") is not None:
            require(label(d["key"]) not in s["interrupts"], "That ID belongs to another interrupt")
            about = dict(id=turn["id"], role=turn["role"], number=turn["number"])
            s = s | dict(interrupts=s["interrupts"] | {d["key"]: about})
        return self.update(s, turn, interrupted=at)

    def on_cancel(self, s, d, at):
        """End a turn that was stopped on request. Its conversation is intact and known."""
        fields(d, ("role", "id", "session", "profile", "evidence", "position", "usage"), ("heard",))
        turn = self.active(s, d, "running", "held")
        require(turn.get("interrupted"), "Nobody interrupted this attempt")
        require(d["profile"] == turn["profile"], "The turn ran with other settings than requested")
        pin(d["evidence"])
        s, turn = self.take_in(s, turn, d.get("heard", ()))
        s = self.bind(s, turn, d)
        over = {key: s["notes"][key] | dict(closed=dict(by="operator", evidence=d["evidence"]))
                for key in bound_notes(s, turn)}
        s = s | dict(active=without(s["active"], turn["role"]), notes=s["notes"] | over)
        return self.dropped(s, turn | dict(status="cancelled"))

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
        fields(d, ("role", "id", "evidence", "proven", "discard"), ("anew",))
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
        if d.get("anew"):
            # Start over with the assignment. A new conversation also lost the notes since then.
            require(turn["session"] is None or turn["status"] == "settled",
                    "This turn goes on from its last request")
            notes = {key: s["notes"][key] | dict(carried=[
                logical for logical in s["notes"][key]["carried"] if logical != turn["logical"]])
                for key in turn["noted"]}
            s, turn = s | dict(notes=s["notes"] | notes), turn | dict(
                request=turn["task"], noted=[], grounds=[])
        if d["proven"] is not True:
            return self.again(self.moved(s, role), turn, turn["request"])
        return self.again(s, turn, turn["request"], unsent=turn["unsent"] + 1,
                          **self.ground(turn, d["evidence"], True))

    def on_drop(self, s, d, at):
        """Give up on an attempt. Whatever is due next starts from the current state."""
        fields(d, ("role", "id", "evidence"))
        turn = self.active(s, d, "issued", "held", "running", "limited")
        pin(d["evidence"])
        s = s | dict(active=without(s["active"], turn["role"]))
        if turn["status"] != "issued":      # Otherwise nobody has touched the conversation.
            s = self.moved(s, turn["role"])
        return self.dropped(s, turn)

    def on_pause(self, s, d, at):
        fields(d, ())
        require(not s["paused"], "Already paused")
        return s | dict(paused=True)

    def on_resume(self, s, d, at):
        fields(d, ())
        require(s["paused"], "Not paused")
        return s | dict(paused=False)

    @staticmethod
    def note_key(s):
        """The next ID that the harness gives by itself. Operators cannot choose one like it."""
        return f"n{len(s['notes']) + 1}"

    def on_upgrade(self, s, d, at):
        """Move the job to other code. The journal checks and advances the release.

        An attempt whose driver died may still be open. The new code explains it.
        """
        fields(d, ("source", "target", "adapter"), ("review",))
        require(s["paused"], "Pause the job first")
        require(d["source"] != d["target"], "The job already uses this release")
        review = d.get("review")
        return s | dict(adapter=text(d["adapter"], 4096), reviewed=review and pin(review))

    def on_note(self, s, d, at):
        """Steer a role. Each of its conversations gets the note once, until it is closed.

        A note that comes while the role works belongs to that turn first. With only,
        it belongs to no other. With wake, a role that waits for others gets a turn for it.
        """
        fields(d, ("role", "text"), ("key", "only", "wake"))
        self.role(s, name(d["role"]))
        turn, key = s["active"].get(d["role"]), d.get("key")
        require(turn or not d.get("only"), "This role has no unfinished turn")
        require(key is None or not re.fullmatch("n[0-9]+", label(key)) and key not in s["notes"],
                "That ID belongs to another note")
        if "wake" in d:
            require(d["wake"] is True, "A steer always wakes")
            require(turn or self.wakes(s, d["role"]),
                    f"{d['role']} has no unfinished turn, and a steer cannot begin one. Use note")
        return self.write_note(s, key, d["role"], d["text"], at, only=bool(d.get("only")),
                               wake=d.get("wake", False))

    def write_note(self, s, key, role, body, at, *, only=False, by="operator", wake=False):
        turn = s["active"].get(role)
        note = dict(role=role, text=pin(body), at=at, by=by, turn=turn and turn["logical"],
                    number=turn and turn["number"], only=only, carried=[], read=[], closed=None)
        if wake:    # It belongs to one turn in any case. target is the turn that was asked for.
            note |= dict(wake=True, target=note["number"] if only else None, only=bool(turn))
        return s | dict(notes=s["notes"] | {key or self.note_key(s): note})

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

        for r in s.get("replacements", {}):
            require(canonical(profile(s, r)) == canonical(profile(after, r)),
                    SWAPPED.format(r))
        changed = [r for r in {**s["sessions"], **s["active"]} if profile(s, r) != profile(after, r)]
        require(not set(changed) & s["active"].keys(),
                "A role with an unfinished turn keeps its profile")
        require(not any(steered(s, role) for role in changed), "Deliver or clear the pending steer first")
        return after | dict(sessions=without(s["sessions"], *changed),
                            switched=[r for r in s["switched"] if r not in changed])

    def reconfigure(self, s, plan):
        require(False, "This kind of job has a fixed plan")
