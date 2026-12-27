"""Explicit, one-use transfers of a settled file request to a backup runtime.

All records must come from trusted adapters. Hashes bind bytes, they cannot
prove that a process stopped, that capacity ran out or who signed a report.
This module has no provider, launch, polling or workflow transition code.
"""
import re

from ..records import canonical, decode, digest, require


def fields(record, names):
    require(type(record) is dict and set(record) == set(names.split()),
            "Unexpected transfer fields")


def fingerprint(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _pins(record, keys):
    require(all(fingerprint(record[k]) for k in keys.split()), "Invalid transfer digest")


def _label(value):
    return type(value) is str and 0 < len(value) <= 128 and value.isprintable() and value.strip() == value


def _time(value):
    return type(value) is int and 0 <= value < 2**63


def exhaustion(limit, ended):
    """Return the exact resource name or None for an unsupported terminal event.

    Treat warnings, nonterminal samples, text diagnostics and ambiguous counters
    as insufficient. Times are integer UTC seconds. This classification alone
    never authorizes a transfer.
    """
    if type(limit) is not dict or not _time(ended) or limit.get("status") != "rejected":
        return None
    if limit.get("resource") == "five_hour" and set(limit) == {"status", "resource", "reset"}:
        if _time(limit["reset"]) and limit["reset"] > ended:
            return "five_hour"
    if limit.get("resource") == "credits" and set(limit) == {"status", "resource", "remaining"}:
        if type(limit["remaining"]) is int and limit["remaining"] == 0:
            return "credits"
    return None


def _profile(profile):
    fields(profile, "adapter model effort seat")
    require(all(_label(profile[k]) for k in ("adapter", "model", "effort")),
            "Invalid runtime profile")
    _pins(profile, "seat")


def key(action, role):
    """One logical slot per action and role, including in a grouped action."""
    require(fingerprint(action) and _label(role), "Invalid transfer identity")
    return digest(["capacity", 1, action, role])


def offer(attempt, proof, backup):
    """Freeze a transfer against a verified stop and an independently chosen profile.

    The caller supplies the primary assignment, request, capability boundary,
    preimage and last settled checkpoint commitments. A different checkpoint is
    allowed for preserved partial work. The host validates the underlying files.
    """
    fields(attempt, "action role assignment request scope initial checkpoint runtime instance seal")
    slot = key(attempt["action"], attempt["role"])
    _pins(attempt, "assignment request scope initial checkpoint instance seal")
    runtime = attempt["runtime"]
    _profile(runtime)
    _profile(backup)
    require(backup["seat"] != runtime["seat"] and backup["adapter"] != runtime["adapter"],
            "Independent backup required")
    fields(proof, "attempt evidence ended expires exit verified settled success limit")
    _pins(proof, "attempt evidence")
    require(proof["attempt"] == digest(attempt) and proof["verified"] is True
            and proof["settled"] is True and proof["success"] is False
            and type(proof["exit"]) is int and 1 <= proof["exit"] <= 255,
            "The original attempt has no verified unsuccessful stop")
    reason = exhaustion(proof["limit"], proof["ended"])
    require(reason is not None and _time(proof["expires"]) and proof["expires"] > proof["ended"],
            "Missing or ambiguous exhaustion evidence")
    if reason == "five_hour":
        require(proof["expires"] <= proof["limit"]["reset"], "Evidence outlives its reset")
    return decode(canonical(dict(slot=slot, attempt=attempt, proof=proof, backup=backup)))


def checked(ticket, at=None):
    fields(ticket, "slot attempt proof backup")
    result = offer(ticket["attempt"], ticket["proof"], ticket["backup"])
    require(result["slot"] == ticket["slot"], "Wrong assignment slot")
    proof = result["proof"]
    if at is not None:
        require(_time(at) and proof["ended"] <= at < proof["expires"],
                "Exhaustion evidence is outside its validity interval")
    return result


def claim(ticket, checkpoint, at):
    """Construct a claim. Only a successful Store.take grants a new delivery."""
    ticket = checked(ticket, at)
    require(_time(at) and checkpoint == ticket["attempt"]["checkpoint"],
            "Missing timestamp or changed working copy")
    return dict(ticket=digest(ticket), checkpoint=checkpoint, at=at)


def verify(ticket, taken, result):
    """Check the trusted completion against the actual backup and original scope."""
    fields(taken, "ticket at checkpoint")
    require(taken == claim(ticket, taken["checkpoint"], taken["at"]), "Stale claim")
    fields(result, "claim runtime instance scope before after seal verified settled success exit")
    _pins(result, "claim instance scope before after seal")
    _profile(result["runtime"])
    original = ticket["attempt"]
    require(result["claim"] == digest(taken) and result["runtime"] == ticket["backup"]
            and result["instance"] != original["instance"] and result["seal"] != original["seal"]
            and result["scope"] == original["scope"] and result["before"] == original["checkpoint"]
            and result["verified"] is True and result["settled"] is True
            and result["success"] is True and type(result["exit"]) is int and result["exit"] == 0,
            "Unverified backup result")
    return digest(result)
