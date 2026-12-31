# Ask a member

Every role keeps its conversation when a job is finished. You can go on talking to
it, and it remembers the work and your earlier questions.

```sh
cluster-arc example team > plan.json
echo "Write poem.txt, four lines about the sea." > goal.md
cluster-arc create poem --plan plan.json --goal goal.md --adapter demo
cluster-arc run poem
echo "What would you improve?" | cluster-arc ask poem arbiter
echo "Which line first?" | cluster-arc ask poem arbiter --id follow-up
cluster-arc answer poem follow-up
```

`ask` reads the question from standard input, prints the request ID to standard
error and the answer to standard output. It starts a background driver, so the
answer arrives even if your connection drops.

* Reconnect with `cluster-arc answer JOB ID --wait`. This never asks again.
* Choose your own ID with `--id` if you might lose the output. Asking again with
  the same ID and the same question returns the same answer. A different question
  under a used ID is refused.
* `--no-wait` returns as soon as the question is recorded.
* Questions to one member are answered in order. Different members answer at the
  same time and do not wait for each other.
* While a member works on a question, `cluster-arc note JOB ROLE` adds to that question.
  The member reads it before the answer counts.
* `cluster-arc interrupt JOB ROLE` stops the question. If the adapter confirms it, the
  question ends without an answer, `answer` exits with code 4, and the next question
  begins in the same conversation. If a note waits, the member goes on with it instead.
  You can [name the turn](teams.md#reach-exactly-one-turn-once) in both cases.
* `cluster-arc answer JOB ID --json` tells the whole story of one question, with every
  attempt at it, however many others came later.
* `cluster-arc status JOB` lists the members and the questions that still wait for an
  answer.

A question cannot change an approval or start new work in the team. To hand
someone more work, [start the next team](teams.md#start-the-next-team).

## Keep members at a desk

A desk is a job without a goal. Its members only answer questions.

```sh
cluster-arc example desk > desk.json
cluster-arc create office --plan desk.json --adapter demo
echo "Remember the number seven." | cluster-arc ask office reviewer
echo "Which number?" | cluster-arc ask office reviewer --profile careful
```

```json
{
  "kind": "desk",
  "members": {
    "reviewer": {
      "profiles": {
        "default": {"model": "example"},
        "careful": {"model": "example", "effort": "high"}
      }
    }
  }
}
```

A member can have several profiles for the same conversation, for example one with
wider permissions. `--profile` picks one for a single question.

Add someone later with `cluster-arc enroll office second member.json`, where the
file holds one member as above. Enrolling a present member again replaces its
profiles, and it keeps its conversation.

## Give a member a seat in another job

```sh
cluster-arc create ballad --plan plan.json --goal goal.md --adapter demo --carry arbiter=office:reviewer
cluster-arc run ballad
```

`--carry ROLE=JOB:MEMBER` begins a role with a copy of a member's conversation.
Here the reviewer from the desk becomes the arbiter of a new team and still knows
everything you told it. The original stays at the desk, and the two do not affect
each other from then on.

The member can come from a desk or from any finished job. It must not have an open
question. The seat can be any role of a team, a persistent role of a flow, or a
place at a new desk. Your adapter has to support
[`fork`](adapters.md#carry-and-take-over-conversations).

For a lead and its existing workers, set `"arbiter": null` in the team's roles
and use [operator dispatch and approval](teams.md#take-the-arbiters-seat).
Carry the lead and each retained worker by name. Set their future
[worker efforts](teams.md#set-a-workers-effort) in the destination plan.
Leave a new worker out of `--carry` and have the lead assign its name when needed.

An adapter can give a copy a different handle. For an exclusive move that must
keep the same identities, verify the actual handles and positions under the
adapter's writer locks. Retire the source desk seats before the target runs.
If exclusive continuity cannot be established, stop before dispatch.

## Bring a conversation along

A member may already exist, in a terminal of yours or under another controller.
Give its native handle as `"session"`. The member then waits until you admit it.

```console
$ cat member.json
{"session": "0a51…", "profiles": {"default": {"model": "example"}}}
$ cluster-arc enroll office engineer member.json
$ cluster-arc admit office engineer
{"hold": "The old writer still runs"}
$ cluster-arc admit office engineer      # after the old writer has exited
$ echo "Confirm that you are here." | cluster-arc ask office engineer
```

`admit` asks your adapter whether anyone else still writes to the conversation.
Until it says no, nobody can ask. This makes a move safe even if the member itself
prepares it as its last act under the old controller.

`cluster-arc retire office engineer "Moved to the new desk"` gives a conversation
up again. Its answers stay readable. The member can return with `enroll` and
`admit`.

## Replace a seat

`cluster-arc swap JOB ROLE PROFILE.json` replaces one idle occupant of a
paused job. Use it for a named worker, a lead, an agent arbiter, a persistent
flow role or an open desk member with a retained conversation. The role name
stays the same. The next actual task or question opens a **new conversation**,
even for the same model. Swap itself sends nothing.

For example, replace the writer of the demo team above. Stop if the receipt
or role differs from the one you reviewed.

```sh
cluster-arc drain poem
cluster-arc verify poem
receipt=$(cluster-arc status poem | python3 -c 'import json,sys; print(json.load(sys.stdin)["receipt"])')
echo '{"provider":"other","model":"illustrator","effort":"high"}' > target.json
cluster-arc swap poem writer target.json --expect "$receipt" --resume
cluster-arc log poem --role writer -n 1
cluster-arc resume poem
echo "What remains to be checked?" | cluster-arc ask poem writer --id recheck
cluster-arc verify poem
```

Omit `--resume` for a clean start. The current job's ordinary instructions,
reports and routing still apply. Check `cluster-arc notes JOB ROLE` first.
Open standing notes belong to the seat and can appear in the new task even
without history. Clear any that should end with the old occupant.

Give the **complete** new profile including
`model` and any provider, effort and options the installed adapter requires.
Only use trusted settings. Profiles are visible in job records and may select
an executable. Never include secrets or native session handles.

* The old conversation, attempts, answers, usage and reports stay in the archive.
  The outgoing backup, effort override and desk profile aliases do not transfer.
  The desk gets a single `default` profile. The other seats keep their settings.
* Drain releases the driver. It cannot resolve an issued, held, running or limited
  turn, or a pending question. Finish or resolve these for the seat first.
  A swap cannot take back the predecessor's unread report. The lead can still read it.
* Inspect `status` under `replacements` until the adapter proves a new conversation.
  `last` continues to show the actual last result. A stale receipt or another swap
  before first use is refused. After a disconnect check `log` before proceeding.

### What the replacement reads

`--resume` freezes a chronological log of the immediate predecessor at the
swap receipt. The first prompt asks the agent to resume from that historical
evidence and marks the current assignment separately. This works across
providers without importing a session. It does not recreate private model state.

By default Arc produces a **partial** journal projection. It can include
addressed assignments and dispatches, flow tasks, delivered lead notes, routed
returns, sealed visible progress, interim answers, decisions and results.
It excludes unrelated seats, internal packets, raw provider logs, tools and
private reasoning. It marks withheld inputs and old, unsealed progress.
Messages in a mutable viewer feed alone are insufficient.

Questions, operator notes, goals and operator dispatches are private by default.
Add `--resume --include-inputs` **only** when authorized to share those inputs
for this conversation with the replacement provider. For a desk this is often
necessary. Arc refuses an answer-only log, unsafe content, missing sealed
evidence or a log with no outcome. Sensitive-text detection is a backstop,
so review the intended disclosure first. `status` and `log` show the source,
log digest, whether it is partial and whether sharing operator inputs was authorized.

Carried or admitted conversations require a [verified adapter export](adapters.md#replacement-history).
A long log needs a readable file. Arc stops if it cannot provide one.
An unsent retry gets the same prompt. A continuation after confirmed intake
gets no second copy. A hold still needs normal [recovery](recovery.md).
If you drop an attempt before any conversation was bound, the next real
task still gets the frozen log.
