"""A configurable graph for local and file-based work. All hooks are pure."""
import re

from .context import check_delivery
from .journal import Workflow
from .records import canonical, digest, require
from .usage import normalize


def example():
    """Two roles and three steps. All work stays on this machine."""
    defaults = dict(adapter="local", model=None, effort=None, session="persistent",
                    history=2, memory_bytes=2048, limit_mib=None)
    return {
        "revision": "sample",
        "start": "outline",
        "steps": {
            "outline": {"task": "Count the words in a tiny example.", "routes": {"ok": "edit"}},
            "edit": {"task": "Read the handoff and count these words.", "routes": {"ok": "finish"}},
            "finish": {"task": "Count these last words.", "routes": {"ok": "done"}},
        },
        "staff": {
            "roles": {"outline": "author", "edit": "editor", "finish": "author"},
            "profiles": {
                "author": dict(defaults, prefix="Return concise counts for this task."),
                "editor": dict(defaults, prefix="Check the previous summary.", session="fresh"),
            },
        },
    }


def fields(value, required, optional=()):
    require(isinstance(value, dict) and set(required) <= value.keys()
            and value.keys() <= set(required) | set(optional), "Unexpected or missing fields")


def text(value, bound):
    require(isinstance(value, str) and value.strip() and len(value.encode()) <= bound,
            "Empty or oversized text")


def name(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value),
            "Invalid identifier")


def validate_staff(staff, steps):
    fields(staff, ("roles", "profiles"))
    roles, profiles = staff["roles"], staff["profiles"]
    require(isinstance(roles, dict) and roles.keys() == steps.keys()
            and isinstance(profiles, dict), "Assign one profile per step")
    for role in roles.values():
        name(role)
    require(set(roles.values()) == profiles.keys(), "Profile mismatch")
    for profile in profiles.values():
        fields(profile, ("prefix", "adapter", "model", "effort", "session",
                         "history", "memory_bytes", "limit_mib"))
        text(profile["prefix"], 64 << 10)
        require(profile["adapter"] in ("file", "local")
                and profile["session"] in ("fresh", "persistent"), "Unknown runtime")
        for key in ("model", "effort"):
            if profile[key] is not None:
                text(profile[key], 256)
        cap = profile["limit_mib"]
        require(cap is None or (type(cap) is int and cap > 0), "Invalid memory cap")
        if profile["adapter"] == "local":
            require(cap is None and profile["model"] is None and profile["effort"] is None,
                    "The offline counter supports no runtime tuning")
        for key, maximum in (("history", 16), ("memory_bytes", 64 << 10)):
            require(type(profile[key]) is int and 0 <= profile[key] <= maximum,
                    "Invalid memory budget")
    # Local actors always return ok. Reject automatic cycles even after a swap.
    for phase in steps:
        visited = set()
        while phase != "done":
            if profiles[roles[phase]]["adapter"] != "local":
                break
            require(phase not in visited, "Unbounded offline loop")
            visited.add(phase)
            routes = steps[phase]["routes"]
            require("ok" in routes, "Local actor needs an ok route")
            phase = routes["ok"]


def validate_plan(plan):
    fields(plan, ("revision", "start", "steps", "staff"))
    steps = plan["steps"]
    text(plan["revision"], 128)
    name(plan["start"])
    require(isinstance(steps, dict) and plan["start"] in steps
            and not ({"empty", "done"} & steps.keys()), "Invalid steps")
    for phase, step in steps.items():
        name(phase)
        fields(step, ("task", "routes"))
        text(step["task"], 64 << 10)
        routes = step["routes"]
        require(isinstance(routes, dict) and routes, "Missing result routes")
        for label, target in routes.items():
            name(label)
            name(target)
            require(target in steps or target == "done", "Unknown target")
    validate_staff(plan["staff"], steps)


def assignment(state, steps):
    staff = state["staff"]
    phase = state["phase"]
    role = staff["roles"][phase]
    profile = staff["profiles"][role]
    prior = state["sessions"].get(role)
    resume = None
    if profile["session"] == "persistent" and prior and prior["profile"] == digest(profile):
        resume = prior["session"]
    history = []
    for item in reversed(state["recent"]):
        candidate = [item, *history]
        if len(candidate) > profile["history"] or len(canonical(candidate)) > profile["memory_bytes"]:
            break
        history = candidate
    suffix = dict(task=steps[phase]["task"], history=history,
                  revision=state["rev"], phase=phase, step=state["step"])
    return dict(role=role, profile=profile, resume=resume, suffix=suffix)


def observed(binding, identity):
    """Validate a trusted receipt against the immutable requested runtime."""
    fields(identity, ("role", "model", "effort", "session", "limit_mib"))
    profile = binding["profile"]
    require(identity["role"] == binding["role"] and all(
        identity[k] == profile[k] and type(identity[k]) is type(profile[k])
        for k in ("model", "effort", "limit_mib")
    ), "Unexpected runtime")
    session = identity["session"]
    text(session, 256)
    require(session == session.strip(), "Invalid session")
    require(binding["resume"] is None or session == binding["resume"], "Session changed")


def completion(state, response, receipt):
    """Reduce a complete private return to a bounded journal entry."""
    intent = state["intent"]
    binding = intent["assignment"]
    fields(response, ("id", "assignment", "identity", "outcome", "summary", "artifacts"),
           ("log", "usage", "context_resolution"))
    require(response["id"] == intent["id"] and response["assignment"] == digest(binding),
            "Return belongs to another assignment")
    identity = response["identity"]
    observed(binding, identity)
    session = identity["session"]
    if binding["resume"] is None:
        require(session not in state["seen"], "Unexpected reuse of an old session")
    name(response["outcome"])
    text(response["summary"], 2048)
    refs = response["artifacts"]
    require(isinstance(refs, list) and len(refs) <= 16, "Invalid references")
    for ref in refs:
        text(ref, 512)
    report = response.get("usage")
    prior = state["sessions"].get(binding["role"]) if binding["resume"] else None
    usage = normalize(report, prior and prior["baseline"])
    baseline = None
    if report and report["scope"] == "cumulative":
        require(report["session"] == session, "Counter session changed")
        baseline = report
    return {
        "id": intent["id"], "receipt": receipt, "identity": identity,
        "profile": digest(binding["profile"]), "usage": usage, "baseline": baseline,
        "handoff": {"phase": state["phase"], "role": binding["role"],
                    "summary": response["summary"], "artifacts": refs, "id": intent["id"]},
    }


def workflow(plan):
    validate_plan(plan)
    steps = plan["steps"]
    edges = {("empty", "adopt"): plan["start"]}
    for phase, step in steps.items():
        edges[phase, "configure"] = phase
        for outcome, target in step["routes"].items():
            edges[phase, "result/" + outcome] = target

    def validate(state, kind, data):
        if kind == "adopt":
            fields(data, ("rev", "plan", "run"))
            require(data["rev"] == plan["revision"] and data["plan"] == digest(plan)
                    and isinstance(data["run"], str) and re.fullmatch("[a-f0-9]{32}", data["run"]),
                    "Plan changed or invalid run identity")
        elif kind == "configure":
            require(state["paused"], "Pause before changing profiles")
            validate_staff(data, steps)
        else:
            require(data["id"] == state["intent"]["id"], "Unexpected result")

    def apply(state, kind, data):
        if kind == "adopt":
            state.update(run=data["run"], staff=plan["staff"], recent=[], sessions={}, seen={})
        elif kind == "configure":
            state["staff"] = data
        else:
            identity = data["identity"]
            role = identity["role"]
            session = identity["session"]
            prior = dict(profile=data["profile"], session=session, baseline=data["baseline"])
            state["sessions"] = {**state["sessions"], role: prior}
            state["seen"] = {**state["seen"], session: role}
            state["recent"] = [*state["recent"][-15:], data["handoff"]]

    def check_intent(state, data):
        expected = assignment(state, steps)
        binding = data.get("assignment")
        require(isinstance(binding, dict) and isinstance(binding.get("suffix"), dict),
                "Missing assignment")
        if "context" in binding["suffix"]:
            delivery = binding["suffix"]["context"]
            check_delivery(expected["role"], data["id"], delivery)
            expected["suffix"]["context"] = delivery
        require(binding == expected, "Assignment changed")

    return Workflow(edges, manual=frozenset({"adopt", "configure"}),
                    validate=validate, apply=apply, check_intent=check_intent)
