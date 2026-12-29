"""Explicit retry of a worker's original turn. Only a site can prove no effects."""

from contextlib import closing
from pathlib import Path

from cluster_arc.plan import name
from cluster_arc.records import hashfile, require
from .receipts import pin
from .rounds import Rounds, ticket


def options(parser):
    """The installed team shortcut provides its own root and adapter."""
    parser.add_argument("role", help="worker label of the interrupted turn")
    parser.add_argument("--pause", help="release only this exact operator pause receipt")
    parser.add_argument("--head", help="require this exact journal receipt")
    parser.add_argument("--check", action="store_true", help="inspect eligibility without retrying")
    return parser


def preview(log, state, role, pause, *, discarded, evidence):
    """Prepare the one event after the adapter has verified its independent proof.

    The lock owner must preserve the old evidence, withdraw any unread report
    from the delivery tree and stage the same input before committing this event.
    """
    old = log.retry_boundary(state["receipt"], role, pause)
    data = dict(role=role, id=ticket(state, role), replaces=old["id"],
                request=old["request"], pause=pause, evidence=evidence, discarded=discarded)
    log.workflow.transition(state, "retry", data)
    return data


def command(args, site):
    root = Path(args.root).absolute()
    name(args.role)
    require(root.resolve() == root, "Use the real team directory")
    head, pause = args.head, args.pause
    if head is not None:
        pin(head)
    if pause is not None:
        pin(pause)
    require(not args.install or (head and pause), "Pin both receipts for a paused installation")
    path = root / "run/rounds.sqlite"
    manifest = root / "kit/release.json"
    with closing(Rounds(path, hashfile(manifest), readonly=True)) as log:
        state = log.replay()
        head = head or state["receipt"]
        prior = log.retry_boundary(head, args.role, pause)
    result = site.retry(root, args.role, head=head, pause=pause, check=args.check,
                        install=args.install)
    with closing(Rounds(path, hashfile(manifest), readonly=True)) as log:
        log.db.execute("begin")
        after = log.replay()
        changes = [r for r, _ in log.events() if r["seq"] > state["seq"]]
        if args.check or args.install:
            log.retry_boundary(after["receipt"], args.role, pause)
            require(after == state if args.check else
                    after["paused"] and after["turns"] == state["turns"] and
                    after["sessions"] == state["sessions"] and after["reports"] == state["reports"]
                    and len(changes) == 1 and changes[0]["kind"] == "upgrade",
                    "Unexpected state change during retry preparation")
        else:
            # The resident driver may already have started the new attempt.
            # Check its reservation even when later events have arrived.
            require(changes and changes[0]["kind"] == "retry" and
                    changes[0]["data"]["id"] == ticket(state, args.role) and
                    changes[0]["data"]["replaces"] == prior["id"] and
                    changes[0]["data"]["request"] == prior["request"],
                    "Unconfirmed retry. Inspect the journal before any further action.")
    return result
