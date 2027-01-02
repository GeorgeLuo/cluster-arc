"""A job is one private directory with one journal.

    journal.sqlite  every decision, in order
    objects/        prompts, reports, notes and evidence, named by SHA-256
    turns/ID/       the request of one attempt, and what the adapter kept about it
    messages/       visible progress, one file per role
    reports/        readable copies of reports, in the order they arrived
    inputs/ work/   material to read, and the directory the team works in
    adapter/        private storage for the adapter

The journal is the only state. Everything else is evidence that it points to,
or a copy that can be written again.
"""
from contextlib import contextmanager
from copy import deepcopy
import os
from pathlib import Path
import secrets
import sys
import time

from . import capacity
from .adapters import (Adapter, Continue, Done, Limited, Refused, Running, Turn, Unsent, load_adapter,
                       outcome, package_release)
from .checks import count, label, name, text
from .desk import Desk, check_member
from .flow import Flow
from .history import attachment, freeze
from .journal import Journal
from .records import (Hold, Interrupted, Objects, Pending, busy, canonical, decode, digest, directory,
                      exclusive, private, put, require, scan)
from .team import Team
from .turns import bound_notes, code, outgoing

KINDS = {kind.kind: kind for kind in (Flow, Team, Desk)}
FOLDERS = ("objects", "turns", "messages", "reports", "adapter")
QUESTION = 256 << 10
IGNORED = [".git", "__pycache__"]


def _bytes(value, limit=QUESTION):
    """Check text an operator wrote, and keep it byte for byte."""
    require(type(value) is bytes, "Expected bytes")
    try:
        text(value.decode(), limit)
    except UnicodeError as exc:
        raise Hold("Use UTF-8 text") from exc
    return value


def _sealed(objects, member):
    """The journal knows a conversation by its digest, never by its handle."""
    check_member(member)
    if member.get("session") is None:
        return member
    return member | dict(session=objects.save(text(member["session"], 4096)))


class _JobFiles:
    """Open just the records and the rules for reading them."""

    def __init__(self, root, journal):
        self.root = private(Path(root).resolve(), directory=True)
        self.path = self.root / "journal.sqlite"
        if not os.path.lexists(self.path):
            turns = self.root / "turns"
            require(not turns.is_dir() or not any(turns.iterdir()),
                    "The journal is missing, but turns ran here. Restore the original journal")
            raise Hold("There is no job in this directory")
        self.kind = journal.first(self.path)["plan"]["kind"]
        self.rules = KINDS[self.kind]()
        self.objects = Objects(self.root / "objects")


class Job(_JobFiles):
    def __init__(self, root, *, adapter=None, expect=None, clock=time.time, wait=None, poll=1.0,
                 notify=None):
        super().__init__(root, Journal)
        self.clock, self.wait, self.poll = clock, wait, poll
        self.notify = notify or (lambda event: None)
        self.expect = expect    # the receipt an operator based a decision on, checked once
        self._given, self._loaded = adapter, None
        self._known = None      # the last state replayed here, where the next replay goes on

    @classmethod
    def create(cls, root, plan, *, adapter, goal=None, inputs=None, work=None, carry=None,
               prepare=None, **options):
        """Create a job without starting anything. The journal is written last.

        A directory without a journal was never a job, so an interrupted creation
        can simply be deleted. carry maps a role to (job, member) and gives it a copy
        of that member's conversation. prepare(root, objects) may add files and
        return the origin of a duplicated team.
        """
        require(type(plan) is dict and plan.get("kind") in KINDS, "The plan needs a known kind")
        kind, team = KINDS[plan["kind"]], plan["kind"] == "team"
        kind.check(plan)
        require(team == (goal is not None), "A team, and only a team, needs a goal")
        require(team or not inputs, "Only a team has inputs")
        if team:
            _bytes(goal)
        root = Path(root).absolute()
        require(root.parent.is_dir(), "The parent directory does not exist")
        root = root.parent.resolve() / root.name
        place = Path(work).resolve() if work else root / "work"
        require(not work or place.is_dir(), "The working directory does not exist")
        require(not root.is_relative_to(place), "Keep the job outside its working directory")
        carry = {name(role): (source if isinstance(source, Job) else Job(source), member)
                 for role, (source, member) in (carry or {}).items()}
        for role, (source, member) in carry.items():
            require(kind().accepts(plan, role), f"{role} cannot begin with a conversation here")
            source.conversation(source.state(), member)
        _, stored, files = load_adapter(adapter, root)
        directory(root)
        with exclusive(root / "control.lock"):
            require({path.name for path in root.iterdir()} == {"control.lock"},
                    "This directory is not empty. Choose a new one")
            for folder in FOLDERS:
                directory(root / folder)
            objects = Objects(root / "objects")
            if not work:
                directory(place)
            if inputs:
                objects.restore(objects.tree(Path(inputs).resolve()), root / "inputs", writable=False)
            data = dict(run=secrets.token_hex(32), plan=plan, work=str(place), adapter=stored)
            if carry:
                data["carry"] = {role: source.copy_member(member, root, role)
                                 for role, (source, member) in sorted(carry.items())}
            if team:
                put(directory(root / "inputs") / "goal.md", goal, create_only=True)
                origin = prepare(root, objects) if prepare else None
                data |= dict(goal=objects.save(goal), inputs=objects.tree(root / "inputs"),
                             snapshot=objects.tree(place, plan.get("ignore", IGNORED)))
                data |= dict(origin=origin) if origin else {}
            if plan["kind"] == "desk":
                data["plan"] = plan | dict(members={role: _sealed(objects, member) for role, member
                                                    in plan["members"].items()})
            # The release is the digest of this list, so the list explains it later on.
            Journal.create(root / "journal.sqlite", kind(), objects.save(files), data)
        return cls(root, adapter=adapter, **options)

    # Reading and changing the journal

    def _replay(self, journal):
        self._known = journal.replay(self._known)
        return self._known

    def state(self):
        with Journal(self.path, self.rules) as journal:
            return self._replay(journal)

    @contextmanager
    def change(self):
        """Serialize one journal change together with the files it refers to."""
        with (exclusive(self.root / "control.lock", wait=True),
              Journal(self.path, self.rules, readonly=False) as journal):
            s = self._replay(journal)
            require(self.expect in (None, s["receipt"]),
                    "The job has moved on since that receipt. Check status first")
            self.expect = None
            yield journal, s

    @contextmanager
    def _undriven(self):
        """Keep drivers out while something changes that they rely on, and say what to do about one."""
        lock = self.root / "driver.lock"
        if busy(lock):
            raise Pending("A driver is at work and holds driver.lock. Use drain first")
        with exclusive(lock), self.change() as (journal, s):
            yield journal, s

    def record(self, journal, s, kind, **data):
        after = self._known = journal.record(s, kind, data)
        about = {key: data[key] for key in ("role", "choice", "note", "key") if data.get(key)}
        self.notify(dict(seq=after["seq"], event=kind, **about))
        return after

    def _control(self, kind, **data):
        with self.change() as (journal, s):
            return self.record(journal, s, kind, **data)

    @property
    def adapter_name(self):
        """What to pass on so that another job uses the same adapter."""
        return self._given or self.state()["adapter"]

    def _load(self):
        """Load the adapter only for operations that need it. Controls work without it."""
        if self._loaded is None:
            self._loaded = load_adapter(self.adapter_name, self.root)
        return self._loaded

    @property
    def adapter(self):
        return self._load()[0]

    def check_release(self):
        """Refuse to act for a job that is pinned to other code."""
        files, release = self._load()[2], self.state()["release"]
        if digest(files) != release:
            changed = self._changes(release, files)
            raise Hold("This job is pinned to other code" + (f" ({', '.join(changed)})" if changed else "")
                       + ". Pause it and run upgrade to accept the change")

    def _changes(self, release, files):
        """Name the files that differ from a pinned release, or None for a job that did not list them."""
        if not (self.objects.root / release).exists():
            return None

        def named(package, own):
            return {f"cluster_arc/{name}": pin for name, pin in package.items()} | (
                own if type(own) is dict else {f"adapter {own}": own})

        old, new = named(*self.objects.load(release)), named(*files)
        return sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))

    def view(self, s, turn):
        """The adapter's view of a turn, with raw handles instead of digests."""
        kept = s["sessions"].get(turn["role"]) if turn["session"] else None
        return Turn(
            id=turn["id"], role=turn["role"], kind=turn["kind"], number=turn["number"],
            attempt=turn["attempt"], profile=deepcopy(turn["profile"]),
            session=self.objects.read(turn["session"]).decode() if turn["session"] else None,
            position=self.objects.load(kept["position"]) if kept and kept["position"] else None,
            prompt=self.objects.read(turn["request"]), choices=self.rules.choices(s, turn),
            code=code(turn), folder=self.root / "turns" / turn["id"], work=Path(s["work"]),
            inbox=self.root / "turns" / turn["id"] / "inbox.jsonl",
            history=attachment(self, turn))

    # Conversations that move to another job

    def conversation(self, s, member):
        """Where a member's conversation ends. It must be complete, with nothing open."""
        require(member in self.rules.members(s) and member in s["sessions"],
                f"{member} has no conversation in {self.root.name} that can be copied now")
        require(member not in s["active"], f"{member} still has an open question")
        return s["sessions"][member]

    def copy_member(self, member, target, role):
        """Copy a conversation for a role of the job in target. The original stays here."""
        objects = Objects(target / "objects")
        with self.change() as (_, s):   # Nobody can ask the member in the meantime.
            kept = self.conversation(s, member)
            position = self.objects.load(kept["position"]) if kept["position"] else None
            session, position = self.adapter.fork(
                member, self.objects.read(kept["id"]).decode(), position, target, role)
            return dict(id=objects.save(session), counter=kept["counter"],
                        position=None if position is None else objects.save(position),
                        source=dict(job=self.root.name, role=member, receipt=s["receipt"]))

    # Files next to the journal

    def snapshot(self, s):
        return self.objects.tree(Path(s["work"]), s["plan"].get("ignore", IGNORED))

    def check_custody(self, *, publish=False):
        """Attempts that the journal does not know mean that an older copy was restored."""
        known = set()
        with Journal(self.path, self.rules) as journal:
            for row, _, s in journal.walk():
                if row["kind"] == "start":
                    known.add(row["data"]["id"])
                if publish:
                    self.publish(s)
        folders = {path.name for path in (self.root / "turns").iterdir() if path.name[0] != "."}
        require(folders <= known, "The journal is older than the attempts in this job. "
                "Restore the latest journal")
        if self.kind == "team":
            require(self.objects.tree(self.root / "inputs") == s["inputs"], "The inputs changed")

    def publish(self, s):
        """Write readable copies of new reports. The journal and objects stay authoritative."""
        entries = [*s["latest"].values(), *s.get("dispatches", ())[-1:], s["approval"]]
        for entry in entries:
            path = self.root / "reports" / entry["file"] if entry and entry.get("file") else None
            if path and entry.get("kind") != "ask" and not path.exists():
                put(path, self.objects.read(entry["report"]))

    def evidence(self, turn, *, retry=None, **about):
        """Save what an event is based on, with the digest of every file of the attempt."""
        files = self._files(turn["id"])
        if retry is not None:
            self._check_refusal(turn, retry, files)
        return self.objects.save(dict(about, attempt=turn["id"], files=files))

    def _files(self, attempt):
        folder = self.root / "turns" / attempt
        return scan(folder) if folder.exists() else {}

    def _check_refusal(self, turn, found=None, files=None):
        """Compare with the hold, using the exact scan about to be saved at commit."""
        if turn["status"] != "held":
            return
        held = self.objects.load(turn["held"])
        kept = held.get("outcome") or {}
        if isinstance(found, Refused) or kept.get("status") == "refused":
            if files is None:
                files = self._files(turn["id"])
            require(held["attempt"] == turn["id"] and held["files"].items() <= files.items(),
                    f"The evidence of attempt {turn['attempt']} has changed, so nothing is sent again. "
                    "Put it back, or drop the turn")
            if found is not None and kept.get("session") and kept.get("status") == "refused":
                require(isinstance(found, Refused) and found.session == kept["session"],
                        "The refusal already placed this request in a conversation")

    def _intact(self, ground):
        try:
            files = self.objects.load(ground["evidence"]).get("files", {})
            return files.items() <= self._files(ground["id"]).items()
        except (Hold, OSError):
            return False

    def doubt(self, s, turn):
        """Look again at what justifies another attempt of this turn. Say why it no longer does.

        This is about the last attempt that was sent. Those that were stopped before they
        went out left no files, and say nothing about the one before them.
        """
        refused, last = turn.get("refusal"), turn["attempt"] - 1
        for ground in reversed(turn["grounds"]):
            attempt = ground["attempt"]
            changed = f"The evidence of attempt {attempt} has changed, so nothing is sent again"
            if not self._intact(ground):
                return changed
            pending = refused and refused["id"] == ground["id"]
            if not pending and attempt != last:
                continue
            if not self.objects.load(ground["evidence"]).get("files"):
                last -= 1
                continue
            earlier = turn | dict(id=ground["id"], attempt=attempt, status="running")
            known = s
            if pending:
                # The adapter must see the original prompt and position, before the refusal.
                earlier |= dict(request=refused["request"], session=refused["session"])
                known = s | dict(sessions=s["sessions"] | {turn["role"]: dict(position=refused["position"])})
            if not ground["empty"] and self.adapter.recheck_limits:
                # A limited segment has already advanced the journal. Inspect
                # exactly what went out, never the newly composed continuation.
                evidence = self.objects.load(ground["evidence"])
                prior = capacity.original_request(self.view(known, earlier))
                try:
                    found = self.adapter.inspect(prior)
                except Exception as exc:
                    found = exc
                current = self.view(s, turn)
                if (evidence["files"] != self._files(ground["id"])
                        or not capacity.matches(self, found, current, ground["evidence"])
                        or found.session and turn["request"] == turn["task"]):
                    return changed
            else:
                found = self.explain(known, earlier)
            if isinstance(found, (Done, Running) + ((Continue, Limited) if ground["empty"] else ())):
                return f"Attempt {attempt} was not over or not empty after all"
            if ground["empty"]:
                if isinstance(found, (Unsent, Refused)):
                    received = found.session if isinstance(found, Refused) else None
                    expected = self.objects.read(turn["session"]).decode() if pending else None
                    if received != expected:
                        return f"Attempt {attempt} has conflicting evidence of delivery"
                if not self._intact(ground):    # The files may have changed during inspection.
                    return changed
        return None

    def capacity(self, role):
        """Ask for one provider status check on a limited attempt at the expected receipt."""
        return capacity.recheck(self, name(role), self.adapter.capacity)

    def post(self, s, note):
        """Put a new note into the inbox of a running attempt. The journal decides what is unread."""
        about = s["notes"][note]
        self._arrive(s, about["role"], dict(id=note, at=about["at"], text=self.objects.read(about["text"]).decode()))

    def _arrive(self, s, role, row):
        turn = s["active"].get(role)
        if turn and turn["status"] == "running":
            path = self.view(s, turn).inbox
            with open(os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "ab") as out:
                out.write(canonical(row) + b"\n")

    def reports(self):
        """The readable copies. A killed process may leave a hidden, unfinished file among them."""
        return sorted(path for path in (self.root / "reports").iterdir() if path.name[0] != ".")

    # Operator controls

    def pause(self):
        """Let running turns finish and start nothing new."""
        with self.change() as (journal, s):
            return s if s["paused"] else self.record(journal, s, "pause")

    def drain(self):
        """Pause and wait until the running turns have finished."""
        self.pause()
        with exclusive(self.root / "driver.lock", wait=True):
            s = self.state()
        require(s["paused"], "The job was resumed while it drained")
        if any(turn["status"] == "running" for turn in s["active"].values()):
            return self.run()   # Their driver died. In a paused job this only takes results in.
        return s

    def resume(self):
        with self.change() as (journal, s):
            s = self.record(journal, s, "resume") if s["paused"] else s
        return self.wake(s)

    def note(self, role, body, *, key=None, turn=None):
        """Tell a role something. It reads the note before its current turn counts, or with the next one.

        With the number of a turn, the note is for that turn only. With a key of your
        own the command can be repeated, and the note is still written once.
        """
        return self._tell(role, body, key, turn)

    def steer(self, role, body, *, key=None, turn=None):
        """Write a note that does not wait for others. A lead that waits for workers gets a turn now.

        A role at work reads it like any note, before its current turn counts. Nobody else
        can be steered. A pause, a held turn, a stopped round and max_turns still come first.
        """
        return self._tell(role, body, key, turn, wake=True)

    def _tell(self, role, body, key, turn, *, wake=False):
        if turn is not None:
            count(turn, 1)
        text = self.objects.save(_bytes(body, 16 << 10))
        with self.change() as (journal, s):
            old = s["notes"].get(key) if key is not None else None
            if old:
                target = old.get("target", old["number"] if old["only"] else None)
                require((old["role"], old["text"], target, old.get("wake", False)) ==
                        (role, text, turn, wake),
                        "That ID belongs to another note")
                return s
            active = s["active"].get(role)
            require(turn is None or active and active["number"] == turn,
                    f"{role} is not at turn {turn}" + (f" but at turn {active['number']}" if active else ""))
            ended = self.kind == "desk" or self.rules.summary(s)["finished"]
            require(active or not ended, f"{role} has no unfinished turn. Use ask")
            about = {} if key is None else dict(key=key)
            if wake:
                self._check_package(s, "steering")
                about["wake"] = True
            s = self.record(journal, s, "note", role=role, text=text, **about,
                            **({} if turn is None else dict(only=True)))
            self.post(s, list(s["notes"])[-1])
        return self.wake(s) if wake and not self.rules.closed(s, active) else s

    def clear(self, note, reason):
        return self._control("clear", note=note, evidence=self._vouched(reason))

    def _vouched(self, reason):
        return self.objects.save(dict(operator=text(reason, 4096)))

    def configure(self, plan):
        """Use a new plan for future turns. What swap and effort have set is part of the plan in force."""
        type(self.rules).check(plan)
        return self._configure(plan=plan)

    def swap(self, role, profile, *, history=False, include_inputs=False):
        """Give an idle seat of a drained job to a new agent, who starts a new conversation.

        With history, its first request has a log of what the old agent was asked and what it
        said. Your own questions, notes, goals and dispatches are only in it with include_inputs.
        Until the new agent has answered for the first time, another swap can change the choice.
        """
        from .views import verify
        require(type(history) is type(include_inputs) is bool and (history or not include_inputs),
                "Your inputs can only be shared as part of the history")
        with self._undriven() as (journal, _):
            # The caller may have edited the state returned by state(). Use the sealed cut.
            self._known = s = journal.replay()
            kept = outgoing(s, name(role))
            require(kept, f"{role} has no conversation to replace. "
                    f"Use {'enroll' if self.kind == 'desk' else 'configure'} to change its profile")
            data = dict(role=role, profile=deepcopy(profile), session=kept["id"],
                        position=kept["position"], history=None)
            self.rules.on_swap(s, data, None)       # Refuse before the adapter is asked for anything.
            self.check_release()
            require(verify(self)["receipt"] == s["receipt"], "The job changed during verification")
            self.adapter.check_profile(role, deepcopy(data["profile"]))
            if history:
                data["history"] = freeze(self, journal, role, kept, data["profile"], include_inputs)
            return self.record(journal, s, "swap", **data)

    def effort(self, role, level):
        """Set the effort of an idle worker for its next tasks. None goes back to that of its profile."""
        require(self.kind == "team", "Only a team has workers with an effort of their own")
        name(role)
        if level is not None:
            name(level)
        return self._configure(role=role, effort=level)

    def _configure(self, **data):
        with self.change() as (journal, s):
            if "effort" in data or {"worker_efforts", "worker_profiles"} & (
                    data["plan"].keys() | s["plan"].keys()):
                self._check_package(s, "setting worker effort")
            if "plan" in data:
                self._keep_seats(s, self.rules.apply(s, "configure", data, None))
            return self.record(journal, s, "configure", **data)

    def _keep_seats(self, s, after):
        """An older plan file must not take a seat from the agent that has it now."""
        ended = s["sessions"].keys() - after["sessions"].keys()
        backup = lambda state, role: self.rules.role(state, role).get("backup")
        undone = sorted(ended & s.get("swaps", {}).keys()) + [
            role for role in after["switched"] if backup(s, role) not in (None, backup(after, role))]
        require(not undone, f"This plan is not about the agent that has the seat of {', '.join(undone)} now. "
                "Edit the plan in force, which configure prints without a plan. To change the agent, use swap")

    def _check_package(self, s, purpose):
        """Older readers cannot replay newer fields. Call this under the same lock as the change.

        It neither imports nor starts any adapter.
        """
        known = (self.objects.root / s["release"]).exists()     # Early versions kept no list.
        require(known and self.objects.load(s["release"])[0] == package_release(),
                f"Use the job's pinned version or upgrade it before {purpose}")

    def upgrade(self, adapter=None, *, check=False, review=None):
        """Accept the installed code, or another adapter, for a paused job.

        Reaching this point means that the installed code replays the journal. With
        check, show what would change. The review in that answer stands for all of it.
        Given back, it makes sure that exactly this is accepted, and nothing newer.
        """
        loaded = _, stored, files = load_adapter(adapter or self.adapter_name, self.root)

        def preview(s):
            return dict(release=s["release"], installed=digest(files), adapter=stored,
                        receipt=s["receipt"], checkpoint=self.rules.checkpoint(s))

        if check:
            s = self.state()
            return preview(s) | dict(review=digest(preview(s)), changes=self._changes(s["release"], files),
                                     paused=s["paused"], driver=busy(self.root / "driver.lock"))
        self._given, self._loaded = adapter or self._given, loaded
        with self._undriven() as (journal, s):
            if review is not None:
                if review == s["reviewed"]:
                    return s    # accepted before, and the answer was lost
                require(review == digest(preview(s)), "This is not what was reviewed. Run upgrade --check again")
                self.objects.save(preview(s))
            return self.record(journal, s, "upgrade", source=s["release"], target=self.objects.save(files),
                               adapter=stored, **({} if review is None else dict(review=review)))

    def decide(self, choice, body):
        """Dispatch or approve as the arbiter of a team that leaves the seat to you."""
        with self.change() as (journal, s):
            s = self.record(journal, s, "decide", choice=choice, report=self.objects.save(_bytes(body)),
                            snapshot=self.snapshot(s))
            self.publish(s)
        return self.wake(s)

    # Attempts that nobody can explain

    def explain(self, s, turn):
        """Say what the evidence shows about an attempt. An error is returned like an answer."""
        if turn["status"] == "held" and "started" not in turn:
            return Unsent({"attempt": "held before it was sent"})
        if (self.root / "turns" / ("." + turn["id"])).exists():
            return Unsent({"adapter": "never called"})
        try:
            found = self.adapter.inspect(self.view(s, turn))
        except Exception as exc:
            found = exc
        if (found is None or isinstance(found, Exception)) and turn["status"] == "held":
            kept = self.objects.load(turn["held"]).get("outcome")
            return outcome(kept, self.view(s, turn)) if kept else found
        return found

    def _uncertain(self, role):
        """Find an attempt that has no driver to explain it."""
        s = self.state()
        turn = s["active"].get(name(role))
        require(turn, "This role has no unfinished turn")
        if turn["status"] == "running" and busy(self.root / "driver.lock"):
            raise Pending("The driver still works on this turn")
        require(turn["status"] != "limited", "This turn waits for a usage limit. Drop it to give up")
        require(turn["status"] in ("running", "held"), "This turn has not started")
        return s, turn

    def settle(self, role, *, check=False):
        """Accept what the evidence of an uncertain attempt shows."""
        from .driver import Driver
        s, turn = self._uncertain(role)
        found = self.explain(s, turn)
        if isinstance(found, Hold):
            raise found
        require(isinstance(found, (Done, Continue, Limited)),
                "The attempt still runs" if isinstance(found, Running) else
                "The evidence shows no usable result. Use retry or drop")
        if check:
            return dict(role=role, attempt=turn["id"], evidence=type(found).__name__.lower(),
                        leads_to=Driver(self).check(s, turn, found))
        self.check_release()
        return self.wake(Driver(self).absorb(role, turn["id"], found, strict=True))

    def retry(self, role, *, confirmed=None, check=False):
        """Send the original request again. Only proof or your word allows it.

        The adapter may prove that the attempt did nothing. Otherwise confirmed
        records why you know that it ended and that its effects are dealt with.
        """
        from .driver import Driver
        s = self.state()
        if role in s["active"]:
            s, turn = self._uncertain(role)
            if "started" not in turn:
                # Of course nothing came of it. What matters is why it was not sent.
                doubt = self.doubt(s, turn)
                require(not doubt, doubt)
        else:
            _, turn = self.rules.withdraw(s, name(role))
        self._check_refusal(turn)
        found = self.explain(s, turn)
        proven = isinstance(found, (Unsent, Refused))
        require(not isinstance(found, Running), "The attempt still runs. Interrupt it first")
        if role in s["active"] and isinstance(found, (Done, Continue, Limited)):
            try:
                Driver(self).check(s, turn, found)
            except Hold:
                pass    # The result is of no use, so your word is enough.
            else:
                raise Hold("The evidence holds a result. Use settle, or drop it")
        require(proven or confirmed,
                "Nothing proves that this attempt had no effect. Confirm it yourself, or drop it")
        if check or not proven:   # Proven retries check the final scan when they record the evidence.
            self._check_refusal(turn, found)
        if check:
            return dict(role=role, attempt=turn["id"],
                        evidence=type(found).__name__.lower() if proven else "confirmed")
        if proven and role in s["active"]:
            return self.wake(Driver(self).absorb(role, turn["id"], found, strict=True))
        # Taking a result back also takes back the conversation that this turn opened.
        opened = turn["session"] if role not in s["active"] and turn["fresh"] else None
        data = self.unsent(turn, found) if proven else dict(
            self._discard(turn, opened), evidence=self._vouched(confirmed), proven=False)
        return self.wake(self._control("retry", role=role, id=turn["id"], **data))

    def unsent(self, turn, found):
        """What to record about an attempt that provably did nothing."""
        opened = found.session if isinstance(found, Unsent) else None
        return dict(self._discard(turn, opened and self.objects.save(opened)), proven=True,
                    evidence=self.evidence(turn, retry=found, proof=found.proof))

    @staticmethod
    def _discard(turn, session):
        """What a retry gives up. It repeats the last request, but some turns have to start over."""
        over = turn["status"] == "settled" or session is not None and session == turn["session"]
        return dict(discard=session) | (dict(anew=True) if over and turn["request"] != turn["task"] else {})

    def drop(self, role, reason):
        """Give up on a turn, also on one that has not started. The job goes on from its current state."""
        from .driver import Driver
        s, text = self.state(), self._vouched(reason)
        turn = s["active"].get(name(role))
        if not turn or turn["status"] not in ("issued", "limited"):
            s, turn = self._uncertain(role)
            found = self.explain(s, turn)
            require(not isinstance(found, Running), "The attempt still runs. Interrupt it first")
            if turn.get("interrupted") and isinstance(found, Continue):
                return self.wake(Driver(self).cancel(role, turn["id"], found, reason))
        with self.change() as (journal, s):
            require(s["active"].get(role) == turn, "The attempt changed. Check status before dropping it")
            s = self.give_up(journal, s, turn, text)
        return self.wake(s)

    def give_up(self, journal, s, turn, evidence):
        """Drop a turn, and close the notes that were only for it."""
        s = self.record(journal, s, "drop", role=turn["role"], id=turn["id"], evidence=evidence)
        for key in bound_notes(s, turn):
            s = self.record(journal, s, "clear", note=key, evidence=evidence)
        return s

    def interrupt(self, role, *, force=False, key=None, turn=None):
        """Stop a running attempt. It goes on with the notes that wait for it, or ends.

        A question ends as interrupted. Other work is held until someone decides. With
        a key of your own the command can be repeated. It then reaches the same attempt
        again, or none if that one is over.
        """
        adapter = self.adapter
        # The lock stays closed until the adapter is done. So nothing can end this attempt in the
        # journal, or begin the next one, while the adapter reaches for it.
        with self.change() as (journal, s):
            found = s["active"].get(name(role))
            running = found is not None and found["status"] == "running"
            old = s["interrupts"].get(key) if key is not None else None
            if old:
                require(old["role"] == role and turn in (None, old["number"]),
                        "That ID belongs to another interrupt")
                if not running or found["id"] != old["id"]:
                    return s
            else:
                require(running, "This role has no running attempt")
                require(turn in (None, found["number"]),
                        f"{role} is not at turn {turn} but at turn {found['number']}")
                require(getattr(adapter.interrupt, "__func__", None) is not Adapter.interrupt,
                        "This adapter cannot interrupt a running turn")
                s = self.record(journal, s, "interrupt", role=role, id=found["id"],
                                **({} if key is None else dict(key=key)))
            if force or not old:
                self._arrive(s, role, dict(id=key, at=s["active"][role]["interrupted"], interrupt=True,
                                           force=force))
            try:
                adapter.interrupt(self.view(s, found), force)
            except Hold:
                # An attempt that has just ended by itself needs no interruption. One that has not
                # begun does, as long as there is a driver that may be about to begin it.
                over = (Done, Continue, Limited, Refused) + (
                    () if busy(self.root / "driver.lock") else (Unsent,))
                if not isinstance(self.explain(s, found), over):
                    raise
        return self.wake(s)

    def restore(self):
        """Put the working directory back to the last snapshot and keep what it replaces."""
        require(self.kind == "team", "Only a team records its working directory")
        with self._undriven() as (journal, s):
            require(all(turn["status"] != "running" for turn in s["active"].values()),
                    "Wait for running turns to settle")
            kept = self.root / f"replaced-{s['seq'] + 1:04d}"
            changed = self.objects.reset(s["snapshot"], Path(s["work"]), kept,
                                         s["plan"].get("ignore", IGNORED))
            require(changed, "The working directory already matches the last snapshot")
            return self.record(journal, s, "restore", evidence=self.objects.save(
                dict(replaced=changed, kept=kept.name)))

    # Questions and members

    def ask(self, role, body, *, key=None, profile="default"):
        """Queue a question. The same ID with the same question is only queued once."""
        key = label(key) if key is not None else "ask-" + secrets.token_hex(6)
        request = self.objects.save(_bytes(body))
        with self.change() as (journal, s):
            item = s["asks"].get(key)
            if item is None:
                s = self.record(journal, s, "ask", key=key, role=role, request=request,
                                profile=profile)
            else:
                require((item["role"], item["request"], item["profile"]) == (role, request, profile),
                        "That request ID belongs to another question")
        return key, s

    def answer(self, key, *, wait=False):
        """Return the answer to a question. Without one, Pending says why."""
        patience, limit = 0, None
        while True:
            driven = busy(self.root / "driver.lock")
            s = self.state()
            item = s["asks"].get(key)
            require(item, "No question with this ID")
            if item["status"] == "answered":
                return self.objects.read(item["answer"]).decode()
            require(item["status"] != "dropped", "This question was dropped")
            if item["status"] == "interrupted":
                raise Interrupted("This question was interrupted. There is no answer")
            turn = s["active"].get(item["role"])
            held = turn and turn["status"] == "held"
            require(not held or not wait, f"{item['role']} is held. Use settle, retry or drop")
            if not wait or s["paused"]:
                raise Pending("The job is paused. The question stays queued" if s["paused"]
                              else "No answer yet")
            patience = 0 if driven else patience + 1
            require(patience <= 30, "Nobody drives this job. Check driver.log and run start")
            if turn and turn["status"] == "limited" and turn["until"] != limit:
                limit = turn["until"]
                self.notify(dict(event="usage limit", role=item["role"], seconds=int(limit - self.clock())))
            (self.wait or time.sleep)(self.poll)

    def enroll(self, role, member):
        """Add a member to a desk. An existing conversation waits for admit."""
        return self._control("enroll", role=role, member=_sealed(self.objects, member))

    def admit(self, role):
        """Take over a member's conversation once its old writer is gone."""
        s = self.state()
        require(s.get("roster", {}).get(name(role), {}).get("session"),
                "This member brings no conversation")
        self.check_release()
        handle = self.objects.read(s["roster"][role]["session"]).decode()
        position = self.adapter.adopt(role, handle)
        kept = None if position is None else self.objects.save(position)
        return self.wake(self._control("admit", role=role, position=kept,
                                       evidence=self.objects.save(dict(adopted=position))))

    def retire(self, role, reason):
        """Give a member's conversation up. Its answers stay readable."""
        return self._control("retire", role=role, evidence=self._vouched(reason))

    def receive(self, raw):
        """Deliver an outside worker's return for the files adapter."""
        require(self.state()["adapter"] == "files", "This job's adapter collects its own returns")
        value = decode(raw)
        s = self.state()
        found = [turn for turn in s["active"].values()
                 if type(value) is dict and turn["id"] == value.get("id")]
        require(found and found[0]["status"] in ("running", "held"),
                "This return is for no unfinished attempt")
        outcome(value, self.view(s, found[0]))
        put(self.root / "turns" / found[0]["id"] / "return.json", raw)
        return self.wake(s)

    # Driving

    def run(self, *, once=False):
        """Drive the job here until it has nothing left to do."""
        from .driver import Driver
        return Driver(self).run(once=once)

    def start(self):
        """Drive the job in the background. It keeps running after a disconnect."""
        self.check_release()
        (self.root / "background").touch(mode=0o600)
        lock, log = self.root / "driver.lock", self.root / "driver.log"
        if busy(lock):
            return
        log.touch(mode=0o600)
        before = log.stat().st_size
        self.adapter.start([sys.executable, "-m", "cluster_arc", "run", str(self.root)], log)
        # A driver takes the lock, or has already said in the log why it stopped.
        for _ in range(500):
            if busy(lock):
                return
            if log.stat().st_size > before:
                return self._refused(log, before)
            time.sleep(0.02)
        raise Hold("The driver has not reported yet. Check driver.log")

    @staticmethod
    def _refused(log, before):
        """Pass on why a driver stopped at once. Nobody would look for the reason in its log."""
        with log.open("rb") as stream:
            stream.seek(before)
            last = stream.read().strip().rpartition(b"\n")[2]
        try:
            reason = decode(last)
        except Hold:
            return
        if type(reason) is dict and reason.keys() == {"hold"}:
            raise Hold(reason["hold"])

    def wake(self, s):
        """Bring the background driver back if a change gave it something to do."""
        if (self.root / "background").exists() and not s["paused"]:
            try:
                self.start()
            except (Hold, OSError) as exc:
                self.notify(dict(event="driver not started", reason=str(exc)))
        return s
