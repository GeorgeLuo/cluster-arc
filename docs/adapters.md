# Adapters

An adapter connects the harness to whatever runs your model. It carries out one turn
at a time and reports what it saw. It never decides who works next, and it never
retries.

## Any program: `--adapter command`

Name a program in the role's profile. It reads one JSON request from standard input
and prints JSON lines, `{"say": "…"}` for progress and the return at the end.

```python
# agent.py
import json
import sys

turn = json.load(sys.stdin)
print(json.dumps({"say": f"Working as {turn['role']}"}), flush=True)
answer = "The note covers fixes, breaking changes and thanks."
print(json.dumps({
    "id": turn["id"],
    "session": turn["session"] or "conversation-1",
    "profile": turn["profile"],
    "text": f"ARC {turn['choices'][0].upper()} {turn['code']}\n{answer}" if turn["choices"] else answer,
}))
```

```sh
cat > plan.json <<'EOF'
{"kind": "flow", "start": "list",
 "steps": {"list": {"role": "author", "task": "List what the note must cover.", "next": {"ok": "done"}}},
 "roles": {"author": {"profile": {"command": ["python3", "../../agent.py"], "model": "example"}}}}
EOF
cluster-arc create note --plan plan.json --adapter command
cluster-arc run note
cluster-arc messages note
```

The program starts in the job's working directory and is independent of the driver. If
the driver dies, the program goes on, and the next driver picks its answer up. Its
request, output and exit status stay in `JOB/turns/ID`. A nonzero exit, or no return, holds
the turn. `cluster-arc interrupt` sends SIGTERM, once for each attempt, and SIGKILL with
`--force`. A program that then prints a return with the status `continue` can go on in the same
conversation.

| Request field | Meaning |
| --- | --- |
| `prompt` | The complete request text. |
| `session`, `position` | The conversation to continue, or null for a new one, and what your last return said about where it ends. |
| `profile` | The requested settings. |
| `choices`, `code` | Decisions the answer may state. The prompt explains the format. |
| `id`, `role`, `kind`, `number`, `attempt` | Which turn this is. `kind` is `step`, `decision`, `work` or `ask`. |
| `work`, `folder` | The shared working directory, and a private one for this attempt. |
| `inbox` | A file in `folder` where [notes and interrupts](#talk-to-a-running-agent) appear while the program runs. |
| `history` | Only in the first request to [a new agent](#support-a-change-of-agents) that has to read a file first. |

| Return field | Meaning |
| --- | --- |
| `id`, `session`, `profile`, `text` | Required. Report the conversation and settings that really ran. If they differ from the request, the turn is held. |
| `usage` | `{"scope": "delta", "total": {"input": 90, "output": 12}}`, optionally with `fresh`, `cache_read` and `cache_write`. Use the scope `cumulative` and add `session` for counters that run on. |
| `position` | Any JSON value that marks the end of the conversation. |
| `choice`, `tasks`, `until`, `told` | The decision, for an agent that decides through a tool and not in its text. `until` is `any` to go on after the next return, and `told` maps busy workers to notes. |
| `heard` | IDs of notes that reached the agent before this answer. |
| `resolved` | Operator notes that this turn settled, as `{"n1": "evidence"}`. |
| `proof` | Anything you want to keep as evidence. |
| `status` | `done` by default. Use `continue` if the segment ended without an answer, `limited` with `detected` and, if known, `reset` and `session`, or `refused` with a `reason`. |

## Your own class

Put a class named `Adapter` in a file and pass the file to `--adapter`. This one drives a
CLI that reads a prompt and prints one JSON event per line.

```python
# adapter.py
import json

import cluster_arc
from cluster_arc import Continue, Done, Limited, Running, Unsent, process


class Adapter(cluster_arc.Adapter):
    def run(self, turn, say):
        argv = ["my-agent", "--model", turn.profile["model"]]
        if "effort" in turn.profile:
            level = turn.profile["effort"]
            if level not in ("low", "high", "xhigh", "ultra"):
                raise cluster_arc.Hold("Unsupported effort for this client")
            argv += ["--effort", level]
        if turn.session:
            argv += ["--resume", turn.session]
        process.start(turn.folder, argv, stdin=turn.prompt, cwd=turn.work)
        for line in process.lines(turn.folder):
            event = json.loads(line)
            if event["type"] == "message":
                say(event["text"])
        return self.inspect(turn)

    def inspect(self, turn):
        if process.never_began(turn.folder):
            return Unsent({"program": "never began"})
        if process.running(turn.folder):
            return Running()
        lines = (turn.folder / "output").read_text().splitlines()
        events = {event["type"]: event for event in map(json.loads, lines)}
        session = events.get("session", {}).get("id")
        if "limit" in events:
            limit = events["limit"]
            return Limited(limit["at"], reset=limit.get("reset"), session=session)
        if "result" in events and process.result(turn.folder) == 0:
            result = events["result"]
            return Done(session, self.observed(result), result["text"],
                        usage={"scope": "delta", "total": result["usage"]})
        if session and process.interrupted(turn.folder):
            return Continue(session, self.observed(events["session"]))
        return None  # Nobody can tell, so the turn is held.

    @staticmethod
    def observed(event):
        return {key: event[key] for key in ("model", "effort") if key in event}

    def interrupt(self, turn, force):
        process.interrupt(turn.folder, force=force)
```

`run` carries the turn out. `inspect` explains an earlier attempt from its evidence and
must not send anything. Writing `run` so that it ends with `inspect`, as here, means that
a crash at any point is explained by the same code. `turn.folder` is the place for
evidence. It already contains the turn as `request.json`.

Use `turn.profile` on every attempt, also when a conversation goes on. The
[effort of a worker](teams.md#set-a-workers-effort) can change from one task to the next, and the
names of the levels are up to you. Report the settings that really ran. If they differ from the
request, the turn is held. If your client cannot change a setting within a conversation, raise
`Hold` before you send, and never open a new conversation instead.

| Outcome | Meaning |
| --- | --- |
| `Done(session, profile, text)` | The final answer. |
| `Continue(session, profile)` | The segment ended without an answer, and its conversation is intact. The turn goes on there. After an interruption it only goes on if a note waits. |
| `Limited(detected)` | A usage limit, seen during this attempt. Pass `session` only if the request had arrived in that conversation. |
| `Running()` | Someone else owns the turn now. The driver asks `inspect` again until it has an answer. |
| `Unsent(proof)` | Positive proof that the attempt did nothing. It is sent again, twice at most before the turn is held. A missing file is not proof. |
| `Refused(reason)` | The provider turned the attempt away before any work, and only a person can change that. A missing sign-in is an example. The turn is held, and `retry` goes on once the cause is solved. Pass `session` if the request is already in that conversation. |
| `None`, or any exception | Unexplained. The turn is held. |

Everything but `run` is optional.

| Method | Purpose |
| --- | --- |
| `inspect(turn)` | Explain an attempt after a crash or for `settle` and `retry`. |
| `interrupt(turn, force)` | Ask a running attempt to stop, and return at once. This is called from another process than `run`, and again if the operator repeats the command. `process.interrupt` sends a repeat only if the first signal did not go out. |
| `meter(profile)` | Read the provider's usage without spending any. Return a list like `[{"name": "five hours", "remaining": 0.4, "reset": 1900000000}]`. A turn is not started on an empty meter. |
| `fork(role, session, position, target, new_role)` | Copy a conversation for `new_role` of the job in the directory `target`. Return the session and position of the copy. |
| `adopt(role, session)` | Confirm that nobody else writes to a conversation, and return its position. |
| `start(command, log)` | Start the driver in the background, for example as a system service. By default it is a detached process. |
| `check_profile`, `history_path`, `session_log` | See [Support a change of agents](#support-a-change-of-agents). |

`self.root` is the job directory and `self.storage` is private space for the adapter in it.
An adapter can consist of several files. Import the ones next to it with
`from .helper import …`. They are pinned with it. List anything else it needs in `files`.

## Try a tool before you send

That a client lists a tool does not mean that it may use it. The call can be denied, or wait for
somebody to confirm it. If a turn is worthless without a tool, try the tool first. This needs a
client that can run a tool **without calling a model**. If yours cannot, there is no such check.

`checks.exercise` makes up a new challenge for each attempt. You pass it to the client, with the
same command, settings, directory and permissions as the turn will have, and return what the
client says about the call. That is the `tool`, `input`, `output`, `profile`, `session`,
`interactive` and `status`. Take all of them from the client, since your own settings prove
nothing. In this example, the client has a mode `--tool checksum`.

```python
# probed.py
import subprocess

from cluster_arc import Inbox, checks
from cluster_arc.adapters import Command
from cluster_arc.records import canonical, decode, digest, put, require, sha


class Adapter(Command):
    probe_timeout = 10

    def run(self, turn, say):
        def call(challenge):
            command = turn.profile["command"]
            require(type(command) is list and command, "Expected an argument list")
            request = dict(input=challenge, profile=turn.profile, session=turn.session)
            result = subprocess.run([*command, "--tool", "checksum"],
                                    input=canonical(request), cwd=turn.work, start_new_session=True,
                                    capture_output=True, timeout=self.probe_timeout)
            require(result.returncode == 0 and not result.stderr, "Tool check failed")
            return decode(result.stdout)

        seen = checks.exercise(turn, "checksum", call, lambda value: sha(value.encode()))
        put(turn.folder / "probe.json", {"checksum": digest(seen)}, create_only=True)
        require(not any(note.get("interrupt") for note in Inbox(turn).new()), "Interrupted before send")
        return super().run(turn, say)
```

Only the expected output for this challenge, from a completed call that asked nobody, lets the turn
go out. Otherwise it is held before anything is sent. Solve the cause and use `retry`, which tries
the tool again. Choose a harmless call that leaves the conversation alone, and limit how long it
may take. A check covers only what it tried. [The tests](../tests/test_tool_probe.py) have a
client that you can run.

## Talk to a running agent

You do not have to. A note that comes during a turn is sent as soon as the turn ends, and only
the answer after it counts. If your agent can take input while it works, you can save that
extra segment, and stop the agent without ending its program.

Whatever arrives for the attempt is added to `turn.inbox`, one JSON object on each line. A note
looks like `{"id": "n3", "at": "…", "text": "Use the other file."}`. An interrupt has
`"interrupt": true` in place of a text, and `"force": true` if the operator insists.
`Inbox(turn).new()` returns what has come since the last call. This adapter drives a client that
is steered over its standard input.

```python
# live.py
import json
import queue
import subprocess
import threading

import cluster_arc
from cluster_arc import Continue, Done, Inbox


class Adapter(cluster_arc.Adapter):
    def run(self, turn, say):
        events, inbox, sent, heard = queue.Queue(), Inbox(turn), [], []
        with subprocess.Popen(["my-agent", "serve"], cwd=turn.work, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as client:
            def read():
                for line in client.stdout:
                    events.put(json.loads(line))
                events.put(None)

            def send(method, **about):
                sent.append(about.pop("row", None))
                client.stdin.write(json.dumps({"id": len(sent), "method": method, **about}) + "\n")
                client.stdin.flush()

            threading.Thread(target=read, daemon=True).start()
            send("start", session=turn.session, model=turn.profile["model"], prompt=turn.prompt.decode())
            begun = events.get()["result"]
            while True:
                for row in inbox.new():
                    # The client refuses it if that turn is over by now.
                    method = "interrupt" if row.get("interrupt") else "steer"
                    send(method, turn=begun["turn"], text=row.get("text"), row=row)
                try:
                    event = events.get(timeout=0.05)
                except queue.Empty:
                    continue
                if event is None:
                    raise ConnectionError("The client ended without an answer")
                if event.get("event") == "message":
                    say(event["text"])      # progress, even if the client calls it final
                elif event.get("event") == "end" and event["turn"] == begun["turn"]:
                    break
                elif "result" in event and sent[event["id"] - 1].get("text"):
                    heard.append(sent[event["id"] - 1]["id"])
            client.stdin.close()
        profile = {"model": event["model"]}
        if event["status"] == "completed":
            return Done(begun["session"], profile, event["text"], heard=heard)
        if event["status"] == "interrupted":
            return Continue(begun["session"], profile, heard=heard)
        raise RuntimeError("The agent failed")

    def interrupt(self, turn, force):
        """Nothing to do here. run finds the request in its inbox."""
```

* Name a note in `heard` only if the client confirmed it before the turn ended. That you could
  write to the client confirms nothing. If the reply is missing or unclear, leave the note out.
  The agent then reads it twice, which does no harm.
* That a client accepts an interrupt does not mean that the turn was interrupted. It may finish
  first. Return `Continue` only if the end of the turn says so.
* Send everything for the native turn that you started. Then nothing can reach the next one.

This client ends together with the driver. Add an `inspect` that reads the provider's own
transcript if a finished answer should survive that.

## What makes an adapter safe

* Report the model, settings and conversation from what the provider says ran, never from
  what you asked for.
* Return `Done` only for a final answer to this prompt, once the turn itself has ended. A status
  message is progress, even if the provider labels it as final.
* An error in the middle of a turn is not the result of the turn. A read that was denied stays
  denied and belongs in `proof` or `say`. If the end of the turn is verified, its answer counts.
  If the turn itself failed, raise.
* Return `Limited` only for a structured refusal of this attempt. The words "usage limit" in a
  log or an answer prove nothing.
* When in doubt return `None`. A held turn costs a minute, a repeated one can cost a day.
* Use `position` to notice activity that did not come from the harness. Compare it with the
  end of the conversation before you send, and raise if it moved. After a `drop`, or a retry
  on your word, the position is null because the end is not known.
* Look at who wrote an entry, not at how many there are. The provider's own client may add
  some, for example a new date at midnight, and that is no second writer.
* Pass only visible text to `say`, never hidden reasoning, prompts or tool output.
* Do not give an answering member tools that change the work. For a turn of kind `ask`, the
  directory should be read-only.

## Carry and take over conversations

`fork` and `adopt` have to deal with how your provider stores conversations. If it uses
SQLite, `cluster_arc.sqlite_copy.snapshots` copies closed databases together with their
write-ahead logs, lets SQLite recover the copy, and checks that no committed page was lost.
Copying the main file alone can silently drop the latest messages.

### Check a retained position

If another process can use a conversation too, compare its end with `turn.position` before you go
on with it. A database in WAL mode may have the latest messages only in the log next to it, so read
a private copy as above. Hold the provider's own lock meanwhile and have no connection to the
original files open. This example has one integer position for each session.

```python
# retained.py
from contextlib import closing
import sqlite3

from cluster_arc import checks
from cluster_arc.records import require
from cluster_arc.sqlite_copy import snapshots


def position(index, scratch, session):
    with snapshots([index], scratch) as (folder, _):
        uri = (folder / index.name).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("pragma trusted_schema=off")
            rows = db.execute("select position from threads where id = ? limit 2", (session,)).fetchall()
    require(len(rows) == 1, "Expected one position for this session")
    return checks.count(rows[0][0])
```

Use the result only after the `with` block has ended without an error, because its end checks that
nothing changed during the copy. `adopt` can return this position once it knows that the old
writer is gone. `run` compares it with `turn.position` and raises if it differs or is unknown.
After the client has closed, `Done` reports the new one. If both files next to the database are
gone, its content may be old without looking so. Then you need another proof of where the
conversation ends. [The tests](../tests/test_wal_resume.py) have a complete desk that works this way.

## Hand turns to people: `--adapter files`

Someone reads `JOB/turns/ID/request.json` and answers it with a return as above.

```sh
cluster-arc example flow > flow.json
cluster-arc create by-hand --plan flow.json --adapter files
cluster-arc start by-hand
until ls by-hand/turns/*/request.json 2> /dev/null; do sleep 0.1; done
python3 - <<'EOF' > return.json
import glob, json
turn = json.load(open(glob.glob("by-hand/turns/*/request.json")[0]))
print(json.dumps({"id": turn["id"], "session": "me", "profile": turn["profile"], "text": "Three points."}))
EOF
cluster-arc pause by-hand
cluster-arc receive by-hand return.json
cluster-arc drain by-hand
```

The job is paused here so that it ends with this answer. If no answer is going to come,
`cluster-arc interrupt JOB ROLE` withdraws the request. The turn is then held, and you can
drop it or send it again.

## Support a change of agents

After a [swap](members.md#give-a-seat-to-another-agent), the same adapter serves another agent in the
same seat. If yours takes its settings from `turn.profile`, and starts a new conversation when
`turn.session` is empty, there is nothing to add. If it keeps a client for each role, it has to let
go of it when the profile changes.

Three optional methods help with it.

| Method | Purpose |
| --- | --- |
| `check_profile(role, profile)` | Raise `Hold` if a new agent could not run with this profile. This is asked before the swap, so a mistake does not cost a turn. Do not call anyone for it. |
| `history_path(role, profile, path)` | Return the absolute path at which an agent with this profile can read the file at `path`. This is asked for a log of more than 48 KiB, at the swap and again before the request goes out. If your agents run as the same user, return `path`. Without this method, a swap with such a long history is refused. |
| `session_log(role, session, position)` | Export a conversation that did not begin in this job, or of which you have more than the journal. |

If a log is passed as a file, the first request comes with `turn.history`. It has the `path` on this
machine, the `location` that `history_path` returned, and the `sha256`. If your agents run in a
sandbox, make this one file readable there, and check its digest from inside before you send.
Never open up the whole `objects` directory. Leave the prompt as it is, since it already mentions
the file.

`session_log` returns the visible messages from the first instruction to exactly that position.

```json
{
  "session": "example",
  "position": {"end": 3},
  "messages": [
    {"speaker": "user", "kind": "input", "text": "Which box is fragile?"},
    {"speaker": "agent", "kind": "progress", "text": "Checking the labels."},
    {"speaker": "agent", "kind": "answer", "text": "The blue one."}
  ]
}
```

What the operator said has the kind `input`, and only goes to the new agent with `--include-inputs`.
`assignment`, `dispatch` and `note` are for what another agent said to this one. Leave out raw
requests, tools and hidden reasoning. An export with something that looks like a secret is refused.
Return `None` to have the log made from the journal, and raise `Hold` if you cannot vouch for it.

## Controls, foreground work and capacity

* While holding `Job.change()`, call `controls.action(state, turn, row)` on a
  pending inbox row and durably claim it before sending a byte. Skip a
  withdrawn row. Keep distinct evidence of a send, acceptance, actual
  delivery and terminal result. Use `controls.withdraw` for an operator's
  unsent turn-only input only when the sender uses the same lock and
  `unclaimed` can positively exclude any possible delivery. Never replay a
  partial write. A cooperative stop still needs proof that work ended.
* For a protocol with queued, started and terminal command markers,
  `controls.command_step` checks order within one authenticated command.
  The adapter binds every auxiliary command to its claim, verifies messages,
  tools, identity and final outcome and rejects unresolved controls.
  `controls.incident` builds a local reference from allowed codes and the
  current receipt. It issues no commands and sends nothing.
* `foreground.serve(dispatch, directory)` handles a line-oriented JSON-RPC
  tool channel. Give clients of the same attempt one trusted private
  directory outside the agent's workspace. Calls use a nonblocking directory
  lock. A second call during a foreground operation receives an error.
  EOF waits for the active operation. The dispatcher must save genuine exit
  evidence before returning. A client timeout alone proves neither failure
  nor safe retry. Configure the client for the actual tool duration.
  `foreground.drain` consumes all output with bounded head and tail capture.
* Set `Adapter.recheck_limits = True` only when `inspect` reconstructs the
  exact `Limited` outcome from the sealed original request and attempt files.
  Arc checks it again before resending or continuing. If settlement added an
  observation, validate it again in `recorded_limit(outcome, proof)`.
  Implement `capacity(turn, receipt)` only with a trusted, non-inference status
  channel. Return `None` for unknown, otherwise a dict with a boolean
  `available`, integer UTC epoch seconds `checked`, and `proof` containing
  the SHA-256 of the sanitized observation. The check must postdate the
  limit, be at most two minutes old and apply to this role and attempt.

## When a worker report is withheld

A worker can complete successfully even when the channel can deliver only a
withholding notice. The latest worker return in `status` has a
`report_visibility` field. The lead and reviewer receive an explicit notice
in place of a withheld return, including for large reports. A later prompt
continues to identify that gap while the report remains current.

For a result tool, check the caller's access and select the return from the
job's verified state. Use the same projection before recording what was read.

```python
# result_tool.py
from cluster_arc import reports


def result_for_lead(job, worker):
    turn = job.state()["latest"][worker]
    result = reports.read(job, turn)
    if result.visibility == "withheld":
        return {"withheld": True, "sequence": result.sequence}
    return {"report": result.text, "sequence": result.sequence}
```

Record a read only after successful delivery. Include the sequence and role in
the receipt. Several turns can have the same text and digest. When an
independent review is needed, `reports.withheld_origin(job, role, sequence, receipt)`
checks the exact settlement against a trusted journal receipt and returns its
identity and evidence references. It cannot recover text. A deployment may
offer a separately reviewed result from independent evidence to the authorized
recipient. Keep that result distinct from the original, bind it to this origin,
and retain the withholding notice. An acknowledgment of the notice proves
neither review of the work nor permission to repeat it. Keep the original
transport evidence private.
