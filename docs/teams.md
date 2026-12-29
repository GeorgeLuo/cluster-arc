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
   can assign more, propose the result as a candidate, or stop.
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
to find out, so give it access to the files and ask it for evidence.

## Steer a running team

```sh
cluster-arc create steered --plan plan.json --goal goal.md --adapter demo
echo "Prefer short words." | cluster-arc note steered lead
cluster-arc run steered --once
cluster-arc notes steered
cluster-arc clear steered n1 "The dispatch says so now"
```

A note goes into every new request for that role until you `clear` it or the role
reports it as settled. It never interrupts a turn that is already running. `notes`
shows whether a note is still waiting.

`pause` lets running turns finish and starts nothing new. `resume` goes on.
`drain` pauses and returns when the running turns have finished. While a job is
paused, `configure JOB plan.json` changes the plan for future turns. A role with a
new profile starts a new conversation.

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
