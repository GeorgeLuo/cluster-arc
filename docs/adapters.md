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

The level names above belong to the example client. Translate the resolved
`turn.profile` on **every** invocation, including resume. Check the old position
against the last verified settings, then apply the new effort for this turn.
Report the settings observed for this attempt. A missing or different effort
holds the result. If the client cannot change effort in the same conversation,
reject the request before sending. Never silently open a replacement.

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

`self.root` is the job directory and `self.storage` is private space for the adapter in it.
An adapter can consist of several files. Import the ones next to it with
`from .helper import …`. They are pinned with it. List anything else it needs in `files`.

## Try a tool before you send

A listed tool may still be denied or wait for a prompt. If a turn depends on it,
use a client that can exercise it **without a model call**. Run the check on each
attempt, including resumes, with the same command, settings, working directory and
permissions. Choose a harmless operation that leaves the conversation untouched.

Here the client's `--tool checksum` mode accepts a fresh challenge on standard input.
It must use the same noninteractive tool dispatcher as a normal turn. If the client
cannot do that without sending a prompt, stop before dispatch.
It reports the actual `tool`, `input`, `output`, `profile`, `session`, `interactive`
flag and completion `status`. The adapter must get those fields from the client.
A listing, a log message or the requested settings alone cannot prove execution.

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

The timeout covers only the harmless call. `exercise` requires a completed,
noninteractive result for this challenge and conversation with exactly the expected
output. A failure holds the turn before the command adapter sends it. Fix the cause
and use `retry` for a fresh check. A successful probe covers only this operation
under the conditions just tested. See [the runnable offline client and tests](../tests/test_tool_probe.py).

## Talk to a running agent

You do not have to. A note that comes during a turn is sent as soon as the turn ends, and only
the answer after it counts. If your agent can take input while it works, you can save that
extra segment, and stop the agent without ending its program.

A wrapper can expose [steering](teams.md#wake-a-waiting-lead) by passing
`role`, the original bytes and a stable `key` to `Job.steer`. Pass `turn`
only to require an active turn with that number. Use the ordinary driver
and status and notes views. A waiting lead receives a standard request
in its retained conversation, including the busy roster. Keep its ability
to choose `wait` and address busy workers through the normal plan.

For an active attempt, pass through inbox records exactly once by their
IDs. Include an ID in `heard` only after verifying receipt in that conversation.
A pipe write or transport acknowledgment alone is insufficient. When the
client cannot take input live, let Arc handle the next segment. Preserve
uncertain sends for inspection and hold the attempt if delivery is ambiguous.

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

* Name a note in `heard` only if the client confirmed it before the turn ended. If the reply is
  missing or unclear, leave the note out. The agent then reads it twice, which does no harm.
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

Read the closed index before resuming, while holding the provider's lifecycle lock.
No connection to the original files may remain open. Here the provider stores one
integer position per session. Read only the private copy and use the result **after**
the context exits. The exit check catches a change during the read.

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

After confirming exclusive custody, `adopt` can return
`position(index, self.storage, session)`. Before sending, compare the new reading with
`turn.position`. Stop if the position is unknown or differs. Record the new position in
`Done` after the client closes. If both sidecars disappeared, even a valid main file can
be stale. Initial admission then needs independent evidence of the correct boundary.
See [the resume test](../tests/test_wal_resume.py) for a working desk example.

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

## Replacement history

[Swapping a seat](members.md#replace-a-seat) leaves the job's adapter installed.
Route by the complete `turn.profile` and honor `session=None` and `position=None`
even if you have a cache keyed by role. Create a genuinely new conversation on
first use. Report the observed profile, independent session and position.
Reject unsupported settings before sending. Preserve the predecessor's store
and use distinct handles across providers. An adapter upgrade is needed first
if the existing adapter cannot do this. Never infer that a request was unsent.
Implement `check_profile(self, role, profile)` to raise `Hold` for unsupported
settings before a swap commits. Keep this check local and free of effects.

The optional read-only `session_log(self, role, session, position)` runs under
the paused writer lock only for `--resume`. Return `None` for the built-in
partial journal view of a local conversation. An adapter that owns a fuller
log should verify the exact session and non-null end position against its
sealed evidence and return the following shape in chronological order.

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

Supply the full **visible** working conversation starting with its first
instruction. Arc requires a shareable instruction followed by an outcome.
Mark private questions and operator direction as `input`. Arc withholds them
without `--include-inputs`.
For a verified, transferable incoming task use `assignment`, `dispatch` or
`note`. These are addressed handoffs, never a way to relabel operator inputs.
Do not return raw requests, prior bootstrap logs, transcripts of other seats,
credentials, tool traces or hidden reasoning. Raise `Hold` if provenance,
completeness or disclosure is uncertain. The core checks the returned identity,
position, message shape and visible text. The adapter owns source verification.

Arc embeds up to 16 KiB of JSON Lines. Above that it pins the entire log
(up to 64 MiB) as one private file. `history_path(self, role, profile, path)`
must return the absolute path the replacement can read. Arc calls it at swap
and rechecks it before sending. The local `command` adapter uses the file
directly. Other integrations must explicitly support file delivery.

For this first request only, `turn.history` (also `history` in command JSON)
includes the host `path`, worker `location` and `sha256`. Map **only that
file**, read-only, at the given location. Check the complete digest and actual
read access inside the worker environment before sending. Never expose the
object directory or rely on an inaccessible host path. Keep the mapping
available for the attempt and its evidence for recovery. Pass `turn.prompt`
unchanged and do not prepend history yourself.
