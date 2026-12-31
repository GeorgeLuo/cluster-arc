# Use it from Python

```python
# drive.py
from cluster_arc import Job, duplicate, views

plan = {"kind": "desk", "members": {"reviewer": {"profiles": {"default": {"model": "example"}}}}}
job = Job.create("office", plan, adapter="demo")
key, _ = job.ask("reviewer", b"Are you there?")
job.run()
print(job.answer(key))
print(views.status(job)["state"])
```

```sh
python3 drive.py
```

`Job.create(root, plan, adapter=…, goal=…, inputs=…, work=…)` makes a job and `Job(root)`
opens one. `adapter` is a built-in name, a path, or an instance of your `Adapter` class.
A job made with an instance can only be driven from Python. Add
`carry={"arbiter": ("office", "reviewer")}` to begin a role with a copy of a member's
conversation.

The methods match the commands: `run`, `start`, `pause`, `drain`, `resume`, `note`, `steer`,
`clear`, `configure`, `effort`, `swap`, `upgrade`, `decide`, `settle`, `retry`, `drop`, `interrupt`,
`restore`, `ask`, `answer`, `enroll`, `admit`, `retire` and `receive`. The read-only
views are in `cluster_arc.views`. `duplicate(source, target, goal, carry=…)` starts the
next team.

For a team, `job.effort("writer", "high")` changes just that idle worker.
`job.effort("writer", None)` restores its base setting. Both return the new
state and record a `configure` event with the role and effort. Use
`Job(root, expect=receipt)` for a change based on a specific journal head.
See [worker efforts](teams.md#set-a-workers-effort).

After draining, `Job(root, expect=receipt).swap("writer", profile, resume=True)`
[replaces the seat](members.md#replace-a-seat) and returns the paused state.
`resume=False` is the default. `include_inputs=True` separately authorizes
private operator inputs in a requested handoff. Use `job.resume()` to reopen
admission.

For [immediate steering](teams.md#wake-a-waiting-lead), use
`job.steer("lead", b"Check the second verse.", key="verse-check")`. Leave
`turn` unset to reach a waiting lead. Check `views.notes(job, key="verse-check")`
for actual intake. Use `job.note` for the ordinary passive behavior.

Two exceptions matter. `Hold` means that a person or evidence is needed. `Pending` means
that nothing is wrong and somebody else is busy, or an answer has not arrived. `answer`
raises `Interrupted`, a kind of `Hold`, for a question that was stopped.

## A job directory

| Path | Content |
| --- | --- |
| `journal.sqlite` | Every decision in order. The only state. |
| `objects/` | Prompts, answers, notes, handles, evidence and file snapshots, named by their SHA-256. |
| `turns/ID/` | The request of one attempt, and what the adapter kept about it. |
| `reports/` | Readable copies of reports, in the order they arrived. |
| `messages/` | Visible progress, one file for each role. |
| `inputs/`, `work/` | Material to read, and the shared working directory. |
| `adapter/` | Private storage of the adapter. |
| `control.lock`, `driver.lock` | Held for a moment by a change, and for its lifetime by a driver. |

Files are only readable for the owner.

## The journal

Each event has a sequence number, a UTC time, a kind, its data, the release it was made
under and the digest of the event before it. Its own digest is its receipt. State is
always replayed from the events by pure rules, never stored. An event is only added if
nothing else happened since the writer looked. `Journal` accepts any rules object with a
method `apply(state, kind, data, at)`, so you can build something else on it.

```python
# read.py
from cluster_arc import Job
from cluster_arc.journal import Journal

job = Job("office")
with Journal(job.path, job.rules) as journal:
    for event, receipt, state in journal.walk():
        print(event["seq"], event["kind"], receipt[:12], state["phase"])
```

```sh
python3 read.py
```

Every kind of job uses `open`, `ask`, `start`, `settle`, `continue`, `limit`, `release`,
`interrupt`, `cancel`, `hold`, `retry`, `drop`, `note`, `clear`, `pause`, `resume`, `swap` and
`upgrade`. Flows and teams add `issue` and `configure`. A team also has `decide` and
`restore`, and a desk has `enroll`, `admit` and `retire`. `turns.py` holds the life of a turn
that they all share.

## What stays the same between versions

A later version replays every journal since 0.2.0 to the same state, or refuses it. The
directory `tests/journals` holds journals of each version, and the tests replay them all. New
behaviour therefore comes as a new event or a new optional field. An older version refuses
what it does not know, so it can never misread a job.

The commands with their options and fields, the adapter contract and the modules below are
the other part that deployments rely on. `tests/surface.txt` lists them. A change there is a
change for everyone who runs this.

## Smaller tools

* `process` runs a program detached from its parent, and records that it began and how it
  ended.
* `records` has canonical JSON, write-once files, locks and tree snapshots.
  `put(path, claim, create_only=True)` before an outside effect grants it once. Any
  earlier claim raises `Hold`, even an identical one.
* `streams.JsonLines` follows an append-only `.jsonl` file, such as a transcript. It can start
  after a known position and notices if the earlier part changed.
* `usage` normalizes token counters. Unknown stays unknown and is never counted as zero.
* `sqlite_copy` copies closed SQLite databases with their write-ahead logs.
* `bundle` packs files into reproducible archives and reads untrusted ones within bounds,
  without extracting them.
