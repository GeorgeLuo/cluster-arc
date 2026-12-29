"""A step graph. One role works at a time and its result picks the next step."""
from .asks import Asks
from .checks import count, fields, name, text
from .records import require
from .turns import role_settings

SAMPLE = {
    "kind": "flow",
    "start": "outline",
    "steps": {
        "outline": {"role": "author", "task": "List three points a short release note must cover.",
                    "next": {"ok": "draft"}},
        "draft": {"role": "author", "task": "Write the release note in under 80 words.",
                  "next": {"ok": "check"}},
        "check": {"role": "editor", "task": "Check the draft against the outline.",
                  "next": {"pass": "done", "revise": "draft"}},
    },
    "roles": {
        "author": {"profile": {"model": "example"}, "instructions": "You write release notes."},
        "editor": {"profile": {"model": "example"}, "instructions": "You edit release notes.",
                   "session": "fresh"},
    },
    "window": 18000,
    "max_turns": 12,
}


def check(plan):
    fields(plan, ("kind", "start", "steps", "roles"), ("window", "max_turns"))
    steps, roles = plan["steps"], plan["roles"]
    require(type(steps) is dict and plan["start"] in steps and "done" not in steps,
            "The plan needs its first step. The name done is reserved for the end")
    for label, step in steps.items():
        name(label)
        fields(step, ("role", "task", "next"))
        text(step["task"], 64 << 10)
        require(type(step["next"]) is dict and step["next"], f"Step {label} leads nowhere")
        for choice, target in step["next"].items():
            name(choice)
            require(target in steps or target == "done", f"Step {label} leads to an unknown step")
    require(type(roles) is dict and {step["role"] for step in steps.values()} == roles.keys(),
            "Describe exactly the roles that the steps use")
    for role, spec in roles.items():
        name(role)
        role_settings(spec, ("session", "history", "memory_bytes"))
        require(spec.get("session", "persistent") in ("persistent", "fresh"), "Unknown session mode")
        require(count(spec.get("history", 2)) <= 16, "A turn can carry at most 16 earlier results")
        count(spec.get("memory_bytes", 16 << 10))
    return plan


class Flow(Asks):
    kind = "flow"
    check = staticmethod(check)
    sample = SAMPLE

    def open(self, d):
        fields(d, ("run", "adapter", "work", "plan"), ("carry",))
        plan = check(d["plan"])
        return self.begin(d, phase=plan["start"], recent=[])

    def accepts(self, plan, role):
        return role in plan["roles"] and plan["roles"][role].get("session") != "fresh"

    def role(self, s, role):
        require(role in s["plan"]["roles"], "Unknown role")
        return s["plan"]["roles"][role]

    def due(self, s):
        if s["phase"] == "done" or s["active"]:
            return None
        return s["plan"]["steps"][s["phase"]]["role"]

    def decisions(self, s, turn):
        return tuple(s["plan"]["steps"][turn["step"]]["next"])

    def on_issue(self, s, d, at):
        fields(d, ("role", "request", "notes"))
        require(d["role"] == self.due(s) and not self.closed(s), "No turn is due for this role")
        fresh = self.role(s, d["role"]).get("session") == "fresh"
        return self.issue(s, d["role"], "step", d["request"], notes=d["notes"], fresh=fresh,
                          step=s["phase"])

    def members(self, s):
        """A finished flow keeps every role that still has a conversation."""
        if s["phase"] != "done":
            return {}
        return {role: {"default": self.current(s, role)} for role in s["sessions"]
                if self.role(s, role).get("session") != "fresh"}

    def advanced(self, s, turn, d):
        fields(d, ("choice",))
        require(d["choice"] in self.choices(s, turn), "This step has no such result")
        target = s["plan"]["steps"][turn["step"]]["next"][d["choice"]]
        entry = {key: turn[key] for key in ("step", "role", "choice", "report", "file")}
        return s | dict(phase=target, recent=[*s["recent"], entry][-16:])

    def reconfigure(self, s, plan):
        check(plan)
        step = s["plan"]["steps"].get(s["phase"])
        require(not step or s["phase"] in plan["steps"], "Keep the current step")
        require(not s["active"] or plan["steps"][s["phase"]] == step,
                "The current step has an unfinished turn")
        return s

    @staticmethod
    def summary(s):
        return dict(step=s["phase"], finished=s["phase"] == "done")
