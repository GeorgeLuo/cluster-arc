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
Carry the lead and each worker by name. A worker that is new does not need to be
named. Two jobs must never write to the same conversation, so if your adapter does not make
a real copy, `retire` the member at the desk before the team runs.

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

## Give a seat to another agent

A seat can change hands while everything else in the job stays as it is. `swap` gives the seat of
one role to another model, or to a fresh conversation with the same one. The role keeps its name,
its instructions and its place in the job. The new agent starts a new conversation with its next
turn, and remembers nothing.

```sh
echo '{"provider": "other", "model": "illustrator", "effort": "high"}' > target.json
cluster-arc drain poem
cluster-arc swap poem writer target.json --history --include-inputs
cluster-arc resume poem
echo "What remains to be checked?" | cluster-arc ask poem writer --id recheck
```

The file has the complete profile that your adapter needs, not only what changes. `status`
shows profiles, so keep secrets out of them. The role must not have an open turn, so `drop` one
that is not going to finish.

* **You can correct the choice.** Until the new agent has answered for the first time, another
  `swap` takes the place of the last one. If its first turn is held because the profile does not
  work, `drop` that turn and swap again.
* The old conversation and its answers stay on record. A report that the lead has not read yet
  is still read.
* A lead is told which of its workers remember nothing, so that it gives them all they need.
* The backup, the effort and the named profiles of a desk member belong to the old agent, and
  go with it.
* Open notes belong to the role, so the new agent gets them. `clear` those that were meant for the
  old one. A steer that waits has to be read or cleared first.

Any role with a conversation can be swapped, except a flow role that starts fresh on every step
anyway. Before its first turn, a role changes its profile with
[`configure`](teams.md#change-the-plan), and a desk member with `enroll`.

### What the new agent gets to read

Without `--history`, it gets its next request and nothing else.

With `--history`, there is a log before that request. It shows what the old agent was asked, its
visible progress, its answers and decisions, and work that ended without an answer. The log is
frozen at the swap and covers the agent that you replace, not the ones before it. It only has what
was said to that agent and by it, without tools or private reasoning.

**Your own inputs are private.** Questions, notes, the goal and your dispatches are left out and
marked, unless you add `--include-inputs`. If that leaves nothing that says what the agent was
asked, as at a desk, the swap is refused. An answer can still quote you. A message that looks like
it has a secret in it is withheld, but do not rely on that.

`status` lists new agents who have not had a turn yet under `replacements`, with the source of the
log and whether it is `partial`. A log from the journal always counts as partial, because an
agent sees more than the journal keeps.

* A conversation that was carried or admitted began elsewhere. Its history needs an adapter that
  can [export it](adapters.md#support-a-change-of-agents).
* A log of more than 48 KiB is passed as a file. If the new agent cannot read it when its turn
  goes out, the turn is held and `status` says why.
