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
