"""Exercise export on synthetic jobs, including the real command's byte stream."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

from cluster_arc import Running, cli, export, views
from cluster_arc.records import scan
from support import DESK, TEAM, JobTest, done, plan

ROOT = Path(__file__).resolve().parents[1]


def row(uid, text, **fields):
    return dict(id=uid, text=text, stream="draft", role="author", phase="progress", turn=2,
                time="2025-02-01T12:00:00Z") | fields


def progress(job, *rows, tail=b""):
    with (job.root / "messages" / "author.jsonl").open("ab") as out:
        for record in rows:
            out.write(json.dumps(record, ensure_ascii=False).encode() + b"\n")
        out.write(tail)


class Export(JobTest):
    def command(self, job, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                status = cli.main(["export", str(job.root), *map(str, args)])
            except SystemExit as exc:
                status = exc.code
        self.error = err.getvalue()
        self.assertEqual(status, code, self.error)
        if code:
            self.assertTrue(self.error)
            self.assertEqual(out.getvalue(), "")
        return out.getvalue()

    def test_finished_team_visible_routes_and_provenance(self):
        job = self.job(TEAM, goal=b"Private goal.")
        job.note("lead", b"Private direction.")
        job.run()
        before = scan(job.root)
        text = self.command(job)
        self.assertEqual(self.error, "")
        sequence = ["job/arbiter  -> lead  dispatch", "job/lead  -> writer  assignment",
                    "job/writer  -> lead  reply", "job/lead  -> arbiter  candidate", "job/arbiter  FINAL"]
        offsets = [text.index(fragment) for fragment in sequence]
        self.assertEqual(offsets, sorted(offsets))
        self.assertIn("segment round-1  turn 1", text)
        self.assertEqual(text.count("Work on writer."), 1)
        for private in ("ARC TASK", "## Goal", "Private", str(job.root), "\x1b"):
            self.assertNotIn(private, text)
        self.assertEqual(scan(job.root), before)
        self.assertTrue(views.verify(job)["verified"])

    def test_busy_desk_never_drives_or_imports_the_adapter(self):
        job = self.job(DESK, {"reviewer": done(text="Reviewed.")})
        job.ask("reviewer", b"Private question.", key="read")
        observations, run = [], self.agents.run

        def inspect(turn, say):
            say("Working.")
            (turn.folder / "private.log").write_text("Hidden thought.")
            before = scan(job.root)
            result = subprocess.run([sys.executable, "-BS", "-W", "error", "-m", "cluster_arc",
                                     "export", str(job.root)], cwd=ROOT, capture_output=True, check=True)
            observations.append((before == scan(job.root), result))
            return run(turn, say)

        self.agents.run = inspect
        job.run()
        (unchanged, result), = observations
        self.assertTrue(unchanged)
        self.assertEqual(result.stderr, b"")
        self.assertIn(b"Working.", result.stdout)
        self.assertNotIn(b"Reviewed.", result.stdout)
        final = self.command(job)
        self.assertIn("Reviewed.", final)
        self.assertNotIn("Private", final)
        self.assertNotIn("Hidden", final)
        self.assertEqual(len(self.agents.calls), 1)

    def test_time_offsets_ties_conflicts_and_incomplete_progress(self):
        job = self.job(DESK)
        first = row("a", "First.", time="2025-02-01T12:59:59.999999999+01:00")
        progress(job, row("b", "Tie A.", step=2), row("c", "Tie B.", step=2),
                 row("d", "Tie zero.", step=0), first, first,
                 row("e", "Excluded.", time="2025-02-01T07:00:00.000000001-05:00"),
                 row("f", "Wrong."), row("f", "Other."), row("g", "Raw.", extra="no"),
                 tail=b'{"id":"incomplete"')
        start = "2025-02-01T04:59:59.999999999-07:00"
        end = "2025-02-01T12:00:00.000000001Z"
        text = self.command(job, "--start", start, "--end", end)
        self.assertEqual(self.error, "coverage conflicting-identity=1 invalid-record=1 partial-line=1\n")
        self.assertIn("2025-02-01 11:59:59.999999999Z", text)
        self.assertEqual([s.strip() for s in text.splitlines() if s.startswith("    ")],
                         ["First.", "Tie zero.", "Tie A.", "Tie B."])
        self.assertNotIn("First.", self.command(job, "--start", "2025-02-01T12:00:00Z"))
        self.assertNotIn("Tie", self.command(job, "--end", "2025-02-01T12:00:00Z"))

    def test_no_terminal_styling_and_only_sanitized_text(self):
        job = self.job(DESK)
        progress(job, row("a", "token=example-secret"), row("b", "\x1b[31mHidden"),
                 row("c", "\n**raw**\r\n\ndef f():\n\treturn 2  \n  \n\n"))
        (job.root / "raw.jsonl").write_text("Other data.")
        text = self.command(job)
        for secret in ("example-secret", "\x1b", "Hidden", "Other data.", "\r"):
            self.assertNotIn(secret, text)
        self.assertIn("[possible credential withheld]", text)
        self.assertIn("[terminal control content withheld]", text)
        self.assertTrue(text.endswith("\n\n\n    **raw**\n\n    def f():\n    \treturn 2  \n      \n\n\n"))

    def test_lead_note_withdrawn_after_window_and_operator_input_stay_out(self):
        job = self.job(TEAM, {"writer": Running(),
                              ("lead", 2): done("wait", "Update.", told={"writer": "Recall this."})},
                       evidence={"writer": Running()})
        self.leave(job)
        job.steer("lead", b"Private request.", key="action")
        self.leave(job)
        self.assertEqual(self.command(job).count("Recall this."), 1)
        key, = [k for k, n in job.state()["notes"].items() if n["by"] == "lead"]
        with mock.patch("cluster_arc.journal.now", return_value="2099-02-01T00:00:00Z"):
            job.clear(key, "Private reason.")
        text = self.command(job, "--end", "2098-02-01T00:00:00Z")
        self.assertIn("Update.", text)
        self.assertIn("Work on writer.", text)
        for secret in ("Private", "Recall this.", "ARC NOTE"):
            self.assertNotIn(secret, text)

    def test_dropped_task_and_withdrawn_unread_result(self):
        job = self.job(TEAM, name="first")
        job.run(once=True)
        job.run(once=True)
        self.assertIn("Work on writer.", self.command(job))
        job.drop("writer", "Called off.")
        self.assertNotIn("Work on writer.", self.command(job))
        job = self.job(TEAM, {("writer", 1, 1): done(text="Incorrect.")})
        for _ in range(3):
            job.run(once=True)
        job.pause()
        self.assertIn("Incorrect.", self.command(job))
        job.retry("writer", confirmed="The tool never ran.")
        job.resume()
        job.run()
        text = self.command(job)
        self.assertIn("From writer.", text)
        self.assertNotIn("Incorrect.", text)
        self.assertEqual(text.count("Work on writer."), 1)

    def test_explicit_desk_router_only(self):
        job = self.job(plan(DESK, members__author=DESK["members"]["reviewer"]))
        job.ask("author", b"Private owner question.")

        def send(turn):
            job.ask("reviewer", b"Check the outline.", key="check")
            return done(text="Ready.")(turn)

        self.agents.table["author"] = send
        job.run()
        self.assertNotIn("Check the outline.", self.command(job))
        options = cli.parser().parse_args(["export", str(job.root)])
        with redirect_stdout(io.StringIO()) as output:
            export.write(job.root, options, ask_sender=lambda s, r, key: "author" if key == "check" else None)
        self.assertIn("author  -> reviewer  assignment", output.getvalue())
        self.assertIn("reviewer  -> author  reply", output.getvalue())
        self.assertEqual(output.getvalue().count("Check the outline."), 1)
        self.assertNotIn("Private", output.getvalue())

    def test_bytes_on_stdout_single_file_and_many_utf8_parts(self):
        job = self.job(DESK)
        progress(job, row("a", "Aà界🍎" * 48), row("b", "Next."))
        # A remote shell may have an ASCII locale and no terminal.
        result = subprocess.run([sys.executable, "-BS", "-W", "error", "-m", "cluster_arc",
                                 "export", str(job.root)], cwd=ROOT, check=True, capture_output=True,
                                env=dict(os.environ, PYTHONIOENCODING="ascii", TERM="xterm"))
        self.assertEqual(result.stderr, b"")
        stream = result.stdout
        self.assertIn(("Aà界🍎" * 48).encode(), stream)
        self.assertEqual(stream, self.command(job).encode())
        path = self.base / "session.txt"
        self.assertEqual(self.command(job, "-o", path), "")
        self.assertEqual(path.read_bytes(), stream)
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        for size in (4, 35, 128, len(stream), len(stream) + 1):
            parts = self.base / str(size)
            self.assertEqual(self.command(job, "--part-size", size, "--output", parts), "")
            files = sorted(parts.iterdir())
            self.assertEqual(files[0].name, "pt-001.txt" if size == 4 else "pt-01.txt")
            if size >= len(stream):
                self.assertEqual(len(files), 1)
            self.assertEqual(parts.stat().st_mode & 0o077, 0)
            for file in files:
                self.assertTrue(0 < file.stat().st_size <= size)
                self.assertEqual(file.stat().st_mode & 0o077, 0)
                file.read_bytes().decode("utf-8")
            self.assertEqual(b"".join(f.read_bytes() for f in files), stream)

    def test_empty_window_in_each_mode(self):
        job = self.job(DESK)
        progress(job, row("a", "At the boundary."))
        limits = ("--start", "2025-02-01T12:00:00Z", "--end", "2025-02-01T12:00:00+00:00")
        self.assertEqual(self.command(job, *limits), "")
        path, parts = self.base / "empty.txt", self.base / "parts"
        self.command(job, *limits, "-o", path)
        self.command(job, *limits, "-o", parts, "--part-size", "2MiB")
        self.assertEqual(path.read_bytes(), b"")
        self.assertEqual([f.name for f in parts.iterdir()], ["pt-01.txt"])
        self.assertEqual((parts / "pt-01.txt").read_bytes(), b"")

    def test_bad_bounds_sizes_and_missing_output(self):
        job = self.job(DESK)
        for value, size in (("4B", 4), ("2KB", 2000), ("2KiB", 2048), ("1MiB", 1048576),
                            ("1GB", 10**9), ("1GiB", 2**30)):
            self.assertEqual(export._size(value), size)
        path = self.base / "unused"
        for value in ("0", "-1", "3B", "4KBs", "1.5MiB", "1e4"):
            self.command(job, "--part-size", value, "-o", path, code=2)
        self.command(job, "--part-size", "100", code=2)
        for value in ("2025-02-01T12:00:00", "2025-02-29T12:00:00Z", "0001-01-01T00:00:00+01:00"):
            self.command(job, "--start", value, "-o", path, code=2)
        self.command(job, "--start", "2025-02-01T12:00:00Z", "--end", "2025-01-01T12:00:00Z",
                     "-o", path, code=2)
        self.assertFalse(path.exists())

    def test_exclusive_destinations_and_outside_work(self):
        work = self.base / "project"
        work.mkdir()
        job = self.job(DESK, work=work)
        existing, folder = self.base / "session", self.base / "parts"
        existing.write_bytes(b"keep")
        folder.mkdir()
        (folder / "pt-02.txt").write_bytes(b"older")
        alias, dangling = self.base / "alias", self.base / "broken"
        alias.symlink_to(job.root / "messages")
        dangling.symlink_to(self.base / "missing")
        for path in (existing, folder, alias / "new", work / "private", dangling):
            self.command(job, "-o", path, code=2)
            self.command(job, "-o", path, "--part-size", "10MB", code=2)
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertEqual((folder / "pt-02.txt").read_bytes(), b"older")
        self.assertFalse((folder / "pt-01.txt").exists())
        self.assertFalse((alias / "new").exists())
        self.assertFalse((work / "private").exists())
        self.assertFalse((self.base / "missing").exists())

    def test_publication_collision_never_replaces_a_racing_file(self):
        job = self.job(DESK)
        progress(job, row("a", "Long enough for several parts."))
        target = self.base / "new"
        link = os.link

        def racing(src, dest):
            if dest.name == "pt-02.txt":
                dest.write_bytes(b"other")
            return link(src, dest)

        with mock.patch("cluster_arc.export.os.link", racing):
            self.command(job, "-o", target, "--part-size", "12", code=2)
        self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()}, {"pt-02.txt": b"other"})

    def test_bad_source_never_falls_back_to_other_files_or_creates_output(self):
        job = self.job(TEAM)
        job.run()
        progress(job, row("a", "Visible."))
        target = self.base / "export.txt"
        report = job.root / "objects" / self.events(job, "settle")[-1]["data"]["report"]
        report.unlink()
        self.command(job, "-o", target, code=2)
        self.assertFalse(target.exists())
        empty = self.job(DESK, name="empty")
        empty.path.unlink()
        (empty.root / "raw.jsonl").write_text(json.dumps(row("a", "Untrusted.")) + "\n")
        self.command(empty, "-o", target, code=2)
        self.assertFalse(target.exists())
