# Review teams

A team turns a goal into approved work.

```text
goal ─> arbiter ──dispatch──> lead ──tasks──> workers
           ^                    ^                │
           │                    └────reports─────┘
           └──candidate or stop─┘
```

1. The **arbiter** reads the goal and writes a dispatch, the assignment for one
   round.
2. The **lead** splits it into tasks for named workers. Workers run in parallel
   and share one working directory. The lead continues when all have returned. It
   can assign more, propose the result as a candidate, or stop. It can also ask to
   continue as soon as one worker is back. Then it gives that worker its next task,
   or tells the others what was found, while they are still at work.
3. A **worker** does one task and reports. If the task cannot be done as asked it
   stops, which closes the round for everyone.
4. The arbiter judges the candidate or the stop against the files. Only a
   candidate can be approved. Otherwise the arbiter writes the next dispatch.

Each role has its own conversation and keeps it across rounds.

## Create one

```sh
cluster-arc example team > plan.json
echo "Write poem.txt, four lines about the sea." > goal.md
mkdir material && echo "Use plain words." > material/style.md
cluster-arc create poem --plan plan.json --goal goal.md --inputs material --adapter demo
cluster-arc run poem
```

`--inputs` copies a directory that everyone may read. It is checked for changes
whenever a driver starts. The team works in `poem/work`. Use `--work DIR` to let
it work in an existing directory such as a checkout.

The plan describes the three roles.

```json
{
  "kind": "team",
  "roles": {
    "arbiter": {"profile": {"model": "example-reviewer"},
                "instructions": "Hold the work to the goal. Ask for evidence, not claims."},
    "lead": {"profile": {"model": "example-planner"}},
    "worker": {"profile": {"model": "example-builder"}, "backup": {"model": "example-spare"}}
  },
  "parallel": 4,
  "window": 18000,
  "max_turns": 60,
  "ignore": [".git", "node_modules"]
}
```

| Field | Meaning |
| --- | --- |
| `profile` | Settings for your adapter. The harness does not interpret them, but the adapter must report that it really used them. |
| `instructions` | Optional text at the start of each request to that role. |
| `backup` | Optional second profile that takes over when a usage limit stops the first. |
| `worker_profiles` | Optional top-level map of worker names to complete profiles, maintained by [swap](members.md#replace-a-seat). |
| `worker_efforts` | Optional top-level map from individual worker names to effort levels. |
| `parallel` | Most workers at a time. The default is 4. |
| `window` | Length of a usage window in seconds, used when the provider does not report a reset. |
| `max_turns` | Stop starting turns after this many attempts. Raise it with `configure`. |
| `ignore` | File and directory names left out of snapshots. The default is `.git` and `__pycache__`. Snapshots keep a copy of every version of a file, so leave out large files that can be built again. |

## What makes an approval trustworthy

* The files are recorded when the lead proposes a candidate. If they change
  before or during the review, the approval is refused.
* A candidate needs at least one worker's report from the same round, and no
  worker may have stopped it.
* The arbiter, the lead and each worker must answer from their own conversations.
  One conversation cannot fill two seats.
* A decision only counts with the code of that turn, on a line like
  `ARC APPROVE 1f0c9a7be254`. A line quoted from a report decides nothing.

The harness checks order and identity. Whether a report is true is for the arbiter
to find out, so give it access to the files and ask it for evidence. The arbiter does not
have to be a model. With the [`command` adapter](adapters.md#any-program---adapter-command) a
script that runs your checks can send the work back until they pass.

## Steer a running team

```sh
cluster-arc create steered --plan plan.json --goal goal.md --adapter demo
echo "Prefer short words." | cluster-arc note steered lead
cluster-arc run steered --once
cluster-arc notes steered
cluster-arc clear steered n1 "The dispatch says so now"
```

A role reads a note before its current turn counts. If it is at work, its answer goes
back once with the note, and only the answer after that is used. If it is idle, the note
is part of its next request. Each conversation gets a note once. Should the role start a
new conversation, it gets all open notes again, so `clear` those that no longer apply.

A long turn does not have to end first. Some adapters
[pass notes on](adapters.md#talk-to-a-running-agent) to an agent at work. With
any adapter that can stop a turn, write the note and then use
`cluster-arc interrupt JOB ROLE`. The role goes on at once, with what you told it.

### Wake a waiting lead

A plain `note` leaves the lead's wait unchanged. Use `steer` to give the lead
a turn even with **no worker returns** and a wait for everyone. The same
driver can run the retained lead alongside the workers. No free worker slot
or active lead turn number is needed.

```console
$ echo "Ask the writer to check the second verse." | cluster-arc steer poem lead --id verse-check
$ cluster-arc notes poem --id verse-check
$ cluster-arc log poem --role lead
```

If the lead is already active the steer goes to that turn. Other roles can
only be steered while active. Use `note` to leave direction for an idle role.
A waiting lead can reply with `wait`, send notes to busy workers or assign
idle ones. It still needs everyone back for a candidate or stop. Returns
arriving while it thinks are kept for its next turn. A steer does not lift a
pause, hold, capacity wait, stop barrier or attempt limit. An open steer
keeps its recipient through a quota reset, even when a backup is configured.
Resolve or clear it before replacing that seat. A foreground-only job still
needs its driver. A background job can wake its normal driver.

Use a stable `--id` to reattach and `--expect RECEIPT` to reject a stale
first command. A steer belongs to one turn. A dropped turn or a repeated
ID cannot trigger another wake. With `--turn N` the specified active turn
must exist. Inspect `notes` for `steer: true` and the receipts. A steer
is `queued` until included in a request or acknowledged through the inbox.
`prepared` means the prompt includes it. A `started` receipt records an
attempt, which may still fail. Only `read` records confirmed conversation
intake. Clearing or dropping an unread steer closes it without that proof.

### Reach exactly one turn, once

By the time you have typed a command, the turn you meant may be over. `note`, `steer` and
`interrupt` take the number of the turn, which `status` shows, and an ID of your own.

```console
$ echo "Use the other file." | cluster-arc note steered writer --turn 3 --id other-file
$ cluster-arc interrupt steered writer --turn 3 --id stop-3
$ cluster-arc notes steered --id stop-3
{"interrupt": "stop-3", "role": "writer", "turn": 3, "state": "interrupted", "verified": true, …}
```

* With `--turn`, a command for a turn that is over is refused. A note for one turn is read
  in that turn or not at all.
* With `--id`, you can repeat a command whose output you lost. The note is still written
  once, and an interrupt never reaches a later attempt.
* `notes` shows what became of each note and interrupt, with the receipts that prove it.

| State of a note | Meaning |
| --- | --- |
| `waiting` | Recorded. It is read before the current turn counts, or with the next one. |
| `sent` | It is in the current request. The role has not answered since. |
| `read` | The conversation that has it has answered. |
| `closed` | The role reported it as settled, its turn is over, or you cleared it. |
| `expired` | It was for one turn, which ended first. |

An interrupt is `requested` until its attempt ends. It is `interrupted` only if the adapter
confirms that, and `completed first` if the answer was faster. If the turn is `held`, you decide
how it goes on, and `verified` says whether the adapter confirmed the stop.

`pause` lets running turns finish and starts nothing new. `resume` goes on.
`drain` pauses and returns when the running turns have finished. While a job is
paused, `configure JOB plan.json` replaces the plan for future turns. Changing the
shared profile starts new conversations. Use individual efforts to keep them.

## Set a worker's effort

For example, give the shared worker profile an effort of `high` and put
`"worker_efforts": {"writer": "low", "editor": "xhigh"}` at the top of the plan.
Each override changes only `profile.effort`. Naming a worker here reserves no slot
and starts no conversation. The lead assigns work by name as usual.

```sh
cluster-arc effort poem writer high
cluster-arc status poem
cluster-arc log poem --role writer
cluster-arc effort poem writer --reset
```

Use a worker already assigned, [carried](members.md#give-a-member-a-seat-in-another-job)
or named in the map. The worker must be idle. Other roles can keep working.
Use `--expect RECEIPT` from `status` to refuse a change if the job moved on.
`--reset` removes the override, restoring that worker's named profile or the
shared default. A named profile keeps the worker instructions and has no
shared backup. Keep `worker_profiles` in any later full plan that needs them.
A full plan replacement also removes omitted
overrides. Both paths protect unfinished turns, including queued tasks, holds
and waits for capacity. A retry keeps the original attempt's profile. A worker
that switched to its backup uses that backup as written.

`status` shows configured overrides in `worker_efforts`. Check `active` for the
issued profile and `last` for the verified one. The setting applies to later tasks
and questions after approval. Use a lowercase name for a level that your
[adapter](adapters.md#your-own-class) supports on both fresh and resumed turns.
Upgrade older jobs before using the field or command. Older readers will refuse
a journal that uses them.

## Take the arbiter's seat

Set `"arbiter": null` and the team waits for you after each round. Your dispatch
can amend the goal, and you may edit the files before you send it.

```sh
cat > manual.json <<'EOF'
{"kind": "team", "roles": {"arbiter": null,
                           "lead": {"profile": {"model": "example-planner"}},
                           "worker": {"profile": {"model": "example-builder"}}}}
EOF
cluster-arc create mine --plan manual.json --goal goal.md --adapter demo
echo "Write the first two lines." | cluster-arc dispatch mine
cluster-arc run mine
cat mine/reports/*-lead-candidate.md
echo "Now add two more lines." | cluster-arc dispatch mine
cluster-arc run mine
echo "Four good lines." | cluster-arc approve mine
```

## Start the next team

```sh
echo "Write a second poem, about the wind." > next.md
cluster-arc duplicate poem wind --goal next.md --carry arbiter --carry writer
cluster-arc run wind
```

The new team starts with a copy of the approved files, the same plan and the new
goal. Members named with `--carry` continue their conversations, including any
questions you asked them since. All others start fresh, and cannot get hold of an
earlier conversation. The old goal, reports, messages and files are in
`wind/inputs/ancestry/poem`.

The first team does not change. Names in `ignore`, such as `.git`, are not
copied. To carry a member your adapter has to support [`fork`](adapters.md#carry-and-take-over-conversations).

A team with another plan can start with an earlier member too, or with one from a
desk. See [Give a member a seat in another job](members.md#give-a-member-a-seat-in-another-job).
