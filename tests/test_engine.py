from contextlib import closing
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc import Hold, Ledger, Pending, Workflow, action_id, advance
from cluster_arc.bundle import add_return, manifest_lines, pack, unpack
from cluster_arc.records import canonical, decode, directory, exclusive, load, put, sha


class Engine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        edges = {("empty", "adopt"): "collect", ("collect", "received"): "finished"}
        self.flow = Workflow(edges)
        self.path = self.root / "journal"
        self.db = self.enterContext(closing(Ledger(self.path, self.flow)))
        self.db.record("adopt", {"rev": "one"}, "r1")
        self.state = self.db.record("resume", {}, "r1")

    def test_pending_key_and_assignment_survive_software_change(self):
        def send(state):
            self.assertEqual(state, self.db.replay())
            raise Pending("checking")

        with self.assertRaises(Pending):
            advance(self.db, "r1", {"collect": send}, bind=lambda s: {"choice": "initial"})
        intent = self.db.replay()["intent"]
        self.assertEqual(action_id(self.state), intent["id"])
        self.db.record("pause", {}, "r1")
        self.assertFalse(advance(self.db, "r2", {"collect": self.fail})[1])
        self.db.record("resume", {}, "r2")

        def reconcile(state):
            self.assertEqual(state["intent"], intent)
            self.assertEqual(intent["assignment"], {"choice": "initial"})
            return "received", {"ok": True}

        final, changed = advance(self.db, "r2", {"collect": reconcile}, bind=self.fail)
        self.assertTrue(changed)
        self.assertEqual(final["phase"], "finished")
        self.assertFalse(advance(self.db, "r2", {})[1])

    def test_invalid_outcomes_and_unreconciled_retry_do_not_advance(self):
        for event in ("pause", "resume", "intent", "retry", "adopt", "unknown"):
            with self.subTest(event=event), self.assertRaises(Hold):
                advance(self.db, "r", {"collect": lambda s: (event, {})})
        state = self.db.replay()
        self.assertEqual(state["seq"], 3)
        with self.assertRaises(Hold):
            self.db.record("retry", {"id": state["intent"]["id"]}, "r")
        self.assertEqual(state, self.db.replay())

    def test_stale_writer_and_corruption_fail_closed(self):
        previous = self.state["receipt"]
        self.db.record("pause", {}, "r")
        with self.assertRaises(Hold):
            self.db.record("resume", {}, "r", expected=previous)
        self.db.db.execute("delete from events where seq=2")
        with self.assertRaises(Hold):
            self.db.replay()

    def test_durable_records_reject_collisions_and_symlinks(self):
        dest = self.root / "record"
        put(dest, {"n": 2})
        put(dest, {"n": 2})
        with self.assertRaises(Hold):
            put(dest, {"n": 3})
        self.assertEqual(load(dest), {"n": 2})
        link = self.root / "redirect"
        link.symlink_to(dest)
        for operation in (lambda: load(link), lambda: put(link, b"rewrite", change=True),
                          lambda: directory(link)):
            with self.assertRaises(Hold):
                operation()
        with self.assertRaises(Hold), exclusive(link):
            self.fail()
        self.assertEqual(load(dest), {"n": 2})
        for raw in (b'{"x":1, "x":2}', b'{"x":NaN}', b'{"x":1e999}'):
            with self.assertRaises(Hold):
                decode(raw)


class Publication(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp).resolve() / "entry"

    def test_existing_claim_holds_even_for_the_identical_request(self):
        put(self.path, {"n": 1}, create_only=True)
        first = self.path.stat()
        for value in ({"n": 1}, {"n": 2}, b'{"n":1}\n'):
            with self.assertRaises(Hold):
                put(self.path, value, create_only=True)
            self.assertEqual(self.path.stat().st_ino, first.st_ino)
            self.assertEqual(load(self.path), {"n": 1})
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_repeat_and_replace_still_available_for_ordinary_publication(self):
        put(self.path, b"first")
        put(self.path, b"first")
        with self.assertRaises(Hold):
            put(self.path, b"first", create_only=True)
        put(self.path, b"second", change=True)
        self.assertEqual(self.path.read_bytes(), b"second")

    def test_conflicting_or_ambiguous_options_create_nothing(self):
        for options in (dict(create_only=True, change=True), dict(create_only=1),
                        dict(create_only=None), dict(create_only="false")):
            with self.assertRaises(Hold):
                put(self.path, b"nothing", **options)
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_atomic_collision_does_not_grant_a_second_claim(self):
        # Interleave at publication so a separate existence check cannot decide.
        from os import link

        def publish_first(source, target):
            with patch("cluster_arc.records.os.link", link):
                put(target, b"same", create_only=True)
            link(source, target)

        with patch("cluster_arc.records.os.link", publish_first), self.assertRaises(Hold):
            put(self.path, b"same", create_only=True)
        self.assertEqual(self.path.read_bytes(), b"same")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_interrupted_sync_leaves_a_claim_to_reconcile(self):
        with patch("cluster_arc.records.syncdir", side_effect=OSError), self.assertRaises(OSError):
            put(self.path, b"pending", create_only=True)
        with self.assertRaises(Hold):
            put(self.path, b"pending", create_only=True)
        self.assertEqual(self.path.read_bytes(), b"pending")

    def test_existing_claim_is_never_read_or_followed(self):
        self.path.symlink_to(self.path.with_name("absent"))
        with self.assertRaises(Hold):
            put(self.path, b"value", create_only=True)
        self.assertTrue(self.path.is_symlink())
        self.path.unlink()
        self.path.mkdir()
        with patch("cluster_arc.records.hashfile", side_effect=AssertionError), self.assertRaises(Hold):
            put(self.path, b"value", create_only=True)
        self.assertTrue(self.path.is_dir())


class Bundles(unittest.TestCase):
    def test_byte_stability_and_sealed_merge(self):
        part = {"text/a": b"alpha", "b": b"beta"}
        blob = pack(part)
        self.assertEqual(blob, pack(dict(reversed(list(part.items())))))
        self.assertEqual(part, unpack(blob))
        inventory = canonical({k: sha(v) for k, v in part.items()})
        pins = dict(bundle_digest=sha(blob), inventory_digest=sha(inventory))
        target = {}
        with self.assertRaises(Hold):
            add_return(target, blob, inventory + b" ", **pins)
        self.assertEqual(target, {})
        add_return(target, blob, inventory, **pins)
        with self.assertRaises(Hold):
            add_return(target, blob, inventory, **pins)
        self.assertEqual(target, part)
        with self.assertRaises(Hold):
            unpack(blob, limit=8)

    def test_unsafe_members_never_extracted(self):
        for member in ("/absolute", "./../escape", "a//b", r"a\b", None, "repeated"):
            with self.subTest(member=member):
                buffer = io.BytesIO()
                with tarfile.open(mode="w:gz", fileobj=buffer) as arc:
                    info = tarfile.TarInfo(member or "link")
                    if member is None:
                        info.type = tarfile.SYMTYPE
                        info.linkname = "../other"
                    arc.addfile(info)
                    if member == "repeated":
                        arc.addfile(info)
                with self.assertRaises(Hold):
                    unpack(buffer.getvalue())
        with self.assertRaises(Hold):
            unpack(b"broken")

    def test_manifest_accepts_canonical_names_only_once(self):
        label = sha(b"file")
        row = f"{label}  ./artifact\n".encode()
        self.assertEqual(manifest_lines(row), {"artifact": label})
        for data in (row * 2, b"bad", row.replace(b"./", b"../"), b"\xff"):
            with self.assertRaises(Hold):
                manifest_lines(data)
