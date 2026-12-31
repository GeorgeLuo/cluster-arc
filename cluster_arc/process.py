"""Run one program per attempt, independent of the driver that started it.

The program keeps running if its driver, terminal or SSH connection goes away.
Its input, output and exit status stay in the attempt's folder, so a later
driver can tell whether it still runs, how it ended, or that it never started.
"""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from contextlib import suppress

from .records import Hold, busy, claim, load, put, require

SUPERVISOR = Path(__file__).resolve().with_name("_supervise.py")
# A second fork leaves the program to init, so no parent has to wait for it.
_DETACH = "import os,sys\nif os.fork(): os._exit(0)\nos.setsid()\nos.execv(sys.argv[1],sys.argv[1:])"


def environment(**changes):
    """This process's environment, with the package importable from a checkout."""
    paths = [str(SUPERVISOR.parents[1]), os.environ.get("PYTHONPATH", "")]
    return dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, paths))) | changes


def detach(argv, **options):
    """Start a program that belongs to no process of ours."""
    subprocess.run([sys.executable, "-IBSc", _DETACH, *argv], check=True,
                   stdin=subprocess.DEVNULL, **options)


def start(folder, argv, *, stdin=b"", cwd=None, env=None):
    """Start argv detached. Each folder starts one program, once."""
    put(folder / "process.json", dict(argv=argv, cwd=str(cwd or folder)), create_only=True)
    put(folder / "input", stdin, create_only=True)
    for name in ("output", "errors", "process.lock"):
        (folder / name).touch(mode=0o600, exist_ok=False)
    with open(folder / "process.lock", "rb") as lock:
        # The lock passes to the program. The kernel drops it when both are gone.
        require(claim(lock), "Another process holds process.lock")
        detach([sys.executable, "-IBS", str(SUPERVISOR), str(folder), str(lock.fileno())],
               pass_fds=(lock.fileno(),), stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL, env=env)


def never_began(folder):
    """Proof that no program ran for the request in this folder, and that nobody will start it.

    Without the request there is no proof. The folder may have lost its other files too.
    """
    return ((folder / "request.json").exists() and not busy(folder / "process.lock")
            and not (folder / "begun.json").exists())


def result(folder):
    """The exit status, or None while it is unknown."""
    path = folder / "exit.json"
    return load(path)["exit"] if path.exists() else None


def running(folder):
    return result(folder) is None and busy(folder / "process.lock")


def lines(folder, *, poll=0.1):
    """Yield complete output lines as they arrive, until the program ends."""
    with open(folder / "output", "rb") as stream:
        held = b""
        while True:
            alive = running(folder)
            while chunk := stream.read(1 << 16):
                *whole, held = (held + chunk).split(b"\n")
                yield from filter(None, whole)
            if not alive:
                break
            time.sleep(poll)
    if held.strip():
        yield held
    if result(folder) is None:
        raise Hold("The program disappeared without an exit status")


def interrupt(folder, *, force=False):
    """Signal the program and everything in its process group.

    Many programs take a second signal as an order to quit without an answer. So a repeat
    does nothing, unless it adds force or the first one was cut off before the signal.
    """
    begun, pid = folder / "begun.json", folder / "pid.json"
    for _ in range(100):
        if pid.exists() or begun.exists() and not running(folder):
            break
        time.sleep(0.05)    # Its driver may be just about to start it.
    require(begun.exists(), "The program has not begun yet. Repeat the command")
    require(running(folder) and pid.exists(), "The program is not running")
    note = folder / "interrupted.json"
    if not force and note.exists() and load(note).get("sent"):
        return
    put(note, dict(forced=force, sent=False), change=True)
    with suppress(ProcessLookupError):      # It ended by itself a moment ago.
        os.killpg(load(pid)["pid"], signal.SIGKILL if force else signal.SIGTERM)
    put(note, dict(forced=force, sent=True), change=True)


def interrupted(folder):
    """Whether the program ended after someone asked for it, and not by itself."""
    return (folder / "interrupted.json").exists() and not running(folder)
