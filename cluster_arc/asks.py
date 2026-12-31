"""Questions to a retained conversation, answered in order, one at a time per member.

A finished flow or team accepts questions in its own journal. So does a desk,
which exists only to keep members available. Members do not block each other.
"""
from .checks import fields, label, pin
from .records import digest, require
from .turns import Rules


class Asks(Rules):
    # Supplied by each kind of job.
    def members(self, s):
        """Map each member who can be asked now to its named profiles."""
        raise NotImplementedError

    def decisions(self, s, turn):
        """What a turn that is not a question may decide."""
        return ()

    def advanced(self, s, turn, d):
        """Apply the result of any turn that is not a question."""
        raise NotImplementedError

    def choices(self, s, turn):
        return () if turn["kind"] == "ask" else self.decisions(s, turn)

    def begin(self, d, **about):
        return super().begin(d, asks={}, **about)

    def current(self, s, role):
        """The profile a member last ran with. One without a turn has that of the plan."""
        last = s["latest"].get(role)
        # A first intake can bind a new session before it answers, including on cancellation.
        if last and last["ended"] > s.get("swaps", {}).get(role, 0):
            return last["profile"]
        return self.role(s, role)["profile"]

    def retained(self, s):
        """A replacement can take its first question even before it has a conversation."""
        return {role: {"default": self.current(s, role)}
                for role in s["sessions"] | s.get("replacements", {})
                if self.role(s, role).get("session") != "fresh"}

    def checkpoint(self, s):
        """A digest of where the job stands and what comes next.

        Two builds that agree on it can take over from each other. A later build has
        to compute the same one for every journal of an earlier build.
        """
        turns = {role: [turn[key] for key in ("id", "kind", "status", "attempt", "request", "session")]
                 for role, turn in s["active"].items()}
        pending = {r: [self.role(s, r)["profile"], log] for r, log in s.get("replacements", {}).items()}
        return digest(dict(
            receipt=s["receipt"], phase=s["phase"], paused=s["paused"], due=self.due(s), turns=turns,
            sessions={role: [kept["id"], kept["position"]] for role, kept in s["sessions"].items()},
            questions={key: item["status"] for key, item in s["asks"].items()},
            notes=[key for key, note in s["notes"].items() if not note["closed"]],
            work=s.get("snapshot"), members=self.members(s)) | (dict(replacements=pending) if pending else {}))

    def on_ask(self, s, d, at):
        fields(d, ("key", "role", "request", "profile"))
        key, members = label(d["key"]), self.members(s)
        require(key not in s["asks"], "That request ID is taken")
        require(d["role"] in members, "This member cannot be asked now")
        require(d["profile"] in members[d["role"]], "Unknown profile for this member")
        item = dict(role=d["role"], request=pin(d["request"]), profile=d["profile"],
                    status="queued", answer=None, at=at)
        return self._next(s | dict(asks=s["asks"] | {key: item}), d["role"])

    def _next(self, s, role):
        """Open the oldest waiting question once the member is free."""
        waiting = [k for k, item in s["asks"].items()
                   if item["role"] == role and item["status"] == "queued"]
        if role in s["active"] or not waiting:
            return s
        key, item = waiting[0], s["asks"][waiting[0]]
        s = self.issue(s, role, "ask", item["request"], key=key,
                       profile=self.members(s)[role][item["profile"]])
        return s | dict(asks=s["asks"] | {key: item | dict(status="open")})

    def settled(self, s, turn, d):
        if turn["kind"] != "ask":
            return self.advanced(s, turn, d)
        fields(d, ())
        item = s["asks"][turn["key"]] | dict(status="answered", answer=turn["report"])
        return self._next(s | dict(asks=s["asks"] | {turn["key"]: item}), turn["role"])

    def dropped(self, s, turn):
        if turn["kind"] != "ask":
            return super().dropped(s, turn)
        status = "interrupted" if turn["status"] == "cancelled" else "dropped"
        item = s["asks"][turn["key"]] | dict(status=status)
        return self._next(s | dict(asks=s["asks"] | {turn["key"]: item}), turn["role"])
