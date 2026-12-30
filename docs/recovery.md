# Recovery

A turn costs money and changes files, so the harness never guesses about one.

A turn is recorded as **issued** before anyone acts on it, and as **running** just
before it is sent. If the driver dies, the next one knows that an issued turn
reached nobody. For a running turn it asks the adapter what the evidence shows. A
finished result is taken in. A program that is still working is waited for. An
attempt that provably did nothing is sent again. Anything else is **held**.

While a turn is held, a team or flow starts nothing new. Other members of a desk
or a finished job are not affected.

## Settle, retry or drop

`cluster-arc status JOB` names the held turn and the reason, and `cluster-arc log JOB`
lists every event that led there. There are three ways on.

| Command | Use it when |
| --- | --- |
| `settle JOB ROLE` | The turn did finish, or can go on. The adapter reads the evidence again, and the result passes every normal check. |
| `retry JOB ROLE` | Nothing came of the turn. The same request is sent again, word for word. |
| `drop JOB ROLE REASON` | You cannot tell, or no longer care. The job goes on from its current state. In a team, the lead learns only that this worker did not finish. |

An answer can also be held because it was of no use, for example without a decision after
two reminders. Tell the role what is missing with `cluster-arc note JOB ROLE`, then use
`settle`. The same turn goes on in its conversation, with your note.

Do the same if something already took effect outside the files. Suppose that a role has
published a change, but could not update the description that belongs to it. A `retry` would
publish again. A note that says what is still open lets the same turn finish the rest, and
the role is told not to repeat what is done.

`settle --check` and `retry --check` show what the evidence allows, and change
nothing. If others may act at the same time, add `--expect RECEIPT` with the receipt
that `status` showed you. The command then does nothing if the job has moved on. The other
commands that steer a job, such as `resume`, `dispatch` or `approve`, take it too.

A retry needs proof from the adapter that the attempt did nothing. If you know it
yourself, say why.

```console
$ cluster-arc retry poem writer
{"hold": "Nothing proves that this attempt had no effect. Confirm it yourself, or drop it"}
$ cluster-arc retry poem writer --confirmed "The machine rebooted before the agent began"
```

Your reason is kept with the job and shown to no agent. The other roles never learn
that there was a failed attempt, so it cannot distract them.

If the provider turned the turn away, for example because it was signed out, `status` says
so. Solve the cause, then use `retry`. Both `retry --check` and `retry` check the files recorded
with the refusal. If one is missing or changed, preserve the evidence and restore only from a
verified copy. A request that already arrived gets a continuation instead of a second copy.
Before sending either way, the driver checks the files again and asks the adapter about the
original attempt. A late answer holds the turn and leaves later questions in the queue.

You can also take back a worker's result that the lead has not read yet, for example
one that only says that its tools were broken. Pause the job first, then use `retry`.

## Stop a turn that went wrong

`cluster-arc interrupt JOB ROLE` stops a running attempt, if the adapter supports it. If a
[note](teams.md#steer-a-running-team) waits for the role, it goes on with that. Otherwise a
[question](members.md) ends, and any other turn is held. You can `settle` it to go on, `drop`
it or `retry` it. After a clean stop, the role keeps its conversation in every case.

If the attempt left files half changed, `cluster-arc restore JOB` puts the team's
working directory back to the last recorded state. The files it replaces are kept in
`JOB/replaced-NNNN`.

## Usage limits

When the adapter reports a verified limit, the turn waits for the reset. Then it
continues in the same conversation if its request had arrived there, and is sent
again unchanged if it had not. Without a known reset the job waits for one full
`window` from the moment the limit was seen. A pause outlasts any reset.

A role with a `backup` profile does not wait. The backup takes the same turn over in
a new conversation, is told that partial work may exist, and keeps the role from then
on. Only a reported limit switches to the backup, never a failure of another kind. A
question to a member is never moved, because its conversation is the point.

If the adapter can read the provider's meter, an empty one is noticed before a turn is
started. `cluster-arc usage JOB --meters` shows the readings.

## New code

A job is pinned to the exact code of this package and of its adapter. After an
update, drivers refuse to run it until you accept the change with `upgrade`. A held turn
stays held across the change, so an improved adapter can still settle it.
[Update a deployment](deploying.md) describes the steps, and the way back.

## A lost or restored journal

`journal.sqlite` is the only state. If it is missing, damaged or older than the
attempts next to it, nothing runs. Restore the latest copy. No command will start a
new journal in its place, since that could repeat everything the old one had paid for.

`cluster-arc verify JOB` replays the journal and checks every prompt, report, snapshot
and piece of evidence that it refers to.
