"""Make an independently owned review team from a closed, verified source.

The caller chooses the trusted host adapter explicitly. No code from a source
job is imported here. Only activate() may start the new team's driver.
"""
from contextlib import closing, contextmanager, ExitStack
from dataclasses import dataclass
import importlib.util
import os
from pathlib import Path
import stat
import sys

from cluster_arc.plan import name, text
from cluster_arc.records import (Hold, Pending, canonical, digest, hashfile, load, put, read,
                                 require, sha, syncdir)
from .inquiry import Inquiries, roster
from .receipts import pin
from .rounds import CONTROLLERS, Rounds


def options(parser):
    parser.add_argument("source", type=Path, help="approved team directory")
    parser.add_argument("--name", required=True, help="unused sibling name")
    parser.add_argument("--carry", action="append", default=[], metavar="ROLE",
                        help="continue this member's latest conversation (repeatable)")
    parser.add_argument("--goal", type=Path, required=True, help="private UTF-8 instruction file")
    parser.add_argument("--site", required=True, type=Path, help="trusted local deployment adapter")
    parser.add_argument("--approval", help="require this source approval receipt")
    parser.add_argument("--inquiry", help="require this inquiry journal head")
    return parser


def inventory(folder, *, skip=()):
    require(folder.resolve() == folder and folder.is_dir(), "Unsafe source directory")
    files = {}
    for path in sorted(folder.rglob("*")):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unsealed file or link")
        if path not in skip:
            files[str(path.relative_to(folder))] = hashfile(path)
    return files


def copy_files(source, destination, files, *, write=False):
    """No hard links, links to mutable state, or overwrites."""
    destination.mkdir(mode=0o700)
    for key, checksum in files.items():
        require(not Path(key).is_absolute() and ".." not in Path(key).parts, "Invalid relative path")
        raw = read(source / key)
        require(sha(raw) == checksum, "Source moved during copy")
        path = destination / key
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        put(path, raw, mode=0o600 if write else 0o400, create_only=True)
    require(inventory(destination) == files, "Copy verification failed")


def _package(folder, manifest):
    meta = folder / manifest
    data = load(meta)
    require(data["kit"] == inventory(folder, skip=(meta,)), "Package integrity failure")
    return hashfile(meta)


@dataclass(frozen=True)
class Source:
    root: Path
    kit: Path
    release: str
    state: dict
    channel: Inquiries
    history: dict
    work: dict
    inputs: dict
    reports: dict


def workflow(root, approval):
    """Check the installed team and its terminal bindings without requiring inquiries."""
    require(root.resolve() == root and root.is_dir(), "Use the actual team directory")
    name(root.name)
    kit = (root / "arc").resolve().parent
    require(kit.parent == root and (root / "arc").resolve() == kit / "arc", "Wrong team entry")
    release = _package(kit, "release.json")
    with closing(Rounds(root / "run/rounds.sqlite", release, readonly=True)) as db:
        state = db.replay()
    members = roster(state)
    require(all(role in members for role in ("arbiter", "lead")), "Incomplete source roster")
    require(approval is None or approval == state["receipt"], "Source approval changed")
    return kit, release, state, members


@contextmanager
def approved(root, approval=None, inquiry=None):
    """Hold shared, non-creating locks only while pinning and copying the source."""
    kit, release, state, members = workflow(root, approval)
    base = root / "inquiry"
    channel_release = _package(base / "kit", "manifest.json")
    require(load(base / "seal.json")["release"] == channel_release, "Wrong inquiry release")
    with ExitStack() as stack:
        channel = stack.enter_context(closing(Inquiries(base / "state", channel_release, readonly=True)))
        for role in sorted(members):
            for which in ("submit", "owner"):
                stack.enter_context(channel.lock(which, reader=True, role=role))
        history = channel.verify()
        require(history["members"] == members and history["approval"] == state["receipt"]
                and history["team"] == state["run"] and not history["active"] and not history["legacy"],
                "Unsettled or mismatched conversation history")
        require(inquiry is None or history["receipt"] == inquiry, "Source inquiry history changed")
        work = inventory(root / "work")
        index = root / "inputs/files.json"
        inputs = inventory(root / "inputs", skip=(index,))
        reports = inventory(root / "run/rounds")
        require(digest(work) == state["snapshot"] and hashfile(index) == state["context"]
                and load(index) == inputs, "Approved source changed")
        yield Source(root, kit, release, state, channel, history, work, inputs, reports)
        with closing(Rounds(root / "run/rounds.sqlite", release, readonly=True)) as db:
            require(db.replay() == state, "Source changed")
        require(channel.verify() == history and _package(kit, "release.json") == release
                and _package(base / "kit", "manifest.json") == channel_release
                and inventory(root / "work") == work
                and inventory(root / "inputs", skip=(index,)) == inputs
                and hashfile(index) == state["context"] and inventory(root / "run/rounds") == reports,
                "Source changed during duplication")


def verify_continuations(src, carry, continuations):
    members = src.history["members"]
    require(set(carry) == set(continuations) and len(set(carry)) == len(carry)
            and set(carry) <= members.keys(), "Wrong member selection")
    selected = {}
    for role in sorted(carry):
        last = src.history["last"].get(role)
        prior = src.history["items"].get(last)
        if prior:
            require(prior["status"] == "answered" and prior["role"] == role, "Unsettled member")
        evidence = continuations[role]
        require(evidence["session"] == members[role]["session"], "Wrong continuation identity")
        require(evidence.get("last_answer") == (prior["output"] if prior else None),
                "Conversation missing its latest answer")
        pin(evidence["prefix"])
        pin(evidence["database"])
        require(type(evidence["offset"]) is int and evidence["offset"] > 0, "Missing history boundary")
        selected[role] = dict(conversation=evidence, answer=prior["output"] if prior else None,
                              request=prior["request"] if prior else None)
    return selected


def plan(src, destination, carry, goal, continuations, visible):
    """All inputs to the logical job ID are independent of launch time."""
    name(destination)
    require(type(goal) is bytes and b"\x00" not in goal, "Bad goal")
    try:
        text(goal.decode("utf-8"), 65536)
    except UnicodeError as exc:
        raise Hold("Use a UTF-8 goal") from exc
    members = src.history["members"]
    selected = verify_continuations(src, carry, continuations)
    return dict(version=1, name=destination, goal=sha(goal), source=src.root.name,
                approval=src.state["receipt"], release=src.release, team=src.state["run"],
                inquiry=src.history["receipt"], channel=src.channel.release,
                context=src.state["context"], snapshot=src.state["snapshot"],
                reports=digest(src.reports), visible=sha(visible), members=members,
                profiles=src.state["profiles"], window=src.state["window"], carry=selected)


def initialization(spec, context, release):
    """Start at draft. Only the selected identities are eligible for reuse."""
    key = digest(spec)
    origin = dict(plan=key, approval=spec["approval"], inquiry=spec["inquiry"],
                  members={k: v["session"] for k, v in spec["members"].items()},
                  carry=sorted(spec["carry"]))
    return dict(run=digest([key, release]), profiles=spec["profiles"], window=spec["window"],
                snapshot=spec["snapshot"], context=context, origin=origin)


def _copy(src, root, spec, goal, visible):
    inputs = root / "inputs"
    copy_files(src.root / "work", root / "work", src.work, write=True)
    copy_files(src.root / "inputs", inputs, src.inputs)
    history = inputs / "ancestry" / src.root.name
    history.mkdir(mode=0o700, parents=True)
    copy_files(src.root / "run/rounds", history / "rounds", src.reports)
    copy_files(src.root / "work", history / "work", src.work)
    put(history / "messages.jsonl", visible, create_only=True)
    put(history / "files.json", read(src.root / "inputs/files.json"), create_only=True)
    if (inputs / "goal.md").exists():
        (inputs / "goal.md").rename(history / "goal.md")
    put(inputs / "goal.md", goal, create_only=True)
    put(inputs / "files.json", inventory(inputs), create_only=True)
    put(root / "lineage.json", spec, create_only=True)
    return hashfile(inputs / "files.json")


def _initialize(root, spec, context):
    release = _package(root / "kit", "release.json")
    run = root / "run"
    entries = initialization(spec, context, release)
    require(digest(inventory(root / "work")) == entries["snapshot"]
            and hashfile(root / "inputs/goal.md") == spec["goal"]
            and hashfile(root / "inputs/files.json") == context
            and inventory(root / "inputs", skip=(root / "inputs/files.json",))
            == load(root / "inputs/files.json")
            and load(root / "lineage.json") == spec, "Unverified child")
    put(run / "objects" / context, read(root / "inputs/files.json"))
    files = inventory(root / "work")
    for key, expected in files.items():
        data = read(root / "work" / key)
        require(sha(data) == expected, "Work changed before initialization")
        put(run / "objects" / expected, data)
    put(run / "objects" / digest(files), canonical(files))
    with closing(Rounds(run / "rounds.sqlite", release, create=True)) as db:
        state = db.record("initialize", entries, release)
        require(db.replay() == state, "Initialization mismatch")
    syncdir(run)
    return state, release


def duplicate(source, destination, carry, goal, site, *, approval=None, inquiry=None):
    """Provision once. Keep a failed or ambiguous reservation for reconciliation."""
    name(destination)
    source = Path(source).absolute()
    root = source.parent / destination
    require(not os.path.lexists(root), "Destination already reserved. Inspect it without resubmitting.")
    require(len(set(carry)) == len(carry), "Repeated member")
    for role in carry:
        name(role)
    with approved(source, approval, inquiry) as src:
        require(set(carry) <= src.history["members"].keys(), "Unknown retained member")
        selected = sorted(carry)
        marks, visible = site.inspect_source(src, selected)
        spec = plan(src, destination, selected, goal, marks, visible)
        site.validate(src, root, spec)
        try:
            root.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise Hold("Destination concurrently reserved") from exc
        syncdir(root.parent)
        context = _copy(src, root, spec, goal, visible)
        site.install(src, root, spec, context)
        state, release = _initialize(root, spec, context)
        require(site.inspect_source(src, selected) == (marks, visible), "Unstable member copy")
    invocation = site.preflight(root, spec, state, release)
    pin(invocation)
    with closing(Rounds(root / "run/rounds.sqlite", release, readonly=True)) as db:
        require(db.replay() == state and _package(root / "kit", "release.json") == release
                and load(root / "lineage.json") == spec, "Child changed during preflight")
    launch = dict(plan=digest(spec), release=release, initial=state["receipt"], invocation=invocation)
    put(root / "run/launch.once", launch, create_only=True)
    site.activate(root, launch)
    put(root / "run/submitted.json", launch, create_only=True)
    return dict(job=root.name, path=str(root), carried=selected, **launch, submitted=True)


def stalled_worker(state, head, *, keep_paused=False):
    """A single delivery may need reconciliation. This never retries the request."""
    pin(head)
    require(state["receipt"] == head and state.get("origin") and state["phase"] == "work"
            and state["paused"] is keep_paused and not state["fault"] and not state["capacity"]
            and len(state["active"]) == 1, "Wrong pause state or ambiguous interruption")
    role, turn = next(iter(state["active"].items()))
    require(role not in CONTROLLERS and turn["status"] in ("running", "acknowledged")
            and set(state["stalls"]) == {turn["id"]}, "No unique held worker")
    return role


def recover(root, head, release, site, *, check, keep_paused=False):
    """Route a pinned interruption to a trusted site with no new work request."""
    root = Path(root).absolute()
    pin(release)
    require(root.resolve() == root and _package(root / "kit", "release.json") == release,
            "Wrong installed team release")
    with closing(Rounds(root / "run/rounds.sqlite", release, readonly=True)) as db:
        state = db.replay()
        role = stalled_worker(state, head, keep_paused=keep_paused)
    require(state["origin"]["plan"] == digest(load(root / "lineage.json")), "Wrong team plan")
    if keep_paused:
        handler = getattr(site, "recover_paused", None)
        require(callable(handler), "No pause-preserving repair installed")
        result = handler(root, head, release, role, check=check)
        current = _package(root / "kit", "release.json")
        with closing(Rounds(root / "run/rounds.sqlite", current, readonly=True)) as db:
            after = db.replay()
            require(after["paused"] and after["turns"] == state["turns"] and
                    after["origin"] == state["origin"] and
                    all(row["kind"] in {"upgrade", "acknowledge", "reconcile"}
                        for row, _ in db.events() if row["seq"] > state["seq"]),
                    "Pause changed during maintenance")
        return result
    return site.recover(root, head, release, role, check=check)


def command(args):
    script = args.site.absolute()
    require(script.resolve() == script and script.is_file() and script.stat().st_uid in (0, os.getuid())
            and not script.stat().st_mode & 0o022, "Use a trusted local adapter")
    previous = sys.dont_write_bytecode
    try:
        # Loading the operator's adapter must not add cache files to its seal.
        sys.dont_write_bytecode = True
        info = importlib.util.spec_from_file_location("cluster_arc_local_site", script)
        require(info and info.loader, "Missing host adapter")
        site = importlib.util.module_from_spec(info)
        info.loader.exec_module(site)
        if getattr(args, "op", None) == "finish-inquiry":
            from .closure import finish_inquiry
            return finish_inquiry(args.root, args.approval, site, check=args.check)
        if getattr(args, "op", None) == "retry":
            from . import retry
            return retry.command(args, site)
        if getattr(args, "op", None) == "recover":
            return recover(args.root, args.head, args.release, site, check=args.check,
                           keep_paused=args.keep_paused)
        goal = read(args.goal.absolute(), 65536)
        return duplicate(args.source, args.name, args.carry, goal, site,
                         approval=args.approval, inquiry=args.inquiry)
    except (Hold, Pending):
        raise
    except Exception as exc:
        if getattr(args, "op", None) == "finish-inquiry":
            raise Hold("Inquiry setup incomplete. Check the existing team before proceeding.") from exc
        if getattr(args, "op", None) == "retry":
            raise Hold("Retry incomplete. Inspect the team before any further action.") from exc
        if getattr(args, "op", None) == "recover":
            raise Hold("Recovery incomplete. Inspect the existing team before further action.") from exc
        raise Hold("Duplication incomplete. Inspect the reserved name before any further action.") from exc
    finally:
        sys.dont_write_bytecode = previous
