"""Read-only answers about a job. None of them print private text or native handles."""
from datetime import datetime, timezone

from .journal import Journal
from .records import Hold, busy, digest, hashfile, require, scan
from .turns import open_notes


def _clock(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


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
    ready = not s["active"] and rules.due(s) or "issued" in found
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


def status(job):
    s = job.state()
    driven = busy(job.root / "driver.lock")
    state, lines = waiting(job, s, driven)

    def brief(turn):
        about = {key: turn[key] for key in ("status", "kind", "number", "attempt", "choice")
                 if turn.get(key) is not None}
        return about | dict(profile=turn["profile"])

    view = dict(job=job.root.name, kind=job.kind, state=state, waiting_for=lines,
                **job.rules.summary(s), paused=s["paused"], driver=driven,
                active={role: brief(turn) for role, turn in s["active"].items()},
                last={role: brief(turn) for role, turn in s["latest"].items()},
                seq=s["seq"], receipt=s["receipt"], work=s["work"])
    members = job.rules.members(s)
    if members:
        view["members"] = {role: sorted(profiles) for role, profiles in members.items()}
    if s["asks"]:
        view["questions"] = dict(
            answered=sum(item["status"] == "answered" for item in s["asks"].values()),
            waiting={key: item["role"] for key, item in s["asks"].items()
                     if item["status"] in ("queued", "open")})
    notes = {role: open_notes(s, role) for role in {n["role"] for n in s["notes"].values()}}
    view["open_notes"] = {role: keys for role, keys in sorted(notes.items()) if keys}
    if s.get("approval"):
        view["approval"] = {key: s["approval"][key] for key in ("by", "round", "seq")}
    if s.get("origin"):
        view["origin"] = s["origin"]["name"]
    if s["carried"]:
        view["carried"] = {role: "{job}:{role}".format(**source) for role, source in s["carried"].items()}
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


def log(job, last=None):
    """List the events of a job, one short row each."""
    rows = []
    with Journal(job.path, job.rules) as journal:
        for row, receipt in journal.events():
            data = row["data"]
            about = {key: data[key] for key in ("role", "choice", "key", "note", "proven", "backup",
                                                "unreadable") if data.get(key)}
            if data.get("tasks"):
                about["workers"] = sorted(data["tasks"])
            rows.append(dict(seq=row["seq"], at=row["utc"], event=row["kind"], **about,
                             receipt=receipt))
    return rows if last is None else rows[-last:] if last else []


def notes(job, role=None):
    """Show each note with its text and how far it has got."""
    s = job.state()
    found = []
    for key, note in s["notes"].items():
        if role not in (None, note["role"]):
            continue
        turn = s["active"].get(note["role"])
        if note["closed"]:
            state = "closed by " + note["closed"]["by"]
        elif turn and turn["logical"] in note["carried"]:
            state = "in the current turn"
        elif turn:
            state = "waiting, the current turn began without it"
        else:
            state = "waiting for the next turn"
        found.append(dict(note=key, role=note["role"], at=note["at"], state=state,
                          turns=len(note["carried"]),
                          text=job.objects.read(note["text"]).decode()))
    return found


def usage(job, meters=False):
    """Token counts per role, and the provider's own meters if the adapter reads them."""
    s = job.state()
    view = dict(roles={role: dict(row["total"] or {}, segments=row["segments"],
                                  unmeasured=row["unmeasured"])
                       for role, row in sorted(s["usage"].items())})
    if meters:
        profiles = {digest(t["profile"]): t["profile"]
                    for t in (*s["latest"].values(), *s["active"].values())}
        view["meters"] = []
        for profile in profiles.values():
            try:
                found = job.adapter.meter(profile)
            except Exception as exc:
                found = f"unavailable, {type(exc).__name__}"
            view["meters"].append(dict(profile=profile, meters=found if found else "unknown",
                                       at=_clock(job.clock())))
    return view


def _pins(data):
    """Yield every saved object that one event refers to."""
    for key in ("request", "report", "evidence", "session", "position", "goal", "inputs",
                "snapshot", "discard", "text"):
        if data.get(key):
            yield key, data[key]
    for pin in (data.get("resolved") or {}).values():
        yield "resolved", pin
    for task in (data.get("tasks") or {}).values():
        yield "request", task["request"]
    for kept in (data.get("carry") or {}).values():
        yield from ((key, kept[key]) for key in ("id", "position") if kept[key])
    members = (data.get("plan") or {}).get("members") or {}
    for member in (*members.values(), data.get("member") or {}):
        if member.get("session"):
            yield "session", member["session"]


def verify(job):
    """Replay the journal and check every byte it refers to."""
    checked, evidence = set(), {}
    with Journal(job.path, job.rules) as journal:
        s = journal.check()
        for row, _ in journal.events():
            for key, pin in _pins(row["data"]):
                if pin not in checked:
                    job.objects.read(pin)
                    checked.add(pin)
                if key == "evidence" and row["kind"] in ("settle", "continue", "limit", "hold"):
                    record = job.objects.load(pin)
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
        require(files.items() <= present.items(), "The evidence of an attempt changed")
    job.check_custody()
    for path in job.reports():
        if hashfile(path) not in checked:
            raise Hold(f"The report {path.name} changed")
    return dict(verified=True, events=s["seq"], objects=len(checked), attempts=len(evidence),
                release=s["release"], receipt=s["receipt"])
