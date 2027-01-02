"""A named export is the same snapshot, never a new authority or launch."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import shutil
import subprocess
import sys
import tarfile

from cluster_arc import Hold, catalog
from cluster_arc.records import put, sha
from support import DESK, TEAM, JobTest
from test_export import ROOT, progress, row


class Catalog(JobTest):
    def call(self, *args, ok=True):
        result = subprocess.run([sys.executable, "-B", "-m", "cluster_arc", *args],
                                cwd=ROOT, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        if not ok:
            self.assertFalse(result.stdout)
        return result.stdout

    def test_named_desk_and_team_with_same_projection(self):
        desk = self.job(DESK, name="one")
        progress(desk, row("a", "Café 🌳"))
        self.assertEqual(self.call("list", self.base), b"")
        for _ in range(2):
            self.call("register", desk.root, "Blue_1")
        team = self.job(TEAM, name="two")
        team.run()
        catalog.register(team.root, "Green")
        self.assertEqual(self.call("list", self.base), b"Blue_1\nGreen\n")
        for job, name in ((team, "Green"), (desk, "Blue_1")):
            for command in ("export", "messages"):
                args = ("--plain",) if command == "messages" else ()
                data = self.call(command, job.root, *args)
                self.assertTrue(data)
                self.assertEqual(self.call(command, name, "--catalog", self.base, *args), data)
            self.call("export", name.lower(), "--catalog", self.base, ok=False)
        self.call("export", str(team.root), "--catalog", self.base, ok=False)

    def test_create_names_it_without_running(self):
        p = self.base / "plan"
        put(p, DESK)
        self.call("create", self.base / "blue", "--plan", p, "--adapter", "demo", "--name", "First")
        self.assertEqual(self.call("list", self.base), b"First\n")
        self.assertEqual(self.call("export", "First", "--catalog", self.base), b"")

    def test_split_and_check_match_even_for_empty_windows(self):
        job = self.job(DESK)
        progress(job, row("a", "Look 🍀" * 120))
        catalog.register(job.root, "Blue")
        for interval in ((), ("--end", "2025-02-01T12:00:00Z")):
            command = ("export", "Blue", "--catalog", self.base, *interval)
            whole = self.call(*command)
            args = (*command, "--part-size", "8")
            check = json.loads(self.call(*args, "--check"))
            wire = self.call(*args)
            self.assertEqual((check["wire_sha256"], check["sha256"]), (sha(wire), sha(whole)))
            with tarfile.open(fileobj=io.BytesIO(wire)) as parts:
                self.assertEqual(len(parts.getnames()), check["parts"])
                self.assertEqual(parts.getnames(), sorted(parts.getnames()))
                pieces = []
                for item in parts:
                    self.assertTrue(item.isfile() and item.size <= 8 and item.mode == 0o600)
                    pieces.append(parts.extractfile(item).read().decode())
                self.assertEqual("".join(pieces).encode(), whole)
        self.call(*command, "--check", "--output", self.base / "out", ok=False)
        self.call(*command, "--part-size", "65MiB", ok=False)

    def test_conflicts_stale_records_and_repair(self):
        a = self.job(DESK, name="one")
        b = self.job(DESK, name="two")
        catalog.register(a.root, "Blue")
        with self.assertRaises(Hold):
            catalog.register(b.root, "blue")
        with self.assertRaises(Hold):
            catalog.register(a.root, "new")
        for name in ("", ".", "../bad", "/bad", "two/teams", "a\nb", "b" * 65):
            with self.assertRaises(Hold):
                catalog.register(b.root, name)
        entry, guard = catalog.resolve(self.base, "Blue")
        put(b.root / "registration.json", dict(name="Blue", opening=entry.opening))
        self.assertEqual(catalog.discover(self.base), {"Blue": entry})
        (b.root / "registration.json").unlink()
        catalog.record(b.root, "Blue")
        self.assertEqual(catalog.discover(self.base), {})
        with self.assertRaises(Hold):
            guard()
        (b.root / "registration.json").unlink()
        catalog.register(b.root, "Red")
        guard()
        shutil.copytree(a.root, self.base / "clone")
        self.assertEqual(list(catalog.discover(self.base)), ["Red"])

    def test_parallel_registration_and_unsafe_links(self):
        a, b = self.job(DESK, name="one"), self.job(DESK, name="two")
        def attempt(job):
            try:
                catalog.register(job.root, "one")
                return job
            except Hold:
                return None
        with ThreadPoolExecutor(2) as pool:
            winners = [v for v in pool.map(attempt, [a, b]) if v]
        self.assertEqual(len(winners), 1)
        path = winners[0].root / "registration.json"
        path.chmod(0o644)
        self.assertEqual(catalog.discover(self.base), {})
        path.rename(path.with_suffix(".old"))
        path.symlink_to(path.with_suffix(".old"))
        self.assertEqual(catalog.discover(self.base), {})
