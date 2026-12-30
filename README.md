# Cluster Arc

Run a small workflow one action at a time or continuously, with the same local
journal and a durable request before each effect. Requires Python 3.11+ on a
POSIX host with local SQLite, hard links and advisory file locks. No service or
third-party runtime packages are needed.

For a chronological view across roles, see [Follow a team's visible
output](docs/messages.md). The foreground reader supports history, last N,
live follow and JSON Lines.

The [persistent team API](docs/teams.md) supports named worker batches,
one-use claims, verified deliveries, joins and explicit continuation after
a halt. It leaves process execution to the host.

[Independent review rounds](docs/rounds.md) add a separate dispatch author
and reviewer, verified handoffs, corrective rounds and shared capacity holds.

[Duplicate an approved team](docs/duplicate.md) with a new name and goal.
Repeat `--carry ROLE` for each conversation to continue. Other roles start fresh.

[Retry an interrupted worker](docs/rounds.md#retry-a-worker-turn) by role
when the host can prove the attempt never executed the assignment.

[Ask any retained member](docs/inquiries.md) with
`cluster-arc ask TEAM ROLE < question.txt`. Follow-ups continue that member's
conversation. Reconnect by request ID while the approved workflow stays closed.
If setup stopped after approval, [finish the passive channel](docs/inquiries.md#finish-interrupted-setup-after-approval)
without restarting the team.

[Transfer a single retained member](docs/single.md) to a named owner at a
committed checkpoint. Keep the existing inbox, verify one acknowledgment
and accept new tasks on demand.

[Address a retained colleague](docs/retained-members.md) through the existing
team. Follow each request separately, and resume a proven refusal without
sending the task again.

## Try it from the checkout

~~~sh
job=$(mktemp -d)
python3 -m cluster_arc init "$job"
python3 -m cluster_arc resume "$job"
python3 -m cluster_arc step "$job"
python3 -m cluster_arc status "$job"
python3 -m cluster_arc run "$job"
python3 -m cluster_arc history "$job" --limit 3
python3 -m cluster_arc verify "$job"
~~~

The example counts words in three tasks. Each command prints JSON. A new run
starts paused. `step` attempts one action. `run` stays in the foreground, polling a
pending file request until its return arrives, a hold occurs or work pauses or
finishes. `status` separates the driver lease, pause flag and pending intent.
A hold exits 2. A competing driver exits 3. Inspect the JSON for pending work
after a successful step.

## Choose work and runtimes

`python3 -m cluster_arc example` prints a complete plan. Edit a private copy
and use `init "$job" --plan plan.json`. Each step has a task and a table mapping
allowed result labels to the next step or `done`. The staff object assigns one role
per step and one profile per role. Use `pause` to stop progress at the next action
boundary. `drain` also waits for the driver lock to clear and returns the pause
snapshot verified under that lock. A changed journal receipt during the wait
puts the command on hold. A later operator action can change the state again.
Check `status` for current conditions. Both commands preserve existing work.
While paused and without an outstanding intent, `configure "$job" staff.json`
accepts the complete staff object for future actions. Resume explicitly.

The local adapter is the offline counter. The file adapter passes model, effort
and an optional memory cap in MiB to a trusted external worker. The worker must
enforce requested settings and report its observed identity. A persistent profile
can resume its previous verified session. A changed profile starts clean. Fresh
sessions may never reuse an old identity. The prompt keeps a stable prefix and
appends the changing task and recent handoffs as JSON. `history` and `memory_bytes`
bound the number and encoded size of prior handoffs. Use opaque artifact
references for larger material. The coordinator never opens them.

## Queue context for a role

~~~sh
printf '%s\n' 'Check the index against the final outline.' |
  python3 -m cluster_arc context-add "$job" author --reason -
python3 -m cluster_arc context-list "$job" author
python3 -m cluster_arc context-trace "$job" author --all
python3 -m cluster_arc context-clear "$job" ITEM_ID --reason 'Checked by the editor'
python3 -m cluster_arc context-list "$job" --all
~~~

A note goes into the next newly prepared prompt for that role. It remains open
on subsequent activations until cleared. A pause, retry, or later operator edit
leaves a prepared request unchanged. Notes are private run data. Each can be up
to 2,048 UTF-8 bytes. An oversized batch holds the action for operator review.

Use `context-trace` to check timing without printing private note text. An open
item is `deferred` if the current request for that role was already prepared
without it, `prepared` if included, and `queued` when waiting for another
activation. A missing current delivery record gives `unknown`. The trace lists
the original intent sequence for each activation and any committed outcome.
A verified return confirms a successful matching receipt. Only an explicit
resolution closes a note. Historical deferrals require strictly ordered times.
Use `--all` to include closed items.

A file adapter receives `context` in the JSON prompt suffix. To let the recipient
resolve an item, copy the delivery and item IDs into the verified `ok` return
and include a supporting observation of at least three words for each item.

~~~json
{"context_resolution": {"delivery": "<delivery>", "items": [
  {"id": "<item id>", "evidence": "The index matches all twelve headings."}
]}}
~~~

Resolution takes effect when the matching result commits. Omit unaddressed
items. The harness checks the recipient, delivery and evidence format. The
trusted adapter and operator remain responsible for the substance of evidence.

## Connect a file adapter

Read `work/<id>/request.json` under the private run directory. Dispatch once per
ID and reconcile the same ID on restart. The request contains the prompt, role,
runtime, resume identity and assignment digest. Only a trusted adapter should
supply a return. Copy the request ID and assignment digest, supply a permitted
outcome and report the actual role, model, effort, session and memory cap. For
example, with a file profile using default settings the return has this shape.

~~~json
{
  "id": "<request id>",
  "assignment": "<assignment digest>",
  "identity": {
    "role": "author", "model": null, "effort": null,
    "session": "<verified identity>", "limit_mib": null
  },
  "outcome": "ok",
  "summary": "Counted seven words.",
  "artifacts": ["ref:word-list"],
  "log": ["Complete private adapter output goes here."],
  "usage": {"scope": "delta", "total": {"input": 20, "cache_read": 5, "output": 3}}
}
~~~

Use `receive "$job" return.json` to validate and seal the exact bytes (up to
64 MiB). `run` or the next `step` consumes the return. Keep the directory owner-only
and outside version control. The journal and files contain private material.
The local account and adapter form the trust boundary. Digests detect drift
but cannot authenticate the account controlling those files.

Usage and logs are optional. `input` includes cache reads and writes. For disjoint
measurements, send `fresh`, `cache_read` and `cache_write`. A delta can include
`samples` and a covering `total`, which is checked against the samples and counted
once. For session totals use `scope` set to `cumulative`, the matching `session`
and a `total` object. Set `reset` to true after a counter reset. An absent baseline
or missing measurement stays unknown. `history` reports the selected window only.

If a request is missing, pause and reconcile externally. Only after confirming
the original ID was never submitted, use
`restore "$job" ID --confirmed-absent EVIDENCE` to publish the same request.
An uncertain outcome must remain on hold. For an upgrade or rollback, drain,
verify that the chosen version reads the journal and pending assignment, then
resume under one driver. Reverting a journal could repeat external work.

## Claim a single external action

A trusted adapter can call `cluster_arc.records.put(path, request, create_only=True)`
under the workflow lock before starting an external action. Use a stable path
for the recorded intent. Only a successful first publication permits the caller
to proceed. Every existing record raises `Hold`, including an identical request.
The default `put` behavior still allows identical repeats.

A crash may leave the record in place before the action starts. Keep the record
and reconcile the original action through independent evidence. A claim cannot
prove that an external action ran or completed. Protect claims from removal or
replacement and keep them across restarts. Combining `create_only` with `change`
is invalid.

## Transfer a settled file request

Custom trusted actions can use `cluster_arc.capacity` for a one-use handoff
when a primary adapter has exhausted its allowance. This is an opt-in library.
The example plan, CLI and normal file return checks stay unchanged.

Use a dedicated owner-only directory for one execution lane. Hold the host's
workflow lock while matching the active assignment, checking that all writers
have stopped and publishing or consuming a transfer. The host authenticates
the evidence, enforces the same role permissions and preserves all files.

~~~python
from cluster_arc.capacity import Store, offer

lane = Store(private_directory)
ticket = offer(attempt, proof, backup)
lane.publish(ticket, at=current_second)
claim = lane.take(ticket, checkpoint=verified_checkpoint, at=claim_second)
# Deliver the original request once, only on a successful take.
# After independently verifying the returned artifacts, record their seal.
receipt = lane.finish(ticket, result)
~~~

- `attempt` contains the role label, a `runtime` profile and the SHA-256
  commitments `action`, `assignment`, `request`, `scope`, `initial`, `checkpoint`,
  `instance` and `seal`. Preserve the starting inventory and the last settled
  checkpoint separately. The slot is keyed by action and role.
- Both profiles (`runtime` and `backup`) contain adapter, model and effort labels
  and an opaque `seat` digest. Use separate adapters and seats.
- `proof` contains `attempt` (the canonical digest of the attempt), an independent
  `evidence` digest, integer UTC seconds `ended` and `expires`, a positive
  terminal `exit`, true `verified` and `settled`, false `success` and a structured
  `limit`. A rejected `five_hour` resource needs an integer `reset` after the
  stop and at least as late as expiry. A rejected `credits` resource needs
  integer `remaining` equal to zero. Both require `status` equal to `rejected`.
  Warnings, diagnostics, unknown usage and elapsed time grant no authority.
- `result` contains `claim` (its canonical digest), the observed backup
  `runtime`, a fresh `instance` digest, the same `scope`, the checkpoint as
  `before`, the returned `after` inventory digest, a new `seal` digest, true
  `verified`, `settled` and `success`, and integer `exit` equal to zero.

Use `cluster_arc.records.digest` for canonical JSON commitments. Verify the
claim against independent observations of the executor and returned bytes.
Only the host can commit a result into its workflow. Retain both identities.
`lane.inspect(ticket["slot"])` returns the saved ticket, claim and result with
missing stages set to `None`. An unused slot gives `None`. Use `lane.entries()`
to reconcile all saved records with the workflow journal and `lane.outstanding()`
to find the sole unfinished transfer. A read-only observer can use
`lane.completed(slot)` to verify one sealed result without taking a writer lock.
The host must still verify its journal and the rest of the lane before acting.

Each backup needs a new instance, separate from primary instances in the same
lane. A second take is refused even after a crash. Keep the directory and
journal intact during reconciliation. A missing or damaged record calls for
independent recovery evidence. See `tests/test_capacity.py` for complete
synthetic records and interrupted deliveries.

For custom trusted actions use `Workflow`, `Ledger`, `advance` and `drive` directly.
Hooks must replay deterministically. Each action receives the saved intent and
must reconcile its ID before submitting work. Raise `Pending` to poll or `Hold`
for operator intervention. Run tests with `python3 -m unittest discover -s tests`.

### Switch a service to another build

For an adapter that runs as a service, [check and select the build](docs/switch.md)
at a paused checkpoint. The same command can select an existing build again or
return to a previous one without rewinding work.

For a package that also changes the installed controller or its bindings,
[review and preview the deployment](docs/deployment.md) against an exact
checkpoint. Verify the result before allowing the controller to continue.
