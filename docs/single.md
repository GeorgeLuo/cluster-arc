# Transfer a single retained member

Use this when one existing conversation, its inbox and its private history
must survive a change of controller. The original history stays authoritative.
A separate membership journal records who owns the writer, which request is
active and which answers the operator can read.

## Operator sequence

Use a trusted local adapter for the selected member. These examples use a
site-installed command named `arc`. The equivalent portable form is
`cluster-arc single --site /path/to/trusted_adapter.py COMMAND ...`. The adapter
runs with the caller's authority. For a protected deployment, use a sealed
command with a fixed adapter and a private store.

1. During the last source turn, run `arc register`. Save the returned
   `receipt`. Registration binds the opening and preceding chain without
   starting the member. Keep the previous controller's records intact.
2. Allow that exact turn to commit and the previous owner to detach. Keep
   the previous launcher offline. A later source turn, a changed identity
   or an occupied writer prevents takeover.
3. From the authorized operator account, check eligibility and take over once.

~~~sh
arc takeover --expect "$receipt" --check
arc takeover --expect "$receipt"
arc wait takeover
arc verify
~~~

The check has no activation effect. The first committed answer must be the
retained member's acknowledgment bound to the final source checkpoint.
Confirm `acknowledged`, `proof_turn`, the verified site ownership evidence and
the expected member in `members`. A registration, an accepted launch or an
unanswered reservation alone cannot prove success.

## Send work and reconnect

~~~sh
arc status
arc send --id review-1 < task.txt
arc wait review-1
arc read review-1 --json
arc messages -n 10 --follow
~~~

`send` reads a single request, prints its ID to standard error and waits.
Omit `--id` to generate an ID or add `--no-wait` for a receipt. The
adapter can offer `--profile NAME` for that request under its existing
authorization rules. External requests can still arrive through the
original authenticated inbox. Use the exact reference with `read` or
`wait`. Neither command submits a turn. If a connection might fail before
the ID arrives, choose an ID upfront and keep it.

`messages` projects only new visible progress and committed finals.
Use `--jsonl` for one record per message. Ctrl-C leaves a foreground wait
or viewer. `arc detach` exits the current client. A disconnected client
does not own or cancel the request.

## Steer or interrupt the current turn

An ordinary `send` remains a separate inbox request. It runs when the member
is ready for the next task. If the installed adapter supports active controls,
you can also update a specific running task or ask it to stop. First read the
`active` number from `arc status`. The examples below assume it is 17.

~~~sh
arc status
arc steer --turn 17 --id correction-1 < correction.txt
arc control correction-1
~~~

To interrupt that same task, use its original number. A changed number means
the member has already moved on.

~~~sh
arc interrupt --turn 17 --id cancel-1
arc control cancel-1
arc read review-1 --json
~~~

Give each control an ID distinct from any task ID. An exact repeat returns
the current receipt.
Reusing the ID with different content, action or target fails. Reconnect with
`control` to inspect an existing receipt. Controls cannot change the task's
profile, target the transfer acknowledgment, or become later inbox requests.

| Control status | Meaning |
| --- | --- |
| `queued` | Recorded for that exact turn |
| `claimed` | The driver reserved the call. Delivery may be uncertain |
| `accepted` | The native client acknowledged the request. Settlement is pending |
| `uncertain` | The client response was lost or ambiguous. The claim stays consumed |
| `delivered` | The adapter verified the additional input in the settled turn |
| `interrupted` | Both an accepted interrupt and matching terminal evidence were verified |
| `expired`, `rejected`, `completed_first` | The turn ended before pickup, the client refused the request, or normal completion won the interruption race |

The control readback separates the initial `registration`, the response event
(`response`, when present) and the current `receipt`. Only
`acknowledged=true` confirms a positive client reply. A response digest can
also record a rejection or lost reply. Only `verified_interrupt=true`
confirms an interrupted terminal. If `status` shows `controls_unavailable`,
the original task can still finish. Reconnect with the same ID to inspect
an earlier submission. A new ID would authorize a separate action.

For a confirmed interruption, `read` and `wait` on the original task return a
JSON receipt and exit with code 4. There is no fabricated final message.
Previously executed actions remain in effect. Inspect the evidence before
deciding what to continue. The next authorized task uses the retained
conversation. A steer or interrupt alone never starts another turn.

## Stop and recovery

- `arc pause` closes admission. A reserved request may finish. `arc resume`
  reopens admission on the same owner.
- `arc stop` drains the active request and releases the writer. Confirm
  `stopped` and a free lease. To return to service, use `takeover` with the
  new receipt. The same committed cut and a fresh operator admission are
  required. A completed acknowledgment is never repeated.
- To retire the installation, `arc withdraw --expect "$receipt"` accepts
  an unused registration or cleanly stopped owner. Preserve the ledger.
  A previous controller can take custody only through its normal authorization
  path after checking the latest committed history.
- If a launch, call, return or checkpoint is uncertain, inspect `status` and
  `verify`. A held or orphaned reservation requires reconciliation against
  the authoritative history. No automatic retry, fallback identity or
  command to erase a reservation is provided.

## Adapter contract

The portable entry point calls `member()` on the trusted adapter. A sealed
entry point calls `cluster_arc_team.single_cli.main(host)` directly. Both
use `cluster_arc_team.single.Cluster`. The host supplies the following.

| Host interface | Responsibility |
| --- | --- |
| `store`, `release`, `input_limit`, `default_profile`, `proof_profile` | Private directory, immutable release digest, transport limit and existing profiles |
| `registration()` | Return the plan validated by `proposal`. Bind the single member, original profile, exact opening, previous turn, inbox coverage and source inventory |
| `transition()`, `fence()`, `writer()`, `detached()` | Use the original operator and writer locks. Confirm the old controller has exited and fail closed on contention |
| `boundary(state)`, `approve(state)` | Verify the final source return and approval history. Return the cut and a one-time grant digest. Publish the approval only after durable authorization |
| `launch(grant)`, `admit(state)` | Start the local driver once and return immediately. The driver calls `Cluster(host).serve(grant)` under a trusted service identity. Consume the grant while fenced and return its owner receipt |
| `submit(state, reference, body, profile)`, `known(reference)` | Authenticate, enforce idempotence in the existing inbox and return only a safe receipt. Reject conflicting reuse |
| `watch()`, `next_request(state)` | Subscribe before reading the durable inbox and local journal. Block in `wait()` when idle. Return the next committed request binding or `None` |
| `activate(state, emit)` | Check the reservation and resume only the original conversation. Verify challenge or input, identity, profile, unique native turn and final answer. Commit the original checkpoint before returning the join fields in `_finish` |
| `authorize_control(state, action)` | Optional pair with `activate_controlled`. Check the authenticated operator and live owner. Raise on failure |
| `activate_controlled(state, emit, port)` | For ordinary tasks, use the same activation and settlement checks as `activate` and service the turn's controls on its existing connection |
| `inspect(state, events, verify=...)` | Return safe status. On verification, cross-check source receipts, presented inputs, approved command, real writer and native returns |

Subscribe to the membership journal before the first `port.take(turn_digest)`.
Check again on journal changes while waiting for client output. A nonempty
result is a durable single-use claim. Send it only on the bound connection,
with the native turn as a mandatory precondition. Resolve a definite response
with `port.resolve(command["key"], accepted=True)` or `accepted=False`. Use
`accepted=None` for a lost reply. Preserve the claim and fail closed if the
identity or effect is uncertain. Call `port.unavailable()` if the adapter
cannot subscribe before the first submission. Never infer delivery from queue admission or an interrupted terminal from an
RPC acknowledgment alone.

For a JSON-RPC client over a local pipe, `cluster_arc_team.channel` exposes
`subscribe` and `TurnChannel`. The adapter supplies the journal watch, the
existing reader, the native request ID allocator and the verified thread
and turn. Set `can_send` only after primary intake and between tool calls.
The channel uses a turn precondition for each operation, resolves one claim
at a time and stops sending at the terminal. The adapter still verifies
all native notifications and owns settlement.

Verify the exact additional inputs against the retained history. On confirmed
interruption, commit the interrupted checkpoint and return the usual join
fields with `interrupt` (the accepted key) and `evidence` (a receipt digest)
in place of `reply`. The `confirmed` flag attests to that checkpoint. A
normal completion that wins the race still returns its verified final.

The short control lock covers each reservation. The original writer fence
covers the driver's entire lifetime. Only a reserved effect may reach the
native client. Never turn event notifications themselves into paid calls.
Keep raw conversations, credentials, command authorizations, site paths and
runtime adapters outside the public checkout. The synthetic site in
`tests/test_single.py` exercises the protocol.
