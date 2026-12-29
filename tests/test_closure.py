"""Passive setup recovery with no launch, submit, or workflow transition."""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc.cli import parse, run
from cluster_arc.records import Hold, Pending, digest, exclusive, hashfile, load, put
from cluster_arc_team.closure import finish_inquiry
from cluster_arc_team.duplicate import approved, inventory
from cluster_arc_team.inquiry import Inquiries, roster
from cluster_arc_team.rounds import Rounds
from test_duplicate import Review, Site


class Passive(Site):
    history = b'{"visible":"previous"}\n'

    def __init__(self):
        super().__init__()
        self.calls = []

    def check_closure(self, root, release, approval):
        return self.history

    def prepare_channel(self, root, release, visible, members, *, check, protect):
        self.calls.append(check)
        if not check:
            channel = root / "inquiry"
            (channel / "kit").mkdir()
            put(channel / "kit/manifest.json", dict(kit={}))
            code = hashfile(channel / "kit/manifest.json")
            with closing(Rounds(root / "run/rounds.sqlite", release, readonly=True)) as db:
                state = db.replay()
            plan = dict(team=state["run"], approval=state["receipt"], members=members, window=100)
            with closing(Inquiries.create(channel / "state", code, plan)) as db:
                put(channel / "seal.json", dict(release=code, initial=db.verify()["receipt"]))
            protect(channel)
        return dict(indexes=1)


class Closure(unittest.TestCase):
    def setUp(self):
        self.root = root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "team"
        self.base = root / "inquiry"
        self.marker = root / "run/closed.json"
        for directory in ("kit", "work", "inputs", "run/rounds", "inquiry"):
            (root / directory).mkdir(parents=True)
        for lock in ("driver", "operation"):
            (root / "run" / (lock + ".lock")).touch()
        put(root / "kit/arc", b"fixture")
        put(root / "kit/release.json", dict(kit=inventory(root / "kit")))
        (root / "arc").symlink_to("kit/arc")
        put(root / "inputs/files.json", {})
        put(root / "work/artifact", b"result")
        put(self.base / "partial", b"retained evidence")
        self.release = hashfile(root / "kit/release.json")
        self.journal = root / "run/rounds.sqlite"
        roles = {r: dict(model=r, effort=None) for r in ("arbiter", "lead", "worker")}
        with closing(Rounds(self.journal, self.release, create=True)) as db:
            r = Review(db, dict(run=digest("review"), profiles=roles, window=100,
                                context=hashfile(root / "inputs/files.json"),
                                snapshot=digest(inventory(root / "work"))))
            r.round()
            self.approval = r.s["receipt"]
            self.members = roster(r.s)
        self.pin = hashfile(self.journal)
        self.site = Passive()

    def finish(self, check=False):
        return finish_inquiry(self.root, self.approval, self.site, check=check)

    def tearDown(self):
        self.assertEqual(hashfile(self.journal), self.pin)
        self.assertEqual(self.site.activated, [])

    def test_check_publish_repeat_and_readiness(self):
        before = inventory(self.base)
        self.assertFalse(self.finish(True)["ready"])
        self.assertEqual(inventory(self.base), before)
        self.assertFalse(self.marker.exists())
        answer = self.finish()
        self.assertTrue(answer["ready"] and answer["published"])
        self.assertEqual(answer["members"], sorted(self.members))
        self.assertEqual(load(self.marker)["approval"], self.approval)
        saved = inventory(self.base)
        self.assertFalse(self.finish()["published"])
        self.assertEqual(self.finish(True)["history"], answer["history"])
        self.assertEqual(saved, inventory(self.base))
        self.assertEqual(self.site.calls, [True, False])
        with approved(self.root, self.approval) as src:
            self.assertEqual(src.history["members"], self.members)
            self.assertFalse(src.history["items"])

    def test_interruption_after_sealing(self):
        with patch("cluster_arc_team.closure.put", side_effect=OSError):
            with self.assertRaises(OSError):
                self.finish()
        self.assertFalse(self.marker.exists())
        previous = inventory(self.base)
        self.assertFalse(self.finish(True)["ready"])
        self.assertTrue(self.finish()["published"])
        self.assertEqual(inventory(self.base), previous)
        self.assertEqual(self.site.calls, [False])

    def test_publish_while_holding_every_member_lock(self):
        def publish(path, data, **kwargs):
            with closing(Inquiries(self.base / "state", data["inquiry"], readonly=True)) as db:
                for role in self.members:
                    for key in ("owner", "submit"):
                        with self.assertRaises(Pending), db.lock(key, role=role):
                            self.fail("overlapping writer")
            put(path, data, **kwargs)

        with patch("cluster_arc_team.closure.put", publish):
            self.assertTrue(self.finish()["published"])
        with exclusive(self.base / "state/submit-writer"):
            self.assertTrue(self.marker.is_file())

    def test_refuse_conflict_and_unsealed_ledger(self):
        state = self.base / "state"
        state.mkdir()
        with self.assertRaises(Hold):
            self.finish()
        state.rmdir()
        put(self.marker, dict(approval=self.approval))
        with self.assertRaises(Hold):
            self.finish()
        self.assertFalse(self.site.calls)

    def test_existing_marker_never_replaced(self):
        self.finish()
        put(self.marker, dict(approval=digest("unrelated")), change=True)
        with self.assertRaises(Hold):
            self.finish()
        self.assertEqual(load(self.marker), dict(approval=digest("unrelated")))
        self.assertEqual(self.site.calls, [False])

    def test_wrong_identity_or_history_never_publishes(self):
        real = self.site.inspect_source

        def wrong(src, roles):
            marks, data = real(src, roles)
            marks["writer"]["session"] = digest("another")
            return marks, data

        with patch.object(self.site, "inspect_source", wrong), self.assertRaises(Hold):
            self.finish()
        with patch.object(self.site, "history", b"changed"), self.assertRaises(Hold):
            self.finish()
        self.assertFalse(self.marker.exists())

    def test_moving_work_and_wrong_approval(self):
        with self.assertRaises(Hold):
            finish_inquiry(self.root, digest("other"), self.site, check=False)
        put(self.root / "work/new", b"changed")
        with self.assertRaises(Hold):
            self.finish()
        self.assertFalse(self.site.calls)

    def test_busy_owners(self):
        for path in ("driver.lock", "operation.lock"):
            with exclusive(self.root / "run" / path), self.assertRaises(Pending):
                self.finish()
        self.assertFalse(self.site.calls)
        self.finish()
        for path in ("owner-lead", "submit-writer"):
            with exclusive(self.base / "state" / path), self.assertRaises(Pending):
                self.finish(True)
        self.assertEqual(self.site.calls, [False])

    def test_command_routes_only_to_passive_operation(self):
        script = self.root / "fixture.py"
        put(script, b"from test_closure import Passive\n"
                    b"check_closure = Passive().check_closure\n"
                    b"prepare_channel = Passive().prepare_channel\n")
        args = parse(["finish-inquiry", str(self.root), "--approval", self.approval,
                      "--site", str(script), "--check"])
        self.assertTrue(run(args)["eligible"])
        self.assertFalse(self.marker.exists())
