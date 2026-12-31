# Cluster Arc

Give a goal to a team of agents, close your laptop, and come back to work that
one of them has checked and you can trace.

* **An independent reviewer.** An arbiter writes each assignment. A lead carries
  it out through parallel workers. The arbiter then judges the files, and either
  approves them or sends the team back with a correction.
* **Nothing is paid for twice.** Each turn is recorded before it is sent. After
  a crash, a lost connection or a usage limit the job goes on where it was. If
  nobody can tell what happened to a turn, it is held for you and not repeated.
* **Members that stay.** Every conversation remains available. Ask the reviewer
  a question next week, or give it a seat in the next team with all it remembers.
* **You stay in charge.** Watch everyone on one screen. Pause, tell a role
  something while it works, give its seat to another model, or rerun a single
  failed turn without the rest of the team noticing.
* **Any model or CLI.** You supply one small adapter. The rest is plain Python
  with no dependencies, no service and no database server.

It needs Python 3.11 or newer and is tested on Linux. Keep jobs on a local disk,
because they rely on file locks and SQLite.

## Try it without a model

The built-in demo agents are scripted. They write a small poem and need two
rounds, because the first candidate is incomplete.

```sh
python3 -m pip install .          # or use python3 -m cluster_arc from the checkout
echo "Write poem.txt, four lines about the sea." > goal.md
cluster-arc example team > team.json
cluster-arc create poem --plan team.json --goal goal.md --adapter demo
cluster-arc run poem
cluster-arc messages poem
```

The team has finished, but its members are still there.

```sh
echo "Which lines did you write last?" | cluster-arc ask poem writer
echo "Write a second poem, about the wind." > next.md
cluster-arc duplicate poem poem-2 --goal next.md --carry arbiter
```

`duplicate` starts the next team from the approved files. This one keeps the
arbiter, with everything it remembers, and gets a new lead and new workers.

## Run your own agents

An adapter runs one turn and says what happened. The shortest one is a program
that reads a JSON request and prints a JSON answer. Name it in the plan and use
`--adapter command`, or write a Python class for full control.
[Adapters](docs/adapters.md) has a complete example of each.

For a real job, start the driver in the background. It survives a disconnect.

```console
$ cluster-arc start release-notes
$ cluster-arc status release-notes
{"job": "release-notes", "kind": "team", "state": "running", "waiting_for": ["writer turn 2, running since …"], …}
$ cluster-arc messages release-notes -n 20 --follow
$ cluster-arc wait release-notes
```

`status` answers the question you have when you come back: what is it doing, and
is it waiting for me? `jobs` shows the same for every job in a directory. `wait`
returns when a job is finished or needs you, with exit code 2 if a turn is held.

`cluster-arc tui` puts all of this [on one screen](docs/tui.md). It lists your jobs,
follows what the agents say, and offers what you can do about each of them. It
changes nothing until you choose an action there and confirm it.

## Three kinds of job

| Kind | Use it for |
| --- | --- |
| [team](docs/teams.md) | A goal that needs review. An arbiter, a lead and workers go round until the result is approved. You can take the arbiter's seat yourself. |
| [flow](docs/flows.md) | A known sequence of steps. The result of each step picks the next one. |
| [desk](docs/members.md) | Members that only answer questions. Also a home for a conversation that you want to move here from somewhere else. |

They share one directory layout, one journal format and the same commands. A
member of one job can [take a seat in another](docs/members.md#give-a-member-a-seat-in-another-job).

## When something goes wrong

| What happened | What the job does | What you do |
| --- | --- | --- |
| The driver or the machine stopped | Asks the adapter what became of open turns | `start` it again |
| A usage limit was reached | Waits for the reset, or hands the turn to a backup you named | Nothing |
| A reply had no readable decision | Sends it back to the same conversation, twice at most | Nothing |
| A turn ended without explanation | Holds it and starts nothing new | `settle`, `retry` or `drop` it |

[Recovery](docs/recovery.md) explains the choices. The rule behind all of them is
short. A turn is recorded before it is sent, and it is only sent again if there
is evidence, or your word, that nothing came of it.

## More

* [Watch and control jobs on one screen](docs/tui.md)
* [Steer a team](docs/teams.md#steer-a-running-team) at work, or a lead that waits for its workers
* [Give a seat to another agent](docs/members.md#give-a-seat-to-another-agent), with or without the history
* [Follow what the agents say](docs/messages.md) and to whom, live or as JSON
* [Update a deployment](docs/deploying.md), go back, or move a running cluster in
* [Use it from Python](docs/library.md), including the journal format
* `cluster-arc --help` lists every command, and `cluster-arc COMMAND --help` its options

A job directory is private. It holds prompts, answers and conversation handles
in the clear, so keep it out of version control. The harness trusts your account
and your adapter. Its digests reveal accidents and drift, not an attacker who
can write to the directory.

Run the tests with `python3 -m unittest discover -s tests`. They need no network,
and they run the commands in this documentation.
