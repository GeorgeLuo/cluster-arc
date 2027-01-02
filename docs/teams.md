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
| `worker_efforts` | Optional, next to `roles`. The [effort](#set-a-workers-effort) of single workers, by name. |
| `worker_profiles` | Optional, next to `roles`. Complete profiles of single workers, by name. They have no backup. [swap](members.md#give-a-seat-to-another-agent) writes them. |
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

A role reads a note before its current turn counts.

* If the turn has not gone out yet, for example because the job is paused, the note goes with it.
* If the role is at work, its answer goes back once with the note. Only the answer after that
  is used.
* If the role is idle, the note is part of its next request.

Each conversation gets a note once. Should the role start a new conversation, it gets all open
notes again, so `clear` those that no longer apply.

A long turn does not have to end first. Some adapters
[pass notes on](adapters.md#talk-to-a-running-agent) to an agent at work. With
any adapter that can stop a turn, write the note and then use
`cluster-arc interrupt JOB ROLE`. The role goes on at once, with what you told it.

### Steer a lead that waits

A lead that has given out work waits for its workers, and a note waits with it. A **steer** does
not wait. The lead gets a turn for it right away, while the workers go on.

```console
$ echo "Ask the writer to check the second verse." | cluster-arc steer poem lead
```

In this turn the lead can write to a worker that is busy, give an idle one a task, or just go on
waiting. Reports that come in meanwhile are part of its next request. A candidate or a stop
has to wait until everybody is back.

For any role at work, a steer is a note to its current turn. A role that has no turn cannot be
steered, apart from a lead that waits. Leave it a note.

Some things come before a steer. These are a pause, a held turn, a stopped round and
`max_turns`. `cluster-arc notes` says if one of them is in the way. A steer ends with the turn
that got it. If you `drop` that turn, steer the lead again to give it another one.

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
  once, a steer gives the lead no second turn, and an interrupt never reaches a later attempt.
* `notes` shows what became of each of them, with the receipts that prove it. A steer has
  `"steer": true`.

| State of a note or steer | Meaning |
| --- | --- |
| `waiting` | Recorded. `about` says what it waits for. |
| `sent` | A request that has it went out. Nobody knows yet whether it arrived. |
| `read` | The conversation that has it has answered. Nothing else proves that it arrived. `about` says if it was closed since. |
| `closed` | You cleared it, or its turn was dropped, before anybody read it. |
| `expired` | It was for one turn, which ended first. |

An interrupt is `requested` until its attempt ends. It is `interrupted` only if the adapter
confirms that, and `completed first` if the answer was faster. If the turn is `held`, you decide
how it goes on, and `verified` says whether the adapter confirmed the stop.

## Change the plan

`pause` lets running turns finish and starts nothing new. `resume` goes on. `drain` pauses and
returns when the running turns have finished. While a job is paused, `configure` changes the
plan for future turns, for example to raise `max_turns`.

```sh
cluster-arc drain steered
cluster-arc configure steered > current.json
cluster-arc configure steered current.json
cluster-arc resume steered
```

Without a file, `configure` prints the plan in force. Edit that one and not the file from which
you created the job, because `effort` and `swap` have changed the plan since. A role whose
`profile` changes starts a new conversation. A plan that would take a seat away from the agent
that [swap](members.md#give-a-seat-to-another-agent) or a usage limit put there is refused.

## Set a worker's effort

All workers share one profile. If one of them should think harder than the others, or less, set
its effort.

```sh
cluster-arc effort poem writer high
cluster-arc effort poem writer --reset
```

This changes `effort` in the profile of that worker's next tasks and questions, and nothing else.
The worker keeps its conversation, and nobody has to stop for it. A task that it already has
keeps its effort, even if it is sent again.

To choose from the start, name workers in the plan, such as
`"worker_efforts": {"writer": "low", "editor": "xhigh"}`. That starts none of them. The lead gives
out the work as usual. A plan that leaves an entry out removes it.

Your [adapter](adapters.md#your-own-class) decides which levels exist. `status` shows the
settings in `worker_efforts`, and the profile that each turn really has under `active` and `last`.
A worker that went on with its `backup` uses that as it is written.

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

## Independent workers

For a reviewer and an implementer that can work separately, add these
top-level fields to a team plan.

```json
{
  "parallel": 2,
  "independent": ["reader", "builder"],
  "lead_check_seconds": 1800
}
```

After the lead starts one independent worker, the lead gets one opportunity
to assign another free seat. It can also wait. A return from an independent
worker wakes the lead even during a wait for all. The lead cannot reassign
a seat that was busy when its turn began. A later return stays unread until
the next lead turn. Stops and final review retain the normal join rules.
The concurrency limit and per-role profiles still apply. Give each writer
its own paths or private copy in the adapter.

Both settings are optional. Without `independent`, ordinary wait rules apply.
A positive `lead_check_seconds` allows a lead check during prolonged work.
It counts from the later of the earliest running worker's start and the last
lead decision. A check can cost a lead turn. It never ends a worker turn.
There is no check while paused, after a fault, or when all workers are
waiting for capacity. A return or steer can wake the lead earlier.
