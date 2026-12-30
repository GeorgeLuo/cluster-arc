# Review and exchange a sealed installation

Use `deploy` when a trusted site adapter manages a catalog of packages and
can fence the writers that use them. Use [switch](switch.md) to select a
build that is already available to a service.

## Operator workflow

Review the code and its digest through your normal release process. The
ordinary CLI executes a local Python adapter with your own permissions.
Only use a trusted file. The pin checks the adapter itself. The adapter
must verify its dependencies and the artifacts it lists.

```sh
deploy_package() {
    python3 -BS -m cluster_arc deploy --site "$SITE" --pin "$SITE_SHA256" "$@"
}
deploy_package review example
deploy_package preview example --review "$REVIEW"
deploy_package promote example --expect "$PREVIEW"
deploy_package verify example --expect "$RECEIPT"
```

1. `review` lists artifact digests without opening a live installation.
   Check them before taking the returned `review` value as `REVIEW`.
2. `preview` acquires the deployment locks, verifies both inventories and
   reports the checkpoint. Check the identity, evidence and journal head.
   Use the returned `preview` value as `PREVIEW` only for this exchange.
3. `promote` repeats those checks under the locks and requires the exact
   forward preview. It checks the resulting selection before returning a
   `receipt`. Save that result privately.
4. `verify` reads the installation again. Use the returned receipt from
   promotion as `RECEIPT` to check for any change. If the acknowledgement
   was lost, run `verify example` without an expected digest and reconcile
   the selected package and checkpoint before doing anything else.

A missing response or a failed check leaves the outcome uncertain. Never
repeat an exchange on that basis. A changed checkpoint needs independent
review. Receipts identify snapshots and do not confer permission.

## Restore the previous selection

Keep both copies until the site has verified the result. Before resuming
work, request a new preview in the reverse direction.

```sh
deploy_package preview example --review "$REVIEW" --rollback
deploy_package rollback example --expect "$REVERSE_PREVIEW"
deploy_package verify example --expect "$RESTORED_RECEIPT"
```

Rollback must preserve all intervening evidence. If the adapter cannot
prove that, leave both copies intact for reconciliation. The restored
phase is terminal for this package pair. A subsequent deployment needs
a fresh selection with its own provenance.

## Adapter contract

An ordinary adapter exports `deployment()`, which returns a site object.
For protected operation, a sealed launcher calls
`cluster_arc.deployment.main(site)` with its own fixed adapter. It has
no path or adapter arguments. Do not grant a privileged caller the
ordinary loader. The loader refuses root and mismatched user IDs.

* `site.review(package)` returns a nonempty mapping of artifact labels to
  SHA-256 digests. Include the adapter, catalog and any rendering recipe.
* `site.fence(package)` is a context manager yielding a transaction.
  It must exclude conflicting owners through final verification.
* `tx.inspect()` returns `phase`, `source`, `target`, `current` and
  `checkpoint`. The three inventories have identical labels. The
  `current` values equal `source` in phases `original` and `restored`,
  and `target` in phase `promoted`. Every inventory value is a nonzero
  lowercase SHA-256 digest. Use at least `head`, `identity` and
  `evidence` in the checkpoint. Include any pending inputs, holds and
  other facts that would invalidate the exchange if they changed.
* `tx.exchange(direction, before)` is the only write. It rechecks the
  actual files and locks, performs an atomic selection, verifies the
  destination and retains the predecessor. Direction is `promote` or
  `rollback`. Leave the checkpoint unchanged. Refuse uncertain states
  and never overwrite newer work to restore a previous selection.

The adapter owns custody, durable selection and safe failure handling.
The library compares the readbacks and binds the package, direction
and full checkpoint into the preview. It does not stop or start services.
See `tests/test_deployment.py` for a disposable implementation.
