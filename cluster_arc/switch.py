"""Select a build for a stopped service at an agreed checkpoint."""
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import stat
import sys

from .records import Hold, Pending, digest, exclusive, load, now, put, require


def _pin(value):
    require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value)
            and value != "0" * 64, "Expected a content digest")
    return value


def _private(path, kind):
    info = path.lstat()
    require(kind(info.st_mode) and path.resolve() == path and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077 and (path.is_dir() or info.st_nlink == 1),
            "Unsafe switch state")
    return info.st_dev, info.st_ino


def _review(plan):
    return digest(["build-selection-v1", plan])


class Builds:
    """A selector for trusted adapters sharing a driver lease and a job.

    The probe must verify the specified installed build, replay the job using
    that build and attest the complete continuation boundary without dispatch.
    The driver checks current() inside the same lease before serving.
    """

    def __init__(self, directory, lease, initial, probe):
        self.root = Path(directory).absolute()
        self.lease = Path(lease).absolute()
        self.initial = _pin(initial)
        self.probe = probe

    def current(self):
        _private(self.root, stat.S_ISDIR)
        build, parent, index = self.initial, None, 0
        for path in sorted(self.root.iterdir()):
            if path.name.startswith(".pending-"):
                continue
            index += 1
            require(path.name == f"{index:012}.json", "Missing or unexpected switch record")
            _private(path, stat.S_ISREG)
            rec = load(path)
            body = rec["selection"]
            require(rec == {"selection": body, "receipt": digest(body)}
                    and body["source"] == build and body["parent"] == parent
                    and body["generation"] == index, "Broken build history")
            _pin(body["checkpoint"])
            _pin(body["head"])
            if "review" in body or "evidence" in body:
                require(set(body) == {"source", "target", "generation", "parent", "checkpoint",
                                      "head", "review", "evidence", "utc"}, "Incomplete selection review")
                _pin(body.get("evidence"))
                plan = {k: v for k, v in body.items() if k not in ("review", "utc")}
                require(body.get("review") == _review(plan), "Broken selection review")
            build, parent = _pin(body["target"]), rec["receipt"]
        return dict(build=build, generation=index, receipt=parent)

    def _check(self, build, head):
        proof = self.probe(build)
        require(proof["build"] == build and proof["paused"] is True
                and proof["settled"] is True and proof["head"] == head,
                "Build, pause, settlement or journal head changed")
        return digest({key: _pin(proof[key]) for key in
                       ("job", "head", "roles", "work", "pending", "messages", "artifacts")})

    def select(self, source, target, head, generation, *, apply=False):
        """Fence a bounce or a change. One durable record selects the build."""
        return self._select(source, target, head, generation, apply, None, None)

    def reviewed(self, source, target, head, generation, *, evidence, expect=None):
        """Bind a selection to a site readback and the exact prior preview.

        evidence() runs under the driver lease. It must return a stable digest
        or refuse the selection. A rollback requires another checked preview.
        """
        require(callable(evidence), "A verified evidence reader is required")
        if expect is not None:
            _pin(expect)
        return self._select(source, target, head, generation, expect is not None, evidence, expect)

    def _select(self, source, target, head, generation, apply, evidence, expect):
        for key in (source, target, head):
            _pin(key)
        require(type(generation) is int and generation >= 0 and type(apply) is bool,
                "Invalid switch request")
        lease = _private(self.lease, stat.S_ISREG)
        directory = _private(self.root, stat.S_ISDIR)

        def unchanged():
            return (_private(self.lease, stat.S_ISREG) == lease
                    and _private(self.root, stat.S_ISDIR) == directory)

        with exclusive(self.lease):
            require(unchanged(), "Changed driver lease or selection directory")
            before = self.current()
            require(before["generation"] == generation and before["build"] == source,
                    "Stale build selection")
            if evidence is not None:
                first = _pin(evidence())
            seal = self._check(source, head)
            require(self._check(target, head) == seal and self._check(source, head) == seal
                    and unchanged() and self.current() == before, "Incompatible or changing checkpoint")
            plan = dict(source=source, target=target, head=head, checkpoint=seal,
                        parent=before["receipt"], generation=generation + 1)
            if evidence is not None:
                require(_pin(evidence()) == first and unchanged() and self.current() == before,
                        "Evidence changed during selection")
                plan["evidence"] = first
                plan["review"] = _review(plan)
                if apply:
                    require(expect == plan["review"], "Selection differs from reviewed preview")
            if not apply:
                return dict(checked=plan, applied=False)
            body = dict(plan, utc=now())
            record = dict(selection=body, receipt=digest(body))
            put(self.root / f"{generation + 1:012}.json", record, create_only=True)
            if evidence is not None:
                require(unchanged() and self.current() == dict(build=target, generation=generation + 1,
                                                               receipt=record["receipt"]),
                        "Unconfirmed selection. Inspect before any further action")
            return dict(record, applied=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m cluster_arc.switch", description=__doc__)
    parser.add_argument("job", type=Path)
    parser.add_argument("--site", required=True, type=Path, help="trusted local adapter")
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--expect", required=True, help="paused journal receipt")
    parser.add_argument("--generation", required=True, type=int)
    parser.add_argument("--apply", action="store_true", help="select after checking both builds")
    args = parser.parse_args(argv)
    try:
        adapter = runpy.run_path(str(args.site))["builds"](args.job.absolute())
        result = adapter.select(args.source, args.target, args.expect, args.generation,
                                apply=args.apply)
    except (Hold, Pending, OSError, KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Build switch stopped: {exc}")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
