# Ask a retained team member

An installed channel can answer questions about a completed workflow. Each
member keeps their own session and profile. A reply is conversational data.
It cannot issue work, advance review, or change the approval.

## Use the CLI

Run on the team host under the authorized account. `TEAM` is the team directory.
The checkout equivalent of `cluster-arc` is `python3 -m cluster_arc`.
The host may provide a team-local `./ask` wrapper that omits the team path.

~~~sh
cluster-arc ask TEAM --members
cluster-arc ask TEAM reader --id review-01 < question.txt
cluster-arc ask TEAM --status review-01
cluster-arc ask TEAM --wait review-01
cluster-arc ask TEAM --read review-01 --json
cluster-arc ask TEAM --verify
~~~

`--members` maps each role to its permission on this channel. Use the exact role
name. Choose one ID before sending and retain it. IDs start with a letter or
digit and contain up to 64 ASCII letters, digits, underscores and hyphens.
The CLI takes one nonempty UTF-8 message of at most 64 KiB on stdin. It binds
every byte, including trailing newlines. Keep the original file private.

The default waits for the matching final reply. `--no-wait` returns a receipt
after acceptance. `--wait ID` reattaches to the local record without connecting
to the sender. `--read ID` returns immediately. Plain replies go to stdout with
receipts on stderr. `--json` returns the exact reply string and receipt in the
result object. `--status` reports metadata only. `--verify` replays the inquiry
journal and checks referenced artifacts. It makes no call to the team.

Over SSH, pipe the private file from the caller and keep the same ID if the
connection drops. For example, with shell variables for the destination and
a preinstalled wrapper, run

~~~sh
ssh "$host" 'cd /path/to/team && ./ask reader --id review-01' < question.txt
ssh "$host" 'cd /path/to/team && ./ask --wait review-01'
~~~

Closing a client after admission leaves the host owner running. If the ID has
no receipt, check the channel and the original ID first. Only submit the exact
same file, ID and role again. A conflicting reuse fails. A duplicate resolves
to the first record. Never change IDs to work around a missing acknowledgment.

| Status | Meaning |
| --- | --- |
| accepted | Admission is durable. |
| claimed | An attempt is recorded and delivery may have happened. |
| capacity | The owner holds the request until the recorded boundary. |
| answered | A matching, verified visible final response is available. |
| held | Reconciliation is required. No automatic retry. |
| uncertain | The owner has gone away without recording settlement. Preserve evidence. |

Exit 0 means the requested operation succeeded. Status and acceptance alone
do not prove an answer. Exit 2 indicates rejection, hold, uncertainty or an
unavailable record. Exit 3 means busy or no final reply yet for a nonblocking
read. Interrupting a waiter returns 130.

## Adapter contract

This is an optional channel. The generic client never imports a job plugin,
runs a provider, or opens a workflow journal for writing. The host supplies a
trusted adapter, read-only evidence, and an owner independent of the caller.
Install under a private real directory with POSIX advisory locks, SQLite and
a local Unix sequential-packet socket. Protect the account and release pins.
Digests detect changed bytes. They cannot authenticate a malicious host.

1. Verify the completed source. For independent rounds, replay `Rounds` read-only,
   then call `inquiry.roster(state)`. Pin `team`, `approval` (the terminal
   receipt), `members`, `allowed`, `limit` and the capacity `window` in seconds.
   A member has `session` and `last` digests plus a `profile` with model and
   effort. Keep all native handles private. Issue the minimum required grants.
2. Install `TEAM/inquiry/kit/manifest.json`. Initialize once with
   `Inquiries.create(folder, release, plan)` where folder is
   `TEAM/inquiry/state` and release is the manifest's SHA-256. Pin the resulting
   initial receipt independently. Verify that the journal, original approval,
   session and read-only evidence still match before accepting.
3. Bind `TEAM/inquiry/request.sock` for the account only. Authenticate the
   peer, verify the host environment and release, and call
   `ask.serve_one(connection, db, validate, execute)`. Use an OS-owned process
   that survives SSH disconnects. The single canonical header and body travel
   in one packet. The owner locks before acceptance and acknowledges only
   after commit. A broken acknowledgment cannot start a second call.
4. `validate(state, item, body)` must be side-effect free.
   `execute(db, state)` can call `respond.respond(db, state, adapter)`.
   `adapter.check(item, member)` returns None, a Blocked decision or Capacity.
   `prepare(item, member, attempt, body)` returns the private message bytes.
   `deliver(item, member, prompt)` owns one attempt. It must verify the retained
   identity, model, input receipt and a new visible final message after that
   input. Return a Final with a unique message digest and private proof,
   Blocked, or Capacity with positive proof the input was never delivered.
   Unrecognized results, conflicting evidence and failed calls hold the channel.
   A clock alone cannot justify retrying an uncertain delivery.
5. Keep operator data out of command arguments and public logs. Project only
   the final visible text. Forbid dispatch and writes to the evidence. Preserve
   raw evidence privately under the site's access controls. Only the adapter
   can establish real delivery. The journal checks its binding and consistency.

The owner sleeps until the latest applicable window boundary or explicit hold.
Without a reliable boundary it waits a full window from detection. Recheck
availability without paid work when the hold expires. Host termination or an
unrecoverable error requires inspection. Reopening a client never takes
ownership of an interrupted effect.
