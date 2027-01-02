"""Write example journals of this version. Every later version has to replay them.

    python3 tests/journals.py

Run it once for each staged version. It works in a new temporary directory and
refuses to touch files that a version already has. They hold invented agents and
texts only. test_history.py explains the rule.
"""
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1])]

from cluster_arc import (Continue, Job, Limited, Refused, Unsent, __version__,  # noqa: E402
                         duplicate)
from cluster_arc.journal import Journal
from cluster_arc.flow import Flow
from cluster_arc.records import digest  # noqa: E402
from support import DESK, FLOW, TEAM, Clock, Script, done, plan, routine  # noqa: E402

FOLDER = Path(__file__).resolve().with_name("journals")


class Examples:
    """Drive a few jobs through every event, the good ones and the bad ones."""

    def __init__(self, place):
        self.place, self.clock = place, Clock()

    def job(self, name, sample, table=None, evidence=None, **options):
        self.agents = Script(table, evidence)
        self.agents.fork = lambda role, session, position, target, new_role: (f"copy-{new_role}", position)
        self.agents.adopt = lambda role, session: {"end": 1}
        if sample["kind"] == "team":
            options.setdefault("goal", b"Write a short poem.")
        return Job.create(self.place / name, sample, adapter=self.agents, clock=self.clock,
                          wait=self.clock.wait, **options)

    def limit(self, **about):
        return lambda turn: Limited(int(self.clock()), reset=int(self.clock()) + 60, **about)

    @staticmethod
    def upgrade(job, agents, reviewed=False):
        job.pause()
        other = type("Changed", (Script,), {})(agents.table, agents.evidence)
        other.fork, other.adopt = agents.fork, agents.adopt
        job.upgrade(other, review=job.upgrade(other, check=True)["review"] if reviewed else None)
        job.resume()
        return other

    def flow(self):
        job = self.job("flow", plan(FLOW, max_turns=20), {
            ("author", 1, 1): Unsent({"exit": 2}), ("author", 1, 2): done("ok", resolved={"n1": "It has one."}),
            ("author", 2, 1): lambda turn: self.limit(session=turn.session)(turn),
            ("editor", 1, 1): OSError("lost"), ("editor", 2): done("revise", "Too long.")})
        job.note("author", b"Mention the date.")
        job.note("editor", b"Be strict.")
        job.run()
        job.drop("editor", "Its log is gone")
        job.clear("n2", "Said often enough")
        job.run()
        self.agents.table["author"] = OSError("lost")
        job.ask("author", b"Which version is best?", key="best")
        job.run()
        job.retry("author", confirmed="The process never began")
        self.agents.table["author"] = done(text="The second.")
        job.run()
        return job

    def team(self):
        work = lambda turn: (turn.work.joinpath(turn.role).write_text(f"{turn.number}"), routine(turn))[1]
        begun = threading.Barrier(3, timeout=60)    # All three are at work before anything goes wrong.
        table = {
            ("arbiter", 1, 1): done(text="Let us begin."), ("arbiter", 2): done("dispatch", "One verse is missing."),
            ("arbiter", 3): done("dispatch", "Drop the rule about rhymes."),
            ("lead", 1): done("assign", workers=("ann", "bob", "cid")), ("lead", 3): done("assign", workers=("ann",)),
            ("lead", 2, 1): lambda turn: Continue(turn.session, turn.profile, position={"end": 2}),
            ("lead", 4): done("stop", "Ann cannot go on."),
            "ann": work, "bob": work, "cid": work,
            ("ann", 1, 1): lambda turn: (begun.wait(), self.limit(session="ann-first")(turn))[1],
            ("ann", 2): done("stop", "The rules contradict each other."),
            ("bob", 1, 1): lambda turn: (begun.wait(), OSError("lost"))[1],
            ("cid", 1, 1): lambda turn: (begun.wait(), OSError("lost"))[1]}
        sample = plan(TEAM, roles__worker__backup={"model": "example-spare"}, max_turns=40)
        job = self.job("team", sample, table)
        self.agents.empty = [[{"name": "five hours", "remaining": 0, "reset": int(self.clock()) + 60}]]
        job.note("lead", b"Prefer short words.")
        job.run()
        (job.root / "work/scrap").write_text("left behind")
        job.restore()
        job.retry("bob", confirmed="It did nothing")
        job.drop("cid", "Not needed")
        job.run(once=True)
        self.agents = self.upgrade(job, self.agents)
        job.run()
        while job.state()["round"] < 3:
            job.run()
        return job

    def unread(self):
        """A result that nobody has read is taken back, then the team is approved."""
        job = self.job("unread", TEAM)
        self.agents.table[("writer", 1, 1)] = lambda turn: (job.pause(), done(text="No tools.")(turn))[1]
        job.run()
        job.retry("writer", confirmed="No command ran")
        job.configure(plan(TEAM, parallel=2))
        job.resume()
        job.run()
        job.ask("writer", b"What was hard?", key="hard")
        job.run()
        self.agents.table.clear()
        return job

    def notes(self):
        """Every way in which a note can reach a turn that already runs."""
        job = self.job("notes", plan(TEAM, roles__worker__backup={"model": "example-spare"}))
        self.agents.interrupt = lambda turn, force: None

        def during(text, then, stop=False):
            def attempt(turn):
                job.note(turn.role, text)
                if stop:
                    job.interrupt(turn.role)
                return then(turn)
            return attempt

        self.agents.table = {
            ("arbiter", 1, 1): during(b"Four lines.", routine), ("lead", 1): done("assign", workers=("ann", "bob")),
            ("ann", 1, 1): during(b"Use blue.", lambda turn: Continue("ann-1", turn.profile), stop=True),
            ("ann", 1, 2): during(b"No, green.", self.limit(session="ann-1")),
            ("bob", 1, 1): during(b"No rhymes.", done(text="Heard you.", heard=[f"n{i}" for i in range(1, 9)])),
            ("lead", 2, 1): lambda turn: during(b"Name the files.", self.limit(session=turn.session))(turn)}
        job.run()
        self.agents.table = {("bob", 2, 1): lambda turn: (job.pause(), Continue(turn.session, turn.profile))[1]}
        job.ask("bob", b"Why green?", key="why")
        job.run()
        return job

    def anew(self):
        """A result is taken back after a second segment, so its conversation is gone."""
        job = self.job("anew", TEAM)
        self.agents.table = {
            ("writer", 1, 1): lambda turn: (job.note("writer", b"Use blue."), Continue("w-1", turn.profile))[1],
            ("writer", 1, 2): lambda turn: (job.pause(), done(text="No tools.")(turn))[1]}
        job.run()
        job.retry("writer", confirmed="No command ran")
        job.resume()
        job.run()
        return job

    def rolling(self):
        """The lead goes on after the first return, writes to the other worker and waits for it."""
        job = self.job("rolling", TEAM)

        def second(turn):
            while job.state()["turns"]["lead"] < 2 or "lead" in job.state()["active"]:
                time.sleep(0.002)
            return routine(turn)

        self.agents.table = {("lead", 1): done("assign", workers=("ann", "bob"), any_=True), "bob": second,
                             ("lead", 2): done("wait", "Bob is not ready.", told={"bob": "Use blue."})}
        job.run()
        return job

    def stopped(self):
        """One question is stopped, one is refused, one gets a note of its own. Then the code changes."""
        job = self.job("stopped", DESK)
        self.agents.interrupt = lambda turn, force: None
        self.agents.table = {
            ("reviewer", 1, 1): lambda turn: (job.interrupt("reviewer", key="stop", turn=1),
                                              Continue("reviewer-1", turn.profile))[1],
            ("reviewer", 2, 1): Refused("signed out", session="reviewer-1"),
            ("reviewer", 3, 1): lambda turn: (job.note("reviewer", b"The first one.", key="first", turn=3),
                                              routine(turn))[1]}
        for key in ("one", "two", "three"):
            job.ask("reviewer", f"Question {key}?".encode(), key=key)
        job.run()
        job.retry("reviewer")
        job.run()
        self.upgrade(job, self.agents, reviewed=True)
        return job

    def seat(self):
        job = self.job("seat", plan(TEAM, roles__arbiter=None))
        job.decide("dispatch", b"Two verses, please.")
        job.run()
        job.decide("approve", b"Good.")
        return job

    def copy(self, source, desk):
        job = duplicate(source, self.place / "copy", b"Write another poem.", clock=self.clock,
                        wait=self.clock.wait, carry={"arbiter": (desk, "reviewer"), "writer": (source, "writer")})
        job.run()
        return job

    def desk(self):
        sample = plan(DESK, members__engineer={"session": "native-1", "profiles": {"default": {"model": "example"}}})
        job = self.job("desk", sample, {
            ("reviewer", 1, 1): lambda turn: Continue("reviewer-1", turn.profile), ("reviewer", 2, 1): OSError("lost")},
            {("reviewer", 2, 1): done(text="It is seven.", position={"end": 3})})
        job.admit("engineer")
        job.ask("reviewer", b"Remember seven.", key="one")
        job.ask("reviewer", b"Which number?", key="two", profile="careful")
        job.ask("engineer", b"Are you here?", key="three")
        job.run()
        job.settle("reviewer")
        job.enroll("second", {"profiles": {"default": {"model": "example"}}})
        job.enroll("reviewer", {"profiles": {"default": {"model": "example-new"}}})
        job.retire("engineer", "Works elsewhere")
        job.enroll("engineer", {"session": "native-1", "profiles": {"default": {"model": "example"}}})
        return job

    def swap(self):
        """The choice of a new agent is corrected. Another seat is given up instead of a first question."""
        job = self.job("swap", plan(DESK, members__second={"profiles": {"default": {"model": "example"}}}))
        for role in ("reviewer", "second"):
            job.ask(role, b"Which verse?", key=f"first-{role}")
        job.run()
        job.pause()
        job.swap("reviewer", {"model": "example-typo"})
        job.swap("reviewer", {"model": "example-new", "effort": "high"}, history=True, include_inputs=True)
        job.swap("second", {"model": "example-new"})
        job.retire("second", "Not needed any more")
        job.resume()
        job.ask("reviewer", b"Explain it.", key="next")
        job.run()
        return job

    def steer(self):
        """A lead that waits is steered. Then a worker gets an effort, a new agent, and a note before it starts."""
        job, steered = self.job("steer", plan(TEAM, roles__arbiter=None)), threading.Event()
        self.agents.table = {
            ("lead", 1): done("assign", workers=("ann", "bob")), ("bob", 1): lambda turn: (
                steered.wait(60), routine(turn))[1],
            ("lead", 2): lambda turn: (steered.set(), done("wait", "Bob goes on.")(turn))[1],
            ("lead", 4): lambda turn: (job.pause(), done("assign", workers=("ann",))(turn))[1]}

        def wait(seconds):
            s = job.state()
            if not s["notes"] and s["active"].get("bob", {}).get("status") == "running" and len(s["active"]) == 1:
                job.steer("lead", b"Keep it short.", key="short")
            self.clock.wait(seconds)

        job.wait = wait
        job.decide("dispatch", b"Two verses, please.")
        job.run()
        job.effort("ann", "high")
        job.pause()
        job.swap("ann", {"model": "example-new", "effort": "low"}, history=True)
        job.resume()
        job.decide("dispatch", b"A third verse, please.")
        job.run()
        job.note("ann", b"It should rhyme.")
        job.resume()
        job.run()
        job.decide("approve", b"Good.")
        return job


def early_reset(place):
    """An invented example with fixed times, paths and digests for replay."""
    path, rules = place / "early.sqlite", Flow()
    with patch("cluster_arc.journal.now", return_value="2030-01-01T00:00:00+00:00") as now:
        state = Journal.create(path, rules, digest("build"),
                               dict(run=digest("example"), adapter="demo", work="/work", plan=FLOW))
        with Journal(path, rules, readonly=False) as journal:
            role = rules.due(state)
            state = journal.record(state, "issue", dict(role=role, request=digest("request"), notes=[]))
            attempt = state["active"][role]["id"]
            state = journal.record(state, "start", dict(role=role, id=attempt))
            state = journal.record(state, "limit", dict(role=role, id=attempt, detected=1893456000,
                                   started=None, reset=1893459600, evidence=digest("limit"),
                                   session=None, position=None, usage=None))
            now.return_value = "2030-01-01T00:00:10+00:00"
            observation = dict(checked=1893456010, proof=digest("status"), available=True,
                               receipt=state["receipt"], release=state["release"], attempt=attempt)
            journal.record(state, "capacity_ready", dict(role=role, id=attempt, basis=digest("limit"),
                                                          observation=observation))
            return render(journal)


def render(journal):
    rows = [raw.decode() for raw, in journal.db.execute("select raw from events order by seq")]
    state = journal.replay()
    end = dict(state=state, checkpoint=journal.rules.checkpoint(state))
    return "\n".join([*rows, json.dumps(end, sort_keys=True)]) + "\n"


def record(place):
    """Run every example below an empty directory. Yield (name, events and final state as text)."""
    make = Examples(place)
    desk, unread = make.desk(), make.unread()
    jobs = dict(desk=desk, unread=unread, copy=make.copy(unread, desk), flow=make.flow(), team=make.team(),
                seat=make.seat(), notes=make.notes(), anew=make.anew(), rolling=make.rolling(),
                stopped=make.stopped(), swap=make.swap(), steer=make.steer())
    for name, job in jobs.items():
        with Journal(job.path, job.rules) as journal:
            yield name, render(journal)
    yield "capacity", early_reset(place)


def write(version=__version__, folder=FOLDER):
    """Add the files of one version. The files of a version are written once."""
    folder.mkdir(exist_ok=True)
    if found := sorted(folder.glob(f"{version}-*")):
        raise SystemExit(f"{version} has its examples already, such as {found[0].name}")
    with tempfile.TemporaryDirectory(prefix="cluster-arc-examples-") as place:
        for name, text in record(Path(place).resolve()):
            with (folder / f"{version}-{name}.txt").open("x") as out:
                out.write(text)


if __name__ == "__main__":
    write()
