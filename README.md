# Cluster Arc

Run a small workflow one action at a time or continuously, with the same local
journal and a durable request before each effect. Requires Python 3.11+ on a
POSIX host with local SQLite, hard links and advisory file locks. No service or
third-party runtime packages are needed.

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
boundary. `drain` also waits for the driver lock to clear. Neither cancels existing
work. While paused and without an outstanding intent, `configure "$job" staff.json`
accepts the complete staff object for future actions. Resume explicitly.

The local adapter is the offline counter. The file adapter passes model, effort
and an optional memory cap in MiB to a trusted external worker. The worker must
enforce requested settings and report its observed identity. A persistent profile
can resume its previous verified session. A changed profile starts clean. Fresh
sessions may never reuse an old identity. The prompt keeps a stable prefix and
appends the changing task and recent handoffs as JSON. `history` and `memory_bytes`
bound the number and encoded size of prior handoffs. Use opaque artifact
references for larger material. The coordinator never opens them.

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

For custom trusted actions use `Workflow`, `Ledger`, `advance` and `drive` directly.
Hooks must replay deterministically. Each action receives the saved intent and
must reconcile its ID before submitting work. Raise `Pending` to poll or `Hold`
for operator intervention. Run tests with `python3 -m unittest discover -s tests`.
