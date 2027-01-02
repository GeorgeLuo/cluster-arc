"""What the agents said, merged by time from any number of streams.

Only visible messages and attributed handoffs get here. Reading never starts
or steers anything.
"""
import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property
import hashlib
import json
import os
from pathlib import Path
import re
import select
import sys
import unicodedata

from . import layout, packets
from .job import _JobFiles
from .journal import Journal
from .records import Pending
from .streams import JsonLines, names
from .turns import code


def timestamp(value):
    """An order-preserving UTC representation with nanosecond precision."""
    if not isinstance(value, str):
        raise ValueError("timestamp required")
    match = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-5][0-9]:[0-5][0-9])"
        r"(?:\.([0-9]{1,9}))?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value)
    if not match:
        raise ValueError("explicit timezone required")
    base, fraction, offset = match.groups()
    moment = datetime.fromisoformat(base + offset).astimezone(timezone.utc)
    return moment.isoformat()[:19] + "." + (fraction or "").ljust(9, "0") + "Z"


_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
# Defense in depth. Never use this as an extractor for untrusted raw traces.
_SENSITIVE = re.compile(
    r"(?i)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\bbearer\s+\S+|\bbasic\s+[a-z0-9+/]{12,}="
    r"|(?:^|\W)(?:authorization|proxy-authorization|cookie|set-cookie|password|passwd|"
    r"(?:api|access|secret|private)[_-]?key|(?:access|refresh|auth|id|session)[_-]?token|"
    r"token|secret|client[_-]secret|signature|credentials?)['\x22]?\s*[:=]\s*\S"
    r"|--(?:api[-_]key|password|token|secret|credentials)\s+\S"
    r"|[a-z][a-z0-9+.-]{0,20}://[^\s/@]+@"
    r"|\b(?:sk-[a-z0-9_-]{16,}|eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]+)"
)


_CONTROLS, _CREDENTIAL = "[terminal control content withheld]", "[possible credential withheld]"
WITHHELD = {_CONTROLS, _CREDENTIAL}     # what stands for a text that is not shown at all


def visible_text(text):
    """Sanitize the single explicit text field before caching or displaying it."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty message")
    text = text.replace("\r\n", "\n")
    if "\x1b" in text or "\r" in text or "\x9b" in text:
        return _CONTROLS
    clean = "".join(c if c in "\n\t" or unicodedata.category(c) not in
                    {"Cc", "Cs", "Cf", "Zl", "Zp"} else "\ufffd" for c in text)
    if _SENSITIVE.search(clean) or _SENSITIVE.search(
            "".join(c for c in clean if c != "\ufffd")):
        return _CREDENTIAL
    return clean


@dataclass(frozen=True)
class Message:
    """One message from a trusted projection. uid is private and stable across copies."""

    uid: str = field(repr=False)
    time: str
    stream: str
    role: str
    phase: str
    text: str = field(repr=False)
    turn: int | None = None
    segment: str | None = None
    step: int | None = None

    def __post_init__(self):
        for label in (self.stream, self.role):
            if not isinstance(label, str) or not _LABEL.fullmatch(label):
                raise ValueError("invalid label")
        if self.segment is not None and not _LABEL.fullmatch(self.segment):
            raise ValueError("invalid segment")
        if not isinstance(self.uid, str) or not self.uid.strip() or len(self.uid) > 512:
            raise ValueError("missing identity")
        if self.phase not in ("progress", "final", "message"):
            raise ValueError("unknown phase")
        for number, minimum in ((self.turn, 1), (self.step, 0)):
            if number is not None and (type(number) is not int or not minimum <= number < 2**63):
                raise ValueError("invalid ordinal")
        object.__setattr__(self, "time", timestamp(self.time))
        object.__setattr__(self, "text", visible_text(self.text))

    @cached_property
    def fingerprint(self):
        return hashlib.sha256(json.dumps(self.public(False), sort_keys=True)
                              .encode("ascii")).digest()

    def public(self, late):
        return dict(time=self.time, stream=self.stream, role=self.role,
                    turn=self.turn, phase=self.phase, segment=self.segment,
                    step=self.step, text=self.text, late=late)

    def render(self, late, jsonl, *, width=None, hue=None):
        """One JSON line, or a human entry that is plain and unwrapped by default."""
        if jsonl:
            return json.dumps(self.public(late), ensure_ascii=False, separators=(",", ":"))
        return layout.entry(self, late, width, hue)


@dataclass(frozen=True, kw_only=True)
class Handoff(Message):
    """A route in the journal. Directory projections cannot assert one."""

    recipient: str
    handoff: str

    def __post_init__(self):
        super().__post_init__()
        if not _LABEL.fullmatch(self.recipient) or not _LABEL.fullmatch(self.handoff):
            raise ValueError("invalid route")

    def public(self, late):
        return super().public(late) | dict(sender=self.role, recipient=self.recipient,
                                           handoff=self.handoff)


@dataclass
class Snapshot:
    messages: list[Message] = field(default_factory=list)
    issues: Counter = field(default_factory=Counter)

    def check(self, source):
        if source.invalid:
            self.issues["invalid-record"] += source.invalid
        if source.partial:
            self.issues["partial-line"] += 1


class Timeline:
    """Sort each observation and suppress duplicates, even across truncation or rotation."""

    def __init__(self):
        self.seen = {}
        self.watermark = ""

    def merge(self, snapshot, last=None):
        fresh = {}
        conflicts = set()
        for msg in snapshot.messages:
            key = msg.stream, msg.role, msg.uid
            if key not in self.seen:
                self.seen[key] = msg.fingerprint
                fresh[key] = msg
            elif self.seen[key] != msg.fingerprint:
                conflicts.add(key)
                fresh.pop(key, None)
        if conflicts:
            snapshot.issues["conflicting-identity"] += len(conflicts)
        # Python's stable sort retains source order for unresolved ties.
        batch = sorted(fresh.values(), key=lambda m: (
            m.time, m.stream, m.role, m.turn or 0, m.step if m.step is not None else -1))
        if last is not None:
            batch = batch[-last:] if last else []
        for msg in batch:
            late = msg.time < self.watermark
            self.watermark = max(self.watermark, msg.time)
            yield msg, late


class _Normalized(list):
    def add(self, row):
        if (not {"id", "time", "stream", "role", "phase", "text"} <= row.keys()
                or row.keys() - {"id", "time", "stream", "role", "phase", "text",
                                 "turn", "segment", "step"}):
            raise ValueError("expected projected message")
        self.append(Message(uid=row.pop("id"), **row))


class Directory:
    """Only point this at a dedicated directory of already projected JSON Lines."""

    def __init__(self, path):
        self.path = Path(path)
        self.sources = {}

    def __call__(self):
        snapshot = Snapshot()
        files = [p for p in names(self.path) if p.endswith(".jsonl") and not p.startswith(".")]
        self.sources = {p: self.sources.get(p) or JsonLines(_Normalized) for p in files}
        for name, source in self.sources.items():
            try:
                snapshot.messages.extend(source.read(self.path / name))
                snapshot.check(source)
            except (OSError, ValueError):
                snapshot.issues["unavailable-stream"] += 1
        return snapshot


class Spool:
    """Append the visible progress of one attempt. Final answers come from the journal."""

    def __init__(self, job, s, turn):
        self.path = job.root / "messages" / (turn["role"] + ".jsonl")
        self.count = 0
        self.start = self.size = 0
        self.seal = hashlib.sha256()
        self.base = dict(place(job, turn), id=turn["id"], phase="progress")

    def receipt(self):
        """Pin the visible slice this attempt produced, without trusting a later tail."""
        return dict(start=self.start, size=self.size, sha256=self.seal.hexdigest())

    def __call__(self, text):
        if not isinstance(text, str) or not text.strip():
            return
        self.count += 1
        row = self.base | dict(id=f"{self.base['id']}:{self.count}", step=self.count,
                               time=datetime.now(timezone.utc).isoformat(), text=visible_text(text))
        raw = json.dumps(row, ensure_ascii=False).encode() + b"\n"
        with open(os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "ab") as out:
            if not self.size:
                self.start = out.seek(0, os.SEEK_END)
            out.write(raw)
        self.size += len(raw)
        self.seal.update(raw)


def place(job, turn):
    """Say where a message comes from, in labels that are safe to print."""
    name = job.root.name
    segment = turn.get("step") or turn.get("key") or f"round-{turn.get('round')}"
    return dict(stream=name if _LABEL.fullmatch(name) else job.kind, role=turn["role"],
                turn=turn["number"], segment=segment if _LABEL.fullmatch(segment) else None)


def assignment(job, before, data, worker):
    """The task that a lead gave a worker, from the event that settled the lead's turn.

    The evidence has it on its own. Earlier versions only kept the request around it, so the
    rest of that request is composed again. If the job has moved since, or the wording has
    changed, the task stays unknown. Nobody gets to see a packet, or a guess at its borders.
    """
    kept = job.objects.load(data["evidence"]).get("tasks")
    if kept:
        return kept[worker]
    task = data["tasks"][worker]
    template, notes = packets.worker_request(job, before, worker, "\0")
    if notes != task["notes"] or template.count("\0") != 1:
        return None
    prefix, suffix = template.split("\0")
    request = job.objects.read(task["request"]).decode()
    if suffix and request.startswith(prefix) and request.endswith(suffix):
        body = request[len(prefix):-len(suffix)]
        if body.strip():
            return body
    return None


def routes(job, row, before, after):
    """What a lead handed to whom, if it really went out."""
    routed = {}
    for worker, task in row["data"].get("tasks", {}).items():
        # A stop while the lead was deciding can suppress the whole assignment.
        issued = after["active"].get(worker)
        if (issued and issued["kind"] == "work" and issued["opened"] == row["seq"]
                and issued["task"] == task["request"]):
            routed["assignment", worker] = assignment(job, before, row["data"], worker)
    for worker, key in row["data"].get("told", {}).items():
        if worker in before["active"]:  # A worker that already returned cannot hear it.
            routed["note", worker] = job.objects.read(key).decode()
    return routed


def intro(report, turn, routes):
    """What a lead says besides its plan, if every part of the plan appears on its own."""
    reply = code(turn)
    try:
        tasks, notes, _ = packets.read_plan(report, reply)
    except packets.Unreadable:
        return report
    if not (tasks or notes) or routes != {
            **{("assignment", role): body for role, body in tasks.items()},
            **{("note", role): body for role, body in notes.items()}}:
        return report
    return packets.commentary(report, reply)


class _Observer(Journal):
    """Follow new commits and write nothing, not even to repair the file after a crash."""

    _mode = "ro"


class JobMessages:
    """The CLI opts into handoffs. Keep the original progress/final archive by default.

    A desk has no intrinsic ask sender. A trusted port can recognize its own
    assignments from (prior state, recipient, key). Unlinked asks stay private.
    """

    def __init__(self, job, *, handoffs=False, ask_sender=None):
        self.job, self.progress = job, Directory(job.root / "messages")
        self.finals, self.state = [], None
        self.handoffs, self.ask_sender = handoffs, ask_sender
        self.callers = {}

    @classmethod
    def open(cls, root, **options):
        return cls(_JobFiles(root, _Observer), **options)

    def _assignment(self, row, receipt, s):
        data = row["data"]
        role, key = data["role"], data["key"]
        sender = self.ask_sender(self.state, role, key)
        if sender is None:
            return
        parent = self.state["active"][sender]
        item = s["asks"][key]
        text = self.job.objects.read(item["request"]).decode()
        where = place(self.job, parent | dict(key=key))
        yield Handoff(receipt, row["utc"], phase="message", text=text,
                      recipient=role, handoff="assignment", **where)
        self.callers[key] = sender

    _intro = staticmethod(intro)

    def _plan(self, row, receipt, s, turn, report):
        routed = routes(self.job, row, self.state, s)
        where = place(self.job, turn)
        said = self._intro(report, turn, routed)
        if said.strip():
            yield Message(receipt, row["utc"], phase="final", text=said, **where)
        for (kind, worker), body in routed.items():
            yield Handoff(f"{receipt}:{kind}:{worker}", row["utc"], **where,
                          phase="message" if said.strip() else "final",
                          text=body or "[assignment text unavailable]",
                          handoff=kind, recipient=worker)

    def _route(self, turn, s):
        if turn["kind"] == "ask":
            sender = self.callers.get(turn["key"])
            if sender:
                return "reply", sender
        elif turn["kind"] == "work":
            return ("stop" if turn["choice"] == "stop" else "reply"), "lead"
        elif turn["kind"] == "decision":
            if turn["choice"] == "dispatch":
                return "dispatch", "lead"
            if turn["choice"] in ("candidate", "stop") and s["plan"]["roles"]["arbiter"]:
                return turn["choice"], "arbiter"

    def _project(self, row, receipt, s):
        data, phase, kind = row["data"], "final", row["kind"]
        text = data.get("report")
        if kind == "ask":
            if self.handoffs and self.ask_sender and self.job.kind == "desk":
                yield from self._assignment(row, receipt, s)
            return
        if kind == "settle":
            turn = s["latest"][data["role"]]
        elif kind == "decide":
            turn = dict(role="operator", number=s["round"] or 1, round=s["round"])
        elif kind == "continue":
            # An answer that went back to its author is never a reply to another role.
            turn, phase = s["active"][data["role"]], "progress"
            text = self.job.objects.load(data["evidence"]).get("answer")
            if not text:
                return
        else:
            return
        body = self.job.objects.read(text).decode()
        where = place(self.job, turn)
        if self.handoffs and kind == "settle":
            if turn["kind"] == "decision" and turn["choice"] in ("assign", "wait"):
                yield from self._plan(row, receipt, s, turn, body)
                return
            if route := self._route(turn, s):
                yield Handoff(receipt, row["utc"], phase=phase, text=body,
                              handoff=route[0], recipient=route[1], **where)
                return
        yield Message(receipt, row["utc"], phase=phase, text=body, **where)

    def _scan(self):
        with _Observer(self.job.path, self.job.rules) as journal:
            for row, receipt, s in journal.walk(self.state):
                entries = list(self._project(row, receipt, s))
                before, self.state = self.state, s
                yield row, before, s, entries

    def __call__(self):
        snapshot = self.progress()
        for _, _, _, entries in self._scan():
            self.finals.extend(entries)
        snapshot.messages.extend(self.finals)
        return snapshot


class Transcript(JobMessages):
    """One observation. A later withdrawal in this scan wins, even outside the time filter."""

    @staticmethod
    def _intro(report, turn, routed):
        # Never fall back to a whole inline plan if any task or note was suppressed.
        return packets.commentary(report, code(turn))

    def __call__(self):
        snapshot = self.progress()
        records, notes, tasks, asks = {}, {}, {}, {}
        completed = set()
        for row, before, after, entries in self._scan():
            event, data = row["kind"], row["data"]
            if event == "retry" and data["role"] not in before["active"]:
                # The operator took back an unread worker return.
                prior = before["latest"][data["role"]]
                records.pop(prior["ended"], None)
                completed.discard(prior["logical"])
            if not entries:
                continue
            records[row["seq"]] = entries
            if event == "ask":
                asks[entries[0].uid] = data["key"]
            if event != "settle":
                continue
            completed.add(before["active"][data["role"]]["logical"])
            for msg in entries:
                if not isinstance(msg, Handoff):
                    continue
                if msg.handoff == "assignment":
                    tasks[msg.uid] = after["active"][msg.recipient]["logical"]
                elif msg.handoff == "note":
                    # Bind by event and recipient, never by time or repeated text.
                    added = after["notes"].keys() - before["notes"].keys()
                    key, = (k for k in added if after["notes"][k]["role"] == msg.recipient)
                    notes[msg.uid] = key

        # A canceled, dropped or suppressed worker no longer has this assignment.
        accounted = completed | {t["logical"] for t in self.state["active"].values()}
        for batch in records.values():
            for msg in batch:
                if msg.uid in notes:
                    note = self.state["notes"][notes[msg.uid]]
                    if note["closed"] and note["closed"]["by"] == "operator":
                        continue
                if msg.uid in asks:
                    if self.state["asks"][asks[msg.uid]]["status"] in ("interrupted", "dropped"):
                        continue
                if msg.uid in tasks and tasks[msg.uid] not in accounted:
                    continue
                snapshot.messages.append(msg)
        return snapshot


def options(parser):
    def count(s):
        n = int(s)
        if n < 0:
            raise argparse.ArgumentTypeError("expected a nonnegative count")
        return n

    def width(s):
        columns = int(s)
        if columns < layout.MIN_WIDTH:
            raise argparse.ArgumentTypeError(f"expected at least {layout.MIN_WIDTH} columns")
        return columns

    parser.add_argument("-n", "--last", type=count, metavar="N",
                        help="start with the last N messages across all streams (default: all)")
    parser.add_argument("-f", "--follow", action="store_true",
                        help="keep reading until interrupted")
    parser.add_argument("--role", action="append", metavar="ROLE",
                        help="only show this role, including either end of a handoff (repeatable)")
    routes = parser.add_mutually_exclusive_group()
    routes.add_argument("--handoffs", action="store_true", help="only show agent-to-agent messages")
    routes.add_argument("--no-handoffs", action="store_true", help="show original progress and finals only")
    parser.add_argument("--width", type=width, metavar="COLS",
                        help="render at this many columns, including over a pipe")
    colors = parser.add_mutually_exclusive_group()
    colors.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                        help="style headings and Markdown, even over a pipe with 'always' (default: auto)")
    colors.add_argument("--plain", action="store_true", help="unwrapped original text without styling")
    parser.add_argument("--json", action="store_true",
                        help="print one JSON object per message")


def _attached(output):
    # Detect a closed consumer even while the files are quiet. No daemon or state file.
    monitor = select.poll()
    monitor.register(output, select.POLLERR | select.POLLHUP)
    return not monitor.poll(1000)


def display(source, args, *, out=None, err=None, wait=_attached):
    """Drive a foreground reader. A source is a callable returning a Snapshot."""
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    timeline = Timeline()
    terminal = layout.Terminal(out, getattr(args, "color", "auto"), getattr(args, "width", None))
    last = args.last
    previous = None
    gap = ""
    try:
        while True:
            try:
                snapshot = source()
            except (OSError, ValueError, OverflowError, Pending):
                snapshot = Snapshot(issues=Counter({"unavailable-source": 1}))
            if getattr(args, "handoffs", False):
                snapshot.messages = [msg for msg in snapshot.messages if isinstance(msg, Handoff)]
            if args.role:
                snapshot.messages = [msg for msg in snapshot.messages if msg.role in args.role
                                     or getattr(msg, "recipient", None) in args.role]
            for msg, late in timeline.merge(snapshot, last):
                if args.json:
                    print(msg.render(late, True), file=out)
                else:
                    style = {} if getattr(args, "plain", False) else terminal.style(msg.stream, msg.role)
                    print(gap + msg.render(late, False, **style), file=out)
                    gap = "\n"
            out.flush()
            if previous != snapshot.issues:
                if snapshot.issues:
                    counts = " ".join(f"{k}={n}" for k, n in sorted(snapshot.issues.items()))
                    print("coverage", counts, file=err, flush=True)
                elif previous:
                    print("coverage restored", file=err, flush=True)
                previous = snapshot.issues.copy()
            if not args.follow:
                return 1 if "unavailable-source" in snapshot.issues else 0
            if "unavailable-source" not in snapshot.issues:
                last = None
            if not wait(out):
                return 0
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        if out is sys.stdout:
            # Avoid a second flush failure at interpreter exit.
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), out.fileno())
        return 0
