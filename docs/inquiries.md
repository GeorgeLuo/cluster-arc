# Ask a retained team member

Each question resumes the selected member's conversation with its existing
model and effort. Members keep their own earlier answers across calls. The
inquiry journal is separate from the completed workflow. Replies cannot issue
work or change approval.

When [duplicating a team](duplicate.md), select a role to continue its latest
verified conversation, including any settled follow-ups. Existing request IDs
and replies remain available from the original team.

## Ask and reconnect

Run on the team host under the project account. Replace TEAM with the team
directory and reader with a name from the roster.

~~~sh
cluster-arc ask TEAM --members
cluster-arc ask TEAM reader < question.txt
cluster-arc ask TEAM reader < follow-up.txt
~~~

The checkout command is `python3 -m cluster_arc ask TEAM`. A team-local wrapper
can shorten this to `./ask`. From another machine, send the file over SSH.

~~~sh
ssh -T "$host" 'cd /path/to/team && ./ask reader' < question.txt
~~~

The CLI prints a generated request ID on stderr before sending, waits and
prints the visible final reply on stdout. On a terminal, finish stdin with
Ctrl-D. Each invocation without an explicit ID starts a new request, even
for identical input. To keep a known ID or return immediately after acceptance,
use the optional flags below.

~~~sh
cluster-arc ask TEAM reader --id review-01 --no-wait < question.txt
cluster-arc ask TEAM --status review-01
cluster-arc ask TEAM --wait review-01
cluster-arc ask TEAM --read review-01 --json
cluster-arc ask TEAM --history
cluster-arc ask TEAM --verify
~~~

* A disconnected client leaves accepted work on the host. Use `--history`
  to recover IDs, roles and states. `--wait ID` waits for the recorded request.
  `--read ID` returns immediately. `--status ID` reports metadata. None of
  these operations connects to a sender. `--json` preserves exact reply text.
* If acceptance was unclear, inspect the original ID. Reusing that ID with
  the same role and bytes returns the existing request if recorded. Changed
  input or role with the same ID is rejected. Explicit IDs are 1–64 ASCII
  letters, digits, underscores or hyphens, starting with a letter or digit.
  The local packet takes up to 64 KiB of nonempty UTF-8, including newlines.
* One writer owns a conversation through settlement. Different conversations
  can proceed concurrently. A confirmed capacity hold uses the provider's
  window and reset. A held or uncertain call requires reconciliation for that
  member. Never send a replacement for a possibly delivered question.
* Exit 0 indicates a successful operation, 2 a rejected, held or uncertain
  operation, 3 a busy conversation or pending immediate read. Ctrl-C detaches
  the waiter. The stored answer remains available by ID.

## Finish interrupted setup after approval

For a duplicated review team whose workflow already has independent approval
but whose passive channel was interrupted, use the exact terminal receipt and
the trusted deployment adapter. Run from the matching checkout.

~~~sh
python3 -BS -m cluster_arc finish-inquiry TEAM --approval RECEIPT --site ADAPTER --check
python3 -BS -m cluster_arc finish-inquiry TEAM --approval RECEIPT --site ADAPTER
python3 -BS -m cluster_arc ask TEAM --members
python3 -BS -m cluster_arc ask TEAM --verify
~~~

`--check` verifies eligibility without publication. On a missing channel the
adapter rehearses the copy in disposable storage. Once ready, the check also
validates every retained conversation through the duplication reader. A repeat
on a ready team reports `published=false`. Neither command sends a question,
restarts the workflow, creates a team or activates a role.

The command takes the existing driver and operation locks without waiting,
checks the issued kit, approval, input manifest and work snapshot, and publishes
`run/closed.json` last. A verified unused seal can be adopted if publication
was interrupted. Conflicting markers, unsealed inquiry ledgers and uncertain
identities require investigation. Keep their files intact. A busy owner
returns exit 3.

The trusted adapter's `check_closure` validates the idle deployment and
returns the verified visible history. Its `prepare_channel` builds isolated
copies, checks the actual native bindings and preserves any partial setup.
On installation call the supplied `protect(candidate)` before moving the
complete directory into place. The command holds the same member locks
through publication. A check must leave the team unchanged.
Use `cluster_arc_team.sqlite_copy.snapshots` inside the owner lock to recover
settled SQLite indexes before filtering by member. It copies the database and
WAL together, lets SQLite verify and checkpoint the private copy, and checks
the committed frame boundary and index integrity. Keep the originals and
sidecars unchanged. Publish only after successful context exit. The adapter's
ordinary `inspect_source` verifies the sealed result before admission.

## Host integration

The generic CLI uses a local Unix sequential-packet socket and a private
SQLite journal with POSIX locks. A trusted host adapter owns delivery across
client disconnects. Protect the account, sockets and release pins. Keep input,
native handles, captures and private proofs on the host.

1. Replay the closed source read-only. For independent rounds, use
   `inquiry.roster(state)`. Bind `team`, terminal `approval`, `members` and the
   capacity `window` in seconds. Each member has session and last-turn digests
   plus a model and effort profile. Every retained member is addressable.
2. Install `TEAM/inquiry/kit/manifest.json` and create the journal once with
   `Inquiries.create(folder, release, plan)`. Use `TEAM/inquiry/state` and
   the manifest SHA-256. Pin the initial receipt and original approval.
3. Bind a private `TEAM/inquiry/sockets/ROLE.sock` per member. For a dynamic
   roster the adapter can declare `"endpoint": "shared"` in the manifest and
   bind `TEAM/ask.sock`. Select the member from the incoming frame, isolate
   that member's storage and verify the role again at admission.
   Authenticate the local caller and check source integrity. Call
   `ask.serve_one(connection, db, validate, execute, role=role)`. The v2 frame
   binds exact input, role and the member's last answered request. The owner
   acknowledges after commit. A short journal lock serializes only appends.
4. `validate(state, item, body)` checks the retained identity and latest
   conversation state without sending. `execute(db, state, key)` calls
   `respond.respond(db, state, adapter, key=key)`. Adapter methods are
   `check(item, member)`, `prepare(item, member, attempt, body)` and
   `deliver(item, member, prompt)`. Only the last can send. Return a verified
   `Final` bound to the request, attempt, input and new visible output, a
   `Blocked` decision, or `Capacity` with proof of non-delivery. Keep project
   evidence read-only. Store the updated conversation position for follow-ups.
5. Observe the latest applicable provider reset or hold. If no reliable
   boundary is available, wait a full window from detection. Resume only a
   proved unsubmitted call. A lost owner never authorizes a resend.

For an existing journal, stop admissions and verify that all requests settled.
Preserve the original directory. On a private copy of a v1 installation, add
`Inquiries.locks(folder, members)`, then use the old release to append
`db.record("upgrade", {"source": old, "target": new}, old, expected=head)`.
Reopen with the new release. Verify the original receipt chain, every answer
and each post-answer conversation before switching listeners. An upgrade
changes neither the roster nor any prior request's ID or receipt.
