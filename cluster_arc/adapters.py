"""The contract between the harness and whatever runs a model.

An adapter owns one effect per attempt and reports what it observed. It never
touches the journal, decides who works next or retries on its own. Anything it
cannot explain should be raised, which holds the turn for an operator.
"""
from dataclasses import MISSING, asdict, dataclass, fields as members
from dataclasses import replace
import importlib.util
import os
from pathlib import Path
import sys
import types

from . import process
from .checks import fields, pin, text
from .records import Hold, canonical, digest, decode, hashfile, load, put, read, require, scan, sha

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
    inbox: Path             # JSON Lines, what arrives for this attempt while it runs
    history: dict | None = None     # a file that a new agent has to read first, if its log is long


class Inbox:
    """Read notes and interrupts for a running attempt, in the order in which they came.

    A note is a row like {"id": "n3", "at": …, "text": …}. An interrupt has
    "interrupt": true in place of a text.
    """

    def __init__(self, turn):
        self.path, self.offset = turn.inbox, 0

    def new(self):
        """Return the rows since the last call. An unfinished row waits for the next one."""
        if not self.path.exists():
            return []
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            whole, _, _ = stream.read().rpartition(b"\n")
        self.offset += len(whole) + 1 if whole else 0
        return [decode(row) for row in whole.splitlines()]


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
    heard: tuple = ()           # IDs of notes that reached the agent before this answer
    until: str = "all"          # with assign or wait, "any" continues after the next return
    told: dict | None = None    # notes for workers that are still at work


@dataclass(frozen=True)
class Continue:
    """The segment ended cleanly without a final answer. Go on in this conversation."""
    session: str
    profile: dict
    usage: dict | None = None
    position: object = None
    proof: dict | None = None
    heard: tuple = ()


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
    heard: tuple = ()


@dataclass(frozen=True)
class Running:
    """Someone else owns the effect now. The harness will ask inspect for the result."""


@dataclass(frozen=True)
class Unsent:
    """Positive proof that this attempt did nothing. Missing evidence is not proof."""
    proof: dict
    session: str | None = None  # an empty conversation it opened, to be discarded


@dataclass(frozen=True)
class Refused:
    """Proof that the provider turned the attempt away before any work, until someone acts.

    A missing sign-in is an example. The turn is held with this reason, and never
    sent again without an operator.
    """
    reason: str                 # shown to the operator
    proof: dict | None = None
    session: str | None = None  # the conversation that already has this input, if any
    position: object = None


class Adapter:
    """Subclass this in a file and name the class Adapter. Only run is required."""

    files = ()  # other files that belong to its release, besides the modules it imports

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
        """Ask a running attempt to stop. Return at once and do not wait for the end.

        This may be called from another process than run, and more than once for the
        same attempt. The job stands still meanwhile, so it cannot hit the next one.
        Continue as the outcome proves that it stopped with its conversation intact.
        """
        raise Hold("This adapter cannot interrupt a running turn")

    def meter(self, profile):
        """Read usage without spending any. Return a list of dicts or None if unknown.

        Each has a name, remaining from 0 to 1 and, if known, started and reset.
        """

    # An adapter that can reconstruct a limit from durable evidence may require
    # this proof again immediately before admitting a continuation.
    recheck_limits = False

    def recorded_limit(self, outcome, proof):
        """Reproduce any adapter-specific enrichment made at settlement.

        Usually the reconstructed outcome already has the exact recorded proof.
        Adapters which attached a status observation must validate it again.
        """
        return outcome

    def capacity(self, turn, receipt):
        """A single independent provider check without sending a prompt.

        Return None or a dict with available (bool), checked (epoch seconds)
        and proof (a digest of the sanitized provider evidence).
        """
        raise Hold("The adapter cannot check for an early reset")

    def fork(self, role, session, position, target, new_role):
        """Copy a conversation for a role of the new job in the directory target.

        Return the (session, position) of the copy. The original must not change.
        """
        raise Hold("This adapter cannot copy conversations")

    def adopt(self, role, session):
        """Confirm that nobody else writes to this conversation. Return its position."""
        raise Hold("This adapter cannot confirm that a conversation is free")

    def check_profile(self, role, profile):
        """Raise Hold if a new agent could not run with this profile. Do not call anyone for it."""

    def session_log(self, role, session, position):
        """Export the visible messages of a conversation, exactly up to this position.

        Return a dict with session, position and messages in their order, each with
        speaker, kind and text. With None, the log is made from the journal. That needs a
        conversation that began in this job.
        """

    def history_path(self, role, profile, path):
        """Say where an agent with this profile can read the file at path, as an absolute path.

        This is asked at the swap and again before the request goes out. If agents run in a
        sandbox, run has to make the file readable there before it sends anything.
        """
        raise Hold("This adapter cannot deliver a long session log")

    def start(self, command, log):
        """Start the job's driver in the background, independent of this terminal."""
        with open(log, "ab") as out:
            process.detach(command, stdout=out, stderr=out, env=process.environment(), cwd="/")


def request(turn):
    """The JSON form of a turn, for programs and people."""
    data = asdict(turn)
    if turn.history is None:
        del data["history"]
    return data | dict(prompt=turn.prompt.decode(), choices=list(turn.choices),
                       folder=str(turn.folder), inbox=str(turn.inbox), work=str(turn.work))


RESULTS = {"done": Done, "continue": Continue, "limited": Limited, "refused": Refused}


def original_request(turn):
    """Restore the original input when inspecting an attempt before a reset.

    An admitted limit has already moved the session and may have changed
    the next prompt. All immutable fields must still match the sealed request.
    """
    saved = load(turn.folder / "request.json")
    prior = replace(turn, prompt=saved["prompt"].encode(), session=saved["session"],
                    position=saved["position"], history=saved.get("history"))
    require(canonical(request(prior)) == canonical(saved), "This request belongs to another attempt")
    return prior


def returned(result, key):
    """Write a result in the JSON form that outcome reads."""
    status = next(name for name, kind in RESULTS.items() if isinstance(result, kind))
    return {name: value for name, value in asdict(result).items() if value is not None} | dict(
        id=key, status=status)


def outcome(value, turn):
    """Read a JSON return. The status is done unless it says otherwise."""
    require(type(value) is dict and value.get("id") == turn.id, "This return is for another attempt")
    kind = RESULTS.get(value.get("status", "done"))
    require(kind, "Unknown return status")
    data = {k: v for k, v in value.items() if k not in ("id", "status")}
    fields(data, [f.name for f in members(kind) if f.default is MISSING],
           [f.name for f in members(kind)])
    return kind(**data)


class Files(Adapter):
    """Leave the request to an outside worker, who answers it with a return.json."""

    def history_path(self, role, profile, path):
        return str(path)    # Whoever reads the request here can read this as well.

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
    so a restarted driver picks the result up. When it is interrupted with SIGTERM,
    it can still print a return with the status continue.
    """

    def history_path(self, role, profile, path):
        return str(path)    # The program runs as this user.

    def check_profile(self, role, profile):
        argv = profile.get("command")
        require(type(argv) is list and argv and all(type(part) is str for part in argv),
                "The profile needs a command, given as a list")

    def run(self, turn, say):
        self.check_profile(turn.role, turn.profile)
        argv = turn.profile["command"]
        process.start(turn.folder, argv, stdin=canonical(request(turn)) + b"\n", cwd=turn.work)
        answer = None
        for line in process.lines(turn.folder):
            if answer:
                say(answer)     # Something followed, so it was progress, whatever it was called.
            row = decode(line)
            answer = row.get("text") if type(row) is dict else None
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


def check_deployment(selection, expected):
    """Check a trusted selection against the source export and this Python installation.

    The caller supplies the SHA-256 of the reviewed selection independently. Call again
    at launch, including in a new process. A job's release alone could pin a fallback.
    """
    pin(expected)
    require(isinstance(selection, (str, os.PathLike)) and Path(selection).is_absolute(),
            "Use an absolute deployment selection")
    selection = Path(selection)
    try:
        raw = read(selection, 16 << 10)
        require(sha(raw) == expected, "The deployment selection changed")
        chosen = fields(decode(raw), ("source", "tree", "runtime"))
        require(chosen["runtime"] == str(PACKAGE), "Running a different Cluster Arc installation")
        source = Path(text(chosen["source"], 4096))
        files = scan(source)
        require(digest(files) == pin(chosen["tree"]), "The selected source changed")
        require(all("sha256" in entry for entry in files.values()), "Use a source export without links")
        modules = {name.removeprefix("cluster_arc/"): entry["sha256"] for name, entry in files.items()
                   if name.startswith("cluster_arc/") and name.endswith(".py")}
        require("__init__.py" in modules and modules == package_release(),
                "The installed package differs from the selected source")
        require(files == scan(source) and modules == package_release() and hashfile(selection) == expected,
                "The deployment changed during verification")
    except OSError as exc:
        raise Hold("Cannot read the deployment selection, source or package") from exc
    return expected


def load_adapter(name, root):
    """Load an adapter and return (object, stored name, the files that make up the release).

    These are the files of this package and of the adapter with their digests. A job
    refuses other code until an operator upgrades it.
    """
    if isinstance(name, Adapter):
        stored = "python:" + type(name).__qualname__
        return name, stored, [package_release(), stored]
    if name in ("files", "command", "demo"):
        from .demo import Demo
        kind = {"files": Files, "command": Command, "demo": Demo}[name]
        return kind(root), name, [package_release(), name]
    require(not name.startswith("python:"),
            "This job was created from Python. Open it there with the same adapter")
    path = Path(name).resolve()
    module, used = _import(path)
    kind = getattr(module, "Adapter", None)
    require(isinstance(kind, type) and issubclass(kind, Adapter) and kind is not Adapter,
            "The file must define its own class named Adapter")
    pins = {extra.relative_to(path.parent).as_posix(): hashfile(extra)
            for extra in (*used, *(path.parent / extra for extra in kind.files))}
    return kind(root), str(path), [package_release(), pins]


def _import(path):
    """Import an adapter and return it with all files that it brought along.

    The files next to it form a package, so `from .helper import x` works. Each
    path has a package of its own. Two versions never share a helper that way.
    """
    package = "cluster_arc_adapter_" + sha(str(path).encode())[:16]
    ours = lambda: [name for name in sys.modules if name == package or name.startswith(package + ".")]
    for name in ours():
        del sys.modules[name]
    _yours(path)
    sys.modules[package] = types.ModuleType(package)
    sys.modules[package].__path__ = [str(path.parent)]
    spec = importlib.util.spec_from_file_location(f"{package}.{path.stem}", path)
    require(spec and spec.loader, "The adapter is not a Python file")
    module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    files = (getattr(sys.modules[name], "__file__", None) for name in ours())
    return module, sorted({_yours(Path(file)) for file in files if file})


def _yours(path):
    require(path.is_file() and path.stat().st_uid in (0, os.geteuid())
            and not path.stat().st_mode & 0o022, "Use an adapter file that only you can change")
    return path
