# Flows

A flow is a graph of steps. One role works on each step and its result picks the
next one, so a flow can branch and loop.

```sh
cluster-arc example flow > plan.json
cluster-arc create note --plan plan.json --adapter demo
cluster-arc run note --once
cluster-arc status note
cluster-arc run note
```

`--once` runs a single step. Without it the flow runs until it is done, paused or
needs you.

```json
{
  "kind": "flow",
  "start": "draft",
  "steps": {
    "draft": {"role": "author", "task": "Write the release note.", "next": {"ok": "check"}},
    "check": {"role": "editor", "task": "Check it.", "next": {"pass": "done", "revise": "draft"}}
  },
  "roles": {
    "author": {"profile": {"model": "example"}, "instructions": "You write release notes."},
    "editor": {"profile": {"model": "example"}, "session": "fresh", "history": 4}
  },
  "max_turns": 12
}
```

`done` ends the flow. If a step has several possible results, the role is told how
to name the one it chose. With a single result it just answers.

| Field of a role | Meaning |
| --- | --- |
| `session` | `persistent` keeps one conversation across the role's steps. `fresh` starts a new one each time. The default is `persistent`. |
| `history` | How many earlier results the request includes, at most 16. The default is 2. |
| `memory_bytes` | Room for those results. Longer ones are passed as a file path. The default is 16384. |
| `profile`, `instructions`, `backup` | As in a [team](teams.md#create-one). |

`max_turns` ends a loop that never converges. `window`, notes, pausing and recovery
work as they do for teams. When the flow is done, you can [ask](members.md) every
role that kept its conversation. Such a role can also
[begin with a conversation from another job](members.md#give-a-member-a-seat-in-another-job).
