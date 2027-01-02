"""Pure team scheduling decisions, also used by restricted team adapters."""
from datetime import datetime


def workers(s):
    """Include declared seats even before their first conversation."""
    plan = s["plan"]
    return sorted((s["turns"].keys() | s["sessions"].keys() | set(plan.get("independent", ()))
                   | plan.get("worker_profiles", {}).keys() | plan.get("worker_efforts", {}).keys())
                  - {"lead", "arbiter"})


def available(s, lead, seats):
    """A concurrent return belongs to the *next* lead. Don't race its unread report."""
    return sorted(set(seats) - set(lead.get("busy", ())) - s["active"].keys() - set(s["unread"]))


def last_return(s, role, *, before=None):
    """The last completed report survives reassignment to the same worker."""
    item = s["latest"].get(role)
    if (item and item.get("round") == s["round"] and item.get("choice") == "return"
            and (before is None or item["ended"] < before)):
        return item
    return None


def opportunity(s, seats):
    """Offer one follow-up after starting independent work with another seat free.

    No repeated turn on wait, retry or quota changes. A return or an operator steer
    is a separate reason to wake the lead.
    """
    active, lead = s["active"], s["latest"].get("lead")
    return bool(active and not s["fault"] and not s["paused"] and active.keys() <= set(seats)
                and lead and lead.get("choice") == "assign" and not lead["busy"]
                and available(s, lead, seats)
                and all(a["status"] in ("running", "limited") and not a.get("interrupted")
                        and lead["ended"] == a["opened"] for a in active.values()))


def deadline(s, seconds, seats, *, eligible=None):
    """A lead check is due only during real work. It never times out a worker."""
    lead = s["latest"].get("lead")
    if (not seconds or s["fault"] or s["paused"] or not s["active"]
            or not s["active"].keys() <= set(seats) or not lead
            or lead.get("choice") not in ("assign", "wait")):
        return None
    live = [datetime.fromisoformat(t["started"]).timestamp() for t in s["active"].values()
            if t["status"] == "running" and not t.get("interrupted")
            and (eligible is None or eligible(t))]
    if live:
        return seconds + max(min(live), datetime.fromisoformat(lead["settled"]).timestamp())
    return None
