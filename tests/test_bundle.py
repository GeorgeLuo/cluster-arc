import io
import tarfile
import unittest

from cluster_arc import Hold
from cluster_arc.bundle import add_return, manifest_lines, pack, unpack
from cluster_arc.records import canonical, sha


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
        for limit in (8, -1, "8"):
            self.assertRaises(Hold, unpack, blob, limit=limit)
        self.assertRaises(Hold, pack, {7: b"number"})
        wrong = canonical({"text/a": sha(b"alpha"), "b": sha(b"other")})
        self.assertRaises(Hold, add_return, {}, blob, wrong, bundle_digest=sha(blob),
                          inventory_digest=sha(wrong))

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


if __name__ == "__main__":
    unittest.main()
