"""The contract between the harness and whatever runs a model.

An adapter owns one effect per attempt and reports what it observed. It never
touches the journal, decides who works next or retries on its own. Anything it
cannot explain should be raised, which holds the turn for an operator.
"""
from dataclasses import MISSING, asdict, dataclass, fields as members
import importlib.util
import os
from pathlib import Path
import sys

from . import process
from .checks import fields
from .records import Hold, canonical, digest, decode, hashfile, load, put, read, require

PACKAGE = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Turn:
    """One attempt. Everything the adapter needs and nothing it may change."""
    id: str                 # one-use attempt ID
    role: str
    kind: str               # step, decision, work or ask
    number: int             # which logical turn of this role
    attempt: int
    profile: dict           # requested runtime settings
    session: str | None     # conversation to continue, or None for a new one
    position: object        # what the last result of this conversation reported
    prompt: bytes
    choices: tuple          # decisions the answer may state, empty for free text
    code: str               # reply code for the decision line
    folder: Path            # private evidence of this attempt, with the turn as request.json
    work: Path              # shared working directory


@dataclass(frozen=True)
class Done:
    """The turn finished and this is its final visible answer."""
    session: str
    profile: dict           # the settings that really ran
    text: str
    usage: dict | None = None
    position: object = None     # where the conversation ends now, for the next turn
    choice: str | None = None   # for agents that decide through a tool, not in text
    tasks: dict | None = None   # worker tasks, when choice is assign
    resolved: dict | None = None    # operator notes this turn settled, with evidence
    proof: dict | None = None


@dataclass(frozen=True)
class Continue:
    """The segment ended cleanly without a final answer. Go on in this conversation."""
    session: str
    profile: dict
    usage: dict | None = None
    position: object = None
    proof: dict | None = None


@dataclass(frozen=True)
class Limited:
    """The provider refused or cut off the turn at a usage limit. Times are epoch seconds."""
    detected: int
    started: int | None = None
    reset: int | None = None
    session: str | None = None  # the conversation that already has this input, if any
    position: object = None
    usage: dict | None = None
    proof: dict | None = None


@dataclass(frozen=True)
class Running:
    """Someone else owns the effect now. The harness will ask inspect for the result."""


@dataclass(frozen=True)
class Unsent:
    """Positive proof that this attempt did nothing. Missing evidence is not proof."""
    proof: dict
    session: str | None = None  # an empty conversation it opened, to be discarded


class Adapter:
    """Subclass this in a file and name the class Adapter. Only run is required."""

    files = ()  # other files next to the adapter that belong to its release

    def __init__(self, root):
        self.root = root                # the job directory
        self.storage = root / "adapter"  # private and yours, kept with the job

    def run(self, turn, say):
        """Do the turn and return Done, Continue, Limited or Running.

        Call say(text) with visible progress. Workers of a team run in parallel,
        so this may be called from several threads.
        """
        raise NotImplementedError

    def inspect(self, turn):
        """Explain an earlier attempt from its evidence. Never send anything.

        Return any outcome, Running, Unsent, or None when nobody can tell. An
        attempt that Unsent proves empty is sent again.
        """

    def interrupt(self, turn, force):
        """Stop a running attempt. It is then held until someone settles or drops it."""
        raise Hold("This adapter cannot interrupt a running turn")

    def meter(self, profile):
        """Read usage without spending any. Return a list of dicts or None if unknown.

        Each has a name, remaining from 0 to 1 and, if known, started and reset.
        """

    def fork(self, role, session, position, target, new_role):
        """Copy a conversation for a role of the new job in the directory target.

        Return the (session, position) of the copy. The original must not change.
        """
        raise Hold("This adapter cannot copy conversations")

    def adopt(self, role, session):
        """Confirm that nobody else writes to this conversation. Return its position."""
        raise Hold("This adapter cannot confirm that a conversation is free")

    def start(self, command, log):
        """Start the job's driver in the background, independent of this terminal."""
        with open(log, "ab") as out:
            process.detach(command, stdout=out, stderr=out, env=process.environment(), cwd="/")


def request(turn):
    """The JSON form of a turn, for programs and people."""
    data = asdict(turn)
    return data | dict(prompt=turn.prompt.decode(), choices=list(turn.choices),
                       folder=str(turn.folder), work=str(turn.work))


def outcome(value, turn):
    """Read a JSON return. The status is done unless it says otherwise."""
    require(type(value) is dict and value.get("id") == turn.id, "This return is for another attempt")
    kinds = {"done": Done, "continue": Continue, "limited": Limited}
    kind = kinds.get(value.get("status", "done"))
    require(kind, "Unknown return status")
    data = {k: v for k, v in value.items() if k not in ("id", "status")}
    fields(data, [f.name for f in members(kind) if f.default is MISSING],
           [f.name for f in members(kind)])
    return kind(**data)


class Files(Adapter):
    """Leave the request to an outside worker, who answers it with a return.json."""

    def run(self, turn, say):
        return Running()

    def inspect(self, turn):
        if (turn.folder / "return.json").exists():
            return outcome(load(turn.folder / "return.json"), turn)
        waiting = ((turn.folder / "request.json").exists()
                   and not (turn.folder / "withdrawn.json").exists())
        return Running() if waiting else None

    def interrupt(self, turn, force):
        """Stop waiting for a worker who will not answer."""
        put(turn.folder / "withdrawn.json", {"id": turn.id})


class Command(Adapter):
    """Run the program in the role's profile, for example {"command": ["./agent"]}.

    It reads one JSON request from standard input. Each line it prints is JSON,
    either {"say": "progress"} or the return. The program outlives its driver,
    so a restarted driver picks the result up.
    """

    def run(self, turn, say):
        argv = turn.profile.get("command")
        require(type(argv) is list and argv and all(type(part) is str for part in argv),
                "The profile needs a command, given as a list")
        process.start(turn.folder, argv, stdin=canonical(request(turn)) + b"\n", cwd=turn.work)
        for line in process.lines(turn.folder):
            row = decode(line)
            if type(row) is dict and row.keys() == {"say"}:
                say(row["say"])
        return self.inspect(turn)

    def inspect(self, turn):
        if process.never_began(turn.folder):
            return Unsent({"program": "never began"})
        if process.running(turn.folder):
            return Running()
        code = process.result(turn.folder)
        require(code == 0, "The program disappeared" if code is None else f"The program exited {code}")
        rows = [decode(line) for line in read(turn.folder / "output").splitlines() if line.strip()]
        require(rows and type(rows[-1]) is dict and "id" in rows[-1], "The program printed no return")
        return outcome(rows[-1], turn)

    def interrupt(self, turn, force):
        process.interrupt(turn.folder, force=force)


def package_release():
    return {path.relative_to(PACKAGE).as_posix(): hashfile(path) for path in sorted(PACKAGE.glob("*.py"))}


def load_adapter(name, root):
    """Load an adapter and return (object, stored name, release digest).

    The release covers this package and the adapter's files. A job refuses other
    code until an operator upgrades it.
    """
    if isinstance(name, Adapter):
        stored = "python:" + type(name).__qualname__
        return name, stored, digest([package_release(), stored])
    if name in ("files", "command", "demo"):
        from .demo import Demo
        kind = {"files": Files, "command": Command, "demo": Demo}[name]
        return kind(root), name, digest([package_release(), name])
    require(not name.startswith("python:"),
            "This job was created from Python. Open it there with the same adapter")
    path = Path(name).resolve()
    require(path.is_file() and path.stat().st_uid in (0, os.geteuid())
            and not path.stat().st_mode & 0o022, "Use an adapter file that only you can change")
    spec = importlib.util.spec_from_file_location("cluster_arc_adapter", path)
    require(spec and spec.loader, "The adapter is not a Python file")
    module = importlib.util.module_from_spec(spec)
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    kind = getattr(module, "Adapter", None)
    require(isinstance(kind, type) and issubclass(kind, Adapter) and kind is not Adapter,
            "The file must define its own class named Adapter")
    pins = {extra: hashfile(path.parent / extra) for extra in (path.name, *kind.files)}
    return kind(root), str(path), digest([package_release(), pins])
