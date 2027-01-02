"""Read-only answers about a job. None of them print private text or native handles."""
from copy import deepcopy
from datetime import datetime, timezone

from . import reports
from .journal import Journal
from .records import Hold, busy, digest, hashfile, require, scan
from .turns import late_notes, open_notes


def _clock(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def _replacement(profile, history):
    """A new agent, and what it gets to read about its seat."""
    return dict(profile=profile, history=history and {
        key: history[key] for key in ("source", "partial", "include_inputs", "sha256")})


def _reason(job, turn):
    error = job.objects.load(turn["held"]).get("error") or {}
    where = error.get("where") or [["", "", ""]]
    return error.get("message") or "{} at {}:{}".format(error.get("type"), where[-1][0], where[-1][2])


def waiting(job, s, driven):
    """Return (state, what it waits for). This is what an operator wants to know first."""
    rules, turns = job.rules, s["active"].values()
    lines, found = [], set()
    for turn in turns:
        about, status = f"{turn['role']} turn {turn['number']}", turn["status"]
        if turn.get("key"):
            about = f"{turn['role']}, question {turn['key']}"
        found.add(status)
        if status == "running":
            lines.append(f"{about}, running since {turn['started']}"
                         + ("" if driven else ", but nobody drives it. Use start or run"))
        elif status == "held":
            lines.append(f"{about} is held: {_reason(job, turn)}. Use settle, retry or drop")
        elif status == "limited":
            lines.append(f"{about}, usage limit until {_clock(turn['until'])}")
    if s["paused"]:
        lines.append("an operator. Use resume")
    finished = rules.summary(s)["finished"]
    ready = rules.due(s) or "issued" in found
    spent = rules.closed(s | dict(paused=False), dict(kind="")) == "spent"
    if "held" in found:
        state = "held"
    elif "running" in found:
        state = "running"
    elif s["paused"]:
        state = "paused"
    elif ready and spent:
        state = "spent"
        lines.append("a higher max_turns. Pause, then use configure")
    elif ready:
        state = "ready"
        lines.append("the next turn to start" if driven else "a driver. Use start or run")
    elif "limited" in found:
        state = "limited"
        if not driven:
            lines.append("a driver. Use start or run")
    elif finished:
        state = "finished"
    elif job.kind == "team":
        state = "operator"
        lines.append("your decision: " + " or ".join(rules.verdicts(s)))
    else:
        state = "idle"
    return state, lines


def build(job, state=None):
    """Compare common code independently of the job-specific adapter and release."""
    from . import __version__
    from .adapters import package_release
    release = (state or job.state())["release"]
    modules = package_release()
    saved = job.objects.root / release
    package = job.objects.load(release)[0] if saved.exists() else None
    return dict(version=__version__, runtime=digest(modules) if modules else None,
                pinned=digest(package) if package else None,
                matched=bool(modules and package and modules == package))


def status(job):
    s = job.state()
    driven = busy(job.root / "driver.lock")
    state, lines = waiting(job, s, driven)

    def brief(turn):
        about = {key: turn[key] for key in ("status", "kind", "number", "attempt", "choice")
                 if turn.get(key) is not None}
        if turn.get("choice") == "return":
            about["report_visibility"] = reports.read(job, turn).visibility
        return about | dict(profile=turn["profile"])

    view = dict(job=job.root.name, kind=job.kind, state=state, waiting_for=lines,
                **job.rules.summary(s), paused=s["paused"], driver=driven,
                build=build(job, s), active={role: brief(turn) for role, turn in s["active"].items()},
                last={role: brief(turn) for role, turn in s["latest"].items()},
                seq=s["seq"], receipt=s["receipt"], release=s["release"], work=s["work"])
    members = job.rules.members(s)
    if members:
        view["members"] = {role: sorted(profiles) for role, profiles in members.items()}
    if s["asks"]:
        view["questions"] = dict(
            answered=sum(item["status"] == "answered" for item in s["asks"].values()),
            waiting={key: item["role"] for key, item in s["asks"].items()
                     if item["status"] in ("queued", "open")})
    notes = {role: [key for key in open_notes(s, role) if _note(job, s, key)[0] != "expired"]
             for role in {n["role"] for n in s["notes"].values()}}
    view["open_notes"] = {role: keys for role, keys in sorted(notes.items()) if keys}
    if s.get("approval"):
        view["approval"] = {key: s["approval"][key] for key in ("by", "round", "seq")}
    if s.get("origin"):
        view["origin"] = s["origin"]["name"]
    if s["carried"]:
        view["carried"] = {role: "{job}:{role}".format(**source) for role, source in s["carried"].items()}
    if s.get("replacements"):
        view["replacements"] = {r: _replacement(job.rules.role(s, r)["profile"], log)
                                for r, log in s["replacements"].items()}
    if job.kind == "team":
        from .scheduling import workers
        view["resolved_workers"] = {r: job.rules.resolved_profile(s, r) for r in workers(s)}
        check = job.rules.check_at(s)
        if check is not None:
            view["lead_check_at"] = _clock(check)
        view["worker_efforts"] = dict(s["plan"].get("worker_efforts", {}))
        if s["plan"].get("worker_profiles"):
            view["worker_profiles"] = s["plan"]["worker_profiles"]
    return view


def overview(folder, opened):
    """One row for every job directly under a directory."""
    for path in sorted(folder.iterdir()):
        if (path / "journal.sqlite").exists():
            try:
                view = status(opened(path))
                yield {key: view[key] for key in ("job", "kind", "state", "waiting_for")}
            except Hold as exc:
                yield dict(job=path.name, state="unreadable", waiting_for=[str(exc)])


def rest(job, sleep):
    """Wait until the job is finished or needs somebody. Return its status."""
    alone = 0
    while (view := status(job))["state"] in ("ready", "running", "limited"):
        alone = 0 if view["driver"] else alone + 1
        require(alone < 3, "Nobody drives this job. Use start or run")
        sleep(job.poll)
    return view


def _rows(job):
    """Yield (event, receipt, the turn it is about, state before it, state after it)."""
    before = None
    with Journal(job.path, job.rules) as journal:
        for row, receipt, s in journal.walk():
            role = row["data"].get("role")
            turn = role and ((before or s)["active"].get(role) or s["active"].get(role))
            if row["kind"] == "ask" and turn and turn.get("key") != row["data"]["key"]:
                turn = None     # The member still works on another question.
            yield row, receipt, turn, before or s, s
            before = s


def log(job, last=None, *, role=None, turn=None, question=None):
    """List the events of a job, one short row each. The filters narrow it down to one turn."""
    rows = []
    for row, receipt, about, _, _ in _rows(job):
        data = row["data"]
        shown = {key: data[key] for key in ("role", "choice", "until", "key", "note", "notes", "heard", "proven",
                                            "backup", "unreadable", "stopped") if data.get(key)}
        if about:
            shown |= dict(turn=about["number"], attempt=about["attempt"])
        if data.get("tasks"):
            shown["workers"] = sorted(data["tasks"])
        if data.get("told"):
            shown["told"] = sorted(data["told"])
        if row["kind"] == "configure" and "effort" in data:
            shown["effort"] = data["effort"]
        if row["kind"] == "swap":
            shown.update(_replacement(data["profile"], data["history"]))
        if row["kind"] == "note" and data.get("wake"):
            shown.update(steer=True)
        if role in (None, data.get("role")) and turn in (None, shown.get("turn")) and question in (
                None, data.get("key") if row["kind"] == "ask" else about and about.get("key")):
            rows.append(dict(seq=row["seq"], at=row["utc"], event=row["kind"], **shown, receipt=receipt))
    return rows if last is None else rows[-last:] if last else []


def _note(job, s, key):
    """Return (state, explanation) of a note or a steer.

    It is waiting until an attempt with it has started, then sent, and read once the
    conversation has answered. Only that answer shows that it arrived. A note that is
    closed was never read.
    """
    note = s["notes"][key]
    turn, kept = s["active"].get(note["role"]), s["sessions"].get(note["role"])
    if note["read"] and note["only"]:
        return "read", f"in turn {note['number']}, which it was for"
    if note["closed"]:
        by = "by " + note["closed"]["by"]
        return ("read", f"and closed {by} since") if note["read"] else ("closed", by)
    if (turn["session"] if turn else kept and kept["id"]) in note["read"]:
        return "read", "by the conversation that this role has now"
    if turn and turn["logical"] in note["carried"]:
        if turn["status"] == "held" and "started" not in turn:
            return "waiting", "the turn was held before the request went out"
        if turn["status"] in ("running", "held"):
            return "sent", "in the current turn, which has not answered yet"
        return "waiting", "in the request that goes out next"
    if turn and key in late_notes(s, turn):
        if turn["status"] in ("issued", "limited"):
            return "waiting", "it goes out with the next request of the current turn"
        return "waiting", ("its turn is held, settle or drop it" if turn["status"] == "held"
                           else "it is read before the current turn counts")
    if note["only"]:
        return "expired", "its turn ended first"
    if not note.get("wake"):
        return "waiting", "for the next turn"
    first = job.rules.closed(s) or s.get("fault") and "stopped"
    return "waiting", {"paused": "the job is paused", "held": "a held turn comes first",
                       "spent": "max_turns is reached", "stopped": "a worker stopped the round, and all return first",
                       }.get(first, f"{note['role']} gets a turn for it now")


def notes(job, role=None, key=None):
    """Show notes and interrupts, how far each has got, and the receipts of the events that prove it."""
    found, stops, s = {}, {}, None
    for row, receipt, _, before, s in _rows(job):
        data, kind = row["data"], row["kind"]
        turn = s["active"].get(data.get("role"))
        for name, note in s["notes"].items():
            old, entry = before["notes"].get(name), found.setdefault(name, {})
            entry.setdefault("recorded", receipt)
            if turn and note["role"] == turn["role"] and turn["logical"] in note["carried"] and (
                    turn["session"] not in note["read"]):
                if kind == "start":
                    entry["sent"] = receipt
                elif kind == "retry":       # Nothing came of that attempt, so the note did not arrive.
                    entry.pop("sent", None)
            for mark in ("read", "closed"):
                if note[mark] and (not old or note[mark] != old[mark]):
                    entry[mark] = receipt
        if kind == "interrupt":
            stops[data["id"]] = dict(interrupt=data.get("key"), role=data["role"], at=row["utc"],
                                     turn=turn["number"], state="requested", verified=False, recorded=receipt)
        elif data.get("id") in stops and stops[data["id"]]["state"] in ("requested", "held"):
            state, verified = _stopped(job, kind, data)
            stops[data["id"]] |= dict(state=state, verified=verified, ended=receipt)
    withdrawn = {n["text"] for n in s["notes"].values() if n["closed"] and not n["read"]}
    rows = [dict(note=name, role=note["role"], by=note["by"], at=note["at"], turn=note["number"],
                 **dict(zip(("state", "about"), _note(job, s, name))), turns=len(note["carried"]),
                 text=("[withdrawn]" if note["text"] in withdrawn
                       else job.objects.read(note["text"]).decode()),
                 receipts=found[name], **({"steer": True} if note.get("wake") else {}))
            for name, note in s["notes"].items()]
    return [row for row in (*rows, *stops.values()) if role in (None, row["role"])
            and key in (None, row.get("note", row.get("interrupt")))]


def _stopped(job, kind, data):
    """What became of an interrupted attempt, and whether the adapter verified that it stopped."""
    if kind == "cancel" or data.get("stopped"):
        return "interrupted", True
    if kind == "hold":
        kept = job.objects.load(data["evidence"]).get("outcome") or {}
        return "held", kept.get("status") == "continue"
    if data.get("proven"):
        return "had not begun", False
    return {"settle": "completed first", "continue": "completed first", "limit": "limited first"}.get(
        kind, "given up"), False


def question(job, key):
    """Everything about one question: how far it is, each attempt at it, and the receipts."""
    item = job.state()["asks"].get(key)
    require(item, "No question with this ID")
    asked, *rows = log(job, question=key)
    attempts = []
    for row in rows:
        if row["event"] == "start":
            attempts.append(dict(attempt=row["attempt"], started=row["receipt"], ended=None))
        elif row["event"] not in ("release", "interrupt", "note") and attempts and not attempts[-1]["ended"]:
            attempts[-1] |= dict(ended=row["event"], proof=row["receipt"])
    turn = job.state()["active"].get(item["role"])
    status = turn["status"] if item["status"] == "open" and turn else item["status"]
    return dict(id=key, role=item["role"], status=status, turn=rows[0]["turn"] if rows else None,
                asked=asked["receipt"], attempts=attempts, receipt=(rows or [asked])[-1]["receipt"],
                answer=job.objects.read(item["answer"]).decode() if item["answer"] else None)


def usage(job, meters=False):
    """Token counts per role, and the provider's own meters if the adapter reads them."""
    s = job.state()
    view = dict(roles={role: dict(row["total"] or {}, segments=row["segments"],
                                  unmeasured=row["unmeasured"])
                       for role, row in sorted(s["usage"].items())})
    if meters:
        # A new agent counts from the swap on. Its meter matters before its first turn.
        seats = [*s["latest"].values(), *s["active"].values(),
                 *(job.rules.role(s, role) for role in s.get("replacements", {}))]
        profiles = {digest(seat["profile"]): seat["profile"] for seat in seats}
        view["meters"] = []
        for profile in profiles.values():
            try:
                found = job.adapter.meter(deepcopy(profile))
            except Exception as exc:
                found = f"unavailable, {type(exc).__name__}"
            view["meters"].append(dict(profile=profile, meters=found if found else "unknown",
                                       at=_clock(job.clock())))
    return view


def _pins(data):
    """Yield every saved object that one event refers to."""
    if data.get("history"):
        yield "history", data["history"]["sha256"]
    for key in ("request", "report", "evidence", "session", "position", "goal", "inputs",
                "snapshot", "discard", "text", "review"):
        if data.get(key):
            yield key, data[key]
    for pin in (data.get("resolved") or {}).values():
        yield "resolved", pin
    for task in (data.get("tasks") or {}).values():
        yield "request", task["request"]
    for body in (data.get("told") or {}).values():
        yield "text", body
    for kept in (data.get("carry") or {}).values():
        yield from ((key, kept[key]) for key in ("id", "position") if kept[key])
    members = (data.get("plan") or {}).get("members") or {}
    for member in (*members.values(), data.get("member") or {}):
        if member.get("session"):
            yield "session", member["session"]


def verify(job):
    """Replay the journal and check every byte it refers to."""
    checked, evidence, refusals = set(), {}, {}
    with Journal(job.path, job.rules) as journal:
        s = journal.check()
        for row, _ in journal.events():
            for key, pin in _pins(row["data"]):
                if pin not in checked:
                    job.objects.read(pin)
                    checked.add(pin)
                if key == "evidence" and row["kind"] in ("settle", "continue", "limit", "hold", "cancel", "retry"):
                    record = job.objects.load(pin)
                    if "files" in record:       # An operator's word has none.
                        # A later retry must not replace the original refusal's file seals.
                        if (record.get("outcome") or {}).get("status") == "refused":
                            refusals[record["attempt"]] = record["files"]
                        evidence[record["attempt"]] = record["files"]
                if key in ("inputs", "snapshot"):
                    for entry in job.objects.load(pin).values():
                        saved = entry.get("sha256")
                        if saved and saved not in checked:
                            require(hashfile(job.objects.root / saved) == saved, "A saved file changed")
                            checked.add(saved)
    for attempt, files in evidence.items():
        folder = job.root / "turns" / attempt
        present = scan(folder) if folder.exists() else {}
        require(files.items() <= present.items() and refusals.get(attempt, {}).items() <= present.items(),
                "The evidence of an attempt changed")
    job.check_custody()
    for path in job.reports():
        if hashfile(path) not in checked:
            raise Hold(f"The report {path.name} changed")
    return dict(verified=True, events=s["seq"], objects=len(checked), attempts=len(evidence),
                release=s["release"], receipt=s["receipt"], checkpoint=job.rules.checkpoint(s))
