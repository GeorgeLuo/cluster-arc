"""What can be done with a job right now, for the menu of the tui.

An action has the name of its command and calls the same method of Job, so the same rules decide
when it is carried out. It never takes effect by itself. It asks for a text or for a yes first, and
it holds on to the turn or the decision that was on the screen when it was offered.
"""
from collections.abc import Callable
from dataclasses import dataclass, replace

from .messages import visible_text
from .panes import clean
from .records import Hold, Pending
from .team import CONTROLLERS


@dataclass(frozen=True)
class Action:
    letter: str             # in the menu. A command has the same one everywhere
    name: str
    about: str              # one line for the menu
    title: str              # the question, or what the text is for
    more: str = ""          # what to know before answering
    call: Callable | None = None    # call(job), or call(job, text) and a profile if there are any
    said: str = ""          # what has been done then
    text: str = ""          # "line" or "text" if it takes one. Otherwise a yes is enough
    empty: bool = False     # whether that text may be empty
    profiles: tuple = ()
    turn: dict | None = None        # only if the role still has this turn, in the same status
    expect: str | None = None       # only if nothing has happened since this receipt
    look: Callable | None = None    # look(job) reads the evidence and returns the action it allows
    among: tuple = ()       # one of these has to be chosen first


def offered(job, s, view, role=None):
    """List what can be done with a role and with the job. job only has to be readable."""
    return [*(_for_role(job, s, view, role) if role else ()), *_for_job(job, s, view)]


def _for_job(job, s, view):
    name, running = clean(job.root.name), any(turn["status"] == "running" for turn in s["active"].values())
    if view["state"] == "operator":
        yield Action("w", "dispatch", "write what the lead does next", f"Dispatch to the lead of {name}",
                     "You decide in place of an arbiter. The lead gets this word for word.",
                     lambda job, body: job.decide("dispatch", body.encode()), "Dispatched to the lead.",
                     text="text", expect=s["receipt"])
        if "approve" in job.rules.verdicts(s):
            yield Action("y", "approve", "accept the candidate and finish", f"Approve the candidate of {name}",
                         "You decide in place of an arbiter. Say what you have checked.",
                         lambda job, body: job.decide("approve", body.encode()), "Approved.",
                         text="text", expect=s["receipt"])
    if not view["driver"] and (running or view["state"] in ("ready", "limited")):
        yield Action("g", "start", "drive the job in the background", f"Start {name}?",
                     "Its agents begin to work. They go on when you leave this window.",
                     lambda job: job.start(), "Started a driver in the background.")
    if s["paused"]:
        yield Action("p", "resume", "let turns start again", f"Resume {name}?",
                     "A driver that worked in the background comes back.",
                     lambda job: job.resume(), "Resumed.")
    elif view["state"] != "finished":
        yield Action("p", "pause", "start no more turns", f"Pause {name}?",
                     "Running turns still finish. Nothing new starts until you resume the job.",
                     lambda job: job.pause(), "Paused.")


def _for_role(job, s, view, role):
    rules, turn = job.rules, s["active"].get(role)
    status, number = (turn["status"], turn["number"]) if turn else (None, None)
    stuck = status == "held" or status == "running" and not view["driver"]
    replaced = role in s.get("replacements", {})
    if stuck:
        yield _settle(role, turn)
    if stuck or (s["paused"] and not s["active"] and not replaced and role in s.get("unread", ())):
        yield _retry(s, role, turn)
    if stuck or status in ("issued", "limited"):
        yield Action("d", "drop", "give up on this turn", f"Drop turn {number} of {role}",
                     "Why? This is for the record, and no agent gets to see it.",
                     lambda job, why: job.drop(role, why), f"Dropped turn {number} of {role}.",
                     text="line", turn=turn)
    if profiles := rules.members(s).get(role):
        yield Action("a", "ask", "the answer appears here", f"Ask {role}",
                     "It answers in its own conversation. " + (
                         "The job is paused, so the question waits." if s["paused"] else
                         "" if view["driver"] else "This starts a driver in the background."),
                     lambda job, body, profile="default": _ask(job, role, body, profile),
                     f"Asked {role}. The answer appears among the messages.", text="text",
                     profiles=("default", *sorted(profiles.keys() - {"default"})) if len(profiles) > 1 else (),
                     expect=s["receipt"])
    if turn or not (job.kind == "desk" or view["finished"]):
        about = {None: "it reads this with its next turn", "running": "it reads this before its turn counts",
                 "held": "it reads this once you have settled the turn",
                 }.get(status, "it reads this with its next request")
        yield Action("n", "note", about, f"Note to {role}", about[0].upper() + about[1:] + ".",
                     lambda job, body: job.note(role, body.encode()), f"Recorded the note to {role}.",
                     text="text")
    if turn and status != "held" or not turn and rules.wakes(s, role):
        about = f"like a note, but only for turn {number}" if turn else "it gets a turn for this now"
        yield Action("t", "steer", about, f"Steer {role}", about[0].upper() + about[1:] + ".",
                     lambda job, body: job.steer(role, body.encode(), turn=number),
                     f"Recorded the steer to {role}.", text="text", expect=None if turn else s["receipt"])
    if status == "running":
        after = ("The question then ends without an answer" if turn["kind"] == "ask" else
                 "The turn is then held until you decide") + ", unless a note waits. With one, it goes on."
        yield Action("i", "interrupt", "stop it", f"Interrupt turn {number} of {role}?", after,
                     lambda job: job.interrupt(role, turn=number), f"Told {role} to stop.", turn=turn)
        if turn.get("interrupted"):
            yield Action("f", "interrupt --force", "stop it by force, if it does not react",
                         f"Stop turn {number} of {role} by force?", after,
                         lambda job: job.interrupt(role, turn=number, force=True),
                         f"Told {role} to stop, by force.", turn=turn)
    if job.kind == "team" and role not in (*CONTROLLERS, *s["switched"]) and not (turn or replaced):
        yield Action("e", "effort", "how hard it thinks about its next tasks", f"Effort of {role}",
                     "A level that its adapter knows. Leave it empty to go back to that of its profile.",
                     lambda job, level: job.effort(role, level or None), f"Set the effort of {role}.",
                     text="line", empty=True)
    if notes := [_clear(job, s, *item) for item in enumerate(view["open_notes"].get(role, ()), 1)]:
        yield Action("c", "clear", "close a note that no longer applies", f"Which note to {role}?",
                     among=tuple(notes))


def _settle(role, turn):
    def look(job):
        leads = job.settle(role, check=True)["leads_to"]
        return replace(action, look=None, more={
            "settle": "Its evidence holds a result, which will count like any other.",
            "continue": "Its evidence holds an answer, but the turn is not over. It will go on from there.",
            "limit": "Its evidence shows a usage limit. The turn will wait for that and then go on.",
        }.get(leads, f"Its evidence leads to this event: {leads}."))
    action = Action("s", "settle", "accept what its evidence shows", f"Settle turn {turn['number']} of {role}?",
                    call=lambda job: job.settle(role), said=f"Settled turn {turn['number']} of {role}.",
                    turn=turn, look=look)
    return action


def _retry(s, role, turn):
    """Send a request again, after an attempt that nobody can explain, or after a result nobody has read."""
    number = (turn or s["latest"][role])["number"]

    def look(job):
        # With a word to go by, the check tells whether that word is needed. It records nothing.
        if job.retry(role, check=True, confirmed="only a check")["evidence"] == "confirmed":
            return replace(action, look=None, text="line", call=lambda job, why: job.retry(role, confirmed=why),
                           more="Nothing proves that the attempt had no effect. If you know that it has ended, "
                                "and have dealt with what it did, say so here. No agent gets to see it.")
        return replace(action, look=None, more="It is proven that nothing came of the attempt.")
    action = Action("r", "retry", "send its request again" if turn else "take its result back, and ask again",
                    f"Retry turn {number} of {role}?", call=lambda job: job.retry(role),
                    said=f"{role} gets its request again.", turn=turn,
                    expect=None if turn else s["receipt"], look=look)
    return action


def _ask(job, role, body, profile):
    job.ask(role, body.encode(), profile=profile)
    try:
        job.start()
    except (Hold, Pending, OSError) as exc:     # The question is recorded, so this is no refusal of it.
        job.notify(dict(event="driver not started", reason=str(exc)))


def _clear(job, s, number, key):
    text = clean(visible_text(job.objects.read(s["notes"][key]["text"]).decode()))
    return Action(str(number) if number < 10 else "", key, text, f"Clear {key}",
                  "Why? This is for the record, and no agent gets to see it.",
                  lambda job, why: job.clear(key, why), f"Closed {key}.", text="line")
