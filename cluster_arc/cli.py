"""Run agents as durable jobs. Every command takes a job directory and works on any kind of job."""
import argparse
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import time

from . import __version__, catalog, export, messages, views
from .duplicate import duplicate
from .job import KINDS, Job
from .records import Hold, Interrupted, Pending, decode, read, require

GROUPS = """
create and watch
  example KIND            print a sample plan: flow, team or desk
  create JOB              create a job from a plan, without starting it
  run JOB                 drive it here          start JOB    drive it in the background
  status JOB              what it is doing and what it waits for
  register JOB NAME       name a job for read-only discovery
  list [DIR]              list the registered names under one private directory
  jobs [DIR]              one line for every job in a directory
  wait JOB                block until it is finished or needs you
  messages JOB            what the agents said, optionally followed live
  export JOB              save the visible conversation as text, optionally in parts
  log JOB                 every event            usage JOB    tokens and provider meters
  verify JOB              replay the journal and check all evidence

steer
  pause JOB               start nothing new      drain JOB    pause and wait for running turns
  resume JOB              open admission again
  note JOB ROLE           tell a role something, even while it works
  steer JOB ROLE          the same, but a lead that waits for workers gets a turn now
  notes JOB               show notes             clear JOB NOTE REASON
  configure JOB [PLAN]    print the plan, or change future turns
  effort JOB ROLE LEVEL   change the effort of one worker, who remembers everything
  swap JOB ROLE PROFILE   give a seat to a new agent, who remembers nothing
  upgrade JOB             accept changed code

when an attempt is uncertain
  capacity JOB ROLE       check a limit once against fresh provider evidence
  settle JOB ROLE         accept what its evidence shows
  retry JOB ROLE          send the same request again, if nothing came of it
  drop JOB ROLE REASON    give up on it          interrupt JOB ROLE   stop a turn
  restore JOB             put a team's files back to the last snapshot

teams and members
  dispatch JOB            write the next dispatch yourself, on standard input
  approve JOB             approve the candidate yourself
  duplicate JOB NEW       start the next team from an approved one
  ask JOB ROLE            ask a retained member, on standard input
  answer JOB ID           read or wait for an answer
  enroll JOB ROLE FILE    add/change a member    admit JOB ROLE   take its conversation over
  retire JOB ROLE REASON  give it up             receive JOB FILE deliver an outside return
"""

CHANGES = ("pause", "resume", "note", "steer", "clear", "configure", "swap", "effort", "upgrade", "settle",
           "retry", "drop", "interrupt", "restore", "dispatch", "approve", "enroll", "admit", "retire")


def parser():
    top = argparse.ArgumentParser(prog="cluster-arc", description=__doc__, epilog=GROUPS,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument("--version", action="version", version=f"cluster-arc {__version__}")
    commands = top.add_subparsers(dest="verb", required=True, metavar="COMMAND")

    def verb(name, about, *names, job=True):
        found = commands.add_parser(name, description=about, allow_abbrev=False)
        if job:
            found.add_argument("job", type=Path, help="job directory")
        if name in CHANGES:
            found.add_argument("--expect", metavar="RECEIPT",
                               help="only act if status still shows this receipt")
        for argument in names:
            found.add_argument(argument)
        return found

    verb("example", "Print a sample plan.", job=False).add_argument("kind", choices=sorted(KINDS))
    make = verb("create", "Create a job. Nothing starts until run or start.")
    make.add_argument("--name", metavar="NAME", help="register under the private parent directory")
    verb("register", "Register an existing job for local readers.", "name")
    verb("list", "List registered jobs.", job=False).add_argument(
        "folder", nargs="?", type=Path, default=Path("."))
    make.add_argument("--plan", type=Path, required=True, help="plan as a JSON file")
    make.add_argument("--adapter", required=True,
                      help="your adapter.py, or one of: command, files, demo")
    make.add_argument("--goal", type=Path, help="what a team must achieve, as a text file")
    make.add_argument("--inputs", type=Path, help="directory that a team can read, copied")
    make.add_argument("--work", type=Path, help="existing directory to work in (default: JOB/work)")
    make.add_argument("--carry", action="append", default=[], metavar="ROLE=JOB:MEMBER",
                      help="begin a role with a member's conversation from another job (repeatable)")
    verb("run", "Drive the job in this terminal until it has nothing left to do."
         ).add_argument("--once", action="store_true", help="start what is due once, then stop")
    verb("start", "Drive the job in the background. It survives a disconnect.")
    capacity = verb("capacity", "Check whether capacity has returned before the reset.", "role")
    capacity.add_argument("--expect", required=True, metavar="RECEIPT", help="current job receipt")
    verb("status", "Show what the job is doing and what it waits for.")
    verb("jobs", "Show every job in a directory.", job=False).add_argument(
        "folder", nargs="?", type=Path, default=Path("."))
    verb("wait", "Block until the job is finished or needs you.")
    log = verb("log", "List events without private text, for one role, turn or question if you like.")
    log.add_argument("-n", "--last", type=int)
    log.add_argument("--role")
    log.add_argument("--turn", type=int)
    log.add_argument("--id", help="only this question")
    for name, configure, help_text in (
            ("messages", messages.options, "Show what agents said. Also reads a directory of projected .jsonl files."),
            ("export", export.options, "Save a snapshot of visible messages and handoffs as UTF-8 text.")):
        command = verb(name, help_text, job=False)
        command.add_argument("job", help="job directory, or exact name with --catalog")
        command.add_argument("--catalog", type=Path, metavar="DIR", help="select by registered name in DIR")
        configure(command)
    verb("usage", "Show tokens per role.").add_argument(
        "--meters", action="store_true", help="also ask the adapter for the provider's meters")
    verb("verify", "Replay the journal and check every byte it refers to.")
    verb("pause", "Let running turns finish and start nothing new.")
    verb("drain", "Pause and wait until the running turns have finished.")
    verb("resume", "Open admission again. A background job goes on by itself.")
    tell = verb("note", "Tell a role something. It reads the note before its current turn counts, or with "
                "its next one. Reads the note from standard input.", "role")
    steer = verb("steer", "Tell a role something without waiting for others. A lead that waits for workers "
                 "gets a turn now. Any other role must be at work. Reads the note from standard input.", "role")
    seen = verb("notes", "Show notes and interrupts, how far they have got, and the receipts.")
    seen.add_argument("role", nargs="?")
    seen.add_argument("--id", help="only this note or interrupt")
    verb("clear", "Close a note.", "note", "reason")
    verb("configure", "Use a new plan for future turns of a paused job. Without a plan, print the one in "
         "force, to edit and give back.").add_argument("plan", nargs="?", type=Path)
    swap = verb("swap", "Give the seat of a role to a new agent, in a drained job. Its next turn starts a new "
                "conversation. Until that has answered, another swap can change the choice.", "role")
    swap.add_argument("profile", type=Path, help="the complete profile of the new agent, as a JSON file")
    swap.add_argument("--history", action="store_true",
                      help="let it read what the old agent was asked and what it said, without your own inputs")
    swap.add_argument("--include-inputs", action="store_true",
                      help="with --history, also your questions, notes, goals and dispatches")
    effort = verb("effort", "Set the effort of an idle worker for its next tasks. It keeps its conversation.",
                  "role").add_mutually_exclusive_group(required=True)
    effort.add_argument("level", nargs="?", help="a level that your adapter supports, in lowercase")
    effort.add_argument("--reset", action="store_true", help="go back to the effort in the worker's profile")
    accept = verb("upgrade", "Accept the installed code for a paused job.")
    accept.add_argument("--adapter", help="also switch to this adapter")
    accept.add_argument("--check", action="store_true",
                        help="only show whether this code can take the job over, and what changes")
    accept.add_argument("--review", metavar="DIGEST",
                        help="accept exactly what upgrade --check showed with this review")
    for name, about in (
            ("settle", "Accept what the evidence of an uncertain attempt shows."),
            ("retry", "Send the original request again, if nothing came of the attempt.")):
        found = verb(name, about, "role")
        found.add_argument("--check", action="store_true", help="only show what the evidence allows")
        if name == "retry":
            found.add_argument("--confirmed", metavar="REASON",
                               help="your own word that the attempt ended and left nothing behind")
    verb("drop", "Give up on an attempt and go on from the current state.", "role", "reason")
    stop = verb("interrupt", "Stop a running attempt. It goes on with the notes that wait for the role. "
                "Without any, a question ends and other work is held.", "role")
    stop.add_argument("--force", action="store_true", help="kill it if it does not react")
    for control in (tell, steer, stop):
        control.add_argument("--turn", type=int, metavar="N",
                             help="only if the role is at this turn. status shows the number")
        control.add_argument("--id", help="your own ID. Repeating the command has no second effect")
    verb("restore", "Put a team's files back to the last snapshot. Changed files are kept.")
    verb("dispatch", "Write the next dispatch for a team that has no arbiter agent.")
    verb("approve", "Approve the candidate of a team that has no arbiter agent.")
    copy = verb("duplicate", "Start the next team from an approved one.")
    copy.add_argument("--name", metavar="NAME", help="register under the private parent directory")
    copy.add_argument("target", type=Path, help="new job directory")
    copy.add_argument("--goal", type=Path, required=True,
                      help="what the new team must achieve, as a text file")
    copy.add_argument("--carry", action="append", default=[], metavar="ROLE",
                      help="continue this member's conversation, or that of ROLE=JOB:MEMBER (repeatable)")
    copy.add_argument("--adapter", help="use another adapter for the new team")
    question = verb("ask", "Ask a retained member. Reads the question from standard input.", "role")
    question.add_argument("--id", help="your own request ID. Repeating it never asks twice")
    question.add_argument("--profile", default="default", help="named profile of a desk member")
    question.add_argument("--no-wait", action="store_true", help="return once it is recorded")
    reply = verb("answer", "Print the answer to a question.", "id")
    reply.add_argument("--wait", action="store_true", help="wait for it. This never asks again")
    reply.add_argument("--json", action="store_true",
                       help="print how far the question is, every attempt and the receipts")
    verb("enroll", "Add a member to a desk, or give one that is there other profiles.", "role"
         ).add_argument("member", type=Path, help="one member as a JSON file")
    verb("admit", "Take over a member's conversation from its old writer.", "role")
    verb("retire", "Give a member's conversation up.", "role", "reason")
    verb("receive", "Deliver a return for the files adapter.").add_argument("file", type=Path)
    return top


def show(value, stream=None, *, pretty=False):
    stream = stream or sys.stdout
    pretty = pretty or hasattr(stream, "isatty") and stream.isatty()
    print(json.dumps(value, ensure_ascii=False, indent=2 if pretty else None), file=stream, flush=True)


def stdin(limit=1 << 20):
    return sys.stdin.buffer.read(limit + 1)


def file(path):
    return read(path.resolve())


def carried(items, source=None):
    """Read ROLE=JOB:MEMBER, or a plain ROLE of the source, as Job.create takes them."""
    found = {}
    for item in items:
        role, other, place = item.partition("=")
        folder, _, member = place.rpartition(":")
        require(folder and member or source and not other, "Use ROLE=JOB:MEMBER")
        require(role not in found, "Name each carried role once")
        found[role] = (Job(folder), member) if other else (source, role)
    return found


def execute(args):
    """Carry out one command. Return an exit code if it is not 0."""
    verb = args.verb
    if verb == "example":
        return show(KINDS[args.kind].sample, pretty=True)
    if verb == "jobs":
        for row in views.overview(args.folder.resolve(), Job):
            show(row)
        return None
    if verb == "register":
        return show(catalog.register(args.job, args.name))
    if verb == "list":
        for name in sorted(catalog.discover(args.folder)):
            print(name)
        return None
    if verb in ("messages", "export"):
        root, check = Path(args.job), None
        if args.catalog:
            entry, check = catalog.resolve(args.catalog, args.job)
            root = entry.root
        if verb == "export":
            return export.write(root, args, check=check)
        if not check and root.is_dir() and not (root / "journal.sqlite").exists():
            return messages.display(messages.Directory(root), args)
        source = messages.JobMessages.open(root, handoffs=not args.no_handoffs)
        return messages.display(catalog.guarded(source, check), args)
    if verb in ("create", "duplicate") and args.name is not None:
        catalog.label(args.name)
    if verb == "create":
        job = Job.create(args.job, decode(file(args.plan)), adapter=args.adapter, work=args.work,
                         goal=args.goal and file(args.goal), inputs=args.inputs,
                         carry=carried(args.carry))
        if args.name:
            catalog.register(job.root, args.name)
        return show(views.status(job))
    job = Job(args.job, expect=getattr(args, "expect", None),
              notify=lambda event: show(event, sys.stderr))
    if verb == "duplicate":
        new = duplicate(job, args.target, file(args.goal), adapter=args.adapter, carry=carried(args.carry, job))
        if args.name:
            catalog.register(new.root, args.name)
        return show(views.status(new))
    if verb == "capacity":
        return show(job.capacity(args.role))
    if verb == "run":
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        s = job.run(once=args.once)
        show(views.status(job))
        return 2 if any(turn["status"] == "held" for turn in s["active"].values()) else 0
    if verb == "wait":
        view = views.rest(job, time.sleep)
        show(view)
        return 2 if view["state"] == "held" else 0
    if verb == "ask":
        key, _ = job.ask(args.role, stdin(), key=args.id, profile=args.profile)
        show(dict(id=key, role=args.role), sys.stderr)
        job.start()
        if args.no_wait:
            return show(dict(id=key, role=args.role, status="recorded"))
        return print(job.answer(key, wait=True), flush=True)
    if verb == "answer":
        try:
            text = job.answer(args.id, wait=args.wait)
        finally:
            if args.json:
                show(views.question(job, args.id))
        return None if args.json else print(text, flush=True)
    if verb in ("log", "notes"):
        rows = views.log(job, args.last, role=args.role, turn=args.turn, question=args.id) if (
            verb == "log") else views.notes(job, args.role, args.id)
        for row in rows:
            show(row)
        return None
    if verb in ("verify", "usage"):
        return show(views.verify(job) if verb == "verify" else views.usage(job, args.meters))
    if verb == "configure" and not args.plan:
        require(job.kind != "desk", "A desk has no plan to change. Use enroll or swap")
        return show(job.state()["plan"], pretty=True)
    if verb == "upgrade" and args.check:
        return show(job.upgrade(args.adapter, check=True))
    if verb in ("settle", "retry") and args.check:
        return show(getattr(job, verb)(args.role, check=True, **(
            {"confirmed": args.confirmed} if verb == "retry" else {})))
    change = {
        "start": job.start, "status": lambda: None, "pause": job.pause, "drain": job.drain,
        "resume": job.resume, "restore": job.restore,
        "note": lambda: job.note(args.role, stdin(), key=args.id, turn=args.turn),
        "steer": lambda: job.steer(args.role, stdin(), key=args.id, turn=args.turn),
        "clear": lambda: job.clear(args.note, args.reason),
        "configure": lambda: job.configure(decode(file(args.plan))),
        "swap": lambda: job.swap(args.role, decode(file(args.profile)), history=args.history,
                                 include_inputs=args.include_inputs),
        "effort": lambda: job.effort(args.role, args.level),
        "upgrade": lambda: job.upgrade(args.adapter, review=args.review),
        "settle": lambda: job.settle(args.role),
        "retry": lambda: job.retry(args.role, confirmed=args.confirmed),
        "drop": lambda: job.drop(args.role, args.reason),
        "interrupt": lambda: job.interrupt(args.role, force=args.force, key=args.id, turn=args.turn),
        "dispatch": lambda: job.decide("dispatch", stdin()),
        "approve": lambda: job.decide("approve", stdin()),
        "enroll": lambda: job.enroll(args.role, decode(file(args.member))),
        "admit": lambda: job.admit(args.role),
        "retire": lambda: job.retire(args.role, args.reason),
        "receive": lambda: job.receive(file(args.file)),
    }
    change[verb]()
    return show(views.status(job))


def main(argv=None):
    os.umask(0o077)
    args = parser().parse_args(argv)
    try:
        return execute(args) or 0
    except Pending as exc:
        show(dict(waiting=str(exc)), sys.stderr)
        return 3
    except Interrupted as exc:
        show(dict(interrupted=str(exc)), sys.stderr)
        return 4
    except Hold as exc:
        show(dict(hold=str(exc)), sys.stderr)
        return 2
    except (OSError, sqlite3.Error) as exc:
        if isinstance(exc, BrokenPipeError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            return 1
        show(dict(hold=f"{type(exc).__name__}: {os.strerror(exc.errno)}"
                  if getattr(exc, "errno", None) else type(exc).__name__), sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
