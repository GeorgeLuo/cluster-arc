"""Transfer one retained member and use its original inbox."""
import argparse
import importlib.util
import os
from pathlib import Path
import secrets
import sys

from cluster_arc.records import canonical, Hold, Pending, require
from . import messages
from .single import Cluster


def options(parser, *, fixed=False):
    if not fixed:
        parser.add_argument("--site", type=Path, required=True, help="trusted local adapter")
    commands = parser.add_subparsers(dest="action", required=True)

    def add(action, description):
        return commands.add_parser(action, help=description, allow_abbrev=False)

    add("register", "bind the final source request without taking ownership")
    add("status", "show ownership, admission and activity")
    add("verify", "verify both histories and the retained binding")
    take = add("takeover", "admit a committed transfer or restart a cleanly stopped owner")
    take.add_argument("--expect", required=True, help="current membership receipt")
    take.add_argument("--check", action="store_true", help="verify eligibility without activating")
    add("pause", "close admission and allow an existing turn to finish")
    add("resume", "reopen admission on the same driver")
    add("stop", "finish any active return and relinquish the writer")
    drop = add("withdraw", "retire an unused or stopped registration")
    drop.add_argument("--expect", required=True, help="current membership receipt")
    send = add("send", "submit standard input to the sole member and wait for its answer")
    send.add_argument("--id", help="stable inbox reference, generated if omitted")
    send.add_argument("--profile", help="site-defined profile for this request")
    send.add_argument("--no-wait", action="store_true")
    for op, desc in (("steer", "add stdin to a specific active turn"),
                     ("interrupt", "request interruption of a specific active turn")):
        control = add(op, desc)
        control.add_argument("--turn", required=True, type=int, help="active number from status")
        control.add_argument("--id", required=True, help="unique control ID for readback")
    add("control", "inspect a steer or interrupt receipt").add_argument("reference")
    for op, desc in (("read", "read a committed answer"), ("wait", "reconnect to the same request")):
        reader = add(op, desc)
        reader.add_argument("reference", help="request ID or takeover")
        reader.add_argument("--json", action="store_true")
    messages.options(add("messages", "read or follow visible output in the foreground"))
    add("detach", "exit this client without changing ownership")
    return parser


def _load(path):
    script = path.absolute()
    require(script.resolve(strict=True) == script and script.is_file() and
            script.stat().st_uid in (0, os.geteuid()) and not script.stat().st_mode & 0o022,
            "Use a trusted adapter")
    info = importlib.util.spec_from_file_location("cluster_arc_member_site", script)
    require(info and info.loader, "Missing adapter")
    site = importlib.util.module_from_spec(info)
    previous = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        info.loader.exec_module(site)
        return site.member()
    finally:
        sys.dont_write_bytecode = previous


def _print(value, stream=None):
    print(canonical(value).decode(), file=stream, flush=True)


def command(args, host=None):
    try:
        if host is None:
            host = _load(args.site)
        cluster = Cluster(host)
        op = args.action
        if op == "register":
            result = cluster.register()
        elif op in ("status", "verify"):
            result = cluster.inspect(verify=op == "verify")
        elif op == "takeover":
            result = cluster.takeover(args.expect, check=args.check)
        elif op in ("pause", "resume", "stop", "withdraw"):
            result = cluster.control(op, expected=getattr(args, "expect", None))
        elif op == "messages":
            return messages.display(cluster.messages, args)
        elif op == "detach":
            return 0
        elif op in ("steer", "interrupt"):
            data = sys.stdin.buffer.read(host.input_limit + 1) if op == "steer" else None
            result = cluster.direct(op, args.turn, args.id, data)
        elif op == "control":
            result = cluster.control_status(args.reference)
        elif op in ("send", "wait", "read"):
            if op == "send":
                key = args.id if args.id is not None else "task-" + secrets.token_hex(12)
                profile = args.profile if args.profile is not None else host.default_profile
                body = sys.stdin.buffer.read(host.input_limit + 1)
                require(len(body) <= host.input_limit, "Request too large")
                body.decode("utf-8")
                _print({"id": key}, sys.stderr)
                submission = cluster.submit(key, body, profile)
                _print(submission, sys.stdout if args.no_wait else sys.stderr)
                if args.no_wait:
                    return 0
            else:
                key = args.reference
            result = cluster.answer(key) if op == "read" else cluster.wait(key)
            if result.get("terminal") == "interrupted":
                _print(result)
                return 4
            if not getattr(args, "json", False):
                print(result["text"], flush=True)
                return 0
        else:
            raise Hold("Unknown action")
        _print(result)
        return 0
    except (KeyboardInterrupt, BrokenPipeError):
        return 130
    except Pending:
        _print({"pending": True, "hint": "Check status or reconnect with wait."}, sys.stderr)
        return 3
    except Hold as exc:
        _print({"hold": str(exc)}, sys.stderr)
        return 2
    except Exception:
        # An adapter exception can contain private provider or inbox data.
        _print({"hold": "Site check failed. Inspect ownership before any new request."}, sys.stderr)
        return 2


def main(host, argv=None):
    """Entry point for a sealed installation with no adapter selection at run time."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    return command(options(parser, fixed=True).parse_args(argv), host)
