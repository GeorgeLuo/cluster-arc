from pathlib import Path
import tempfile
import unittest

from cluster_arc.records import Hold, Pending, digest, exclusive, load, put
from cluster_arc.switch import Builds


class Switching(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.lease = self.root / "driver.lock"
        self.lease.touch(mode=0o600)
        self.log = self.root / "changes"
        self.log.mkdir(mode=0o700)
        self.first, self.second, self.head = map(digest, ("one", "two", "pause"))
        self.proof = dict(head=self.head, paused=True, settled=True, **{
            name: digest(name) for name in ("job", "roles", "work", "pending", "messages", "artifacts")})
        self.views = {b: dict(self.proof, build=b) for b in (self.first, self.second)}
        self.builds = Builds(self.log, self.lease, self.first, self.views.__getitem__)

    def change(self, apply=True):
        return self.builds.select(self.first, self.second, self.head, 0, apply=apply)

    def review(self, evidence, expect=None, reverse=False):
        pair = (self.second, self.first) if reverse else (self.first, self.second)
        return self.builds.reviewed(*pair, self.head, int(reverse), evidence=evidence, expect=expect)

    def test_review_and_separate_rollback(self):
        def witness():
            with self.assertRaises(Pending), exclusive(self.lease):
                self.fail("Evidence was collected outside the lease")
            return digest("readback")

        token = self.review(witness)["checked"]["review"]
        self.assertFalse(list(self.log.iterdir()))
        result = self.review(witness, token)
        self.assertEqual(result["selection"]["evidence"], digest("readback"))
        self.assertEqual(result["receipt"], self.builds.current()["receipt"])
        self.assertRaises(Hold, self.review, witness, token)
        self.assertRaises(Hold, self.review, witness, token, True)
        reverse = self.review(witness, reverse=True)["checked"]["review"]
        restored = self.review(witness, reverse, True)
        self.assertEqual(restored["selection"]["parent"], result["receipt"])
        self.assertEqual(self.builds.current()["build"], self.first)
        self.assertRaises(Hold, self.review, witness, reverse, True)

    def test_stale_review_after_evidence_or_checkpoint_change(self):
        token = self.review(lambda: digest("before"))["checked"]["review"]
        self.assertRaises(Hold, self.review, lambda: digest("after"), token)
        for view in self.views.values():
            view["work"] = digest("after")
        self.assertRaises(Hold, self.review, lambda: digest("before"), token)
        self.assertFalse(list(self.log.iterdir()))

    def test_changed_or_missing_evidence(self):
        token = self.review(lambda: digest("first"))["checked"]["review"]
        for values in ((digest("first"), digest("second")), ("0" * 64,), (None,)):
            self.assertRaises(Hold, self.review, iter(values).__next__, token)
        self.assertFalse(list(self.log.iterdir()))

    def test_replaced_lock_or_selection_directory_during_review(self):
        for path in (self.lease, self.log):
            token = self.review(lambda: digest("same"))["checked"]["review"]
            calls = iter((False, True))

            def changed():
                if next(calls):
                    path.rename(path.with_suffix(".old"))
                    if path == self.lease:
                        path.touch(mode=0o600)
                    else:
                        path.mkdir(mode=0o700)
                return digest("same")

            self.assertRaises(Hold, self.review, changed, token)
            self.assertFalse(list(self.log.iterdir()))

    def test_replay_rejects_mismatched_review_even_with_recomputed_outer_hash(self):
        def evidence():
            return digest("evidence")

        token = self.review(evidence)["checked"]["review"]
        self.review(evidence, token)
        path, = self.log.iterdir()
        original = load(path)["selection"]
        for field in ("review", "evidence", "checkpoint"):
            edited = original | {field: digest("other")}
            put(path, {"selection": edited, "receipt": digest(edited)}, change=True)
            self.assertRaises(Hold, self.builds.current)

    def test_preview_commit_rollback_and_bounce(self):
        self.assertFalse(self.change(False)["applied"])
        self.assertFalse(list(self.log.iterdir()))
        result = self.change()
        self.assertEqual(self.builds.current()["receipt"], result["receipt"])
        with self.assertRaises(Hold):
            self.change()
        nxt = digest("later")
        for item in self.views.values():
            item["head"] = nxt
        self.builds.select(self.second, self.first, nxt, 1, apply=True)
        self.builds.select(self.first, self.first, nxt, 2, apply=True)
        self.assertEqual(self.builds.current()["generation"], 3)
        with self.assertRaises(Hold):
            self.builds.select(self.first, self.second, nxt, 0, apply=True)

    def test_owner_busy(self):
        with exclusive(self.lease), self.assertRaises(Pending):
            self.change()
        self.assertFalse(list(self.log.iterdir()))

    def test_different_or_unsettled_jobs(self):
        for key in self.views[self.second]:
            with self.subTest(key=key):
                value = False if key in ("paused", "settled") else digest("changed")
                self.views[self.second] = dict(self.proof, build=self.second) | {key: value}
                with self.assertRaises(Hold):
                    self.change()
        self.assertFalse(list(self.log.iterdir()))

    def test_source_moves_under_probe(self):
        def probe(build):
            if build == self.second:
                self.views[self.first]["head"] = digest("drift")
            return self.views[build]
        self.builds.probe = probe
        with self.assertRaises(Hold):
            self.change()

    def test_lost_receipt_or_damage_stops_selection(self):
        self.change()
        self.builds.select(self.second, self.first, self.head, 1, apply=True)
        first, second = sorted(self.log.iterdir())
        saved = first.read_bytes()
        first.unlink()
        with self.assertRaises(Hold):
            self.builds.current()
        first.write_bytes(saved)
        first.chmod(0o600)
        second.chmod(0o600)
        second.write_bytes(second.read_bytes().replace(self.first.encode(), self.second.encode()))
        with self.assertRaises(Hold):
            self.builds.current()

    def test_linked_or_absent_lease(self):
        self.lease.unlink()
        with self.assertRaises(FileNotFoundError):
            self.change()
        self.lease.symlink_to(self.log)
        with self.assertRaises(Hold):
            self.change()
