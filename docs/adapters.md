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
the turn.

| Request field | Meaning |
| --- | --- |
| `prompt` | The complete request text. |
| `session`, `position` | The conversation to continue, or null for a new one, and what your last return said about where it ends. |
| `profile` | The requested settings. |
| `choices`, `code` | Decisions the answer may state. The prompt explains the format. |
| `id`, `role`, `kind`, `number`, `attempt` | Which turn this is. `kind` is `step`, `decision`, `work` or `ask`. |
| `work`, `folder` | The shared working directory, and a private one for this attempt. |

| Return field | Meaning |
| --- | --- |
| `id`, `session`, `profile`, `text` | Required. Report the conversation and settings that really ran. If they differ from the request, the turn is held. |
| `usage` | `{"scope": "delta", "total": {"input": 90, "output": 12}}`, optionally with `fresh`, `cache_read` and `cache_write`. Use the scope `cumulative` and add `session` for counters that run on. |
| `position` | Any JSON value that marks the end of the conversation. |
| `choice`, `tasks` | The decision, for an agent that decides through a tool and not in its text. |
| `resolved` | Operator notes that this turn settled, as `{"n1": "evidence"}`. |
| `proof` | Anything you want to keep as evidence. |
| `status` | `done` by default. Use `continue` if the segment ended without an answer, or `limited` with `detected` and, if known, `reset` and `session`. |

## Your own class

Put a class named `Adapter` in a file and pass the file to `--adapter`. This one drives a
CLI that reads a prompt and prints one JSON event per line.

```python
# adapter.py
import json

import cluster_arc
from cluster_arc import Done, Limited, Running, Unsent, process


class Adapter(cluster_arc.Adapter):
    def run(self, turn, say):
        argv = ["my-agent", "--model", turn.profile["model"]]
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
            return Done(session, {"model": result["model"]}, result["text"],
                        usage={"scope": "delta", "total": result["usage"]})
        return None  # Nobody can tell, so the turn is held.

    def interrupt(self, turn, force):
        process.interrupt(turn.folder, force=force)
```

`run` carries the turn out. `inspect` explains an earlier attempt from its evidence and
must not send anything. Writing `run` so that it ends with `inspect`, as here, means that
a crash at any point is explained by the same code. `turn.folder` is the place for
evidence. It already contains the turn as `request.json`.

| Outcome | Meaning |
| --- | --- |
| `Done(session, profile, text)` | The final answer. |
| `Continue(session, profile)` | The segment ended cleanly without an answer. The turn goes on in the same conversation. |
| `Limited(detected)` | A usage limit, seen during this attempt. Pass `session` only if the request had arrived in that conversation. |
| `Running()` | Someone else owns the turn now. The driver asks `inspect` again until it has an answer. |
| `Unsent(proof)` | Positive proof that the attempt did nothing. It is sent again, twice at most before the turn is held. A missing file is not proof. |
| `None`, or any exception | Unexplained. The turn is held. |

Everything but `run` is optional.

| Method | Purpose |
| --- | --- |
| `inspect(turn)` | Explain an attempt after a crash or for `settle` and `retry`. |
| `interrupt(turn, force)` | Stop a running attempt. |
| `meter(profile)` | Read the provider's usage without spending any. Return a list like `[{"name": "five hours", "remaining": 0.4, "reset": 1900000000}]`. A turn is not started on an empty meter. |
| `fork(role, session, position, target, new_role)` | Copy a conversation for `new_role` of the job in the directory `target`. Return the session and position of the copy. |
| `adopt(role, session)` | Confirm that nobody else writes to a conversation, and return its position. |
| `start(command, log)` | Start the driver in the background, for example as a system service. By default it is a detached process. |

`self.root` is the job directory and `self.storage` is private space for the adapter in it.
List helper files next to the adapter in `files`, so that they are pinned with it.

## What makes an adapter safe

* Report the model, settings and conversation from what the provider says ran, never from
  what you asked for.
* Return `Done` only for a final answer to this prompt. Text that merely looks final, such as
  a notification in the middle of a turn, is progress.
* Return `Limited` only for a structured refusal of this attempt. The words "usage limit" in a
  log or an answer prove nothing.
* When in doubt return `None`. A held turn costs a minute, a repeated one can cost a day.
* Use `position` to notice activity that did not come from the harness. Compare it with the
  end of the conversation before you send, and raise if it moved. After a `drop`, or a retry
  on your word, the position is null because the end is not known.
* Pass only visible text to `say`, never hidden reasoning, prompts or tool output.
* Do not give an answering member tools that change the work. For a turn of kind `ask`, the
  directory should be read-only.

## Carry and take over conversations

`fork` and `adopt` have to deal with how your provider stores conversations. If it uses
SQLite, `cluster_arc.sqlite_copy.snapshots` copies closed databases together with their
write-ahead logs, lets SQLite recover the copy, and checks that no committed page was lost.
Copying the main file alone can silently drop the latest messages.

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
