"""What the agents said, merged by time from any number of streams.

Only text that an adapter passed on as visible gets here. Reading never starts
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

from . import layout
from .journal import Journal
from .streams import JsonLines, names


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


def visible_text(text):
    """Sanitize the single explicit text field before caching or displaying it."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty message")
    text = text.replace("\r\n", "\n")
    if "\x1b" in text or "\r" in text or "\x9b" in text:
        return "[terminal control content withheld]"
    clean = "".join(c if c in "\n\t" or unicodedata.category(c) not in
                    {"Cc", "Cs", "Cf", "Zl", "Zp"} else "\ufffd" for c in text)
    if _SENSITIVE.search(clean) or _SENSITIVE.search(
            "".join(c for c in clean if c != "\ufffd")):
        return "[possible credential withheld]"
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
        self.base = dict(place(job, turn), id=turn["id"], phase="progress")

    def __call__(self, text):
        if not isinstance(text, str) or not text.strip():
            return
        self.count += 1
        row = self.base | dict(id=f"{self.base['id']}:{self.count}", step=self.count,
                               time=datetime.now(timezone.utc).isoformat(), text=visible_text(text))
        with open(os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "ab") as out:
            out.write(json.dumps(row, ensure_ascii=False).encode() + b"\n")


def place(job, turn):
    """Say where a message comes from, in labels that are safe to print."""
    name = job.root.name
    segment = turn.get("step") or turn.get("key") or f"round-{turn.get('round')}"
    return dict(stream=name if _LABEL.fullmatch(name) else job.kind, role=turn["role"],
                turn=turn["number"], segment=segment if _LABEL.fullmatch(segment) else None)


class JobMessages:
    """Everything visible in a job, progress and final answers."""

    def __init__(self, job):
        self.job, self.progress = job, Directory(job.root / "messages")
        self.finals, self.state = [], None

    def __call__(self):
        snapshot = self.progress()
        with Journal(self.job.path, self.job.rules) as journal:
            for row, receipt, s in journal.walk(self.state):
                self.state = s
                data, phase = row["data"], "final"
                text = data.get("report")
                if row["kind"] == "settle":
                    turn = s["latest"][data["role"]]
                elif row["kind"] == "decide":
                    turn = dict(role="operator", number=s["round"] or 1, round=s["round"])
                elif row["kind"] == "continue":
                    # An answer that went back to its author. The one that counts comes later.
                    turn, phase = s["active"][data["role"]], "progress"
                    text = self.job.objects.load(data["evidence"]).get("answer")
                if text:
                    self.finals.append(Message(
                        receipt, row["utc"], phase=phase, text=self.job.objects.read(text).decode(),
                        **place(self.job, turn)))
        snapshot.messages.extend(self.finals)
        return snapshot


def options(parser):
    def count(s):
        n = int(s)
        if n < 0:
            raise argparse.ArgumentTypeError("expected a nonnegative count")
        return n

    parser.add_argument("-n", "--last", type=count, metavar="N",
                        help="start with the last N messages across all streams (default: all)")
    parser.add_argument("-f", "--follow", action="store_true",
                        help="keep reading until interrupted")
    parser.add_argument("--role", action="append", metavar="ROLE",
                        help="only show this role (repeatable)")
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
    terminal = layout.Terminal(out)
    last = args.last
    previous = None
    gap = ""
    try:
        while True:
            try:
                snapshot = source()
            except (OSError, ValueError, OverflowError):
                snapshot = Snapshot(issues=Counter({"unavailable-source": 1}))
            if args.role:
                snapshot.messages = [msg for msg in snapshot.messages if msg.role in args.role]
            for msg, late in timeline.merge(snapshot, last):
                if args.json:
                    print(msg.render(late, True), file=out)
                else:
                    style = terminal.style(msg.stream, msg.role)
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
