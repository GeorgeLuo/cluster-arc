"""Scripted agents, a manual clock and jobs in disposable directories. No model is called."""
import contextlib
import copy
from pathlib import Path
import tempfile
import threading
import time
import unittest

from cluster_arc import Adapter, Done, Job
from cluster_arc.desk import SAMPLE as DESK
from cluster_arc.flow import SAMPLE as FLOW
from cluster_arc.journal import Journal
from cluster_arc.team import SAMPLE as TEAM

__all__ = ["Clock", "DESK", "FLOW", "JobTest", "Script", "TEAM", "done", "plan"]


def plan(sample, **changes):
    """Copy a sample plan. A double underscore reaches into nested mappings."""
    result = copy.deepcopy(sample)
    for path, value in changes.items():
        *parents, last = path.split("__")
        target = result
        for key in parents:
            target = target[key]
        target[last] = value
    return result


def done(choice=None, text="Report.", workers=("writer",), any_=False, told=None, **about):
    """Answer with a decision line, the way an agent would."""
    def answer(turn):
        body = text
        if choice == "assign":
            body = "\n".join(f"ARC TASK {name} {turn.code}\nWork on {name}." for name in workers)
        for name, note in (told or {}).items():
            body += f"\nARC NOTE {name} {turn.code}\n{note}"
        if any_:
            body += f"\nARC UNTIL ANY {turn.code}"
        if choice:
            body = f"ARC {choice.upper()} {turn.code}\n{body}"
        return Done(turn.session or f"{turn.role}-{turn.id[:8]}", turn.profile, body, **about)
    return answer


def routine(turn):
    """A cooperative team, or a flow that always takes its first result."""
    if turn.kind == "decision":
        first = {"arbiter": ("approve", "dispatch"), "lead": ("candidate", "assign", "stop")}
        choice = next(c for c in first[turn.role] if c in turn.choices)
        return done(choice, f"{choice} {turn.number}")(turn)
    return done(turn.choices[0] if turn.kind == "step" else None, f"From {turn.role}.")(turn)


class Script(Adapter):
    """Take each outcome from a table keyed by role, (role, number) or (role, number, attempt)."""

    def __init__(self, table=None, evidence=None):
        super().__init__(Path("/"))
        self.table, self.evidence = table or {}, evidence or {}
        self.calls, self.inspected, self.empty = [], [], []

    @staticmethod
    def pick(table, turn, default=None):
        for key in ((turn.role, turn.number, turn.attempt), (turn.role, turn.number), turn.role):
            if key in table:
                found = table[key]
                return found(turn) if callable(found) else found
        return default(turn) if default else None

    def run(self, turn, say):
        self.calls.append(turn)
        outcome = self.pick(self.table, turn, routine)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def inspect(self, turn):
        self.inspected.append(turn)
        outcome = self.pick(self.evidence, turn)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def meter(self, profile):
        return self.empty.pop(0) if self.empty else None

    def of(self, role):
        return [turn for turn in self.calls if turn.role == role]


class Clock:
    """Real time, plus whatever the test skips. Waiting skips ten minutes."""

    def __init__(self):
        self.ahead = self.waits = 0

    def __call__(self):
        return time.time() + self.ahead

    def wait(self, seconds):
        self.waits += 1
        self.ahead += 600
        time.sleep(0.001)


class JobTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.clock = Clock()

    def job(self, sample, table=None, evidence=None, name="job", **options):
        self.agents = Script(table, evidence)
        if sample["kind"] == "team":
            options.setdefault("goal", b"The goal.")
        return Job.create(self.base / name, sample, adapter=self.agents, clock=self.clock,
                          wait=self.clock.wait, **options)

    def reopen(self, job, adapter=None):
        return Job(job.root, adapter=adapter or self.agents, clock=self.clock, wait=self.clock.wait)

    def leave(self, job):
        """Drive until only outside turns are left, then stop the driver as Ctrl-C does."""
        threads, before = threading.active_count(), job.wait

        def wait(seconds):
            if threading.active_count() == threads:
                raise KeyboardInterrupt
            time.sleep(0.001)

        job.wait = wait
        with contextlib.suppress(KeyboardInterrupt):
            job.run()
        job.wait = before
        return job.state()

    def events(self, job, *kinds):
        with Journal(job.path, job.rules) as journal:
            return [row for row, _ in journal.events() if not kinds or row["kind"] in kinds]

    def kinds(self, job):
        return [row["kind"] for row in self.events(job)]
