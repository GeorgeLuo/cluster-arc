"""Pure transitions for one persistent coordinator and named worker turns."""

import re

from cluster_arc.plan import fields, name, observed, text
from cluster_arc.records import canonical, digest, require, sha
from cluster_arc.runtime import request

from .receipts import decision, delivery, pin, reference, warnings


def _plan(plan):
    fields(plan, ("common", "lead", "worker", "minimum_workers", "checks", "recoveries"))
    text(plan["common"], 512 << 10)
    for role in ("lead", "worker"):
        runtime = plan[role]
        fields(runtime, ("model", "effort", "instructions", "limit_mib"))
        text(runtime["model"], 256)
        if runtime["effort"] is not None:
            text(runtime["effort"], 256)
        cap = runtime["limit_mib"]
        require(cap is None or (type(cap) is int and cap > 0), "Invalid limit")
        text(runtime["instructions"], 64 << 10)
    require(type(plan["minimum_workers"]) is int and plan["minimum_workers"] > 0,
            "Invalid worker minimum")
    checks = plan["checks"]
    require(type(checks) is list and len(checks) <= 128, "Invalid checks")
    for check in checks:
        name(check)
    require(len(checks) == len(set(checks)), "Duplicate checks")
    require(type(plan["recoveries"]) is list, "Invalid recovery policy")
    for pattern in plan["recoveries"]:
        warnings(pattern)
        require(pattern, "Empty recovery rule")


def _ticket(state, role, task, prior=None):
    name(role)
    text(task, 64 << 10)
    plan = state["plan"]
    role_spec = plan["lead" if role == "lead" else "worker"]
    prefix = [role_spec["instructions"], plan["common"], *state["amendments"]]
    profile = {k: role_spec[k] for k in ("model", "effort", "limit_mib")}
    profile.update(adapter="file", prefix="\n".join(prefix), session="persistent",
                   history=0, memory_bytes=0)
    number = prior["turn"] + 1 if prior else 1
    binding = dict(role=role, profile=profile,
                   resume=prior["identity"]["session"] if prior else None,
                   suffix=dict(role=role, turn=number, task=task, segment=state["segment"]))
    key = digest([state["run"], state.get("receipt"), binding])
    packet = request(dict(id=key, assignment=binding))
    return dict(role=role, id=key, turn=number, segment=state["segment"],
                binding=binding, request=sha(canonical(packet) + b"\n"), status="issued",
                baseline=prior.get("baseline") if prior else None)


def packet(ticket):
    """Return the exact canonical request bytes for an adapter."""
    data = canonical(request(dict(id=ticket["id"], assignment=ticket["binding"]))) + b"\n"
    require(sha(data) == ticket["request"], "Request mismatch")
    return data


def _coordinator(s, data):
    lead = s["latest"]["lead"]
    require(lead["status"] == "running" and data.get("by") == lead["start"],
            "Expected current coordinator")


def _turn(s, data, status):
    role = data.get("role")
    name(role)
    t = s["latest"].get(role)
    require(t and t["id"] == data.get("id") and t["status"] == status,
            "Unknown or stale turn")
    return t


def _put(s, turn):
    return s | {"latest": {**s["latest"], turn["role"]: turn}}


def _dispatch(s, data):
    fields(data, ("by", "jobs"))
    _coordinator(s, data)
    jobs = data["jobs"]
    require(type(jobs) is list and 1 <= len(jobs) <= 64, "Invalid batch")
    added = {}
    for job in jobs:
        fields(job, ("role", "task"), ("after",))
        role = job["role"]
        name(role)
        require(role != "lead" and role not in added, "Invalid worker")
        prior = s["latest"].get(role)
        if prior:
            require(prior["status"] == "delivered" and job.get("after") == prior["result"],
                    "Follow-up requires the preceding verified return")
        else:
            require("after" not in job, "Fresh worker cannot follow another role")
        added[role] = _ticket(s, role, job["task"], prior)
    return s | dict(latest=s["latest"] | added, joined=None)


def _start(s, data):
    fields(data, ("role", "id", "claim", "launch", "identity"))
    turn = _turn(s, data, "claimed")
    require(data["claim"] == turn["claim"], "Wrong claim")
    pin(data["launch"])
    identity = data["identity"]
    observed(turn["binding"], identity)
    handle = identity["session"]
    if turn["binding"]["resume"] is None:
        require(handle not in s["used"], "Reused session")
    else:
        require(s["used"].get(handle) == turn["role"], "Wrong session owner")
    started = turn | dict(identity=identity, start=digest(data), status="running")
    return _put(s, started) | dict(used=s["used"] | {handle: turn["role"]})


def _admit(s, data):
    fields(data, ("source", "phase", "roles"))
    require(type(data["roles"]) is dict and
            canonical(decision(s, list(data["roles"]))) == canonical(data),
            "Admission evidence changed")
    for role in data["roles"]:
        original = s["latest"][role]
        s = _put(s, original | dict(status="delivered", original_status="held",
                                   admission=digest(data)))
    return s


def _workers(s):
    workers = {r: t for r, t in s["latest"].items() if r != "lead"}
    require(all(t["status"] == "delivered" for t in workers.values()), "Unsettled workers")
    return workers


def _join(s, data):
    fields(data, ("by", "results"))
    _coordinator(s, data)
    workers = _workers(s)
    require(not s["joined"] and any(t["segment"] == s["segment"] for t in workers.values()),
            "A new worker result is required for this join")
    expected = {role: t["result"] for role, t in workers.items()}
    require(data["results"] == expected, "Expected every current report")
    return s | dict(joined=digest(data))


def _finish(s, data):
    fields(data, ("by", "join", "summary", "checks"))
    _coordinator(s, data)
    require(s["joined"] and data["join"] == s["joined"] and
            len(_workers(s)) >= s["plan"]["minimum_workers"], "Missing worker join")
    text(data["summary"], 8192)
    fields(data["checks"], s["plan"]["checks"])
    for item in data["checks"].values():
        text(item, 8192)
    return s | dict(phase="finished", outcome=data, paused=True)


def _continuation(s, kind, data):
    if kind == "authorize":
        fields(data, ("halt", "authority", "amendment", "workspace"))
        require(s["phase"] == "halted" and s["latest"]["lead"]["status"] == "running"
                and not s["pending"] and data["halt"] == s["stops"][-1],
                "Expected a settled halt with a retained coordinator")
        _workers(s)
        pin(data["authority"])
        pin(data["workspace"])
        text(data["amendment"], 512 << 10)
        require(data["authority"] not in s["authorities"], "Authority already used")
        pending = data | dict(source=s["receipt"], coordinator=s["latest"]["lead"]["start"])
        return s | dict(phase="staged", pending=pending, joined=None,
                        authorities=s["authorities"] + [data["authority"]])
    pending = s["pending"]
    require(pending and data.get("workspace") == pending["workspace"], "Workspace changed")
    if kind == "present":
        fields(data, ("workspace", "authorization"))
        require(s["phase"] == "staged" and data["authorization"] == s["receipt"],
                "Already presented or stale")
        return s | dict(phase="presented")
    fields(data, ("by", "workspace", "presentation", "text"))
    _coordinator(s, data)
    require(s["phase"] == "presented" and data["presentation"] == s["receipt"]
            and data["by"] == pending["coordinator"]
            and data["text"] == sha(pending["amendment"].encode()), "Wrong acknowledgment")
    return s | dict(phase="open", pending=None, paused=False, segment=s["segment"] + 1,
                    amendments=s["amendments"] + [pending["amendment"]])


class Rules:
    """Ledger transition protocol with an explicit allowlist of controls."""

    def transition(self, state, kind, data):
        require(type(data) is dict, "Expected an event object")
        if kind == "adopt":
            require(state["phase"] == "empty", "Already adopted")
            fields(data, ("run", "plan", "task"))
            require(isinstance(data["run"], str) and re.fullmatch("[0-9a-f]{32}", data["run"]),
                    "Invalid run")
            _plan(data["plan"])
            s = state | dict(phase="open", paused=False, run=data["run"], plan=data["plan"],
                             latest={}, used={}, segment=1, stops=[], joined=None,
                             amendments=[], authorities=[], pending=None)
            return _put(s, _ticket(s, "lead", data["task"]))
        s = state
        require(s["phase"] not in ("empty", "finished"), "Closed journal")
        if kind == "halt":
            fields(data, ("reason",))
            require(s["phase"] != "halted", "Already halted")
            text(data["reason"], 64 << 10)
            return s | dict(phase="halted", stops=s["stops"] + [digest([s["receipt"], data])],
                            paused=True)
        if kind in ("authorize", "present", "acknowledge"):
            return _continuation(s, kind, data)
        if kind == "admit":
            return _admit(s, data)
        if kind == "return":
            turn = _turn(s, data, "running")
            require(turn["role"] != "lead" and s["phase"] in ("open", "halted"),
                    "Worker delivery required")
            return _put(s, delivery(turn, data))
        require(s["phase"] == "open", "No active assignment boundary")
        if kind in ("pause", "unpause"):
            require(not data and s["paused"] == (kind == "unpause"), "Invalid pause control")
            return s | dict(paused=kind == "pause")
        if kind == "progress":
            fields(data, ("id", "role", "start", "checkpoint"))
            turn = _turn(s, data, "running")
            require(data["start"] == turn["start"], "Wrong progress owner")
            reference(data["checkpoint"])
            return _put(s, turn | dict(checkpoint=data["checkpoint"]))
        require(not s["paused"], "Dispatch paused")
        if kind == "claim":
            fields(data, ("role", "id", "request"))
            turn = _turn(s, data, "issued")
            require(data["request"] == turn["request"], "Wrong request")
            return _put(s, turn | dict(status="claimed", claim=digest([s["receipt"], data])))
        if kind == "start":
            return _start(s, data)
        if kind == "dispatch":
            return _dispatch(s, data)
        if kind == "note":
            fields(data, ("by", "role", "id", "text"))
            _coordinator(s, data)
            turn = _turn(s, data, "running")
            text(data["text"], 64 << 10)
            return _put(s, turn | dict(notes=turn.get("notes", []) + [data["text"]]))
        if kind == "join":
            return _join(s, data)
        if kind == "finish":
            return _finish(s, data)
        require(False, "Unknown team action")
