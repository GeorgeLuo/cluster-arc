"""Control admission and receipts for adapters with a live input channel.

A transport must persist its claim *inside* the job change lock, before any
bytes can leave. Provider acceptance, delivery and a terminal result need
independent evidence. A command's scheduling markers alone prove none of them.
"""
from .checks import name, pin
from .records import require, sha


def action(state, turn, row):
    """Check an inbox row under the job change lock. Ignore a withdrawn note."""
    current = state["active"].get(turn.role)
    require(current and current["id"] == turn.id and current["status"] == "running",
            "Stale control attempt")
    key = row["id"]
    if row.get("interrupt"):
        stop = state["interrupts"].get(key)
        require(stop and stop["id"] == turn.id and current.get("interrupted")
                and not row.get("force"), "Unbound cooperative interrupt")
        return "interrupt"
    note = state["notes"].get(key)
    require(note and note["role"] == turn.role and note["turn"] == current["logical"]
            and note["text"] == sha(row["text"].encode()), "Unbound steering")
    return None if note["closed"] else "steer"


def withdraw(job, key, reason, unclaimed):
    """Clear under the same lock as action(). For guarded, turn-only input.

    The adapter must positively verify exclusive control of the sender and the
    absence of *all* send claims. An exception, unknown or partial write blocks it.
    """
    with job.change() as (journal, state):
        note = state["notes"].get(key)
        require(note and note["by"] == "operator" and not note["closed"],
                "No open operator note with this ID")
        current = state["active"].get(note["role"])
        if current:
            require(state["paused"] and current["status"] == "running" and not note["read"]
                    and note["only"] and not note["carried"] and note["turn"] == current["logical"],
                    "A busy or carried control cannot be withdrawn")
            require(unclaimed(state, job.view(state, current), key) is True,
                    "Delivery possible. Do not withdraw")
        return job.record(journal, state, "clear", note=key, evidence=job._vouched(reason))


def command_step(chain, index, marker, *, timestamp, primary, cancelled):
    """Verify one command's ordering. The caller authenticates its command ID.

    Extra commands may complete before the turn ends. The primary must be idle.
    Cancellation needs independent stop or capacity evidence for that attempt.
    """
    n = len(chain)
    require(n < 3 and marker["state"] in (("queued",), ("started",), ("completed", "cancelled"))[n],
            "bad_command_state")
    if primary and n == 2:
        require(marker.get("idle", True) is True, "incomplete_lifecycle")
    if marker["state"] == "cancelled":
        require(primary and marker.get("idle") is True and cancelled, "unverified_cancellation")
    when = timestamp(marker)
    if n:
        previous, row = chain[-1]
        require(previous < index and timestamp(row) <= when, "command_order")
    return when


def incident(state, role, phase, code, *, adapter, roles, phases, codes):
    """A deterministic reference for local incident handoff. No free text or authority."""
    require(role in roles and phase in phases and code in codes, "Unknown incident")
    active = state["active"].get(role, {})
    return dict(format=1, seq=state["seq"], receipt=pin(state["receipt"]),
                release=pin(state["release"]), adapter=name(adapter), round=state.get("round"),
                role=name(role), turn=active.get("number"), attempt=active.get("attempt"),
                phase=name(phase), code=name(code))
