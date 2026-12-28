"""Validate a delivery separately from the team's judgment about its contents."""

import re

from cluster_arc.plan import fields, name, observed, text
from cluster_arc.records import canonical, digest, require, sha
from cluster_arc.usage import normalize


def pin(value):
    require(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)
            and value != "0" * 64, "Invalid evidence digest")


def reference(ref):
    fields(ref, ("location", "bytes", "sha256"))
    location = ref["location"]
    text(location, 512)
    require(location.strip() == location and location.isprintable(), "Invalid locator")
    require(type(ref["bytes"]) is int and ref["bytes"] >= 0, "Invalid length")
    pin(ref["sha256"])


def warnings(values):
    require(type(values) is list and len(values) <= 64, "Invalid warning sequence")
    for value in values:
        pin(value)


def delivery(ticket, record):
    """Check a settled, trusted adapter receipt including the exact returned text."""
    fields(record, ("role", "id", "request", "claim", "start", "identity",
                    "settled", "verified", "exit", "outcome", "report", "output",
                    "transcript", "diagnostics", "warnings", "artifacts", "usage"),
           ("usage_note",))
    require(all(record[k] == ticket[k] for k in ("role", "id", "request", "claim", "start")),
            "Delivery belongs to another launch")
    observed(ticket["binding"], record["identity"])
    require(canonical(record["identity"]) == canonical(ticket["identity"]), "Runtime changed")
    require(record["verified"] is True and record["settled"] is True
            and type(record["exit"]) is int, "Unconfirmed settlement")
    require(record["outcome"] in ("completed", "failed"), "Unknown transport outcome")
    body = record["report"]
    require(type(body) is str and len(body.encode()) <= 4 << 20
            and record["output"] == sha(body.encode()), "Output mismatch")
    reference(record["transcript"])
    reference(record["diagnostics"])
    require(record["transcript"]["bytes"] > 0, "Missing transcript")
    files = record["artifacts"]
    require(isinstance(files, list) and len(files) <= 64, "Invalid artifacts")
    for ref in files:
        reference(ref)
    paths = [ref["location"] for ref in files + [record["transcript"], record["diagnostics"]]]
    require(len(paths) == len(set(paths)), "Ambiguous evidence")
    warnings(record["warnings"])
    usage = record["usage"]
    if usage is None:
        text(record.get("usage_note"), 512)
    else:
        require("usage_note" not in record, "Ambiguous usage")
    interval = normalize(usage, ticket.get("baseline"))
    baseline = None
    if usage and usage["scope"] == "cumulative":
        require(usage["session"] == ticket["identity"]["session"], "Wrong counter session")
        baseline = usage
    if record["exit"] != 0 or record["outcome"] == "failed":
        status = "failed"
    else:
        require(body.strip(), "Missing final report")
        status = "held" if record["warnings"] else "delivered"
    return ticket | dict(status=status, result=digest(record), delivery=record, usage=interval,
                         baseline=baseline)


def _expected_proof(ticket, allowed):
    """Expected projection of independent evidence, in strict transport order.

    Compare this with a trusted reader's observations. Never supply this
    reconstruction as evidence. The application owns the original captures.
    """
    require(ticket["status"] == "held", "Expected a held delivery")
    record = ticket["delivery"]
    require(record["warnings"] and record["warnings"] in allowed, "Unrecognized warnings")
    require(record["outcome"] == "completed" and record["exit"] == 0, "Failed transport")
    return [
        {"event": "started", **{key: record[key] for key in (
            "id", "role", "identity", "request", "claim", "start")}},
        *[{"event": "warning", "sha256": value} for value in record["warnings"]],
        {"event": "final", "sha256": record["output"]},
        {"event": "completed", **{key: record[key] for key in (
            "verified", "settled", "exit", "transcript", "diagnostics", "artifacts", "usage")}},
    ]


def decision(state, roles):
    """Pin the entire cohort and source cut before updating any effective status."""
    require(state["phase"] in ("open", "halted") and type(roles) is list and roles,
            "Invalid admission boundary")
    for role in roles:
        name(role)
        require(role != "lead" and role in state["latest"], "Unknown worker")
    require(len(roles) == len(set(roles)), "Duplicate worker")
    entries = {}
    for role in sorted(roles):
        ticket = state["latest"][role]
        proof = _expected_proof(ticket, state["plan"]["recoveries"])
        entries[role] = dict(id=ticket["id"], result=ticket["result"], evidence=digest(proof))
    return dict(source=state["receipt"], phase=state["phase"], roles=entries)
