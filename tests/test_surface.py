"""What operators, adapters and other programs rely on, written down in surface.txt.

A difference is not always a mistake, but it must never be an accident. If you meant
it, run `python3 tests/test_surface.py --write` and let the change be reviewed with
the file. Name it in the release notes if something was removed or renamed.
"""
from dataclasses import fields, is_dataclass
import inspect
from pathlib import Path
import sys
import tempfile
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1])]

import cluster_arc  # noqa: E402
from cluster_arc import (Job, adapters, bundle, checks, cli, journal, process, records, reports, sqlite_copy,  # noqa: E402
                         streams, usage, views)
from cluster_arc.job import KINDS  # noqa: E402
from support import DESK, FLOW, TEAM, Clock, Script  # noqa: E402

RECORD = Path(__file__).resolve().with_name("surface.txt")
MODULES = bundle, journal, process, records, reports, sqlite_copy, streams, usage, views
VERBS = cli.parser()._subparsers._group_actions[0].choices


def signature(function):
    """Parameters without annotations. A trailing = marks an optional one."""
    shown, star = [], False
    for name, value in inspect.signature(function).parameters.items():
        if value.kind is value.KEYWORD_ONLY and not star:
            shown.append("*")
        star = star or value.kind in (value.KEYWORD_ONLY, value.VAR_POSITIONAL)
        mark = {value.VAR_POSITIONAL: "*", value.VAR_KEYWORD: "**"}.get(value.kind, "")
        optional = value.default is not value.empty
        shown.append(mark + name + ("=" if optional else ""))
    return "(" + ", ".join(name for name in shown if name not in ("self", "cls")) + ")"


def described(owner, name, thing):
    """One line for a function or a record, several for a class."""
    if is_dataclass(thing):
        yield " ".join([f"{owner}{name}:", *(field.name for field in fields(thing))])
    elif inspect.isclass(thing):
        yield f"{owner}{name}" + (signature(thing) if not issubclass(thing, Exception) else "")
        for method, value in vars(thing).items():
            value = getattr(thing, method) if isinstance(value, (classmethod, staticmethod)) else value
            # Other methods of a job are for the modules of this package.
            if thing is Job and method not in {*VERBS, "create", "state", "decide"}:
                continue
            if method[0] != "_" and callable(value):
                yield f"{owner}{name}.{method}{signature(value)}"
    elif callable(thing):
        yield f"{owner}{name}{signature(thing)}"


def commands():
    for verb, parser in VERBS.items():
        words = []
        for action in parser._actions:
            if action.dest != "help":
                word = max(action.option_strings, key=len) if action.option_strings else action.dest
                words.append(word if action.required else f"[{word}]")
        yield " ".join(["command", verb, *words])


def shown():
    """The names in what the commands print."""
    with tempfile.TemporaryDirectory() as folder:
        found, clock = {}, Clock()
        for sample in (FLOW, TEAM, DESK):
            agents = Script()
            job = Job.create(Path(folder).resolve() / sample["kind"], sample, adapter=agents, clock=clock,
                             wait=clock.wait, goal=b"Goal." if sample["kind"] == "team" else None)
            if sample["kind"] != "desk":
                job.note("lead" if sample["kind"] == "team" else "author", b"Note.")
                job.run()
            if sample["kind"] == "team":
                job.effort("writer", "high")
                job.pause()
                job.swap("writer", {"model": "other"}, history=True)
            role = sorted(job.rules.members(job.state()))[0]
            job.ask(role, b"Question?")
            job.steer(role, b"Clarification.")
            for name, value in dict(status=views.status(job), verify=views.verify(job), usage=views.usage(job, True),
                                    check=job.upgrade(check=True)).items():
                found.setdefault(name, set()).update(value)
            for name, rows in dict(log=views.log(job), notes=views.notes(job)).items():
                found.setdefault(name, set()).update(*rows)
        for name, keys in sorted(found.items()):
            yield f"prints {name}: " + " ".join(sorted(keys))


def surface():
    yield from commands()
    yield from shown()
    for kind, rules in sorted(KINDS.items()):
        yield f"events {kind}: " + " ".join(sorted(name[3:] for name in dir(rules) if name.startswith("on_")))
    for name in cluster_arc.__all__:
        yield from described("cluster_arc.", name, getattr(cluster_arc, name))
    yield from described("adapters.", "Command", adapters.Command)
    yield from described("adapters.", "check_deployment", adapters.check_deployment)
    yield from described("checks.", "exercise", checks.exercise)
    for module in MODULES:
        owner = module.__name__.rpartition(".")[2] + "."
        for name, thing in vars(module).items():
            if name[0] != "_" and getattr(thing, "__module__", None) == module.__name__:
                yield from described(owner, name, thing)


class Surface(unittest.TestCase):
    maxDiff = None

    def test_nothing_changed_by_accident(self):
        self.assertEqual("\n".join(surface()) + "\n", RECORD.read_text(), "see the top of this file")


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        RECORD.write_text("\n".join(surface()) + "\n")
    else:
        unittest.main()
