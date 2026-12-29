# Duplicate an approved review team

Use this when the next goal needs its own journal, working copy and lifetime.
Install the host adapter first. The library handles planning, copying and
admission. The adapter owns native conversation storage and service controls.

## Operator command

Choose an unused sibling name, prepare a private UTF-8 goal and inspect the
source before submitting. This example continues only the reviewer.

~~~sh
cluster-arc ask ./original --members
cluster-arc ask ./original --verify
cluster-arc duplicate ./original --name next-team --carry arbiter \
    --goal ./next-goal.md --site /path/to/trusted/entry.py
~~~

From the checkout use `python3 -BS -m cluster_arc` for `cluster-arc`.
Repeat `--carry ROLE` for additional named members. Omit it to start every
role fresh. The source must be a closed [review team](rounds.md) with a sealed
[inquiry channel](inquiries.md). Use `--approval RECEIPT --inquiry HEAD` to
reject a changed workflow approval or inquiry journal. The goal must contain
nonblank text, at most 65,536 bytes, with no NUL characters. Names start with
a lowercase letter and contain up to 64 lowercase letters, digits, underscores
or hyphens.

The command is a request to start the child. Run it once. Private paths and
the packaged adapter must be trusted. The adapter is executable code and
should come from the operator's deployment, never from a task artifact.

## What moves

- The plan binds the source approval, sealed releases, input and working
  snapshots, reports, visible history, inquiry head, role profiles, selected
  history boundaries, destination and exact goal. Selection order and wall
  clock time do not affect the plan digest.
- The child gets independent files under `work/`, the earlier inputs and
  `inputs/ancestry/SOURCE/` with the approved baseline, prior reports, visible
  messages and input index. An earlier goal moves there too. The active goal
  is `inputs/goal.md`.
- Only selected roles can reuse their previous conversations. Admission
  checks their identities even on the first claim. Unselected roles keep
  their profile templates and must acquire new conversations. No prior
  assignment, delivery, stop, approval or steering note becomes live.
- The new journal begins at draft with the arbiter due. The service owns
  the first trigger and further [rounds](rounds.md). An operator pause,
  capacity hold and an uncertain return have distinct meanings.

## Reconnect and inspect

The JSON receipt reports the destination, plan, release, initial receipt and
host invocation digest. Submission alone proves no model activity. Use the
installed team's status, verification and visible-message commands to confirm
admission and progress. A site may expose them as follows.

~~~sh
cd next-team
./arc status
./arc verify
./messages --counts
./messages -n 20 --follow
~~~

The destination itself is an exclusive reservation. A repeat call, including
one after a dropped connection, never overwrites it. Inspect `lineage.json`,
`run/launch.once`, `run/submitted.json`, host service status and the journal.
A claim without a submission receipt can mean delivery was interrupted after
the service started. Preserve that directory and reconcile before any
further operation. Do not launch the driver separately.

## Host adapter contract

The adapter implements five functions. They run under the project account.
Pin the trusted package and validate all source bindings. Treat all records
and message text as data.

1. `inspect_source(src, selected)` returns a mapping keyed by the exact
   selection and bytes of authorized visible history. Verify the latest
   native storage and its correlation with settled answers. Each mapping
   contains the session digest, database or binding digest, verified prefix
   SHA-256 and byte offset, and `last_answer` with the last output digest
   or null. Never put handles or raw captures into the plan. Inspection
   runs twice under shared locks and must be stable.
2. `validate(src, root, spec)` checks the destination and site prerequisites
   before reservation. `install(src, root, spec, context)` installs an
   isolated kit, empty run directories including `run/objects`, and
   independent copies of only the named continuations. The private
   `kit/release.json` must contain a `kit` path-to-digest map covering
   every file except itself. Neither function may activate a role.
3. `preflight(root, spec, state, release)` checks the isolated host view
   without inference and returns a digest of the intended invocation.
4. `activate(root, launch)` starts the verified driver once, bound to the
   durable claim and initial receipt. The driver should record its own
   one-use admission before doing anything else. Recheck the actual
   command, release, role identity, evidence and context at use.

Use `session_for(state, role)` when claiming a turn. Match new input and
visible final output strictly after the verified boundary on the selected
conversation. `JsonLines(factory, start=(offset, prefix))` can skip the
verified historical prefix for an append-only viewer. Keep original bytes
private. A changed, ambiguous or incomplete boundary requires a hold.

## Held worker recovery

For a first turn that never executed, see [retry a worker turn](rounds.md#retry-a-worker-turn).
That operation keeps an interruption entirely out of the decision process.
Use the recovery path below when the goal is to deliver a verified return.

An installation can provide a trusted recovery adapter for a specific,
independently verifiable interruption. Check the existing name and both
pins before doing anything that could resume it.

~~~sh
python3 -m cluster_arc recover ./copy --head "$RECEIPT" --release "$INSTALLED" \
  --site "$REPAIR_ADAPTER" --check
~~~

The optional adapter method `recover(root, head, release, role, *, check)`
receives the sole held worker from the verified journal. With `--check` it
must only inspect eligibility. An applicable repair can be requested by
omitting `--check`. Before making changes the adapter must lock and
recheck the receipt, prove all providers idle, bind the exact request,
session and returned evidence, and reject any evidence it cannot verify.
Preserve the old kit and the hold. Record adapter changes with a paused
upgrade and use the journal reconciliation transition for the actual
delivery. Resume only a pause the repair owns. An interrupted assignment
remains an interrupted assignment. Only the coordinator can issue further
work. A changed head, task fault, capacity boundary, approval or competing
owner must prevent recovery.

An operator pause blocks ordinary recovery. If a site supports repairs
while paused, use the new paused head and `--keep-paused`. This selects
a separate `recover_paused` method with the same arguments. It can only
upgrade the kit and reconcile the existing return. It must verify the
original pause and leave admission closed. Only the operator can resume.
