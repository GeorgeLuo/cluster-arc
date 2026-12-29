# Independent review across rounds

Use `cluster_arc_team.rounds.Rounds` for a persistent arbiter, an implementation
lead and named workers. The arbiter authors each dispatch and judges proposed
success. The lead assigns work and reports the outcome. The journal records
their decisions and checks the ordering, identity and evidence requirements.
It cannot decide whether a report is true.

## Start and inspect

```python
from contextlib import closing
from cluster_arc.records import digest
from cluster_arc_team.rounds import Rounds, due, ticket

profiles = {role: {"model": role, "effort": None}
            for role in ("arbiter", "lead", "worker")}
release = digest("example release")
with closing(Rounds("review.db", release, create=True)) as log:
    state = log.record("initialize", dict(
        run=digest("example run"), profiles=profiles,
        context=digest("authorized history"), snapshot=digest("initial inventory"),
        window=3600), release)
    role = due(state)
    key = ticket(state, role)
    state = log.append(state["receipt"], "claim",
        id=key, role=role, request=digest("exact request"), basis=state["basis"],
        by=None, after=None, session=None)

with closing(Rounds("review.db", release, readonly=True)) as reader:
    assert reader.replay() == state
    assert due(state) is None
```

Use a unique private directory. Each digest above represents an artifact the
host must retain and verify. Bind the initial context to a manifest containing
the exact source history, current instruction and supporting material. Delimit
historical conversation as data. A new role starts with no inherited identity.
The adapter should verify reception of the full input and retain that proof.

## Effect contract

Append with the current receipt under an exclusive admission lock. Each step
returns the new replayed state. The host must hold that lock across the final
pause check, claim, actual launch and start record. Release it while the
external work runs. Persist output bytes before appending their references.

| Event | Binding and effect |
| --- | --- |
| `claim` | Derive a ticket from the current head. Supply the exact request hash and basis. Controllers use the current basis and no parent. Workers require the active acknowledged lead ticket as `by` and the latest dispatch hash as basis. Set `after` to that role's prior ticket, if any. |
| `started` | Record the ticket, role, launch proof and exact configured profile. |
| `acknowledge` | Bind the exact request, basis, evidence and verified session digest to the ticket. Subsequent turns must use that session. Different roles must have distinct identities. |
| `fault` | Capture a task stop with evidence from an active role. Close new assignments immediately and retain outstanding returns. |
| `join` | The acknowledged lead joins the current nonempty worker report map and a verified work snapshot with no outstanding workers or fault. A new assignment invalidates this join. |
| `deliver` | Require the active acknowledged role and ticket, matching session and request, zero exit, explicit verification, action, evidence, report and snapshot. Only a candidate supplies a join digest. |
| `note` | Store a message digest for an authorized recipient. Lead-to-worker notes require the live lead ticket. A note alone cannot create work. |
| `pause`, `resume` | Stop or reopen admission. Already launched work can settle. A paused controller may return a checkpoint retaining its outstanding decision. |
| `stall` | Preserve a ticket and evidence when delivery or launch cannot be resolved. Pause and resume cannot clear this hold. Reconcile against independent evidence before any further effect. |

A lead can yield after an assignment. Only after all workers settle can the
lead continue. A worker returns a report or stop. A lead stop and a lead
candidate both go to the arbiter. A candidate must match the joined inventory.
The arbiter can issue a distinct corrective dispatch with the prior work
preserved. Only an independent approval of a joined candidate makes success
terminal. A corrected round requires its own worker evidence.

### Changing an adapter after a hold

Preserve the previous package, its receipts and all original output. Pause
admission and independently confirm that no effect is running. An `upgrade`
binds the current `source` release to a different `target` with an `evidence`
digest. Each unsettled ticket must already have a recorded stall. Reopen
the journal with the target release. Replay checks each historical release
in sequence. The adapter verifies both packages and the authority to change.

After a verified acknowledgment, a paused `reconcile` can settle the existing
ticket exactly once. Supply the original `held` digest, independent `evidence`
and a complete `delivery` object. Normal delivery checks still apply. A hold
alone never authorizes a new submission. An explicit `resume` is still needed
before the next action.

## Capacity and wakeups

Use `defer` for a verified exhausted meter before launch. It consumes no turn.
After an interrupted controller has actually settled, use `capacity` with the
known session digest and a proof of the interruption. Preserve pending work
and bind the next request to the same role. Never treat an uncertain effect
as proof of exhaustion.

Both holds cover the decision roles together. Times are positive integer
epoch seconds. Use a trustworthy window start plus the configured duration
or an explicit reset, observing the later boundary if both apply. If neither
is usable, wait a full window from detection. A release requires the matching
hold ticket, a clock at or beyond the boundary, and no operator pause.

A host can block on a control or completion notification with a deadline
only for capacity recovery. Recheck the journal after waking. `due` returns
no role for paused, in-flight, exhausted, stalled or completed work. An
unresolved claim survives process loss. Never infer a safe retry from an
empty output file, elapsed time or the absence of a local process.

See [the replay tests](../tests/test_rounds.py) for complete event payloads,
correction, follow-up, rejection, late returns and interruption examples.

## Retry a worker turn

On a team with the retry adapter installed, check the worker by role and
then retry it once. The team driver runs the original request.

~~~sh
./arc retry writer --check
./arc retry writer
./arc verify
~~~

The standalone form is `cluster-arc retry TEAM ROLE --site ADAPTER`.
Both forms take an optional `--head RECEIPT` to pin the current journal.
If the operator paused for this repair, supply `--pause PAUSE_RECEIPT`
on both commands. This selects the exact pause to release, even if a
maintenance upgrade has advanced the head. Never resume first. A site
that needs a paused upgrade can implement `--install` on the standalone
form. Pin both receipts for installation. It leaves the pause in place,
so recheck the new head before triggering the retry.

Only a fresh worker's first turn is eligible, after its coordinator yields.
The adapter must prove the previous attempt ended before any task actions,
the work is unchanged, no result reached a decision maker, and the actual
execution dependencies are available. Supported cases are a sole stalled
attempt before acknowledgment or a still-paused, unread reconciled return.
Task stops, ambiguous effects, previously retained workers, intervening
instructions and provider holds require separate handling.

The trusted site implements `retry(root, role, *, head, pause, check, install)`.
With the admission lock held, recheck the head and evidence and use
`cluster_arc_team.retry.preview` to validate the proposed event. A check
only inspects. Preserve all failed evidence separately, remove it from
reports and conversation inputs, and reserve an exact copy of the request.
Append one `retry` event to supersede the old attempt, reserve its replacement
and consume only the specified pause. Keep the role, profile, authorizing
assignment, receipt code, logical turn number and round. Use a new attempt
ticket and the original clean conversation boundary. No decision is due
until the replacement returns. Only its result can enter reports or a join.

After a disconnect, inspect the journal. A claimed or running replacement
already owns the turn. Never resubmit an uncertain request.
