"""Write-once files, locks, private paths and content-addressed trees."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from cluster_arc import records
from cluster_arc.checks import count, fields, label, name, pin, settings, text
from cluster_arc.records import (Hold, Objects, Pending, busy, decode, digest, directory, exclusive,
                                 load, private, put, scan)


class Files(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "entry"

    def test_strict_json(self):
        for raw in (b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":1e999}', b"\xff", b"{", b"[" * 100_000):
            with self.subTest(raw=raw[:12]), self.assertRaises(Hold):
                decode(raw)
        self.assertEqual(decode('{"b":1,"a":"é"}'), {"a": "é", "b": 1})

    def test_a_claim_is_granted_once_even_for_identical_bytes(self):
        put(self.path, {"n": 1}, create_only=True)
        inode = self.path.stat().st_ino
        for value in ({"n": 1}, {"n": 2}, b'{"n":1}\n'):
            self.assertRaises(Hold, put, self.path, value, create_only=True)
        self.assertEqual((self.path.stat().st_ino, load(self.path)), (inode, {"n": 1}))
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_ordinary_records_can_repeat_but_not_differ(self):
        put(self.path, b"first")
        put(self.path, b"first")
        self.assertRaises(Hold, put, self.path, b"second")
        put(self.path, b"second", change=True)
        self.assertEqual(self.path.read_bytes(), b"second")
        for options in (dict(create_only=True, change=True), dict(create_only=1)):
            self.assertRaises(Hold, put, self.root / "other", b"x", **options)

    def test_a_racing_claim_has_one_winner(self):
        link = os.link

        def publish_first(source, target):
            with patch("cluster_arc.records.os.link", link):
                put(target, b"same", create_only=True)
            link(source, target)

        with patch("cluster_arc.records.os.link", publish_first):
            self.assertRaises(Hold, put, self.path, b"same", create_only=True)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_an_interrupted_sync_still_leaves_the_claim(self):
        with patch("cluster_arc.records.syncdir", side_effect=OSError):
            self.assertRaises(OSError, put, self.path, b"pending", create_only=True)
        self.assertRaises(Hold, put, self.path, b"pending", create_only=True)

    def test_links_and_shared_files_are_refused(self):
        put(self.path, {"n": 2})
        link = self.root / "link"
        link.symlink_to(self.path)
        for operation in (lambda: load(link), lambda: put(link, b"x", change=True),
                          lambda: directory(link), lambda: private(link)):
            self.assertRaises(Hold, operation)
        with self.assertRaises(Hold), exclusive(link):
            self.fail("locked a link")
        os.link(self.path, self.root / "twin")
        self.assertRaises(Hold, private, self.path)
        self.assertRaises(Hold, private, self.root / "missing")
        real = directory(self.root / "real")
        (self.root / "alias").symlink_to(real)
        self.assertRaises(Hold, directory, self.root / "alias/inner")
        self.assertFalse((real / "inner").exists())
        self.assertRaises(Hold, scan, self.root / "alias")
        self.assertRaises(Hold, records.read, self.path, limit=3)
        (self.root / "open").mkdir(mode=0o755)
        (self.root / "open").chmod(0o755)
        self.assertRaises(Hold, private, self.root / "open", directory=True)

    def test_a_replaced_lock_protects_nobody(self):
        lock, real = self.root / "lock", records.fcntl.flock

        def replace(stream, how):
            real(stream, how)
            lock.unlink()
            lock.touch(mode=0o600)

        with patch("cluster_arc.records.fcntl.flock", replace):
            with self.assertRaisesRegex(Hold, "was replaced"), exclusive(lock):
                self.fail("locked a file that nobody else sees")

    def test_locks_report_their_holder_without_queueing(self):
        lock = self.root / "lock"
        self.assertFalse(busy(lock))
        self.assertFalse(lock.exists())
        with exclusive(lock):
            self.assertTrue(busy(lock))
            with self.assertRaises(Pending), exclusive(lock):
                self.fail("two holders")
        self.assertFalse(busy(lock))

    def test_a_look_does_not_take_the_lock_away(self):
        """Whoever asks for the status shares the lock for an instant, and is no holder."""
        lock, naps = self.root / "lock", []
        lock.touch(mode=0o600)
        with open(lock, "rb") as reader:
            fcntl.flock(reader, fcntl.LOCK_SH)

            def nap(seconds):
                naps.append(seconds)
                if len(naps) == 3:
                    fcntl.flock(reader, fcntl.LOCK_UN)

            with patch("cluster_arc.records.time.sleep", nap), exclusive(lock):
                self.assertTrue(busy(lock))
                fcntl.flock(reader, fcntl.LOCK_UN)
                with self.assertRaises(Pending), exclusive(lock):
                    self.fail("two holders")
            self.assertEqual(len(naps), 3, "a real holder is reported at once")
            # Even a look that never ends does not block anybody for good.
            fcntl.flock(reader, fcntl.LOCK_SH)
            naps.clear()
            with patch("cluster_arc.records.time.sleep", lambda seconds: naps.append(-1)):
                with self.assertRaises(Pending), exclusive(lock):
                    self.fail("the lock is shared")
            self.assertEqual(len(naps), 200)

    def test_only_one_of_many_gets_the_lock(self):
        lock, held, most, done = self.root / "lock", [0], [0], threading.Event()
        lock.touch(mode=0o600)

        def look():
            while not done.is_set():
                busy(lock)

        def take(_):
            with contextlib.suppress(Pending), exclusive(lock):
                held[0] += 1
                most[0] = max(most[0], held[0])
                time.sleep(0.001)
                held[0] -= 1
                return 1
            return 0

        with ThreadPoolExecutor(6) as pool:
            looks = [pool.submit(look) for _ in range(2)]
            taken = sum(pool.map(take, range(200)))
            done.set()
            for one in looks:
                one.result()
        self.assertEqual(most[0], 1)
        self.assertGreater(taken, 0)

    def test_validators(self):
        for check, good, bad in (
                (name, ["a", "writer_2", "x-y"], ["", "A", "../a", "a b", "1a", 1, "a" * 65]),
                (label, ["a", "Q1.b-c_d", "1"], ["", "-a", "a/b", None, "a" * 65]),
                (pin, [digest(1)], ["", "0" * 63, "G" * 64, None]),
                (count, [0, 5], [-1, True, 1.0, None, 2**63]),
                (settings, [{"model": "x"}], [{}, None, [], {"x": "y" * 20_000}])):
            for value in good:
                self.assertEqual(check(value), value)
            for value in bad:
                with self.subTest(check=check.__name__, value=str(value)[:20]):
                    self.assertRaises(Hold, check, value)
        self.assertRaises(Hold, text, "a\0b", 10)
        self.assertRaises(Hold, text, "éé", 3)
        self.assertRaises(Hold, fields, {"a": 1, "c": 2}, ("a",), ("b",))


class Trees(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.objects = Objects(directory(self.root / "objects"))
        self.work = directory(self.root / "work")
        (self.work / "src").mkdir()
        (self.work / "src/run.sh").write_text("#!/bin/sh\n")
        (self.work / "src/run.sh").chmod(0o755)
        (self.work / "notes").write_text("one")
        (self.work / "latest").symlink_to("notes")

    def test_a_tree_restores_with_links_and_executables(self):
        key = self.objects.tree(self.work)
        self.objects.restore(key, self.root / "copy")
        self.assertEqual(scan(self.root / "copy"), scan(self.work))
        self.assertTrue(os.access(self.root / "copy/src/run.sh", os.X_OK))
        self.assertEqual(self.objects.tree(self.root / "copy"), key)
        self.assertFalse((self.root / "copy/notes").samefile(self.work / "notes"))
        self.assertRaises(Hold, self.objects.restore, key, self.root / "copy")

    def test_links_are_recorded_and_never_followed(self):
        (self.work / "outside").symlink_to("/etc")
        self.assertEqual(scan(self.work)["outside"], {"link": "/etc"})
        self.assertFalse(any(entry.startswith("outside/") for entry in scan(self.work)))
        os.mkfifo(self.work / "pipe")
        self.assertRaises(Hold, scan, self.work)

    def test_ignored_names_anywhere_in_the_path(self):
        (self.work / ".git").mkdir()
        (self.work / ".git/index").write_text("volatile")
        before = self.objects.tree(self.work, [".git"])
        (self.work / ".git/index").write_text("changed")
        self.assertEqual(self.objects.tree(self.work, [".git"]), before)
        self.assertNotEqual(self.objects.tree(self.work, []), before)

    def test_a_moving_file_is_not_a_snapshot(self):
        real = records.copy

        def edit_during_copy(source, target, **options):
            source.write_text("changed meanwhile")
            return real(source, target, **options)

        with patch("cluster_arc.records.copy", edit_during_copy):
            self.assertRaises(Hold, self.objects.tree, self.work)
        key, scans = self.objects.tree(self.work), []

        def edit_between_scans(*args):
            found = scan(*args)
            scans.append(found)
            (self.work / "notes").write_text(f"edit {len(scans)}")
            return found

        with patch("cluster_arc.records.scan", edit_between_scans):
            self.assertRaises(Hold, self.objects.tree, self.work)
        write = Objects.write

        def edit_after_write(objects, entry, path, **options):
            write(objects, entry, path, **options)
            path.write_text("edited again")

        with patch.object(Objects, "write", edit_after_write):
            self.assertRaises(Hold, self.objects.reset, key, self.work, self.root / "kept")

    def test_reset_keeps_what_it_replaces(self):
        key = self.objects.tree(self.work)
        self.assertEqual(self.objects.reset(key, self.work, self.root / "kept"), [])
        self.assertFalse((self.root / "kept").exists())
        (self.work / "notes").write_text("two")
        (self.work / "src/run.sh").unlink()
        (self.work / "new/deep").mkdir(parents=True)
        (self.work / "new/deep/file").write_text("extra")
        changed = self.objects.reset(key, self.work, self.root / "kept")
        self.assertEqual(changed, ["new/deep/file", "notes", "src/run.sh"])
        self.assertEqual(self.objects.tree(self.work), key)
        self.assertFalse((self.work / "new").exists())
        self.assertEqual((self.root / "kept/notes").read_text(), "two")
        self.assertEqual((self.root / "kept/new/deep/file").read_text(), "extra")

    def test_reset_when_a_file_became_a_directory(self):
        key = self.objects.tree(self.work)
        for number, inside in enumerate((["inner"], [], ["__pycache__/x"], ["inner", "__pycache__/x"])):
            with self.subTest(inside=inside):
                (self.work / "notes").unlink()
                (self.work / "notes").mkdir()
                for name in inside:
                    (self.work / "notes" / name).parent.mkdir(exist_ok=True)
                    (self.work / "notes" / name).write_text("x")
                kept = self.root / f"kept{number}"
                self.objects.reset(key, self.work, kept)
                self.assertEqual((self.work / "notes").read_text(), "one")
                self.assertEqual(sum(path.is_file() for path in kept.rglob("*")), len(inside))

    def test_reset_leaves_ignored_and_empty_folders_alone(self):
        for folder in (".git/refs/tags", ".git/objects/info", "empty"):
            (self.work / folder).mkdir(parents=True)
        key = self.objects.tree(self.work, [".git"])
        (self.work / "notes").write_text("two")
        (self.work / "src/extra").write_text("x")
        self.objects.reset(key, self.work, self.root / "kept", [".git"])
        for folder in (".git/refs/tags", ".git/objects/info", "empty", "src"):
            self.assertTrue((self.work / folder).is_dir(), folder)
        self.assertEqual((self.work / "notes").read_text(), "one")

    def test_damaged_objects_are_noticed(self):
        key = self.objects.save("text")
        (self.objects.root / key).chmod(0o600)
        (self.objects.root / key).write_text("other")
        self.assertRaises(Hold, self.objects.read, key)


if __name__ == "__main__":
    unittest.main()
