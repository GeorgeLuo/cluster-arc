"""Explain which frozen activations carried a message without repeating its text."""
from datetime import datetime

from .records import require


def timing(state, context, roles, target):
    """Capture the existing receipt before adding a note under the same lock."""
    intent = state["intent"]
    outcome = "queued"
    if intent and target in roles(intent):
        bound = context.prepared(target, intent["id"])
        outcome = "deferred" if bound else "unknown"
    return dict(seq=state["seq"], receipt=state["receipt"], state=outcome)


def _attempts(ledger):
    current = None
    for event, _ in ledger.events():
        kind = event["kind"]
        if kind == "intent":
            current = event
        elif current and kind not in ("pause", "resume"):
            yield current, event
            current = None
    if current:
        yield current, None


def _between(created, when, end):
    # Equal timestamps and unknown clocks cannot establish strict ordering.
    try:
        start, added, finish = map(datetime.fromisoformat, (when, created, end))
        return start < added < finish
    except (ValueError, TypeError):
        return False


def trace(ledger, context, roles, verify, *, target=None, history=False):
    """Run under the coordinator's transition lock.

    roles(intent) returns recipients. verify(intent, delivery, event) attests a
    matching committed return. Neither a prepared prompt nor a verified return
    implies that a recipient has acted on the message.
    """
    state = ledger.replay()
    all_items = context.items(target, history=True)
    receipts = {event["seq"]: receipt for event, receipt in ledger.events()}
    rows = {}
    texts = {}
    for item in all_items:
        close = item["resolution"]
        when = item.get("timing")
        if when is not None:
            require(isinstance(when, dict) and set(when) == {"seq", "receipt", "state"}
                    and type(when["seq"]) is int and when["seq"] in receipts
                    and receipts[when["seq"]] == when["receipt"]
                    and when["state"] in ("queued", "deferred", "unknown"),
                    "Message timing refers to another journal")
        rows[item["id"]] = dict(id=item["id"], target=item["target"], created=item["created"],
                                timing=when,
                                closed_by=close["source"] if close else None,
                                state="closed" if close else "queued", activations=[], deferred=[])
        texts[item["id"]] = item["text"]
    for opened, result in _attempts(ledger):
        intent = opened["data"]
        for role in roles(intent):
            if target is not None and target != role:
                continue
            record = context.prepared(role, intent["id"])
            if not record:
                if not result:
                    for row in rows.values():
                        if row["target"] == role and not row["closed_by"]:
                            row["state"] = "unknown"
                continue
            carried = {i["id"]:i["text"] for i in record["context"]["items"]}
            for key, text in carried.items():
                require(key in rows and rows[key]["target"] == role and texts[key] == text,
                        "Frozen context does not match its original item")
            returned = bool(carried and result and result["kind"] != "retry"
                            and verify(intent, record, result))
            for row in rows.values():
                if row["target"] != role:
                    continue
                if row["id"] in carried:
                    row["activations"].append(dict(
                        intent=opened["seq"], at=opened["utc"],
                        completed=result["seq"] if result else None,
                        outcome=result["kind"] if result else None, verified_return=returned))
                    if not result and not row["closed_by"]:
                        row["state"] = "prepared"
                elif result:
                    added = row["timing"]
                    if added:
                        late = (opened["seq"] <= added["seq"] < result["seq"]
                                and added["state"] == "deferred")
                    else:
                        late = _between(row["created"], opened["utc"], result["utc"])
                    if late:
                        row["deferred"].append(opened["seq"])
                elif not row["closed_by"]:
                    row["state"] = "deferred"
                    row["deferred"].append(opened["seq"])
    return dict(seq=state["seq"], receipt=state["receipt"], paused=state["paused"],
                pending=bool(state["intent"]),
                items=[row for row in rows.values() if history or not row["closed_by"]])
