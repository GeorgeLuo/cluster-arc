"""Drive a job. This is the only code that starts attempts and records results.

One process drives a job at a time. It holds driver.lock, while operators need
only the short control.lock, so a pause never waits for a model.
"""
from datetime import datetime
import fcntl
import threading
import traceback

from .adapters import Continue, Done, Limited, Running, Unsent, request
from .messages import Spool
from .packets import (Unreadable, compose, correction, read_decision, read_tasks, resumption,
                      takeover, worker_request)
from .records import Hold, Pending, directory, exclusive, put, require, scan, syncdir
from .team import RESERVED
from .turns import CORRECTIONS, RESENDS, code
from .usage import normalize

LONGEST_ANSWER = 4 << 20


class Driver:
    def __init__(self, job):
        self.job = job
        self.mine = {}          # attempts whose thread belongs to this process
        self.stopping = False
        self.failure = None     # an error outside any adapter, such as a full disk
        self.settled = threading.Event()

    # The loop

    def run(self, *, once=False):
        """Work until the job is finished, paused, held or has nothing left to do."""
        job, launched = self.job, False
        job.check_release()
        with exclusive(job.root / "driver.lock") as lease:
            job.check_custody(publish=True)
            while True:
                try:
                    if self.failure:
                        raise self.failure
                    self._collect()
                    with job.change() as (journal, s):
                        s = self._reissue(journal, s)
                        if not self.stopping and not (once and launched):
                            s = self._issue(journal, s)
                            launched |= self._launch(s)
                        if not self.mine and not self._expecting(s, once):
                            # Let go while the control lock keeps operators out. Whoever
                            # changes the job next then sees that nobody drives it.
                            fcntl.flock(lease, fcntl.LOCK_UN)
                            return s
                    self._rest()
                except KeyboardInterrupt:
                    if self.stopping or not self.mine:
                        raise
                    self.stopping = True
                    job.notify(dict(event="stopping", waiting_for=len(self.mine)))
                except Exception:
                    # Never abandon turns that this process started.
                    for thread in self.mine.values():
                        thread.join()
                    raise

    def _rest(self):
        if self.job.wait:
            self.job.wait(self.job.poll)
        else:
            self.settled.wait(self.job.poll)
            self.settled.clear()

    def _collect(self):
        """Take in results that arrived without a thread of ours, for example after a crash."""
        self.mine = {key: thread for key, thread in self.mine.items() if thread.is_alive()}
        s = self.job.state()
        for role, turn in s["active"].items():
            if turn["status"] == "running" and turn["id"] not in self.mine:
                outcome = self.job.explain(s, turn)
                if not isinstance(outcome, Running):
                    self.absorb(role, turn["id"], outcome)

    def _expecting(self, s, once):
        """Whether waiting can help without starting anything new."""
        return not self.stopping and any(
            turn["status"] == "running" or
            turn["status"] == "limited" and not once and not self.job.rules.closed(s, turn)
            for turn in s["active"].values())

    def _reissue(self, journal, s):
        """Bring limited turns back after the reset, or hand them to a backup now."""
        job = self.job
        for role, turn in list(s["active"].items()):
            if turn["status"] != "limited" or job.rules.closed(s, turn):
                continue
            now, request, backup = int(job.clock()), turn["request"], False
            if (turn["kind"] != "ask" and role not in s["switched"]
                    and job.rules.role(s, role).get("backup")):
                backup = True
                if turn["ran"]:
                    request = job.objects.save(takeover(job.objects.read(request).decode()))
            elif now < turn["until"]:
                continue
            elif turn["arrived"]:
                request = job.objects.save(
                    resumption(job.kind, "limit", job.rules.choices(s, turn), code(turn)))
            s = job.record(journal, s, "release", role=role, id=turn["id"], now=now,
                           request=request, backup=backup)
        return s

    def _issue(self, journal, s):
        """Compose and record the next turn, if the rules say that a role is due."""
        job, rules = self.job, self.job.rules
        role = rules.due(s)
        if role is None or rules.closed(s):
            return s
        about = {}
        if job.kind == "team":
            about["snapshot"] = job.snapshot(s) if role == "arbiter" else None
            require(role != "arbiter" or s["phase"] == "draft" or about["snapshot"] == s["snapshot"],
                    "The work changed after the last report. Run restore to put it back")
        text, notes = compose(job, s, role)
        return job.record(journal, s, "issue", role=role, request=job.objects.save(text),
                          notes=notes, **about)

    def _launch(self, s):
        """Start a thread for every issued turn that may run now."""
        room = s["plan"].get("parallel", 4) - len(self.mine)
        ready = [turn for turn in s["active"].values() if turn["status"] == "issued"
                 and turn["id"] not in self.mine and not self.job.rules.closed(s, turn)]
        for turn in ready[:max(0, room)]:
            thread = threading.Thread(target=self._attempt, args=(turn["role"], turn["id"]),
                                      daemon=True)
            self.mine[turn["id"]] = thread
            thread.start()
        return bool(ready)

    # One attempt

    def _attempt(self, role, key):
        try:
            job = self.job
            turn = job.state()["active"].get(role)
            limit = turn and self._empty_meter(turn["profile"])
            with job.change() as (journal, s):
                turn = s["active"].get(role)
                if not turn or turn["id"] != key or job.rules.closed(s, turn):
                    return
                if limit:
                    job.record(journal, s, "limit", role=role, id=key, **self._limited(turn, limit))
                    return
                view = job.view(s, turn)
                # As long as the folder has this name, the adapter was not called.
                ready = directory(job.root / "turns" / ("." + key))
                put(ready / "request.json", request(view))
                # Written before the effect. From here on only evidence can say
                # whether the attempt reached anyone.
                s = job.record(journal, s, "start", role=role, id=key)
                ready.rename(view.folder)
                syncdir(view.folder.parent)
            try:
                outcome = job.adapter.run(view, Spool(job, s, turn))
            except Exception as exc:
                outcome = exc
            if not isinstance(outcome, Running):
                self.absorb(role, key, outcome)
        except Exception as exc:
            self.failure = exc
        finally:
            self.settled.set()

    def _empty_meter(self, profile):
        """Read the meter without letting it get in the way. Unknown usage blocks nothing."""
        try:
            rows = [row for row in self.job.adapter.meter(profile) or () if row["remaining"] <= 0]
            if rows:
                started = [row["started"] for row in rows if row.get("started") is not None]
                resets = [row["reset"] for row in rows if row.get("reset") is not None]
                return Limited(int(self.job.clock()), started=max(started, default=None),
                               reset=max(resets, default=None), proof={"meter": rows})
        except Exception as exc:
            self.job.notify(dict(event="meter unavailable", error=type(exc).__name__))
        return None

    # Results

    def absorb(self, role, key, outcome, *, strict=False):
        """Record what became of an attempt. Anything unexplained holds the turn.

        With strict, an operator is asking and an unusable outcome is an error.
        """
        job = self.job
        with job.change() as (journal, s):
            turn = s["active"].get(role)
            if not turn or turn["id"] != key:
                return s
            try:
                if isinstance(outcome, Exception):
                    raise outcome
                kind, data = self._event(s, turn, outcome)
                s = job.record(journal, s, kind, role=role, id=key, **data)
            except Exception as exc:
                if strict or turn["status"] == "held":
                    raise
                s = job.record(journal, s, "hold", role=role, id=key,
                               evidence=self._evidence(turn, error=_describe(exc)))
            job.publish(s)
            return s

    def _evidence(self, turn, **about):
        folder = self.job.root / "turns" / turn["id"]
        files = scan(folder) if folder.exists() else {}
        return self.job.objects.save(dict(about, attempt=turn["id"], files=files))

    def _event(self, s, turn, outcome):
        """Turn an adapter's outcome into the one event it justifies."""
        if isinstance(outcome, Limited):
            started = int(datetime.fromisoformat(turn["started"]).timestamp())
            require(started <= outcome.detected <= int(self.job.clock()) + 1,
                    "The usage limit was not observed during this attempt")
            return "limit", self._limited(turn, outcome)
        if isinstance(outcome, Continue):
            return "continue", self._answered(turn, outcome) | dict(
                unreadable=False, evidence=self._evidence(turn, proof=outcome.proof),
                request=self.job.objects.save(resumption(
                    self.job.kind, "segment", self.job.rules.choices(s, turn), code(turn))))
        if isinstance(outcome, Unsent):
            require(turn["unsent"] < RESENDS, "This attempt never ran, like the ones before it")
            return "retry", self.job.unsent(outcome)
        require(isinstance(outcome, Done), "Nothing explains how this attempt ended")
        require(type(outcome.text) is str and outcome.text.strip()
                and len(outcome.text.encode()) <= LONGEST_ANSWER, "There is no usable final answer")
        shared = self._answered(turn, outcome)
        evidence = dict(proof=outcome.proof, answer=self.job.objects.save(outcome.text))
        try:
            choice, body, tasks = self._decision(s, turn, outcome)
        except Unreadable as exc:
            require(turn["corrections"] < CORRECTIONS, f"The answer is unreadable: {exc}")
            text = correction(self.job.kind, exc, self.job.rules.choices(s, turn), code(turn))
            return "continue", shared | dict(unreadable=True, request=self.job.objects.save(text),
                                             evidence=self._evidence(turn, **evidence))
        data = shared | dict(report=self.job.objects.save(body),
                             evidence=self._evidence(turn, **evidence))
        if outcome.resolved:
            data["resolved"] = {note: self.job.objects.save(str(why))
                                for note, why in outcome.resolved.items()}
        if choice:
            data["choice"] = choice
        if turn["kind"] in ("decision", "work"):
            data["snapshot"] = self._quiet_snapshot(s, turn, choice)
        if tasks:
            data["tasks"] = {}
            for worker, task in tasks.items():
                text, notes = worker_request(self.job, s, worker, task)
                data["tasks"][worker] = dict(request=self.job.objects.save(text), notes=notes)
        return "settle", data

    def _answered(self, turn, outcome):
        require(type(outcome.session) is str and 0 < len(outcome.session) <= 4096,
                "The adapter did not identify the conversation")
        return dict(session=self.job.objects.save(outcome.session), profile=outcome.profile,
                    position=self._position(outcome), usage=self._usage(outcome))

    def _position(self, outcome):
        return None if outcome.position is None else self.job.objects.save(outcome.position)

    def _usage(self, outcome):
        """A broken counter must not cost a finished turn. It counts as unmeasured."""
        try:
            if outcome.usage is not None:
                normalize(outcome.usage)
            return outcome.usage
        except Hold:
            self.job.notify(dict(event="unusable usage report"))
            return None

    def _limited(self, turn, outcome):
        session = outcome.session and self.job.objects.save(outcome.session)
        return dict(detected=outcome.detected, started=outcome.started, reset=outcome.reset,
                    session=session, position=self._position(outcome), usage=self._usage(outcome),
                    evidence=self._evidence(turn, proof=outcome.proof))

    def _decision(self, s, turn, outcome):
        choices = self.job.rules.choices(s, turn)
        if not choices:
            return None, outcome.text, None
        body, tasks = outcome.text, outcome.tasks
        if outcome.choice is not None:
            choice = outcome.choice
            if choice not in choices:
                raise Unreadable(f"{choice} is not one of the choices now")
        else:
            default = "return" if turn["kind"] == "work" else (
                choices[0] if turn["kind"] == "step" and len(choices) == 1 else None)
            choice, body = read_decision(outcome.text, code(turn), choices, default)
        if choice == "assign" and turn["kind"] == "decision":
            if tasks is None:
                tasks = read_tasks(body, code(turn), RESERVED)
            if not tasks or set(tasks) & set(RESERVED):
                raise Unreadable("it names no worker or uses a reserved name")
            return choice, body, tasks
        return choice, body, None

    def _quiet_snapshot(self, s, turn, choice):
        """Snapshot the work unless another worker is still changing it."""
        others = [t for role, t in s["active"].items() if role != turn["role"]
                  and not (choice == "stop" and t["status"] in ("issued", "limited"))]
        return None if others else self.job.snapshot(s)


def _describe(exc):
    """Keep the reason for a hold in private evidence, without values from the frames."""
    where = [[frame.filename.rsplit("/", 1)[-1], frame.name, frame.lineno]
             for frame in traceback.extract_tb(exc.__traceback__)]
    return dict(type=type(exc).__name__, where=where,
                message=str(exc) if isinstance(exc, (Hold, Pending)) else None)
