# Persistent teams

Use `cluster_arc_team.team.Team` for one persistent coordinator with named
workers. Each call commits a single control or observation in a local SQLite
journal. The caller owns authentication, exclusive custody of the working
directory, transport, original evidence, and the decision to halt or finish.
The library never runs a program, chooses a task, or schedules a retry.

## Open and claim

Use a new directory under a private parent. Supply a stable release digest.
This example creates a request and claims it without launching anything.

~~~python
from pathlib import Path
from tempfile import TemporaryDirectory

from cluster_arc.records import digest
from cluster_arc_team.team import Team

profile = dict(model="example", effort=None, limit_mib=None, instructions="sample")
plan = dict(common="sample contract", lead=profile, worker=profile,
            minimum_workers=1, checks=["review"], recoveries=[])
release = digest("example release")
with TemporaryDirectory() as directory:
    root = Path(directory) / "team"
    team = Team.create(root, release, plan, "example task")
    state = team.state()
    lead = state["latest"]["lead"]
    head, claim, request = team.claim(state["receipt"], "lead", lead["id"], lead["request"])
    print(Team(root, release).status()["roles"]["lead"]["status"])
~~~

Use `Team(root, release, reader=reader)` to reopen an existing team. A
missing or changed journal, a different release or an existing directory
on creation puts the operation on hold. Protect the directory from other
writers and retain the last verified receipt independently to detect
rollback of the entire store.

`state()` returns private replay state. `history()` returns the verified
event and receipt pairs. `status()` omits task text, reports and session
handles. Every transition requires the last verified receipt. The receipt
fences concurrent writers. It does not authenticate them.

Only the winner of `claim` receives launch permission, with the new head,
claim digest and canonical request bytes. These bytes are in the same
format as a file adapter request. Verify the request digest, check for a
subsequent stop under the host's dispatch lock, then launch once. A lost
acknowledgment leaves a claim that needs reconciliation. Never infer that
a missing process or output makes the ticket available again.

## Record observations

`team.record(head, kind, **fields)` returns the new private state. Refresh
the head after each operation. Keys and hashes below come from the matching
entry under `state["latest"][role]`. The coordinator's start digest is
`by`. It remains stable across authorized continuations.

| Kind | Required fields and effect |
| --- | --- |
| start | role, id, claim, launch (launch evidence digest), identity. The identity has role, model, effort, limit_mib and session. Match the requested runtime and any preceding session. |
| dispatch | by, jobs. Each member of the list has role and task. For an existing role include after equal to its last delivered result digest. The whole batch is issued atomically. Claim each ticket separately. |
| note | by, role, id, text. Only a running recipient can receive a note. The adapter handles delivery. |
| progress | role, id, start, checkpoint. The checkpoint is an evidence reference. |
| return | The complete worker receipt below. A late return can be recorded after halt. |
| join | by, results. Supply a mapping from every worker role to its latest delivered result digest. New assignments invalidate the join. |
| finish | by, join (the current joined digest), summary, checks. The coordinator must supply nonempty text for exactly the configured checks and meet the worker minimum. |
| pause, unpause | No fields. Temporarily gate new actions in an open team. Outstanding deliveries and progress remain recordable. |
| halt | reason. Stops further work and preserves the stop in the journal. The host must enforce interruption of running processes. |

A delivery receipt contains the exact role, id, request digest, claim,
start and observed identity. Also supply boolean verified and settled
(both true), integer exit, transport outcome (`completed` or `failed`), report
text, output (SHA-256 of the exact UTF-8 report), transcript, diagnostics,
artifacts (list), warnings (ordered list of digests), and usage. References
contain location, bytes, sha256. Locations are opaque. Usage follows the
base engine's delta or cumulative protocol. Supply a usage_note only for
null usage. The application verifies the references and retains their bytes.

A nonzero exit or failed transport stays failed. A complete warning-free
delivery is collectible with `team.collect(head, role, id)`. A report with
warnings stays held until formally admitted. A delivered report says nothing
about whether the task passed. The library validates the presence and shape
of the coordinator's review, leaving its substance to the coordinator.

## Verify a recovered delivery

The plan's recoveries field lists allowed ordered sequences of warning
digests. An empty list disables recovery. For `team.admit(head, roles)`,
configure a trusted, deterministic `reader(turn_id)` that independently
parses the original retained captures. It must reject ambiguous frames,
unexpected diagnostics and any failed, partial or inconsistent attempt.
It returns a list of evidence objects in this exact order.

1. A started event with id, role, identity, request, claim and start.
2. One warning event per observed warning, each with sha256.
3. One final event with the output sha256.
4. One completed event with verified, settled, exit, transcript,
   diagnostics, artifacts and usage.

Use the key `event` for each event name. Never derive the reader's observations
from the expected receipt. Only the turn identifier is passed to the reader.
The engine compares every field, order and type to the original delivery
and plan, admits all the named holds at one source cut or none, and requires
the same independent evidence on future replay. Protect the reader and raw
evidence as part of the trusted adapter. The original warnings, return and
halt remain in history. Recovery alone permits no new work after a halt.

## Resume a halted team under an amendment

1. Verify the halt, absence of unfinished workers, retained coordinator and
   workspace. With the current head, record `authorize` with halt (the last
   entry in stops), authority (a unique authorization document digest),
   workspace (snapshot digest), and amendment (exact text). Record the
   caller's authorization and snapshot outside the journal too.
2. Recheck the workspace. Call `team.present(head, workspace)` once. It
   durably records presentation before returning its receipt and the exact
   UTF-8 bytes to deliver to the same coordinator. If delivery is uncertain,
   reconcile it. A second presentation is refused.
3. On confirmed acknowledgment, record `acknowledge` with by, workspace,
   presentation (the receipt from step 2) and text (the SHA-256 of the
   received bytes). Check the workspace again before recording it.

Only acknowledgment opens the next segment. Old reports and session
bindings remain available. New packets carry the original contract and
the amendments in order. A new join requires at least one new worker
delivery in this segment. A further halt during uncertain presentation
keeps the team closed for reconciliation. There is no automatic relaunch.
