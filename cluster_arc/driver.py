"""Drive a job. This is the only code that starts attempts and records results.

One process drives a job at a time. It holds driver.lock, while operators need
only the short control.lock, so a pause never waits for a model.
"""
from copy import deepcopy
from datetime import datetime
import fcntl
import threading
import traceback

from . import history
from .adapters import Continue, Done, Limited, Refused, Running, Unsent, request, returned
from .messages import Spool
from .packets import (LIMIT, NOTED, REFUSED, SEGMENT, UNREADABLE, Unreadable, check_plan, compose,
                      follow_up, read_decision, read_plan, takeover, with_notes, worker_request)
from .records import (Hold, Pending, canonical, directory, exclusive, holds, now, put, require,
                      syncdir)
from .team import RESERVED
from .turns import CORRECTIONS, RESENDS, bound_notes, code, late_notes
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
                    require(holds(lease, job.root / "driver.lock"),
                            "The driver lock was replaced. Another driver may be at work")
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
            if turn["kind"] == "work" and s["fault"]:
                # The round is over for everyone. Neither a reset nor a backup is worth waiting for.
                s = job.give_up(journal, s, turn, job.objects.save(dict(round="stopped by a worker")))
                continue
            moment, change, backup = int(job.clock()), dict(request=turn["request"]), False
            if (turn["kind"] != "ask" and role not in s["switched"]
                    and job.rules.role(s, role).get("backup")):
                backup = True
                if turn["ran"] or turn["request"] != turn["task"]:
                    notes = late_notes(s, turn)
                    known = [key for key in turn["noted"] if not s["notes"][key]["closed"]]
                    change = self._with(notes, takeover(job, s, turn, [*known, *notes]))
            elif moment < turn["until"]:
                continue
            elif turn["arrived"]:
                change = self._go_on(s, turn, LIMIT)
            s = job.record(journal, s, "release", role=role, id=turn["id"], now=moment,
                           backup=backup, **change)
        return s

    def _issue(self, journal, s):
        """Compose and record the next turn, if the rules say that a role is due."""
        job, rules = self.job, self.job.rules
        role = rules.due(s)
        if role in (None, "lead") and job.kind == "team":
            # A restricted ruleset may project a scheduled lead check as due
            # in older journals. Respect its earliest time in either case.
            when = rules.check_at(s)
            if when is not None:
                if job.clock() < when:
                    return s
                role = "lead"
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
        """Start a thread for every issued turn that may run now.

        The plan limits how many workers run in parallel, also counting those that an earlier
        driver left running. Nobody else waits for them.
        """
        room = s["plan"].get("parallel", 4) - sum(
            turn["kind"] == "work" and (turn["status"] == "running" or turn["id"] in self.mine)
            for turn in s["active"].values())
        ready = [turn for turn in s["active"].values() if turn["status"] == "issued"
                 and turn["id"] not in self.mine and not self.job.rules.closed(s, turn)]
        workers = [turn for turn in ready if turn["kind"] == "work"]
        for turn in [*workers[:max(0, room)], *(turn for turn in ready if turn["kind"] != "work")]:
            thread = threading.Thread(target=self._attempt, args=(turn["role"], turn["id"]),
                                      daemon=True)
            self.mine[turn["id"]] = thread
            thread.start()
        return bool(ready)

    # One attempt

    def _attempt(self, role, key):
        try:
            job = self.job
            s = job.state()
            turn = s["active"].get(role)
            limit = turn and self._empty_meter(turn["profile"])
            trouble = turn and self._trouble(s, turn)
            with job.change() as (journal, s):
                turn = s["active"].get(role)
                if not turn or turn["id"] != key or job.rules.closed(s, turn):
                    return
                if trouble:
                    job.record(journal, s, "hold", role=role, id=key,
                               evidence=job.evidence(turn, error=_describe(trouble)))
                    return
                if limit:
                    job.record(journal, s, "limit", role=role, id=key, **self._limited(turn, limit))
                    return
                start = dict(role=role, id=key, **self._changed(s, turn))
                turn = job.rules.on_start(s, start, now())["active"][role]
                view = job.view(s, turn)
                # As long as the folder has this name, the adapter was not called.
                ready = directory(job.root / "turns" / ("." + key))
                put(ready / "request.json", request(view))
                # Written before the effect. From here on only evidence can say
                # whether the attempt reached anyone.
                s = job.record(journal, s, "start", **start)
                ready.rename(view.folder)
                syncdir(view.folder.parent)
            spool = Spool(job, s, turn)
            try:
                outcome = job.adapter.run(view, spool)
            except Exception as exc:
                outcome = exc
            if not isinstance(outcome, Running):
                self.absorb(role, key, outcome, progress=spool.receipt())
        except Exception as exc:
            self.failure = exc
        finally:
            self.settled.set()

    def _trouble(self, s, turn):
        """Look again at what this attempt rests on. Return the reason why it must not go out."""
        try:
            doubt = self.job.doubt(s, turn)
            require(not doubt, doubt)
            history.check(self.job, s, turn)
        except Exception as exc:
            return exc
        return None

    def _changed(self, s, turn):
        """What is new in a request that goes out now: the history of a seat, and late notes."""
        text, notes = history.first_request(self.job, s, turn), late_notes(s, turn)
        if text is None and not notes:
            return {}
        text = text or self.job.objects.read(turn["request"]).decode()
        return self._with(notes, with_notes(self.job, s, text, notes))

    def _empty_meter(self, profile):
        """Read the meter without letting it get in the way. Unknown usage blocks nothing."""
        try:
            rows = [row for row in self.job.adapter.meter(deepcopy(profile)) or () if row["remaining"] <= 0]
            if rows:
                started = [row["started"] for row in rows if row.get("started") is not None]
                resets = [row["reset"] for row in rows if row.get("reset") is not None]
                return Limited(int(self.job.clock()), started=max(started, default=None),
                               reset=max(resets, default=None), proof={"meter": rows})
        except Exception as exc:
            self.job.notify(dict(event="meter unavailable", error=type(exc).__name__))
        return None

    # Results

    def absorb(self, role, key, outcome, *, strict=False, progress=None):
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
                kind, data = self._event(s, turn, outcome, strict, progress)
                before, s = s, job.record(journal, s, kind, role=role, id=key, **data)
                for note in s["notes"].keys() - before["notes"].keys():
                    job.post(s, note)
            except Exception as exc:
                if strict or turn["status"] == "held":
                    raise
                s = job.record(journal, s, "hold", role=role, id=key, evidence=job.evidence(
                    turn, error=_describe(exc), **self._kept(turn, outcome)))
            job.publish(s)
            return s

    def cancel(self, role, key, outcome, reason):
        """Give up on a turn that stopped on request. Its conversation is kept."""
        job = self.job
        with job.change() as (journal, s):
            turn = job.rules.active(s, dict(role=role, id=key), "running", "held")
            return job.record(journal, s, "cancel", role=role, id=key, **dict(
                self._answered(turn, outcome), **self._heard(s, turn, outcome),
                evidence=job.evidence(turn, proof=outcome.proof, operator=reason)))

    def check(self, s, turn, outcome):
        """Name the event that an outcome would justify now, or raise the reason why there is none."""
        kind, data = self._event(s, turn, outcome, True)
        self.job.rules.apply(s, kind, dict(data, role=turn["role"], id=turn["id"]), now())
        return kind

    @staticmethod
    def _kept(turn, outcome):
        """Keep a result that could not be used. The adapter may be unable to show it again."""
        try:
            kept = returned(outcome, turn["id"])
            canonical(kept)
            return dict(outcome=kept)
        except Exception:
            return {}

    def _with(self, notes, text):
        """A saved request, and the notes in it. An event without notes does not mention them."""
        return dict(request=self.job.objects.save(text)) | (dict(notes=notes) if notes else {})

    def _go_on(self, s, turn, lead, heard=()):
        """Write the next request of a turn. It carries every note that came late for the turn."""
        notes = [key for key in late_notes(s, turn) if key not in heard]
        return self._with(notes, follow_up(self.job, s, turn, lead, notes))

    def _event(self, s, turn, outcome, strict, progress=None):
        """Turn an adapter's outcome into the one event it justifies."""
        if isinstance(outcome, Limited):
            started = int(datetime.fromisoformat(turn["started"]).timestamp())
            require(started <= outcome.detected <= int(self.job.clock()) + 1,
                    "The usage limit was not observed during this attempt")
            return "limit", self._limited(turn, outcome, progress) | self._heard(s, turn, outcome)
        if isinstance(outcome, (Unsent, Refused)):
            return self._empty(s, turn, outcome, strict)
        require(isinstance(outcome, (Continue, Done)), "Nothing explains how this attempt ended")
        heard = self._heard(s, turn, outcome)
        waiting = [key for key in late_notes(s, turn) if key not in heard.get("heard", ())]
        if isinstance(outcome, Continue):
            shared = self._answered(turn, outcome) | heard | dict(
                evidence=self.job.evidence(turn, proof=outcome.proof, progress=progress))
            stopped = dict(stopped=True) if turn.get("interrupted") else {}
            if stopped and not waiting and not strict:
                # Nobody asked for more, so a question ends here and the next one can begin.
                require(turn["kind"] == "ask", "It was interrupted, and no note says how to go on")
                return "cancel", shared
            return "continue", shared | stopped | dict(
                unreadable=False, **self._go_on(s, turn, SEGMENT, **heard))
        require(type(outcome.text) is str and outcome.text.strip()
                and len(outcome.text.encode()) <= LONGEST_ANSWER, "There is no usable final answer")
        shared, about = self._answered(turn, outcome) | heard, dict(
            proof=outcome.proof, progress=progress, answer=self.job.objects.save(outcome.text))

        def goes_back(lead, unreadable):
            return "continue", shared | dict(evidence=self.job.evidence(turn, **about), unreadable=unreadable,
                                             **self._go_on(s, turn, lead, **heard))

        if waiting:
            # No result counts before the role has read what the operator told it meanwhile.
            return goes_back(NOTED, False)
        try:
            choice, body, plan = self._decision(s, turn, outcome)
        except Unreadable as exc:
            require(turn["corrections"] < CORRECTIONS, f"The answer is unreadable: {exc}")
            return goes_back(UNREADABLE.format(exc), True)
        if plan.get("tasks"):
            about["tasks"] = plan["tasks"]  # The requests also hold what the packets add.
        data = shared | dict(evidence=self.job.evidence(turn, **about), report=self.job.objects.save(body))
        resolved = {note: self.job.objects.save(str(why)) for note, why in (outcome.resolved or {}).items()}
        # A note to one turn or question ends with it.
        resolved |= dict.fromkeys(bound_notes(s, turn), data["report"])
        if resolved:
            data["resolved"] = resolved
        if choice:
            data["choice"] = choice
        if turn["kind"] in ("decision", "work"):
            data["snapshot"] = self._quiet_snapshot(s, turn, choice)
        for worker, task in plan.get("tasks", {}).items():
            text, notes = worker_request(self.job, s, worker, task)
            data.setdefault("tasks", {})[worker] = dict(request=self.job.objects.save(text), notes=notes)
        if plan.get("told"):
            data["told"] = {worker: self.job.objects.save(text) for worker, text in plan["told"].items()}
        if plan.get("until") == "any":
            data["until"] = "any"
        return "settle", data

    def _empty(self, s, turn, outcome, strict):
        """Repeat an attempt that provably did nothing, or go on if its request had arrived."""
        if isinstance(outcome, Refused):
            require(strict, f"The provider refused it: {outcome.reason}. Solve that, then use retry")
            if outcome.session:
                return "continue", dict(
                    session=self.job.objects.save(outcome.session), profile=turn["profile"], usage=None,
                    position=self._position(outcome), unreadable=False, refused=True,
                    evidence=self.job.evidence(turn, retry=outcome, proof=outcome.proof),
                    **self._go_on(s, turn, REFUSED))
        require(strict or not turn.get("interrupted"), "It was interrupted before it began")
        require(strict or turn["unsent"] < RESENDS, "This attempt never ran, like the ones before it")
        return "retry", self.job.unsent(turn, outcome)

    def _answered(self, turn, outcome):
        require(type(outcome.session) is str and 0 < len(outcome.session) <= 4096,
                "The adapter did not identify the conversation")
        return dict(session=self.job.objects.save(outcome.session), profile=outcome.profile,
                    position=self._position(outcome), usage=self._usage(outcome))

    @staticmethod
    def _heard(s, turn, outcome):
        """Notes that a live adapter passed on. A wrong list must not cost a finished turn."""
        named = outcome.heard if outcome.session and isinstance(outcome.heard, (list, tuple)) else ()
        heard = [key for key in late_notes(s, turn) if key in named]
        return dict(heard=heard) if heard else {}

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

    def _limited(self, turn, outcome, progress=None):
        session = outcome.session and self.job.objects.save(outcome.session)
        return dict(detected=outcome.detected, started=outcome.started, reset=outcome.reset,
                    session=session, position=self._position(outcome), usage=self._usage(outcome),
                    evidence=self.job.evidence(turn, proof=outcome.proof, progress=progress))

    def _decision(self, s, turn, outcome):
        choices = self.job.rules.choices(s, turn)
        if not choices:
            return None, outcome.text, {}
        body = outcome.text
        if outcome.choice is not None:
            choice = outcome.choice
            if choice not in choices:
                raise Unreadable(f"{choice} is not one of the choices now")
        else:
            default = "return" if turn["kind"] == "work" else (
                choices[0] if turn["kind"] == "step" and len(choices) == 1 else None)
            choice, body = read_decision(outcome.text, code(turn), choices, default)
        if turn["kind"] != "decision" or choice not in ("assign", "wait"):
            return choice, body, {}
        tasks, told, until = read_plan(body, code(turn))
        if outcome.choice is not None:
            # Decided through a tool. The text may still have the tasks in it.
            tasks, told, until = outcome.tasks or tasks, outcome.told or told, outcome.until
        if not (type(tasks) is type(told) is dict and until in ("all", "any")):
            raise Unreadable("its plan is not in the agreed form")
        check_plan(choice, tasks, told, RESERVED, turn["busy"])
        return choice, body, dict(tasks=tasks, told=told, until=until)

    def _quiet_snapshot(self, s, turn, choice):
        """Snapshot the work unless somebody else may still change it."""
        ended = self.job.rules.idle(s) if turn["kind"] == "work" and choice == "stop" else ()
        return None if s["active"].keys() - {turn["role"], *ended} else self.job.snapshot(s)


def _describe(exc):
    """Keep the reason for a hold in private evidence, without values from the frames."""
    where = [[frame.filename.rsplit("/", 1)[-1], frame.name, frame.lineno]
             for frame in traceback.extract_tb(exc.__traceback__)]
    return dict(type=type(exc).__name__, where=where,
                message=str(exc) if isinstance(exc, (Hold, Pending)) else None)
