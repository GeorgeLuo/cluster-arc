"""The same one-action boundary supports manual and continuous operation."""

import time

from .journal import action_id
from .records import Pending, exclusive, require


def describe(state):
    return {key: state.get(key) for key in (
        "rev", "phase", "paused", "step", "test", "review", "seq", "receipt", "intent"
    )}


def advance(db, release, actions, *, publish=None, bind=None, allowed=None):
    """Advance at most one action under the caller's transition lock.

    Bindings are captured only on first submission. A resumed adapter must
    reconcile the recorded key, even after a pause or a deployment change.
    """
    s = db.replay()
    if s["paused"] or s["phase"] not in actions or (allowed and not allowed(s)):
        return s, False
    if s["intent"] is None:
        intent = dict(phase=s["phase"], id=action_id(s), release=release)
        if bind:
            intent["assignment"] = bind(s)
        s = db.record("intent", intent, release, expected=s["receipt"])
        if publish:
            publish(s, release)
    receipt = s["receipt"]
    kind, result = actions[s["phase"]](s)
    require(kind not in {"pause", "resume", "intent", "retry"}
            and kind not in db.workflow.manual, "Action returned a control event")
    successor = db.record(kind, result, release, expected=receipt)
    if publish:
        publish(successor, release)
    return successor, True


def drive(root, step, *, once=False, delay=1, waiting=None, sleep=time.sleep):
    """Hold the driver lease across waits. Leave the control lock free to pause."""
    require(delay > 0, "Use a positive polling interval")
    last = None
    with exclusive(root / "driver.lock"):
        while True:
            try:
                with exclusive(root / "advance.lock"):
                    state, changed = step()
            except Pending as exc:
                if waiting and last != str(exc):
                    waiting(str(exc))
                if once:
                    return
                last = str(exc)
                sleep(delay)
                continue
            if once or not changed:
                return state
            last = None
