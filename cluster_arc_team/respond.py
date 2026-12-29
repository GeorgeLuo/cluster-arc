"""Run one accepted inquiry under the host owner's exclusive lock.

The trusted adapter exposes only a preflight, a formatter and a single call.
Only positive proof of non-delivery permits another attempt after a quota wait.
"""
from dataclasses import dataclass
import time

from cluster_arc.records import canonical, require
from .inquiry import ANSWER_LIMIT, LIMIT, REASONS, active_key, answer, attempt, question


@dataclass(frozen=True)
class Capacity:
    proof: dict
    detected: int
    started: int | None = None
    reset: int | None = None
    unsubmitted: bool = False


@dataclass(frozen=True)
class Final:
    request: str
    attempt: str
    role: str
    session: str
    profile: dict
    prompt: str
    message: str
    body: bytes
    proof: dict
    phase: str
    verified: bool
    exit: int


@dataclass(frozen=True)
class Blocked:
    reason: str
    proof: dict


def _binding(item):
    return {k: item[k] for k in ("key", "request", "attempt")}


def _proof(db, item, proof):
    require(type(proof) is dict and proof, "Missing adapter proof")
    raw = canonical(dict(binding=_binding(item), proof=proof))
    require(len(raw) <= ANSWER_LIMIT, "Proof too large")
    return db.save(raw)


def _hold(db, state, item, refusal):
    require(refusal.reason in REASONS, "Unknown refusal")
    return db.append(state, "hold", **_binding(item), reason=refusal.reason,
                     evidence=_proof(db, item, refusal.proof))


def _finish(db, state, item, result):
    require(type(result) is Final, "Unknown reply")
    require(result.request == item["request"] and result.attempt == item["attempt"],
            "Unrelated return")
    answer(result.body)
    return db.append(state, "answer", **_binding(item), role=result.role,
                     session=result.session, profile=result.profile, prompt=result.prompt,
                     phase=result.phase, verified=result.verified, exit=result.exit,
                     message=result.message, output=db.save(result.body),
                     evidence=_proof(db, item, result.proof))


def respond(db, state, adapter, *, key=None, clock=time.time, sleep=time.sleep):
    """Own this admission until settlement. Never recover an orphan by re-sending.

    prepare() is pure. check() may observe a quota but cannot send the message.
    deliver() must check the actual recipient and own the one external call.
    """
    key = active_key(state, key)
    item = state["items"][key]
    require(item["status"] == "accepted" and item["number"] == 0,
            "Expected a fresh admission")
    member = state["members"][item["role"]]
    try:
        body = db.get(item["content"], LIMIT)
        question(body)
        while True:
            item = state["items"][key]
            observing = int(clock())
            result = adapter.check(item, member)
            if result is None:
                token = attempt(state, key)
                prompt = adapter.prepare(item, member, token, body)
                require(type(prompt) is bytes and 0 < len(prompt) <= ANSWER_LIMIT,
                        "Invalid outgoing message")
                state = db.append(state, "claim", key=key, request=item["request"],
                                  attempt=token, prompt=db.save(prompt))
                item = state["items"][key]
                observing = int(clock())
                result = adapter.deliver(item, member, prompt)
            if type(result) is Blocked:
                return _hold(db, state, item, result)
            if type(result) is not Capacity:
                return _finish(db, state, item, result)
            require(result.unsubmitted is True and observing <= result.detected <= int(clock()),
                    "Unproven capacity refusal")
            state = db.append(state, "capacity", **_binding(item),
                              evidence=_proof(db, item, result.proof), unsubmitted=True,
                              detected=result.detected, started=result.started, reset=result.reset)
            item = state["items"][key]
            while (remaining := item["until"] - clock()) > 0:
                sleep(remaining)
            state = db.append(state, "release", **_binding(item), now=int(clock()))
    except Exception:
        # A transport failure can still have reached the recipient. Even raw
        # exception text can contain the question or private transport details.
        current = db.replay()
        if current["items"][key] != state["items"][key]:
            raise
        item = current["items"][key]
        reason = "ambiguous" if item["status"] == "claimed" else "evidence"
        return _hold(db, current, item, Blocked(reason, {"unsettled": True}))
