"""Directed member commands for an existing team."""
from pathlib import Path
import secrets
import sys

from cluster_arc.records import require
from . import messages
from .roster import Team
from .single_cli import _load, _print


def options(parser, *, fixed=False):
    if not fixed:
        parser.add_argument("--site", type=Path, required=True, help="trusted local adapter")
    choices = parser.add_subparsers(dest="action", required=True)
    for action in ("enroll", "status", "members", "verify", "send", "read", "wait",
                   "messages", "pause", "resume", "detach", "progress", "recover"):
        sub = choices.add_parser(action, allow_abbrev=False)
        if action in ("messages", "send", "read", "wait", "pause", "resume"):
            sub.add_argument("role")
        if action in ("progress", "recover"):
            sub.add_argument("--admission", help="expected request receipt")
        if action == "progress":
            sub.add_argument("reference", nargs="?", help="request ID, defaults to the latest")
        if action == "recover":
            sub.add_argument("--id", help="expected held request")
            sub.add_argument("--hold", required=True, help="current held journal receipt")
            choice = sub.add_mutually_exclusive_group(required=True)
            choice.add_argument("--check", action="store_true", help="verify and print the evidence digest")
            choice.add_argument("--evidence", help="recover only if the checked evidence is unchanged")
        if action == "send":
            sub.add_argument("--id", help="idempotent request name")
            sub.add_argument("--no-wait", action="store_true")
        if action in ("read", "wait"):
            sub.add_argument("reference")
        if action == "messages":
            messages.options(sub)
    return parser


def command(args, host=None):
    if args.action == "detach":
        return 0
    h = host if host is not None else _load(args.site)
    team = Team(h)
    member = h.binding["member"]
    role = getattr(args, "role", member)
    if role == h.binding["owner"]:
        return h.delegate(args)
    require(role == member, "Unknown member")
    op = args.action
    if op == "enroll":
        result = team.enroll()
    elif op in ("members", "status", "verify"):
        result = team.status(op == "verify")
        if op == "members":
            result = {key: result[key] for key in ("name", "members", "receipt")}
    elif op == "progress":
        result = team.progress(args.reference, args.admission)
    elif op == "recover":
        result = team.recover(args.hold, args.check, key=args.id,
                              admission=args.admission, evidence=args.evidence)
    elif op in ("pause", "resume"):
        result = team.control(op)
    elif op == "messages":
        return messages.display(team.messages, args)
    else:
        if op == "send":
            key = args.id or "request-" + secrets.token_hex(12)
            _print(dict(id=key), sys.stderr)
            result = team.submit(key, sys.stdin.buffer.read())
            _print(result, sys.stdout if args.no_wait else sys.stderr)
            if args.no_wait:
                return 0
        else:
            key = args.reference
        print(team.answer(key) if op == "read" else team.wait(key), flush=True)
        return 0
    _print(result)
    return 0
