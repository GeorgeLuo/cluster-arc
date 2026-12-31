"""The tui in a real pseudo-terminal, with jobs of the built-in agents and of small programs."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from cluster_arc import Job, views
from support import DESK, FLOW, TEAM, plan
from terminal import PACKAGE, Session

UP, DOWN, ESC, ENTER, SEND = "\x1b[A", "\x1b[B", "\x1b", "\r", "\x04"
# A program that works until a file appears. It can be told to ignore an interrupt.
AGENT = """
import json, os, signal, sys, time
turn = json.load(sys.stdin)
if turn["role"] == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(json.dumps({"say": "Working as " + turn["role"]}), flush=True)
while not os.path.exists("go"):
    time.sleep(0.02)
print(json.dumps({"id": turn["id"], "session": "s1", "profile": turn["profile"],
                  "text": f"ARC {turn['choices'][0].upper()} {turn['code']}\\nAll done."}))
"""
# It cannot say what became of a turn, and makes some noise about it.
NOISY = """
import subprocess
from cluster_arc import adapters

class Adapter(adapters.Adapter):
    def run(self, turn, say):
        raise OSError("lost")

    def inspect(self, turn):
        print("loud words")
        subprocess.run(["sh", "-c", "echo and $(cat | wc -c) keys"])
"""


class Terminal(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.jobs = self.base / "jobs"
        self.jobs.mkdir()

    def job(self, name, sample=TEAM, adapter="demo"):
        return Job.create(self.jobs / name, sample, adapter=adapter, goal=b"Goal." if sample is TEAM else None)

    def working(self, name, role="author"):
        """A flow with one step, which a program carries out."""
        (self.base / "agent.py").write_text(AGENT)
        profile = {"command": [sys.executable, str(self.base / "agent.py")], "model": "example"}
        return self.job(name, plan(FLOW, start="only", roles={role: {"profile": profile}}, steps={
            "only": {"role": role, "task": "Do it.", "next": {"ok": "done"}}}), "command")

    def tui(self, path=None, **options):
        return self.enterContext(Session("-m", "cluster_arc", "tui", str(path or self.jobs), **options))

    def state(self, job, state, seconds=30):
        end = time.monotonic() + seconds
        while (view := views.status(job))["state"] != state or view["driver"]:
            self.assertLess(time.monotonic(), end, view)
            time.sleep(0.02)
        return view

    def leave(self, window, code=0):
        window.until(f"exit {code}")
        self.assertTrue(window.restored())
        self.assertNotIn("Traceback", "\n".join(window.display.text()))

    def test_run_a_job_from_beginning_to_end(self):
        job = self.job("poem")
        window = self.tui(job.root)
        window.until("Waits for a driver. Use start or run")
        self.assertTrue(window.display.full)
        self.assertNotIn(25, window.display.modes, "there is no cursor without an editor")
        window.type(ENTER)
        window.until("drive the job in the background")
        window.type("g")
        window.until("Start poem?")
        window.until("n  no")
        self.assertEqual(views.status(job)["seq"], 1)
        self.assertEqual(window.display.styled("n  no"), {"7"})
        window.type("y")
        window.until("The goal is met.")
        window.until("finished   round 2")
        self.state(job, "finished")
        window.until(lambda rows: window.display.bells == 1)
        window.type(DOWN, DOWN, DOWN)
        rows = window.until("example-builder")
        self.assertTrue(any("Wrote lines 3 and 4 of poem.txt." in row for row in rows))
        self.assertFalse(any("arbiter -> " in row for row in rows))
        window.type("q")
        self.leave(window)

    def test_write_a_note_through_a_resize_a_stop_and_a_paste(self):
        job = self.job("poem")
        window = self.tui(size=(80, 24))
        window.until("1 job ")
        window.until("Waits for a driver")
        window.type(ENTER)
        window.until("example-planner")
        window.type(DOWN, DOWN, ENTER)
        window.until("it reads this with its next turn")
        window.type("n")
        window.until("Note to lead")
        for part in ("Use sh", "ort é漢", "字 words."):      # The parts of a character may come apart.
            for byte in part.encode():
                window.type(bytes([byte]))
        window.until("> Use short é漢字 words.")
        display = window.display
        window.until(lambda rows: (display.row, display.column) == (22, 3 + 22) and 25 in display.modes)
        window.resize(120, 40)
        window.until(lambda rows: rows[38].startswith(" > Use") and rows[39].startswith("Ctrl-D send"))
        window.type("\x1a")
        window.until("stopped")
        self.assertTrue(window.restored(), "the shell has its terminal back")
        self.assertFalse(window.display.full)
        window.type("\n")
        window.until("> Use short é漢字 words.")
        window.type("\x1b[200~\rq y\r\x1b[201~", "\x1b[D", "!")
        window.until("> q y!")
        window.type(SEND)
        window.until("Recorded the note to lead.")
        self.assertEqual(views.notes(job)[0]["text"], "Use short é漢字 words.\nq y!\n")
        window.type(ESC)
        window.until("1 job ")
        window.type("q")
        self.leave(window)

    def test_interrupt_force_and_retry_real_programs(self):
        for name, role, keys, said in (
                ("one", "author", ("i", "y"), "Told author to stop."),
                ("two", "stubborn", ("i", "y", ENTER, "f", "y"), "Told stubborn to stop, by force.")):
            job = self.working(name, role)
            window = self.tui(job.root)
            window.until("Waits for a driver")
            window.type(ENTER)
            window.until("drive the job")
            window.type("g")
            window.until("Start ")
            window.type("y")
            window.until(f"Working as {role}")
            window.until(f"* {role}")
            window.type(DOWN, ENTER)
            for key in keys:
                window.until({"i": "stop it", "f": "--force", ENTER: "Told"}.get(key, "n  no"))
                window.type(key)
            window.until(said)
            window.until("Use settle, retry or drop")
            if name == "one":
                window.until(lambda rows: window.display.bells == 1)
            self.assertEqual(self.state(job, "held")["active"][role]["status"], "held")
        window.type(ENTER)
        window.until("send its request again")
        window.type("r")
        window.until("Nothing proves that the attempt had no effect.")
        (job.root / "work" / "go").touch()
        window.type("I stopped it myself", ENTER)
        window.until("All done.")
        self.state(job, "finished")

    def test_a_job_goes_on_when_the_window_is_closed(self):
        job = self.working("long")
        window = self.tui(job.root)
        window.until("Waits for a driver")
        window.type(ENTER)
        window.until("drive the job")
        window.type("g")
        window.until("Start long?")
        window.type("y")
        window.until("Working as author")
        window.hang_up()
        end = time.monotonic() + 20
        while Path(f"/proc/{window.program}/stat").exists() and (
                Path(f"/proc/{window.program}/stat").read_text().split()[2] != "Z"):
            self.assertLess(time.monotonic(), end, "the window is gone, but not its program")
            time.sleep(0.02)
        self.assertTrue(views.status(job)["driver"])
        (job.root / "work" / "go").touch()
        self.state(job, "finished")

    def test_a_signal_gives_the_terminal_back(self):
        self.job("poem")
        window = self.tui()
        window.until("Waits for a driver")
        os.kill(window.program, signal.SIGTERM)
        self.leave(window, 130)

    def test_what_an_adapter_prints_waits_and_it_gets_no_keys(self):
        """It runs in this process for some actions. Whatever it starts must leave the terminal alone."""
        adapter = self.base / "adapter.py"
        adapter.write_text(NOISY)
        adapter.chmod(0o600)
        job = self.job("held", FLOW, str(adapter))
        subprocess.run([sys.executable, "-BS", "-m", "cluster_arc", "run", str(job.root)], capture_output=True,
                       env=dict(os.environ, PYTHONPATH=PACKAGE), check=False)
        window = self.tui(job.root)
        window.until("Use settle, retry or drop")
        window.type(ENTER)
        window.until("accept what its evidence shows")
        window.type("s")
        rows = window.until("The evidence shows no usable result.")
        self.assertFalse(any("loud" in row or "keys" in row for row in rows))
        window.type("q")
        window.until("loud words")
        window.until("and 0 keys")
        self.leave(window)

    def test_no_color_leaves_only_what_carries_meaning(self):
        self.job("poem")
        for environ, colors in (({}, True), ({"NO_COLOR": "1"}, False)):
            window = self.tui(self.jobs / "poem", **environ)
            window.until("Waits for a driver")
            window.until("Nothing has been said yet")
            styles = {code for row in window.display.grid for _, style in row for code in style.split()}
            with self.subTest(environ=environ):
                self.assertTrue({"1", "2", "7"} <= styles)
                self.assertEqual(any(code[0] in "349" and len(code) == 2 for code in styles), colors)

    def test_output_from_an_adapter_is_filtered_when_leaving(self):
        adapter = self.base / "noisy.py"
        adapter.write_text(NOISY.replace("loud words", "token=example-for-display"))
        adapter.chmod(0o600)
        job = self.job("held", FLOW, str(adapter))
        job.run()
        window = self.tui(job.root)
        window.until("Use settle, retry or drop")
        window.type(ENTER, "s")
        window.until("The evidence shows no usable result.")
        window.type("q")
        rows = window.until("[possible credential withheld]")
        self.assertNotIn("example-for-display", "\n".join(rows))
        self.leave(window)

    def test_a_small_window_and_an_empty_directory(self):
        window = self.tui(size=(30, 8))
        window.until("The window is too small")
        window.resize(60, 12)
        window.until("There are no jobs here yet.")
        self.job("new", DESK)
        window.until("1 job ")
        window.type("q")
        self.leave(window)

    def test_without_a_terminal_or_a_directory_it_says_so(self):
        environment = dict(os.environ, PYTHONPATH=PACKAGE, PYTHONDONTWRITEBYTECODE="1", TERM="xterm")
        found = subprocess.run([sys.executable, "-S", "-m", "cluster_arc", "tui", str(self.jobs)], env=environment,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual((found.returncode, found.stdout), (2, ""))
        self.assertIn("The tui needs a terminal", json.loads(found.stderr)["hold"])
        for path, environ, reason in ((self.base / "missing", {}, "There is no directory"),
                                      (self.jobs, {"TERM": "dumb"}, "The tui needs a terminal")):
            window = self.tui(path, size=(160, 24), **environ)
            window.until(reason)
            self.leave(window, 2)


if __name__ == "__main__":
    unittest.main()
