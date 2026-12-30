"""Review a fixed package and bind an exchange to an exact, fenced preview."""
import argparse
import os
from pathlib import Path
import re
import sys

from cluster_arc.records import Hold, canonical, digest, read, require, sha


def _pin(value):
    require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value) and value != "0" * 64,
            "Expected a nonzero SHA-256")
    return value


def _inventory(files):
    require(type(files) is dict and files, "Empty inventory")
    for name, value in files.items():
        require(type(name) is str and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,95}", name),
                "Invalid inventory label")
        _pin(value)
    return files.copy()


def _snapshot(tx):
    s = tx.inspect()
    require(set(s) == {"phase", "source", "target", "current", "checkpoint"},
            "Incomplete deployment state")
    phase = s["phase"]
    require(phase in ("original", "promoted", "restored"), "Unrecognized installation")
    data = {k: _inventory(s[k]) for k in ("source", "target", "current", "checkpoint")}
    require(set(data["source"]) == set(data["target"]) and data["source"] != data["target"]
            and data["current"] == data["target" if phase == "promoted" else "source"],
            "Installed files disagree with selection")
    require({"head", "identity", "evidence"} <= data["checkpoint"].keys(),
            "Missing deployment checkpoint")
    return dict(data, phase=phase)


def run(site, action, package, *, review=None, expect=None, rollback=False):
    """The site owns the catalog, real writer locks, replay and atomic exchange.

    Preview and commit take the same locks. Only exchange() may change the
    installation. It must verify the destination before releasing either fence.
    """
    require(action in ("review", "preview", "promote", "verify", "rollback")
            and (not rollback or action == "preview"), "Unknown operation")
    require(type(package) is str and re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", package),
            "Invalid package name")
    artifacts = _inventory(site.review(package))
    stamp = digest(["deployment-v1", package, artifacts])
    result = dict(package=package, review=stamp, changed=False)
    if action == "review":
        return dict(result, artifacts=artifacts)
    if action == "preview":
        require(_pin(review) == stamp, "Different package than the one reviewed")
    if action in ("promote", "rollback") or expect is not None:
        _pin(expect)
    with site.fence(package) as tx:
        before = _snapshot(tx)
        if action == "verify":
            receipt = digest([stamp, before])
            require(expect is None or expect == receipt, "Verification receipt changed")
            return dict(result, **before, receipt=receipt)
        reverse = rollback or action == "rollback"
        direction = "rollback" if reverse else "promote"
        require(before["phase"] == ("promoted" if reverse else "original"),
                "Wrong installation phase. Verify before acting")
        preview = digest([stamp, direction, before])
        if action == "preview":
            return dict(result, **before, direction=direction, preview=preview)
        require(expect == preview, "Stale or incorrect preview")
        require(_inventory(site.review(package)) == artifacts and _snapshot(tx) == before,
                "Deployment changed during inspection")
        after = dict(before, phase="restored" if reverse else "promoted",
                     current=before["source" if reverse else "target"])
        tx.exchange(direction, before)
        require(_snapshot(tx) == after, "Uncertain exchange. Verify before acting")
        return dict(result | {"changed": True}, **after, preview=preview, receipt=digest([stamp, after]))


def options(parser, *, fixed=False):
    if not fixed:
        parser.add_argument("--site", type=Path, required=True, help="trusted local site file")
        parser.add_argument("--pin", required=True, help="independently checked SHA-256 of the site")
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("review", "preview", "promote", "verify", "rollback"):
        op = actions.add_parser(name, allow_abbrev=False)
        op.add_argument("package", help="name in the site's fixed catalog")
        if name == "preview":
            op.add_argument("--review", required=True, help="review digest")
            op.add_argument("--rollback", action="store_true", help="preview restoring the predecessor")
        elif name == "verify":
            op.add_argument("--expect", help="expected installed receipt")
        elif name in ("promote", "rollback"):
            op.add_argument("--expect", required=True, help="exact preview digest")


def command(args, site=None):
    if site is None:
        path = args.site.absolute()
        require(os.getuid() == os.geteuid() != 0 and path.stat().st_uid in (0, os.geteuid())
                and not path.stat().st_mode & 0o022, "Use a fixed protected entry point")
        raw = read(path)
        require(sha(raw) == _pin(args.pin), "Site digest mismatch")
        scope = {"__name__": "cluster_arc_deployment_site", "__file__": str(path)}
        exec(compile(raw, str(path), "exec"), scope)
        site = scope["deployment"]()
    return run(site, args.action, args.package, review=getattr(args, "review", None),
               expect=getattr(args, "expect", None), rollback=getattr(args, "rollback", False))


def main(site, argv=None):
    """A protected entry point supplies its own site and accepts no paths."""
    parser = argparse.ArgumentParser(prog="arc-deploy", allow_abbrev=False, description=__doc__)
    options(parser, fixed=True)
    args = parser.parse_args(argv)
    try:
        result = command(args, site)
    except Hold as exc:
        print(canonical({"hold": str(exc)}).decode(), file=sys.stderr)
        return 2
    except Exception as exc:
        print(canonical({"hold": type(exc).__name__}).decode(), file=sys.stderr)
        return 2
    print(canonical(result).decode())
    return 0
