"""Finish only the passive, post-approval step of a review team."""
from contextlib import closing, contextmanager, ExitStack
import fcntl
import os
from pathlib import Path

from cluster_arc.records import Pending, digest, hashfile, load, put, require, sha
from .duplicate import approved, inventory, verify_continuations, workflow
from .inquiry import Inquiries
from .receipts import pin


@contextmanager
def _idle(lock):
    """Use the existing owner locks. Even a dry run must not create them."""
    require(lock.resolve() == lock and lock.is_file() and lock.stat().st_nlink == 1,
            "Missing or ambiguous team lock")
    with lock.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Pending("Team owner busy") from exc
        require(os.path.samestat(os.fstat(stream.fileno()), lock.stat()), "Changed team lock")
        yield


def _source(root, approval):
    _, release, state, members = workflow(root, approval)
    require(state["approval"]["action"] == "approve" and state["joined"] and not state["fault"],
            "Missing independent approval")
    index = root / "inputs/files.json"
    require(hashfile(index) == state["context"] and load(index) == inventory(index.parent, skip=(index,))
            and digest(inventory(root / "work")) == state["snapshot"], "Approved source changed")
    return release, members, dict(approval=approval, snapshot=state["snapshot"], seq=state["seq"],
                                  journal=hashfile(root / "run/rounds.sqlite"), release=release,
                                  reports=digest(inventory(root / "run/rounds")))


def finish_inquiry(root, approval, site, *, check):
    """Never enter the workflow, send a question or replace an inquiry ledger.

    The deployment builds and checks isolated native copies, preserving any
    unsealed staging area. A complete seal can survive a crash before publication.
    Hold all member locks from before installation until the final marker is durable.
    """
    pin(approval)
    root = Path(root).absolute()
    run = root / "run"
    base = root / "inquiry"
    marker = run / "closed.json"
    seal = base / "seal.json"
    require(base.resolve() == base and base.is_dir(), "Invalid inquiry directory")
    with _idle(run / "driver.lock"), _idle(run / "operation.lock"), ExitStack() as locks:
        release, members, source = _source(root, approval)
        protected = {}

        def protect(folder):
            """Follow the actual lock inodes through the adapter's directory rename."""
            require(not protected and not check, "Unexpected channel installation")
            manifest = hashfile(folder / "kit/manifest.json")
            db = locks.enter_context(closing(Inquiries(folder / "state", manifest, readonly=True)))
            for role in sorted(members):
                for owner in ("submit", "owner"):
                    locks.enter_context(db.lock(owner, reader=True, role=role))
                    key = owner + "-" + role
                    protected[key] = (folder / "state" / key).stat()

        visible = site.check_closure(root, release, approval)
        require(type(visible) is bytes and visible, "Missing verified history")
        result = dict(**source, members=sorted(members), visible=sha(visible), published=False)
        closed = os.path.lexists(marker)
        if not os.path.lexists(seal):
            require(not closed and not os.path.lexists(base / "state"), "Unsealed existing ledger")
            proof = site.prepare_channel(root, release, visible, members, check=check, protect=protect)
            require(_source(root, approval) == (release, members, source)
                    and site.check_closure(root, release, approval) == visible
                    and not os.path.lexists(marker), "Changed closure boundary")
            result["recovery"] = proof
            if check:
                require(not os.path.lexists(seal) and not os.path.lexists(base / "state"),
                        "Unexpected channel during check")
                return dict(result, ready=False, eligible=True)
        elif not closed and not check:
            protect(base)
        binding = dict(approval=approval, inquiry=hashfile(base / "kit/manifest.json"),
                       seal=hashfile(seal))
        if closed:
            require(load(marker) == binding, "Conflicting closure marker")
        with approved(root, approval) as src:
            require(src.release == release and src.history["members"] == members
                    and src.channel.release == binding["inquiry"], "Channel binding changed")
            if not closed:
                require(not src.history["items"] and src.history["receipt"] == load(seal)["initial"],
                        "Unpublished channel already used")
            marks, history = site.inspect_source(src, sorted(members))
            verify_continuations(src, members, marks)
            require(history == visible, "Visible history changed")
            result["history"] = src.history["receipt"]
        require(hashfile(seal) == binding["seal"] and hashfile(run / "rounds.sqlite") == source["journal"],
                "Changed closure proof")
        if not closed and not check:
            require(protected and all(os.path.samestat(info, (base / "state" / key).stat())
                                      for key, info in protected.items()), "Changed member locks")
            put(marker, binding, create_only=True)
            result["published"] = True
        return dict(result, inquiry=binding["inquiry"], seal=binding["seal"],
                    ready=closed or not check, eligible=True)
