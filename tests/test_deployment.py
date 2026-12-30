import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc import cli, deployment
from cluster_arc.records import Hold, digest, sha


class Site:
    def __init__(self):
        self.artifacts = {"code": digest(1), "adapter": digest(2)}
        self.state = dict(phase="original", current={"app": digest(3)}, source={"app": digest(3)},
                          target={"app": digest(4)}, checkpoint={k: digest(k) for k in
                            ("head", "hold", "identity", "evidence", "pending")})
        self.locked = False
        self.changes = []

    def review(self, name):
        if name != "example":
            raise Hold("Unknown package")
        return self.artifacts

    @contextlib.contextmanager
    def fence(self, name):
        if self.locked:
            raise Hold("Busy")
        self.locked = True
        try:
            yield self
        finally:
            self.locked = False

    def inspect(self):
        assert self.locked
        return self.state

    def exchange(self, direction, before):
        assert self.locked and self.state == before
        self.changes.append(direction)
        if direction == "promote":
            self.state.update(phase="promoted", current=self.state["target"])
        else:
            self.state.update(phase="restored", current=self.state["source"])


class Deployment(unittest.TestCase):
    def setUp(self):
        self.site = Site()
        self.review = self.call("review")["review"]

    def call(self, op, **kwargs):
        return deployment.run(self.site, op, "example", **kwargs)

    def preview(self, **kwargs):
        return self.call("preview", review=self.review, **kwargs)["preview"]

    def test_review_offline_and_invalid_package(self):
        self.site.locked = True
        self.assertEqual(self.call("review")["review"], self.review)
        for label in ("../test", "path/to", "", "x"):
            self.assertRaises(Hold, deployment.run, self.site, "review", label)

    def test_preview_release_readback_and_restore(self):
        forward = self.preview()
        self.assertEqual(forward, self.preview())
        self.assertFalse(self.site.changes)
        change = self.call("promote", expect=forward)
        self.assertEqual(change["phase"], "promoted")
        self.assertFalse(self.call("verify", expect=change["receipt"])["changed"])
        self.assertRaises(Hold, self.call, "promote", expect=forward)
        reverse = self.preview(rollback=True)
        self.assertRaises(Hold, self.call, "rollback", expect=forward)
        restored = self.call("rollback", expect=reverse)
        self.assertEqual(restored["phase"], "restored")
        self.assertEqual(self.call("verify")["receipt"], restored["receipt"])
        self.assertRaises(Hold, self.call, "verify", expect=change["receipt"])
        self.assertRaises(Hold, self.call, "rollback", expect=reverse)
        self.assertRaises(Hold, self.call, "promote", expect=forward)
        self.assertEqual(self.site.changes, ["promote", "rollback"])

    def test_busy(self):
        forward = self.preview()
        with self.site.fence("example"):
            self.assertRaises(Hold, self.preview)
            self.assertRaises(Hold, self.call, "promote", expect=forward)
        self.assertFalse(self.site.changes)

    def test_replaced_artifact(self):
        forward = self.preview()
        self.site.artifacts["code"] = digest(17)
        self.assertRaises(Hold, self.preview)
        self.assertRaises(Hold, self.call, "promote", expect=forward)
        self.assertFalse(self.site.changes)

    def test_changed_checkpoint(self):
        for k in self.site.state["checkpoint"]:
            plan = self.preview()
            self.site.state["checkpoint"][k] = digest([k])
            self.assertRaises(Hold, self.call, "promote", expect=plan)
        self.assertFalse(self.site.changes)

    def test_malformed_or_ambiguous_verification(self):
        data = self.site.state
        for fields in (dict(phase="promoted"), dict(phase="unknown"), dict(source=data["target"]),
                       dict(checkpoint={}), dict(checkpoint={"head": "0"*64}),
                       dict(target={"wrong": digest(5)}), dict(extra="unapproved")):
            with patch.object(self.site, "state", data | fields):
                self.assertRaises(Hold, self.call, "verify")

    def test_race_during_preview_comparison(self):
        pin = self.preview()
        original = self.site.inspect
        calls = []
        def read():
            if calls:
                self.site.state["checkpoint"]["head"] = digest(81)
            calls.append(True)
            return original()
        with patch.object(self.site, "inspect", read):
            self.assertRaises(Hold, self.call, "promote", expect=pin)
        self.assertFalse(self.site.changes)

    def test_never_automatically_repeat_ambiguous_exchange(self):
        pin = self.preview()
        real = self.site.exchange
        def lost(*args):
            real(*args)
            raise OSError()
        with patch.object(self.site, "exchange", lost):
            self.assertRaises(OSError, self.call, "promote", expect=pin)
        self.assertEqual(self.call("verify")["phase"], "promoted")
        self.assertRaises(Hold, self.call, "promote", expect=pin)
        self.assertEqual(self.site.changes, ["promote"])

    def test_unverified_result(self):
        with patch.object(self.site, "exchange", return_value=None):
            self.assertRaises(Hold, self.call, "promote", expect=self.preview())

    def test_reject_options_and_unknown_actions(self):
        for args in (["--site", "example", "review", "example"], ["promote", "example"],
                     ["rollback", "example", "--exp", digest("x")], ["start", "example"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                deployment.main(self.site, args)
        self.assertFalse(self.site.changes)

    def test_bound_entry(self):
        def call(*args):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(deployment.main(self.site, args), 0)
                return json.loads(out.getvalue())
        info = call("review", "example")
        preview = call("preview", "example", "--review", info["review"])
        result = call("promote", "example", "--expect", preview["preview"])
        self.assertEqual(call("verify", "example", "--expect", result["receipt"])["phase"], "promoted")
        undo = call("preview", "example", "--review", info["review"], "--rollback")
        self.assertEqual(call("rollback", "example", "--expect", undo["preview"])["phase"], "restored")

    def test_ordinary_command(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td).resolve() / "site.py"
            raw = (b"class Site:\n    def review(self, key): return {'code': '1'*64}\n"
                   b"def deployment(): return Site()\n")
            path.write_bytes(raw)
            path.chmod(0o600)
            args = ["deploy", "--site", str(path), "--pin", sha(raw), "review", "example"]
            with patch.object(deployment.os, "geteuid", return_value=0):
                self.assertRaises(Hold, cli.run, cli.parse(args))
            user = path.stat().st_uid or 1001
            with patch.object(deployment.os, "geteuid", return_value=user), \
                 patch.object(deployment.os, "getuid", return_value=user):
                self.assertIn("review", cli.run(cli.parse(args)))
                path.chmod(0o620)
                self.assertRaises(Hold, cli.run, cli.parse(args))
                path.chmod(0o600)
                path.write_bytes(b"raise AssertionError('executed unreviewed site')")
                self.assertRaises(Hold, cli.run, cli.parse(args))


if __name__ == "__main__":
    unittest.main()
