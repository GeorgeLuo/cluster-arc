# Switch at a checkpoint

Use this when the running service must change executables. Pause admission,
drain calls and stop the driver. Keep its lease file. Preserve the work directory,
provider state, pending inputs, reports and any files on temporary mounts.
Keep both builds available by content digest.

This small rehearsal uses two readers of the same synthetic checkpoint. Run
it in an empty directory. For a service, substitute the real job, trusted
adapter, build digests, paused receipt and generation from its status. The
service probe must actually verify the evidence described below.

```python
# example.py
from cluster_arc.records import digest
from cluster_arc.switch import Builds


def builds(job):
    def probe(build):
        assert build in (digest("first"), digest("second"))
        return dict(build=build, paused=True, settled=True, head=digest("pause"),
                    job=digest("example"), roles=digest(["author"]), work=digest("tree"),
                    pending=digest([]), messages=digest([]), artifacts=digest([]))

    return Builds(job / "history", job / "owner.lock", digest("first"), probe)
```

```sh
job=sample
adapter=example.py
mkdir -m 700 "$job" "$job/history"
(umask 077 && touch "$job/owner.lock")
pin() { python3 -c 'import sys; from cluster_arc.records import digest; print(digest(sys.argv[1]))' "$1"; }
current=$(pin first)
candidate=$(pin second)
generation=0
paused_receipt=$(pin pause)
python3 -m cluster_arc.switch "$job" --site "$adapter" \
  --source "$current" --target "$candidate" --generation "$generation" \
  --expect "$paused_receipt"
```

Repeat with `--apply` to commit the selection. Start the **same** service through
its normal owner. Verify the selected digest, journal, member identities and
message tail before resuming admission. No agent runs during selection. If
acknowledgment is lost, read `current()` before taking further action. A bounce
uses the current digest as the target. A rollback selects the previous build at
a fresh, settled checkpoint with the current generation. Never restore a stale
copy over newer work.

## Service integration

The site file defines `builds(job)` returning `cluster_arc.switch.Builds` with
an empty private directory reserved for switch records, the **same** lock file
the driver takes, the original executable digest and a `probe(build)` callable.
The directory is initialized once. Keep its records with the journal. The
driver must check `current()` under the lease on every start, verify the
selected executable and refuse stale entrypoints. Stop, start, isolation and
operator pause ownership remain the service manager's responsibility.

The probe verifies the installed content, then uses that build's read-only replay
to return `build`, `paused`, `settled`, and SHA-256 digests for `job`, `head`,
`roles`, `work`, `pending`, `messages` and `artifacts`. Include every session,
input and receipt needed to resume. Report `settled` only with no outstanding
external effects, writers, or ambiguous submissions. For a different journal
format use a versioned reader or a separately staged conversion and compare the
same logical digests. Abort if the older build cannot represent newer work.

Selection takes the driver lease, checks the expected generation and head,
compares both views, and rechecks the source. One write-once record selects
the build. The probe must never launch work. The selector cannot make an
unsafe adapter safe or detect deletion of the last record without an external
receipt. Keep the printed receipt and protect the directory like the journal.

### Bind a selection to a reviewed preview

For a protected command, call `Builds.reviewed` from a fixed adapter that
owns its package list and evidence reader. Give the adapter the expected
source, target, pause receipt and generation. Keep the operator's approval
separate from the readback.

```python
plan = builds.reviewed(source, target, head, generation, evidence=readback)
token = plan["checked"]["review"]
# After independent review, supply the previously approved token.
result = builds.reviewed(source, target, head, generation, evidence=readback, expect=token)
```

`readback()` runs under the driver lease before and after the probes. It
must verify any additional evidence required by the site, return its stable
digest and raise `Hold` on uncertainty. The preview binds that digest to
both builds, the previous selection, generation, pause and checkpoint.
The new selection records the evidence and review digests. A lost reply
requires a read of `current()` and comparison with the saved selection
history. For rollback, preview the reverse direction at the current
settled boundary and obtain separate approval. A digest confers no access.
