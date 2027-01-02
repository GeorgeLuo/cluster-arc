# Update a deployment

Every job is pinned to the exact code that drives it, which is this package together
with its adapter. The journal holds that pin. No other code drives the job until you
move it over with `upgrade`, so an update never takes a running job by surprise.

## Keep every version

Install each version in a directory of its own and leave the old one in place. Here
`old/bin` and `new/bin` are the `bin` directories of two virtual environments.

`cluster-arc status JOB` shows the `release` that the job is pinned to. A driver with other
code refuses to start.

## Make sure that the right build runs

A new job is pinned to whatever build creates it, even if that is an old copy which Python happened
to find first. If only one reviewed build may run, let your adapter check that. The check compares
three things, which are a clean export of the source, the installed package, and a record of the
two that you made when you reviewed them.

```python
# select_build.py
from pathlib import Path
import sys

from cluster_arc.records import digest, hashfile, put, scan

source, runtime, record = map(Path, sys.argv[1:])
put(record, dict(source=str(source), tree=digest(scan(source)), runtime=str(runtime)),
    create_only=True)
print(hashfile(record))
```

Run it as `python3 select_build.py SOURCE PACKAGE RECORD` with absolute paths. `PACKAGE` is the
installed `cluster_arc` directory. Keep the record outside the source, and the printed SHA-256 with
your approval. Whoever starts drivers has to get that number from the approval and never from the
record itself. This adapter checks before it starts a driver, and again before each turn.

```python
# guarded.py
from pathlib import Path

from cluster_arc.adapters import Command, check_deployment


def check():
    check_deployment(Path(__file__).with_name("selection.json"), "APPROVED_SHA256")


class Adapter(Command):
    def start(self, command, log):
        check()
        super().start(command, log)

    def run(self, turn, say):
        check()
        return super().run(turn, say)
```

A turn is held if the record, the source, the installed files or the place that Python imported them
from is not what you approved. The source may not contain links, and executable bits count. Leave
all three alone while jobs run. The check trusts Python itself and whoever approved the build. It
looks at files, so it cannot tell what a process loaded before they changed.

## Move a job to new code

```console
$ old/bin/cluster-arc drain poem
$ old/bin/cluster-arc verify poem
{"verified": true, …, "receipt": "51c0…", "checkpoint": "e7a4…"}
$ new/bin/cluster-arc upgrade poem --check
{"release": "90bd…", "installed": "c3f1…", …, "receipt": "51c0…", "checkpoint": "e7a4…",
 "review": "7d20…", "changes": ["adapter.py", "cluster_arc/driver.py"], …}
$ new/bin/cluster-arc upgrade poem --review 7d20…
$ new/bin/cluster-arc resume poem
```

1. `drain` starts nothing new and waits for the running turns.
2. `verify` checks the journal and all evidence with the old code. The `checkpoint` stands
   for where the job is and what comes next, including every conversation, open turn,
   question and note.
3. `upgrade --check` replays the same journal with the new code and changes nothing. Go on
   only if it shows the **same checkpoint**, and only the `changes` that you expect. If the
   new code cannot read the job, the command says so.
4. `upgrade --review` moves the pin. The `review` stands for everything that the check
   showed. If a file or the job has changed since, the command refuses.
5. `resume` goes on in the same conversations. A job that ran in the background gets a new
   driver.

If you lost the output of `upgrade --review`, repeat it. It takes effect once. The journal
keeps the review, and `JOB/objects` has what it stands for.

Jobs of version 0.4.0 need this step before you can use `steer`, `swap` or `effort`. If such a job
has just been told to `retry` a turn that a provider had refused, let that turn finish first. What
0.4.0 has queued goes out without a second look at its evidence.

A new adapter is an update as well. Pass its path with `--adapter`.

```sh
cluster-arc example flow > plan.json
cluster-arc create note --plan plan.json --adapter demo
cluster-arc run note --once
cluster-arc drain note
cluster-arc upgrade note --adapter files --check
cluster-arc upgrade note --adapter files
cluster-arc resume note
```

## Go back

Going back is the same procedure with the versions exchanged. The work that the new
version did stays. If it recorded something that the old version does not know, such as a
steer or a swap, the old one refuses to read the job. Then stay with the new version, or
repair it.

Never restore an older copy of a job to undo an update. It would not know which turns
were already paid for.

## Move a running cluster in

Agents that work under another controller keep their conversations and their files when
they move.

1. Bring the old controller to a point where nobody works, and stop it.
2. Create a [desk](members.md#bring-a-conversation-along) with one member for each agent, and
   give the native handle of its conversation as `session`.
3. `admit` each member. Your adapter confirms that the old writer is gone.
4. Create the team around the same directory, with the open work as its goal, and give the
   members their seats.

```console
$ cluster-arc create harbor --plan members.json --adapter adapter.py
$ cluster-arc admit harbor lead
$ cluster-arc admit harbor tester
$ cluster-arc create harbor-team --plan team.json --goal open-work.md --adapter adapter.py \
    --work ~/checkout --carry lead=harbor:lead --carry tester=harbor:tester
```

The desk keeps the original conversations. If the move does not work out, `retire` the
members and hand them back.

## Keep it running

`cluster-arc start JOB` is safe to repeat at any time, for example for every job after a
reboot. To run drivers under a service manager, override
[`start`](adapters.md#your-own-class) in your adapter, or let the service call
`cluster-arc run JOB`. It ends with one of these codes.

| Exit code | Meaning | Start it again? |
| --- | --- | --- |
| 0 | Nothing left to do. The job is finished, paused, or waits for you. | After a change |
| 2 | A turn is held, or the job cannot be driven. The output says why. | Not before you looked |
| 3 | Another driver has this job. | No |
| other | The driver was stopped or crashed. | Yes |

A held turn waits for you, however long that takes, so arrange to hear about it.
`cluster-arc wait JOB` returns as soon as the job is finished or needs somebody, with exit code
2 for a held turn. Let a script call it and send you a message.

Keep jobs on a local disk. Do not delete `driver.lock`. The lock is not the file itself, so a
file that is left over does no harm.

## Check the code running a job

`status` includes a `build` object with the running package version, module
digest, pinned module digest and match flag. Check the full release too.
A package match alone says nothing about an adapter, its permissions or the
contents of a mutable work directory. Resolve profiles from the active request
first. `resolved_workers` also includes named seats before first use.

A restricted launcher can keep a fixed entry and import the selected package
from an immutable copy. Use `Job.check_release()` before operations and
`views.status(job)`, `views.verify(job)` and `messages.display` for normal
readback. A one-member desk can own a single durable task. The requesting
process queues it with `Job.ask` and an independent Arc driver runs the desk.
The task owner needs no running parent. Bind a unique key and verify the
opening, profile and source before launch. Keep the writable project separate
from both the runtime and the review base.

For a managed reader, use `catalog.discover` with a trusted admission function
that verifies the entry, release, name and opening. Reserve fixed aliases and
check selection before and after each read. Record the name under the site's
admission lock and verify discovery as part of provisioning. A registration
file alone grants no trust. Read `messages.Transcript` and use `export.render`
for the same visible stream. Keep privileged readers on stdout only.
