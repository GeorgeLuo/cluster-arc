"""Serve foreground JSON-RPC tool calls, one writer per private receipt directory.

This module can be mounted alone in a stdlib-only tool sandbox. The caller
supplies the dispatcher, tool policy and trusted directory. Never queue a
second call behind one the client may have stopped waiting for.
"""
import fcntl
import json
import os
import sys
import threading


def serve(dispatch, directory, *, source=None, output=None):
    """Drain a started operation on EOF. A client timeout says nothing about its outcome."""
    current = None
    gate = threading.Lock()

    def write(reply):
        if reply is not None:
            try:
                print(json.dumps(reply, separators=(",", ":")), file=output, flush=True)
            except BrokenPipeError:
                # The dispatcher is responsible for durable evidence of the real outcome.
                pass

    def reject(message):
        text = ("Not executed. A foreground command is in progress. Check the original exit "
                "status and durable evidence before submitting another operation.")
        return dict(jsonrpc="2.0", id=message["id"],
                    result=dict(isError=True, content=[dict(type="text", text=text)]))

    def execute(message):
        nonlocal current
        try:
            fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    reply = reject(message)
                else:
                    reply = dispatch(message)
            finally:
                os.close(fd)
        except Exception:
            reply = dict(jsonrpc="2.0", id=message["id"], error=dict(
                code=-32603, message="Command outcome unknown. Inspect evidence before proceeding."))
        with gate:
            current = None
            write(reply)

    for line in sys.stdin.buffer if source is None else source:
        with gate:
            try:
                message = json.loads(line)
                if not isinstance(message, dict) or not isinstance(message.get("method"), str):
                    raise ValueError
                if message["method"] != "tools/call":
                    write(dispatch(message))
                elif "id" in message:
                    if current is not None:
                        write(reject(message))
                    else:
                        current = threading.Thread(target=execute, args=(message,), daemon=False)
                        current.start()
            except (ValueError, TypeError, AttributeError, KeyError):
                write(dict(jsonrpc="2.0", id=None, error=dict(code=-32600, message="Invalid request")))
    with gate:
        pending = current
    if pending is not None:
        pending.join()


def drain(stream, head, tail=0):
    """Drain to EOF but retain only the first and last requested bytes, without overlap."""
    if not all(type(v) is int and v >= 0 for v in (head, tail)):
        raise ValueError("Invalid output budget")
    total, first, last = 0, bytearray(), b""
    for block in iter(lambda: stream.read(65536), b""):
        total += len(block)
        take = min(head - len(first), len(block))
        first.extend(block[:take])
        if tail:
            last = (last + block[take:])[-tail:]
    return total, bytes(first), last
