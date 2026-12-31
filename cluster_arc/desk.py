"""A desk keeps conversations available. Members answer questions and nothing else.

A member can start fresh, or bring a conversation that another controller owns
today. The second kind stays pending until the adapter confirms that the old
writer is gone. Retiring a member gives the conversation up again.
"""
from .asks import Asks
from .checks import count, fields, name, pin, settings
from .records import require
from .turns import SWAPPED, without

SAMPLE = {
    "kind": "desk",
    "members": {
        "reviewer": {"profiles": {"default": {"model": "example"},
                                  "careful": {"model": "example", "effort": "high"}}},
    },
    "window": 18000,
}


def check_member(member):
    fields(member, ("profiles",), ("session",))
    require(type(member["profiles"]) is dict and "default" in member["profiles"],
            "A member needs a default profile")
    for label, profile in member["profiles"].items():
        name(label)
        settings(profile)


def check(plan):
    fields(plan, ("kind", "members"), ("window",))
    count(plan.get("window", 1), 1)
    require(type(plan["members"]) is dict, "Expected a mapping of members")
    for role, member in plan["members"].items():
        name(role)
        check_member(member)
    return plan


class Desk(Asks):
    kind = "desk"
    check = staticmethod(check)
    sample = SAMPLE

    def open(self, d):
        fields(d, ("run", "adapter", "work", "plan"), ("carry",))
        check(d["plan"])
        s = self.begin(d, phase="open", roster={})
        for role, member in d["plan"]["members"].items():
            s = self._seat(s, role, member)
        return s

    def accepts(self, plan, role):
        return role in plan["members"] and plan["members"][role].get("session") is None

    @staticmethod
    def _seat(s, role, member):
        """The journal names an existing conversation by the digest of its handle."""
        session = member.get("session")
        if session is not None:
            holder = s["roster"].get(s["seen"].get(pin(session)))
            require(session not in s["seen"] or holder and holder["status"] == "retired",
                    "Another member holds this conversation")
            s = s | dict(seen=s["seen"] | {session: role})
        seat = dict(profiles=member["profiles"], session=session,
                    status="pending" if session else "open")
        return s | dict(roster=s["roster"] | {role: seat})

    def role(self, s, role):
        require(s["roster"].get(role), "Unknown member")
        return dict(profile=s["roster"][role]["profiles"]["default"])

    def members(self, s):
        return {role: seat["profiles"] for role, seat in s["roster"].items()
                if seat["status"] == "open"}

    def replace(self, s, role, profile):
        require(role in self.members(s), "Only an open member can be replaced")
        return self._seat(s, role, dict(profiles={"default": profile}))

    def on_note(self, s, d, at):
        require(d["role"] in s["active"], "This member has no unfinished question. Use ask")
        return super().on_note(s, d, at)

    def on_enroll(self, s, d, at):
        """Add a member, let a retired one return, or change the profiles of a present one."""
        fields(d, ("role", "member"))
        role, member = name(d["role"]), d["member"]
        require(role not in s.get("replacements", {}), SWAPPED.format(role))
        check_member(member)
        seat = s["roster"].get(role)
        if not seat or seat["status"] == "retired":
            return self._seat(s | dict(sessions=without(s["sessions"], role)), role, member)
        require(member.get("session") in (None, seat["session"]),
                "This member already has a conversation. Retire it first")
        require(role not in s["active"], "Settle this member's question first")
        return s | dict(roster=s["roster"] | {role: seat | dict(profiles=member["profiles"])})

    def on_admit(self, s, d, at):
        """Take over a conversation. The adapter confirmed that its old writer is gone."""
        fields(d, ("role", "evidence", "position"))
        pin(d["evidence"])
        seat = s["roster"].get(d["role"])
        require(seat and seat["status"] == "pending", "This member is not waiting for admission")
        if d["position"] is not None:
            pin(d["position"])
        kept = dict(id=seat["session"], position=d["position"], counter=None)
        return s | dict(sessions=s["sessions"] | {d["role"]: kept},
                        roster=s["roster"] | {d["role"]: seat | dict(status="open")})

    def on_retire(self, s, d, at):
        """Give a conversation up. Its answers stay readable."""
        fields(d, ("role", "evidence"))
        pin(d["evidence"])
        seat = s["roster"].get(d["role"])
        require(seat and seat["status"] != "retired", "No such member")
        require(d["role"] not in s["active"], "Settle this member's question first")
        if d["role"] in s.get("replacements", {}):
            s = s | dict(replacements=without(s["replacements"], d["role"]))
        return s | dict(roster=s["roster"] | {d["role"]: seat | dict(status="retired")})

    @staticmethod
    def summary(s):
        return dict(finished=False,
                    members={role: seat["status"] for role, seat in s["roster"].items()})
