"""Verify the attempt behind a wait and shorten it only on new provider evidence."""
from datetime import datetime

from .adapters import Limited, original_request
from .checks import count, fields, pin
from .journal import Journal
from .records import digest, require, sha

FRESH = 120


def inspect_limit(job, state, turn):
    """Reconstruct the admitted attempt, including its *incoming* position."""
    require(turn["status"] in ("held", "limited") and not turn.get("interrupted")
            and not state.get("fault"), "This is not a recoverable capacity boundary")
    held = turn["status"] == "held"
    evidence = job.objects.load(turn["held" if held else "shown"])
    require(evidence["attempt"] == turn["id"] and evidence["files"] == job._files(turn["id"]),
            "The files for this attempt changed")
    current = job.view(state, turn)
    previous = current if held else original_request(current)
    result = job.adapter.inspect(previous)
    require(isinstance(result, Limited), "No verified capacity limit")
    if not held:
        require(matches(job, result, current, turn["shown"]), "Changed limit or continuation")
    return previous, result


def matches(job, result, current, basis):
    """Bind reconstructed evidence to the actual limit, even after its release."""
    evidence = job.objects.load(basis)
    if not isinstance(result, Limited) or not result.proof:
        return False
    with Journal(job.path, job.rules) as journal:
        data = next((row["data"] for row, _ in journal.events() if row["kind"] == "limit"
                     and row["data"]["id"] == evidence["attempt"]), None)
    if not data or data["evidence"] != basis or data["role"] != current.role:
        return False
    proof = evidence.get("proof")
    result = job.adapter.recorded_limit(result, proof)
    expected = (current.session, current.position) if data["session"] else (None, None)
    return ((result.session, result.position) == expected
            and (result.session and sha(result.session.encode())) == data["session"]
            and (None if result.position is None else digest(result.position)) == data["position"]
            and (result.detected, result.started, result.reset) == (data["detected"], data["started"], data["reset"])
            and list(result.heard) == data.get("heard", [])
            and digest(result.proof) == digest(proof))


def fresh(checked, now, detected):
    require(count(detected) < count(checked) <= count(now) <= checked + FRESH,
            "The provider observation is stale or predates the limit")
    return checked


def advance(state, turn, observation, at):
    """Validate the portable part of a release decision during journal replay."""
    fields(observation, ("receipt", "release", "attempt", "checked", "available", "proof"))
    require(not state.get("fault") and not turn.get("interrupted") and turn["ran"]
            and observation["available"] is True and pin(observation["proof"])
            and (observation["receipt"], observation["release"], observation["attempt"])
            == (state["receipt"], state["release"], turn["id"]),
            "Unbound provider status")
    checked = fresh(observation["checked"], int(datetime.fromisoformat(at).timestamp()),
                    max(turn["limit_detected"], int(datetime.fromisoformat(turn["started"]).timestamp())))
    require(checked < turn["until"], "The reset already came due")
    return checked


def recheck(job, role, probe):
    """Perform one non-inference status observation. Never launch the next attempt."""
    job.check_release()
    s = job.state()
    require(job.expect == s["receipt"], "Check status first and give the current receipt")
    turn = s["active"].get(role)
    require(turn and turn["status"] == "limited" and turn["ran"] and turn["until"] > int(job.clock()),
            "No provider wait to shorten")
    prior, limit = inspect_limit(job, s, turn)
    reading = probe(prior, s["receipt"])
    if reading is None:
        return dict(state="unknown", receipt=s["receipt"])
    fields(reading, ("available", "checked", "proof"))
    require(type(reading["available"]) is bool, "Unknown provider status")
    pin(reading["proof"])
    checked = fresh(reading["checked"], int(job.clock()), limit.detected)
    record = dict(reading, receipt=s["receipt"], release=s["release"], attempt=turn["id"])
    with job.change() as (journal, current):
        require(current["receipt"] == s["receipt"] and inspect_limit(job, current, turn) == (prior, limit),
                "The attempt changed during the observation")
        if reading["available"] and checked < turn["until"]:
            current = job.record(journal, current, "capacity_ready", role=role, id=turn["id"],
                                 basis=turn["shown"], observation=record)
    return dict(state="available" if reading["available"] else "exhausted", checked=checked,
                receipt=current["receipt"], until=current["active"][role]["until"])
