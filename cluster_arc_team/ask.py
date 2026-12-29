"""Local client and one-packet admission protocol for a retained team."""
from contextlib import closing, suppress
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import sys
from datetime import datetime, timezone

from cluster_arc.plan import fields
from cluster_arc.records import Hold, Pending, canonical, decode, hashfile, require
from .inquiry import LIMIT, TERMINAL, Inquiries, admission, answer, identifier, question

WIRE = LIMIT + 1024


def options(parser, *, team=True):
    if team:
        parser.add_argument("root", type=Path, help="team directory with an installed inquiry channel")
    parser.add_argument("role", nargs="?", help="retained role, read the question from standard input")
    parser.add_argument("--id", help="stable operator request ID, required for submission")
    parser.add_argument("--no-wait", action="store_true", help="return after durable acceptance")
    parser.add_argument("--json", action="store_true", help="one JSON object including any answer")
    selection = parser.add_mutually_exclusive_group()
    for flag, desc in (("wait", "wait for the same response without submitting"),
                       ("status", "show receipt and current status"),
                       ("read", "print a completed response without waiting")):
        selection.add_argument("--" + flag, metavar="ID", help=desc)
    selection.add_argument("--members", action="store_true", help="list retained roles and permission")
    selection.add_argument("--verify", action="store_true", help="verify the private inquiry journal")
    return parser


def packet(state, key, role, body):
    item, fresh = admission(state, key, role, question(body))
    if not fresh:
        return item, None
    header = dict(version=1, head=state["receipt"], **item)
    return item, canonical(header) + b"\n" + body


def accept(db, raw, validate):
    """Called by the owner under the admission lock. A duplicate never starts work."""
    require(0 < len(raw) <= WIRE, "Invalid request frame")
    header, sep, body = raw.partition(b"\n")
    req = decode(header)
    fields(req, ("version", "head", "key", "role", "content", "request"))
    require(sep and canonical(req) == header and type(req["version"]) is int and req["version"] == 1,
            "Invalid protocol")
    state = db.verify()
    item, new = admission(state, req["key"], req["role"], question(body))
    require(req["content"] == item["content"] and req["request"] == item["request"],
            "Invalid request binding")
    if not new:
        return state, False
    require(req["head"] == state["receipt"], "Admission changed")
    validate(state, item, body)
    db.save(body)
    return db.append(state, "accept", **item), True


def _receive(sock, limit):
    raw, _, flags, _ = sock.recvmsg(limit)
    require(raw and not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC), "Incomplete packet")
    return raw


def serve_one(conn, db, validate, execute):
    """One trusted local caller. A disconnected waiter cannot cancel accepted work."""
    try:
        with db.lock():
            conn.settimeout(30)  # The admission frame only. No timeout on the request.
            raw = _receive(conn, WIRE)
            state, new = accept(db, raw, validate)
            with suppress(OSError):
                conn.sendall(b"accepted" if new else b"existing")
            with suppress(OSError):
                conn.close()
            if new:
                execute(db, state)
            return new
    except (Hold, Pending, ValueError, OSError, sqlite3.Error):
        if conn.fileno() != -1:
            try:
                conn.sendall(b"held")
            except OSError:
                pass
        raise


def _send(path, payload):
    info = path.lstat()
    require(path.resolve() == path and stat.S_ISSOCK(info.st_mode)
            and not info.st_mode & 0o077 and info.st_uid == os.getuid(),
            "Unsafe local inquiry endpoint")
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(30)
        client.connect(str(path))
        require(client.send(payload) == len(payload), "Incomplete submission")
        return _receive(client, 64)


def _lookup(state, key):
    identifier(key)
    require(key in state["items"], "No receipt for that ID. Check the ID before submitting.")
    return state["items"][key]


def submit(db, endpoint, key, role, body):
    with db.lock("submit"):
        item, payload = packet(db.replay(), key, role, body)
        if payload is None:
            return db.replay()
        # A lost acknowledgment is resolved only by a matching local record.
        response = None
        try:
            response = _send(endpoint, payload)
        except (OSError, Hold):
            pass
        state = db.replay()
        if key not in state["items"]:
            require(response != b"held", "Admission held. Check the channel and original ID.")
            raise Hold("No acknowledgment. Check --status with the same ID. Do not invent a new ID.")
        require(state["items"][key]["request"] == item["request"], "Receipt mismatch")
        return state


def _public(db, state, key):
    item = _lookup(state, key)
    result = {k: item[k] for k in ("key", "role", "request", "status")}
    result["receipt"] = db.receipt_for(key, state["receipt"])
    if item.get("until"):
        result["until"] = datetime.fromtimestamp(item["until"], timezone.utc).isoformat()
    if item.get("reason"):
        result["reason"] = item["reason"]
    return result


def result_for(db, key, *, wait=False, read=False):
    state = db.verify()
    item = _lookup(state, key)
    if item["status"] not in TERMINAL:
        try:
            with db.lock(reader=True, wait=wait):
                state = db.verify()
                latest = _lookup(state, key)
                require(latest["request"] == item["request"], "Request changed while waiting")
                if latest["status"] not in TERMINAL:
                    return _public(db, state, key) | dict(status="uncertain"), 2
                item = latest
        except Pending:
            return _public(db, state, key), 3 if read or wait else 0
    record = _public(db, state, key)
    if item["status"] == "held":
        return record, 2
    if wait or read:
        record["reply"] = answer(db.get(item["output"]))
    return record, 0


def run(args, stdin, err):
    root = args.root.absolute() / "inquiry"
    require(root.resolve() == root, "Unsafe team path")
    release = hashfile(root / "kit" / "manifest.json")
    with closing(Inquiries(root / "state", release, readonly=True)) as db:
        query = next((k for k in ("members", "verify", "status", "wait", "read")
                      if getattr(args, k) is not None and getattr(args, k) is not False), None)
        if query:
            require(args.role is None and args.id is None and not args.no_wait,
                    "Inspection does not accept submission options")
            if query in ("members", "verify"):
                state = db.verify()
                if query == "members":
                    return {"members": {k: k in state["allowed"] for k in state["members"]}}, 0
                return dict(verified=True, approval=state["approval"], release=release,
                            receipt=state["receipt"], requests=len(state["items"]),
                            answers=len(state["responses"]), active=state["active"]), 0
            return result_for(db, getattr(args, query), wait=query == "wait", read=query == "read")
        require(args.role and args.id, "Specify ROLE --id ID or use --members, --status, --wait or --read")
        identifier(args.id)
        state = db.replay()
        require(args.role in state["members"], "Unknown team member")
        require(args.role in state["allowed"], "Recipient not authorized on this channel")
        state = submit(db, root / "request.sock", args.id, args.role, stdin.read(LIMIT + 1))
        if args.no_wait:
            return result_for(db, args.id)
        # Losing the SSH stream here cannot change the owner's decision.
        print(canonical(_public(db, state, args.id)).decode(), file=err, flush=True)
        return result_for(db, args.id, wait=True)


def command(args, *, stdin=None, stdout=None, stderr=None):
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    try:
        record, code = run(args, sys.stdin.buffer if stdin is None else stdin, err)
        if "reply" in record and not args.json:
            body = record.pop("reply")
            print(canonical(record).decode(), file=err, flush=True)
            out.write(body if body.endswith("\n") else body + "\n")
            out.flush()
        else:
            print(canonical(record).decode(), file=out, flush=True)
        return code
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 1
    except (Hold, Pending) as exc:
        print(json.dumps({"error": str(exc)}), file=err)
        return 3 if isinstance(exc, Pending) else 2
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, OverflowError, RuntimeError):
        print('{"error":"Channel or input unavailable. Check the original request ID."}', file=err)
        return 2
