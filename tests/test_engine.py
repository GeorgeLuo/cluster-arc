from contextlib import closing
import io
from pathlib import Path
import tarfile
import tempfile
import unittest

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
