# Direct a request to a retained member

A second address gives an existing team an independently managed conversation.
The original owner keeps its inbox and lease. Enrollment alone starts no work.
An operator supplies a trusted site adapter with both addresses and the original
conversation binding.

~~~sh
team() { python3 -m cluster_arc team --site "$adapter" "$@"; }
team enroll
team members
team verify
team send reader --id review --no-wait < request.txt
team progress review
team messages reader -n 10 --follow
team wait reader review
team read reader review
~~~

Installations can bind the adapter in their own entry point. The example uses
`reader` for the attached member. Sending to the original owner uses its existing
controls. A normal send generates an ID and waits. Save the ID and admission
receipt. A repeated ID with identical input returns that reservation without a
second launch. Different input under the same ID is refused. After the answer
commits, a new ID starts a follow-up in the same conversation.

After disconnecting, use `wait` or `read` with the existing ID. Use `pause reader`
and `resume reader` to control admission between segments. Pausing lets the
current call settle. Ctrl-C closes a viewer or wait. Neither closing a reader
nor running `detach` cancels the task.

## Recognize progress

`status` shows the latest request. Its `verified_turns` counts verified segments
of that request. Only `lifetime_verified_turns` includes earlier requests.
`progress ID --admission DIGEST` follows one reservation even after newer work.
It reports the current ledger receipt, request totals, the current attempt and
any committed answer. Read the fields together.

* `served` means a verified segment exists for this request. A reservation or a
  capacity hold alone cannot set it.
* `current_attempt.verified` distinguishes a settled segment from an outstanding
  or refused call. Before a new start the current attempt can be null.
* `in_flight`, if supported, is provisional. It cannot establish completion.
* After a recovery, `reconciled` identifies the recovery event.
  `served_since_recovery` requires a new verified segment after that event.
  Earlier activity on the same task remains in its totals.

`read` and `wait` recheck the request, its reply and the receipts for its
attempts before returning an answer. A conflicting record blocks the read
even if the stored reply has the expected hash. Keep the evidence for
reconciliation and use `verify` to check the full history. Reading a reply
never retries a delivery.

## Resume a refused attempt

An unresolved call stays held. Check the disposition through the adapter and
resolve the cause first. A provider reset with a verified wake time uses the
normal capacity path only after the adapter proves intake of this request.
If the limit arrived before the new input was recorded, preserve the hold
and check the evidence. A timeout, an earlier task in the same conversation
or a lost acknowledgement cannot justify sending the task again.

For a held delivery, take `admission` and the current `receipt` from
`team progress review`. Check that both match the intended request and hold.
The first command below validates the evidence without dispatching.

~~~sh
team recover --id review --admission "$admission" --hold "$receipt" --check
~~~

Use the returned `evidence` digest to authorize a single continuation.

~~~sh
team recover --id review --admission "$admission" --hold "$receipt" --evidence "$evidence"
team progress review --admission "$admission"
team verify
~~~

The command rechecks the same request, attempt, identity, prior settlements,
evidence, owner admission and journal head while holding the inbox and writer
leases. A stale digest, a changed head, possible work, conflicting proof or a
pause prevents recovery. Each new refusal needs fresh evidence. There is no
automatic retry of an authentication failure.

If the connection breaks during recovery, inspect `progress` before taking any
action. A reconciliation receipt commits the decision even if the detached
writer has not started. Avoid reissuing a send or treating missing output as
proof that a provider never received it.

## Adapter contract

The trusted local module exposes a `member()` factory. Its binding fixes the
team name, owner, member, profile and digests for the source, conversation and
enrollment release. Keep raw evidence, native identifiers and credentials in
the protected installation.

The adapter validates admission, starts one detached writer running
`Team.serve` for the recorded key, supplies a notification source for readers
and projects visible messages. Its `available()` checks parent admission before
a new reservation. `verify(event)` validates each successful or capacity
record and may return nonnegative counts named `tools` and `messages`.
Optional `inflight(state, body)` must report only evidence from the active
attempt. `verify` checks every prior request, reply, settlement and recovery.

Bind intake to the first delivery under the current admission. Check the
speaker, conversation branch and exact request within its own recorded
interval. Apply the same checks to refusals and to archived records. An
earlier task with identical text and a later generic continuation cannot
establish intake. If a reset interrupts a continuation before it reaches
the conversation, require a verified original input for this admission
and evidence of a clean limit with no new work.

Before resuming a paused request, reentering the writer or continuing at a
capacity wake, the team rechecks the active request's earlier receipts.
An invalid receipt blocks the next attempt before a new start is recorded.

Recovery requires both `refusal(state, body)` and `verify_refusal(event)`.
The former must prove a definite refusal before any work on the failed
attempt and return a nonempty record of evidence pins. The latter must
independently verify that record before commitment, at continuation and
during later replay. Bind the exact input, predecessor and end boundary,
identity and terminal provider outcome. Exclude ambiguous activity and
uncommitted side effects. A continuation must use the settled native head
without inserting a second copy of an input already recorded there.
