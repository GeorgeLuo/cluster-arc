"""Operate a private workflow directory and print one JSON answer."""
import argparse
import os
from pathlib import Path
import sqlite3
import sys

from . import deployment
from .plan import example
from .records import Hold, Pending, canonical, load, read
from .runtime import initialize, open_run
from cluster_arc_team import ask, duplicate, retry, roster_cli, single_cli


def parse(args):
    parser = argparse.ArgumentParser(description=__doc__)
    choices = parser.add_subparsers(dest="op", required=True)
    choices.add_parser("example", help="print a sample plan")
    deployment.options(choices.add_parser("deploy", allow_abbrev=False,
                                          help="review and exchange a sealed installation"))
    roster_cli.options(choices.add_parser("team", allow_abbrev=False,
                                         help="address a retained member on the existing team"))
    single_cli.options(choices.add_parser("single", allow_abbrev=False,
                                          help="transfer and operate one retained member"))
    duplicate.options(choices.add_parser("duplicate", allow_abbrev=False,
                                         help="create a named team from an approved source"))
    action = choices.add_parser("finish-inquiry", allow_abbrev=False,
                                help="finish passive member setup after an approved workflow")
    action.add_argument("root", type=Path)
    action.add_argument("--site", required=True, type=Path, help="trusted local deployment adapter")
    action.add_argument("--approval", required=True, help="exact terminal approval receipt")
    action.add_argument("--check", action="store_true", help="verify without publishing a channel")
    action = choices.add_parser("retry", allow_abbrev=False,
                                help="retry an interrupted worker from its original input")
    action.add_argument("root", type=Path)
    retry.options(action)
    action.add_argument("--site", required=True, type=Path, help="trusted team adapter")
    action.add_argument("--install", action="store_true", help="install support while paused, without retrying")
    action = choices.add_parser("recover", allow_abbrev=False,
                                help="check or reconcile a held worker in a named team")
    action.add_argument("root", type=Path)
    action.add_argument("--site", required=True, type=Path, help="trusted local recovery adapter")
    action.add_argument("--head", required=True, help="expected stalled journal receipt")
    action.add_argument("--release", required=True, help="expected installed release digest")
    action.add_argument("--check", action="store_true", help="only verify evidence and eligibility")
    action.add_argument("--keep-paused", action="store_true",
                        help="require an existing operator pause and leave admission closed")
    ask.options(choices.add_parser("ask", allow_abbrev=False,
                                   help="address a retained member without advancing a workflow"))
    for op in ("init", "status", "history", "step", "run", "pause", "drain", "resume",
               "configure", "receive", "restore", "verify"):
        action = choices.add_parser(op)
        action.add_argument("root", type=Path)
        if op == "init":
            action.add_argument("--plan", type=Path)
        if op == "history":
            action.add_argument("--limit", type=int, default=5)
        if op in ("receive", "configure"):
            action.add_argument("file", type=Path)
        if op == "restore":
            action.add_argument("key")
            action.add_argument("--confirmed-absent", required=True, metavar="EVIDENCE")
    for op in ("context-add", "context-list", "context-clear", "context-trace"):
        action = choices.add_parser(op)
        action.add_argument("root", type=Path)
        if op in ("context-list", "context-trace"):
            action.add_argument("role", nargs="?")
            action.add_argument("--all", action="store_true")
        else:
            action.add_argument("role" if op == "context-add" else "id")
            action.add_argument("--reason", required=op == "context-add", default="",
                                help="text or a dash to read standard input")
    return parser.parse_args(args)


def run(args):
    op = args.op
    if op == "deploy":
        return deployment.command(args)
    if op in ("duplicate", "recover", "retry", "finish-inquiry"):
        return duplicate.command(args)
    if op == "example":
        return example()
    if op == "init":
        return initialize(args.root, load(args.plan.absolute()) if args.plan else None)
    with open_run(args.root, readonly=op in ("status", "history", "verify", "context-list", "context-trace")) as job:
        if op in ("context-list", "context-trace"):
            return job.messages(op, args.role, history=args.all)
        if op in ("context-add", "context-clear"):
            text = sys.stdin.read(2049) if args.reason == "-" else args.reason
            return job.messages(op, args.role if op == "context-add" else args.id, text)
        if op == "status":
            return job.status()
        if op == "history":
            return job.history(args.limit)
        if op in ("step", "run"):
            return job.execute(once=op == "step")
        if op == "configure":
            return job.control(op, load(args.file.absolute()))
        if op == "receive":
            return job.receive(read(args.file.absolute()))
        if op == "restore":
            return job.restore(args.key, args.confirmed_absent)
        if op == "drain":
            return job.drain()
        if op == "verify":
            return job.verify()
        return job.control(op)


def main(argv=None):
    os.umask(0o077)
    try:
        args = parse(argv)
        if args.op == "team":
            return roster_cli.command(args)
        if args.op == "single":
            return single_cli.command(args)
        if args.op == "ask":
            return ask.command(args)
        result = run(args)
        code = 0
    except Pending as exc:
        result = {"waiting": str(exc)}
        code = 3
    except Hold as exc:
        result = {"hold": str(exc)}
        code = 2
    except (OSError, sqlite3.Error) as exc:
        result = {"hold": type(exc).__name__}
        code = 2
    print(canonical(result).decode(), flush=True)
    return code
