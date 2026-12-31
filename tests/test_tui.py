"""The window of the tui, with scripted agents and without a terminal. test_terminal.py has a real one."""
import hashlib
import re
import shutil
import threading
import unittest
from unittest.mock import patch

from cluster_arc import Hold, Job, Limited, Pending, Running, Unsent, layout, tui, views
from cluster_arc.actions import offered
from cluster_arc.journal import Journal
from cluster_arc.panes import Editor, Entry, Menu, Paste, Scroll, clean
from cluster_arc.screen import Keys, clip, fit, monochrome
from support import DESK, FLOW, TEAM, JobTest, Script, done, plan

OPERATOR = plan(TEAM, roles__arbiter=None)
STYLE = re.compile(r"\x1b\[[0-9;]*m")


class Glass:
    """What the tui needs of a screen. It keeps the last rows."""

    def __init__(self, columns=100, rows=30):
        self.window, self.rows, self.cursor, self.bells = (columns, rows), [], None, 0
        self.ready = threading.Event()

    def size(self):
        return self.window

    def draw(self, rows, cursor=None):
        self.rows, self.cursor = [STYLE.sub("", row) for row in rows], cursor

    def bell(self):
        self.bells += 1

    def wake(self):
        self.ready.set()


class Window(JobTest):
    """Open the tui on a job, press keys, and see what is there."""

    def open(self, path, **options):
        self.glass = Glass(**options)
        self.tui = tui.Tui(path, self.glass, clock=self.clock, opened=lambda root, **about: Job(
            root, adapter=self.agents, clock=self.clock, **about))
        self.look()

    def look(self):
        """Read everything that is due, and what is not."""
        self.tui.scan = 0
        for watch in self.tui._watched():
            watch.due = 0
        for _ in range(2):      # What opens a page is only read with the next look.
            if self.tui.page:
                self.tui.page.due = 0
            self.tui.read()
        self.tui.draw()
        return "\n".join(self.glass.rows)

    def press(self, *keys, wait=True):
        """Press keys, and wait for the action if they begin one."""
        for key in keys:
            self.glass.ready.clear()
            self.tui.press(key)
            if self.tui.task and wait:
                self.assertTrue(self.glass.ready.wait(20))
            self.look()
        return "\n".join(self.glass.rows)

    def write(self, text, *keys):
        self.press(*text)
        return self.press(*keys)

    def choose(self, role):
        """Go to a role, or to everyone."""
        roles = [None, *self.tui.page.watch.roles()]
        self.press(*["up"] * len(roles), *["down"] * roles.index(role))

    def names(self):
        """The actions in the menu that is open."""
        return [item[1] for item in self.tui.dialog.items]

    def tree(self):
        """Every file with its content and times."""
        return {str(path): (path.lstat().st_mtime_ns, path.lstat().st_mode,
                            path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest())
                for path in sorted(self.base.rglob("*"))}


class Looking(Window):
    def test_opening_moving_around_and_leaving_changes_nothing(self):
        """The adapter is a file that would tell if anybody loaded it."""
        spy = self.base / "adapter.py"
        spy.write_text(f"open({str(self.base / 'loaded')!r}, 'a').close()\n"
                       "from cluster_arc.demo import Demo\nclass Adapter(Demo): pass\n")
        spy.chmod(0o600)
        for name, sample in dict(team=TEAM, flow=FLOW, desk=DESK, seat=OPERATOR).items():
            goal = b"Goal." if sample["kind"] == "team" else None
            Job.create(self.base / name, sample, adapter=str(spy), goal=goal)
        Job(self.base / "desk").ask("reviewer", b"What is the word?")
        Job(self.base / "team").note("lead", b"Be brief.")
        (self.base / "loaded").unlink()
        before = self.tree()
        self.agents = None
        self.open(self.base)
        self.press("down", "up", "n", "end", "home", "pagedown", "?", "x")
        for _ in range(4):
            self.press("enter", "down", "tab", "tab", "tab", "backtab", "home", "j", " ", "k", "b", "end", "z", "z")
            # Even the menu, an editor and a question do nothing until they are answered.
            for letter in "ntagpwydce":
                self.press("enter", letter, "x", "enter", "esc", "esc", "esc")
                if not self.tui.page:       # The last esc went back to the list.
                    self.press("enter", "down")
            self.press("esc", "down")
        self.tui.texts.clear()
        self.press("q", "q")
        self.assertTrue(self.tui.over)
        self.assertEqual(self.tree(), before)

    def test_a_team_at_work(self):
        begun, go = threading.Barrier(2), threading.Event()

        def writer(turn):
            begun.wait(20)
            go.wait(20)
            return done(text="It is *done*.")(turn)

        job = self.job(TEAM, {("lead", 1): done("assign", workers=("checker", "writer")), "writer": writer,
                              "checker": OSError("connection reset")})
        driver = threading.Thread(target=job.run)
        driver.start()
        try:
            begun.wait(20)
            while "checker" in job.state()["active"] and job.state()["active"]["checker"]["status"] != "held":
                pass
            self.clock.ahead += 64
            self.open(job.root)
            shown = "\n".join(self.glass.rows)
            self.assertRegex(self.glass.rows[0], r"^ job   team   held   round 1  .* \d\d:\d\d:\d\dZ $")
            self.assertRegex(self.glass.rows[1], "checker turn 1 is held: OSError at .*Use settle, retry or drop")
            self.assertRegex(shown, r"(?m)^! checker   turn 1, held")
            self.assertRegex(shown, r"(?m)^\* writer    turn 1, \d+[dhm]\d\d[hms]")
            self.assertRegex(shown, r"(?m)^  lead      waits for 2")
            self.assertEqual(self.tui.page.role, "checker", "whoever needs a decision comes first")
            self.assertIn("lead -> checker  assignment  round 1  turn 1", shown)
            self.assertNotIn("lead -> writer", shown)
            self.choose("writer")
            self.assertIn("lead -> writer  assignment", self.look())
        finally:
            go.set()
            driver.join()
        self.assertRegex(self.look(), r"writer -> lead  reply .*\n.*It is done\.")

    def test_the_operator_speaks_to_the_lead(self):
        self.open(self.job(OPERATOR).root)
        self.assertIn("Waits for your decision: dispatch", self.press("enter"))
        self.press("w")
        self.assertIn("Dispatched to the lead.", self.write("Write it.", "ctrl-d"))
        self.choose("lead")
        self.assertRegex(self.look(), r"operator  FINAL .*\n.*Write it\.")

    def test_a_question_is_never_shown_and_a_note_only_with_the_notes(self):
        job = self.job(DESK, {"reviewer": done(text="The answer.")})
        job.ask("reviewer", b"The secret word.", key="first")
        job.run()
        job.ask("reviewer", b"The secret word.", key="second")
        self.open(job.root)
        shown = [self.press("home"), self.press("tab"), self.press("tab"), self.press("enter")]
        self.press("esc")
        self.assertIn("The answer.", shown[0])
        self.assertRegex(shown[1], r"question first to reviewer  answered")
        self.assertRegex(shown[1], r"question second to reviewer  open")
        self.assertRegex(shown[2], r"ask +reviewer .*second")
        for frame in shown:
            self.assertNotIn("secret", frame)

    def test_notes_and_steers_show_how_far_they_got(self):
        job = self.job(TEAM)
        job.note("lead", b"Mind the **gap**.")
        job.note("lead", b"Beware \x1b[2J")
        job.clear("n1", "It is closed now")
        self.open(job.root)
        self.assertNotIn("Mind the gap", self.look())
        shown = self.press("tab")
        self.assertRegex(shown, r"note n1 to lead  closed  by operator *\n.*  Mind the gap\.")
        self.assertRegex(shown, r"note n2 to lead  waiting  for the next turn *\n.*\[terminal control content")

    def test_nothing_from_a_job_can_command_the_terminal(self):
        self.assertEqual(clean("a\x1b[2Jb\nc\u202ed\u200be\x07"), "a\ufffd[2Jb c\ufffdd\ufffde\ufffd")
        root = self.job(FLOW, {"author": Hold("bad\x1b[2J\nline")}, name="od\x1bd").run() and self.base / "od\x1bd"
        self.open(self.base)
        for shown in (self.look(), self.press("enter"), self.press("enter")):
            self.assertNotIn("\x1b", shown)
        self.assertEqual(self.tui.page.watch.root, root)

    def test_a_profile_shows_the_program_without_its_arguments_and_a_hold_is_filtered(self):
        program = ["/bin/example", "--input", "private-argument"]
        job = self.job(plan(FLOW, roles__author__profile={"command": program}),
                       {"author": Hold("token=example-for-display")})
        self.leave(job)
        self.open(job.root)
        shown = self.look()
        self.assertIn("example", shown)
        self.assertNotIn("private-argument", shown)
        self.assertIn("[possible credential withheld]", shown)
        self.assertNotIn("example-for-display", shown)

    def test_broken_and_missing_jobs_are_named_and_block_nothing(self):
        good, gone = self.job(FLOW, name="good"), self.job(FLOW, name="gone")
        broken = self.base / "broken"
        broken.mkdir(0o700)
        (broken / "journal.sqlite").write_bytes(b"not a database, but long enough for one" * 40)
        (broken / "journal.sqlite").chmod(0o600)
        self.open(self.base)
        self.assertRegex(self.look(), r"! broken +unreadable +Damaged journal file")
        self.assertIn("cannot be read", self.press("home", "enter", "enter"))
        self.press("esc", "down", "enter")
        self.assertEqual(self.tui.page.watch.root, gone.root)
        shutil.rmtree(gone.root)
        self.assertIn("unreadable", self.look())
        self.press("n", "n")
        self.assertEqual(self.tui.page.watch.root, good.root)
        self.assertNotIn("gone", self.press("esc"))

    def test_another_job_in_the_same_place_starts_over(self):
        job = self.job(FLOW, {"author": done("ok", text="From the old one.")})
        job.run()
        self.open(job.root)
        self.assertIn("From the old one.", self.look())
        shutil.rmtree(job.root)
        self.job(FLOW)
        self.look()     # The old journal is gone. The next look opens the new one.
        shown = self.look()
        self.assertNotIn("old one", shown)
        self.assertIn("Nothing has been said yet", shown)

    def test_the_list_marks_who_needs_you_and_rings_once(self):
        held = self.job(TEAM, {"writer": OSError("reset")}, name="held")
        self.leave(held)
        self.job(FLOW, name="done").run()
        later = self.job(DESK, name="later")
        self.open(self.base)
        shown = self.look()
        self.assertRegex(shown, r"3 jobs +1 needs you")
        self.assertRegex(shown, r"(?m)^  done  +flow  finished")
        self.assertRegex(shown, r"(?m)^! held  +team  held +writer turn 1 is held")
        self.assertRegex(shown, r"(?m)^  later +desk  idle")
        self.assertEqual(self.glass.bells, 0, "it was so when you came")
        later.pause()
        for watch in self.tui._watched():
            watch.read()
        self.assertEqual(self.glass.bells, 0, "a job between two drivers looks like that for a moment")
        self.look()
        self.assertEqual(self.glass.bells, 1)
        self.assertRegex(self.look(), r"3 jobs +2 need you")
        self.assertEqual(self.glass.bells, 1)
        self.press("home", "n")
        self.assertEqual(self.tui.chosen, held.root)
        self.press("n")
        self.assertEqual(self.tui.chosen, later.root)
        another = self.job(FLOW, name="another")
        self.assertIn("4 jobs", self.look())
        self.assertEqual((self.tui.chosen, self.glass.bells), (later.root, 1))
        another.run()
        self.look()
        self.assertEqual(self.glass.bells, 2, "it has done its work")

    def test_every_window_is_filled_and_a_small_one_says_so(self):
        job = self.job(TEAM, {("lead", 1): done("assign", workers=[f"worker-{n}" for n in range(12)])})
        job.note("lead", "Wide 漢字 and a very long line, ".encode() * 20)
        self.leave(job)
        self.open(self.base)
        for keys in ((), ("enter",), ("down", "tab"), ("enter",), ("n",), ("漢",) * 60, ("esc", "?"), ("x", "z")):
            self.press(*keys)
            for size in ((40, 10), (41, 11), (60, 13), (80, 24), (91, 12), (92, 12), (200, 60)):
                self.glass.window = size
                self.tui.draw()
                self.assertEqual(len(self.glass.rows), size[1], (keys, size))
                if self.glass.cursor:
                    self.assertTrue(self.glass.cursor[0] < size[1] and self.glass.cursor[1] < size[0])
        self.glass.window = 39, 24
        self.tui.draw()
        self.assertEqual(self.glass.rows, ["The window is too small"])

    def test_an_empty_or_a_missing_directory(self):
        self.agents = None
        self.open(self.base)
        self.assertIn("no jobs here yet", self.press("enter", "down", "n", "end"))
        with self.assertRaisesRegex(Hold, "There is no directory"):
            tui.Tui(self.base / "missing", Glass())


class Acting(Window):
    def test_the_menu_offers_what_the_commands_accept(self):
        """Try every command on a copy of the job. What the menu leaves out has to be refused, or be useless."""
        def limited(turn):
            return Limited(int(self.clock()), reset=int(self.clock()) + 9000)

        def paused(job):
            self.leave(job)
            job.pause()

        def withdrawn(job):
            paused(job)
            job.drop("writer", "Not needed")

        both = {("lead", 1): done("assign", workers=("checker", "writer"))}
        states = dict(
            new=(TEAM, {}, None, lambda job: job.note("lead", b"One")),
            held=(TEAM, both | {"writer": OSError("x")}, done(text="Late"), self.leave),
            paused=(TEAM, both | {"writer": OSError("x")}, Unsent({}), paused),
            withdrawn=(TEAM, both | {"writer": OSError("x")}, None, withdrawn),
            alone=(TEAM, both | {"writer": Running()}, Running(), self.leave),
            limited=(TEAM, {"lead": limited}, None, self.leave),
            verdict=(OPERATOR, {}, None, lambda job: None),
            candidate=(OPERATOR, {}, None, lambda job: (job.decide("dispatch", b"Go."), job.run())),
            approved=(TEAM, {}, None, lambda job: job.run()),
            flow=(FLOW, {}, None, lambda job: None),
            finished=(FLOW, {}, None, lambda job: job.run()),
            desk=(DESK, {}, None, lambda job: job.ask("reviewer", b"What?")),
        )
        useless = {("steer", "held", "writer"), ("steer", "paused", "writer"),      # No better than a note.
                   ("pause", "approved", None), ("pause", "finished", None)}
        for name, (sample, table, evidence, prepare) in states.items():
            job = self.job(sample, table, {"writer": evidence}, name=name)
            prepare(job)
            s, view = job.state(), views.status(job)
            roles = {*s["turns"], *s["sessions"], *s["active"], *s.get("roster", ()),
                     *(role for role in ("arbiter", "lead", "author") if s["plan"].get("roles", {}).get(role))}
            for role in (None, *sorted(roles)):
                turn = s["active"].get(role, {}).get("number")
                tries = {
                    "settle": lambda job: job.settle(role), "retry": lambda job: job.retry(role, confirmed="I know"),
                    "drop": lambda job: job.drop(role, "Why"), "ask": lambda job: job.ask(role, b"What?"),
                    "note": lambda job: job.note(role, b"This"), "effort": lambda job: job.effort(role, "high"),
                    "steer": lambda job: job.steer(role, b"This", turn=turn),
                } if role else {
                    "dispatch": lambda job: job.decide("dispatch", b"Again."),
                    "approve": lambda job: job.decide("approve", b"Good."),
                    "pause": lambda job: job.change().__enter__() and None if view["paused"] else job.pause(),
                    "resume": lambda job: job.resume(),
                }
                if role is None:
                    tries.pop("pause" if view["paused"] else "resume")
                menu = {action.name for action in offered(job, s, view, role)}
                for command, attempt in tries.items():
                    copy = self.base / "copy"
                    shutil.copytree(job.root, copy)
                    try:
                        attempt(Job(copy, adapter=self.agents, clock=self.clock))
                        accepted = True
                    except (Hold, Pending) as exc:
                        accepted = str(exc)
                    shutil.rmtree(copy)
                    with self.subTest(state=name, role=role, command=command, accepted=accepted):
                        if command in menu and command in ("settle", "retry") + ("drop",) * (name == "alone"):
                            continue    # Only the evidence can tell.
                        self.assertEqual(accepted is True, command in menu or (command, name, role) in useless)
                self.assertEqual("start" in menu, view["state"] in ("ready", "limited", "running"), name)

    def test_a_note_and_a_question_arrive_word_for_word(self):
        job = self.job(TEAM)
        self.open(job.root)
        self.choose("lead")
        self.assertIn("note", self.press("enter") and self.names())
        self.press("n")
        self.press(Paste("Two\r\nlines"), "enter", *"and é漢", "backspace")
        self.assertIn("Recorded the note to lead.", self.press("ctrl-d"))
        self.assertEqual(views.notes(job)[0]["text"], "Two\nlines\nand é")
        self.assertIn("open notes: n1", self.look())

        desk = self.job(DESK, {"reviewer": done(text="Yes.")}, name="desk")
        self.open(desk.root)
        with patch.object(Job, "start") as start:
            self.press("down", "enter", "a")
            self.assertIn("Ask reviewer, profile default", "\n".join(self.glass.rows))
            self.assertIn("profile careful", self.press("tab"))
            self.assertIn("Asked reviewer.", self.write("Is it?", "ctrl-d"))
            start.assert_called_once_with()
        (key, item), = desk.state()["asks"].items()
        self.assertEqual((item["profile"], desk.objects.read(item["request"])), ("careful", b"Is it?"))
        desk.run()
        self.assertRegex(self.look(), rf"FINAL  {key}")

    def test_a_question_whose_driver_did_not_start_is_not_asked_again(self):
        job = self.job(DESK)
        self.open(job.root, columns=160)
        self.press("down", "enter", "a")
        shown = self.write("Is it?", "ctrl-d")      # A job from Python cannot have a driver of its own.
        self.assertRegex(shown, r"Asked reviewer.*But no driver started: This job was created from Python")
        self.assertIsNone(self.tui.dialog)
        self.assertFalse(self.tui.texts)
        self.assertEqual(len(job.state()["asks"]), 1)

    def test_one_key_is_never_enough(self):
        """Whatever a menu offers, choosing it only leads to a question or to an editor."""
        job = self.job(OPERATOR, {"writer": OSError("reset")})
        job.decide("dispatch", b"Go.")
        self.leave(job)
        job.note("writer", b"One")
        before = job.state()["receipt"]
        self.open(job.root)
        for role in (None, "lead", "writer"):
            self.choose(role)
            self.press("enter")
            for letter in [item[0] for item in self.tui.dialog.items]:
                self.press(letter)
                self.assertTrue(self.tui.dialog or self.tui.notice, letter)
                if isinstance(self.tui.dialog, Menu) and self.names() == ["yes", "no"]:
                    self.press("enter")     # A second Enter by accident means no.
                    self.assertIsNone(self.tui.dialog)
                self.press("esc", "esc", "enter")
            self.press("esc")
        self.assertEqual(job.state()["receipt"], before)

    def test_settle_retry_and_drop_look_at_the_evidence_first(self):
        job = self.job(TEAM, {"writer": OSError("reset")})
        self.leave(job)
        self.open(job.root)
        self.assertIn("The evidence shows no usable result. Use retry or drop.", self.press("enter", "s"))
        self.agents.evidence["writer"] = done(text="Late, but here.")
        self.assertIn("The evidence holds a result. Use settle, or drop it.", self.press("enter", "r"))
        self.assertIn("Its evidence holds a result, which will count", self.press("enter", "s"))
        self.assertEqual(job.state()["active"]["writer"]["status"], "held")
        self.assertIn("Settled turn 1 of writer.", self.press("y"))
        self.assertEqual(job.state()["latest"]["writer"]["choice"], "return")

        for name, evidence, more, keys in (
                ("proven", Unsent({}), "It is proven that nothing came of the attempt.", ["y"]),
                ("unknown", None, "Nothing proves that the attempt had no effect.", [*"It rebooted", "enter"])):
            job = self.job(TEAM, {("writer", 1, 1): OSError("reset")}, {"writer": evidence}, name=name)
            self.leave(job)
            self.open(job.root)
            self.assertIn(more, self.press("enter", "r"))
            self.assertEqual(job.state()["active"]["writer"]["attempt"], 1)
            self.assertIn("writer gets its request again.", self.press(*keys))
            self.assertEqual(job.state()["active"]["writer"]["attempt"], 2)
        proof = self.events(job, "retry")[0]["data"]["evidence"]
        self.assertEqual(job.objects.load(proof), {"operator": "It rebooted"})

        self.press("enter", "d")
        self.assertIn("Drop turn 1 of writer", self.press("enter"), "a reason is needed")
        self.assertIn("Dropped turn 1 of writer.", self.write("Not needed", "enter"))
        self.assertEqual(job.state()["missing"], ["writer"])

    def test_steer_effort_clear_and_pause(self):
        job = self.job(TEAM, {("lead", 1): done("assign", workers=("writer", "checker")), "writer": Running()},
                       {"writer": Running()})
        self.leave(job)
        self.open(job.root)
        self.choose("lead")
        self.press("enter", "t")
        self.write("Ask for less.", "ctrl-d")
        self.assertTrue(views.notes(job)[0]["steer"])
        self.choose("checker")
        self.press("enter", "e")
        self.assertIn("Set the effort of checker.", self.write("high", "enter"))
        self.assertIn("example-builder high", self.look())
        self.press("enter", "e", "enter")
        self.assertNotIn("worker_efforts", job.state()["plan"].keys() - {"worker_efforts"})
        self.assertFalse(job.state()["plan"]["worker_efforts"])
        for text in (b"First one", b"Second one"):
            job.note("checker", text)
        self.look()
        self.press("enter", "c")
        self.assertEqual(self.names(), ["n2", "n3"])
        self.press("2")
        self.assertIn("Closed n3.", self.write("Too late", "enter"))
        self.assertEqual([row["state"] for row in views.notes(job, "checker")], ["waiting", "closed"])
        self.choose(None)
        self.assertIn("Paused.", self.press("enter", "p", "y"))
        self.assertTrue(job.state()["paused"])
        self.press("enter")
        self.assertIn("resume", self.names())
        self.press("p", "y")
        self.assertFalse(job.state()["paused"])

    def test_interrupt_and_then_by_force(self):
        class Stoppable(Script):
            stopped = []

            def interrupt(self, turn, force):
                self.stopped.append((turn.role, turn.number, force))

        self.agents = Stoppable({"author": Running()}, {"author": Running()})
        job = Job.create(self.base / "job", FLOW, adapter=self.agents, clock=self.clock)
        self.leave(job)
        self.open(job.root)
        self.press("down", "enter")
        self.assertNotIn("interrupt --force", self.names())
        self.assertIn("Told author to stop.", self.press("i", "y"))
        self.press("enter")
        self.assertIn("Told author to stop, by force.", self.press("f", "y"))
        self.assertEqual(self.agents.stopped, [("author", 1, False), ("author", 1, True)])
        self.assertRegex(self.press("tab"), r"interrupt to author  requested  turn 1")

    def test_an_action_is_only_for_the_turn_that_was_on_the_screen(self):
        job = self.job(TEAM, {("writer", 1, 1): OSError("reset"), ("writer", 1, 2): OSError("again")})
        self.leave(job)
        self.open(job.root)
        self.press("enter", "d", *"Not needed")
        other = self.reopen(job)
        other.retry("writer", confirmed="I know")
        self.leave(other)       # Somebody else tried again, and that attempt is held now.
        shown = self.press("enter")
        self.assertIn("writer has moved on since you looked, so nothing was done. Your text is kept.", shown)
        self.assertIn("writer", job.state()["active"])
        self.press("enter")
        self.assertIn("> Not needed", self.press("d"))
        self.assertIn("Dropped turn 1 of writer.", self.press("enter"))

    def test_a_retry_between_check_and_commit_cannot_inherit_a_drop(self):
        job = self.job(TEAM, {("writer", 1, 1): OSError("lost"), ("writer", 1, 2): OSError("again")})
        self.leave(job)
        self.open(job.root)
        self.press("enter", "d", *"Not needed")
        original = Job.drop

        def raced(control, role, why):
            other = self.reopen(job)
            other.retry(role, confirmed="Already over")
            self.leave(other)
            return original(control, role, why)

        with patch.object(Job, "drop", raced):
            self.assertIn("moved on since that receipt", self.press("enter"))
        self.assertEqual(job.state()["active"]["writer"]["attempt"], 2)
        self.assertEqual(self.events(job, "drop"), [])

    def test_a_steer_for_a_waiting_lead_cannot_reach_a_later_wait(self):
        job = self.job(TEAM, {"writer": Running(), ("lead", 2): done("wait")}, {"writer": Running()})
        self.leave(job)
        self.open(job.root)
        self.choose("lead")
        self.press("enter", "t", *"For the first wait")
        job.steer("lead", b"Already handled")
        self.leave(job)
        self.assertEqual(job.state()["turns"]["lead"], 2)
        self.assertIn("moved on since that receipt", self.press("ctrl-d"))
        self.assertEqual([note["text"] for note in views.notes(job)], ["Already handled"])

    def test_a_steer_and_an_interrupt_never_reach_a_later_turn(self):
        job = self.job(FLOW, {"author": Running()}, {"author": Running()})
        self.leave(job)
        self.open(job.root)
        self.press("down", "enter", "t", *"Use blue")
        self.agents.evidence["author", 1] = lambda turn: done(turn.choices[0])(turn)
        job.settle("author")
        self.leave(job)
        self.assertEqual(job.state()["active"]["author"]["number"], 2)
        self.assertIn("author is not at turn 1 but at turn 2. Your text is kept.", self.press("ctrl-d"))
        self.assertEqual(views.notes(job), [])
        self.press("enter", "i")
        self.agents.evidence["author"] = None
        job.retry("author", confirmed="I stopped it")
        self.agents.evidence["author"] = Running()
        self.leave(job)     # The same turn is at work again, but this is not the attempt that you saw.
        self.assertIn("author has moved on since you looked, so nothing was done.", self.press("y"))
        self.assertEqual(self.events(job, "interrupt"), [])

    def test_a_decision_is_only_for_the_candidate_that_was_on_the_screen(self):
        job = self.job(OPERATOR)
        job.decide("dispatch", b"Go.")
        job.run()
        self.open(job.root)
        self.press("enter", "y")
        self.press(*"Checked")
        self.reopen(job).note("lead", b"One more thing")
        self.assertIn("The job has moved on since that receipt.", self.press("ctrl-d"))
        self.assertEqual(job.state()["phase"], "review")
        self.press("enter", "y")
        self.assertIn("Approved.", self.press("ctrl-d"))
        self.assertEqual(job.state()["phase"], "approved")
        self.assertIn("There is nothing to do now.", self.press("enter"))

    def test_an_action_stays_with_its_job_when_you_go_on(self):
        """The evidence of one job comes when another one is open. It must not be asked about there."""
        jobs = [self.job(TEAM, {"writer": OSError("reset")}, name=name) for name in ("one", "two")]
        for job in jobs:
            self.leave(job)
        gate = threading.Event()

        def slow(turn):
            gate.wait(20)
            return done(text="Late.")(turn)

        self.agents.evidence["writer"] = slow
        self.open(self.base)
        self.press("home", "enter")
        self.press("enter", "s", wait=False)
        self.assertIn("Looking at the evidence, ", "\n".join(self.glass.rows))
        self.assertIn("Looking at the evidence, ", self.press("enter", wait=False), "one action at a time")
        self.assertIsNone(self.tui.dialog)
        self.press("n", wait=False)
        self.assertEqual(self.tui.page.watch.root, jobs[1].root)
        gate.set()
        self.assertTrue(self.glass.ready.wait(20))
        self.assertIn("one: nothing was done, because you left before the question: Settle turn 1 of writer?",
                      self.look())
        self.assertIsNone(self.tui.dialog)
        self.press("enter", "s")
        self.press("y")
        self.assertEqual([len(job.state()["active"]) for job in jobs], [1, 0])

    def test_an_action_on_its_way_stays_with_its_job_too(self):
        jobs = [self.job(TEAM, name=name) for name in ("one", "two")]
        self.open(self.base)
        gate, release = threading.Event(), self.tui.release
        with patch("cluster_arc.tui.package_release", lambda: gate.wait(20) and release):
            self.press("home", "enter", "enter", "p", "y", "n", wait=False)
            self.assertEqual(self.tui.page.watch.root, jobs[1].root)
            gate.set()
            self.assertTrue(self.glass.ready.wait(20))
        self.assertIn("one: Paused.", self.look())
        self.assertEqual([job.state()["paused"] for job in jobs], [True, False])

    def test_a_text_survives_everything_but_success(self):
        job = self.job(TEAM)
        self.open(job.root)
        self.choose("lead")
        self.press("enter", "n", *"Keep this", "esc", "down", "up")
        self.choose("lead")
        self.press("enter")
        self.assertIn("> Keep this", self.press("n"))
        with patch.object(Journal, "record", side_effect=OSError(28, "full")):
            shown = self.press("ctrl-d")
        self.assertIn("OSError: No space left on device. Your text is kept.", shown)
        self.press("enter", "n")
        self.assertIn("Recorded the note", self.press(*" too", "ctrl-d"))
        self.assertEqual([row["text"] for row in views.notes(job)], ["Keep this too"])
        self.press("enter")
        self.assertNotIn("Keep this", self.press("n"))

    def test_a_reused_directory_cannot_inherit_a_draft_or_its_send(self):
        first = self.job(TEAM)
        self.open(first.root)
        self.choose("lead")
        self.press("enter", "n", *"For the first job")
        first.root.rename(self.base / "previous")
        second = self.job(TEAM)
        self.press("ctrl-d")     # Send before the window gets a chance to refresh.
        self.assertFalse(views.notes(second))
        self.assertIsNone(self.tui.dialog)
        self.choose("lead")
        self.assertNotIn("For the first job", self.press("enter", "n"))
        self.assertIn("Recorded the note", self.write("For the second job", "ctrl-d"))
        self.assertEqual([note["text"] for note in views.notes(second)], ["For the second job"])

    def test_an_inbox_error_after_commit_is_not_an_unsent_draft(self):
        job = self.job(TEAM)
        self.open(job.root)
        self.choose("lead")
        with patch.object(Job, "post", side_effect=OSError(28, "full")):
            shown = self.press("enter", "n", *"Exactly once", "ctrl-d")
        self.assertIn("Already recorded", shown)
        self.assertFalse(self.tui.texts)
        self.assertNotIn("Exactly once", self.press("enter", "n"))
        self.assertEqual([note["text"] for note in views.notes(job)], ["Exactly once"])

    def test_leaving_does_not_lose_a_text_without_a_word(self):
        self.open(self.job(TEAM).root)
        self.choose("lead")
        self.press("enter", "n", *"Unsent", "esc")
        self.assertIn("You have not sent this: Note to lead.", self.press("q"))
        self.assertFalse(self.tui.over)
        self.press("up", "q")
        self.assertFalse(self.tui.over, "any other key means that you stay")
        self.press("q")
        self.assertTrue(self.tui.over)

    def test_leaving_waits_for_an_action_and_stays_if_it_is_refused(self):
        for refused in (False, True):
            with self.subTest(refused=refused):
                gate = threading.Event()
                job = self.job(TEAM, name=f"job-{refused}")
                self.open(job.root)

                def pause(job):
                    gate.wait(20)
                    if refused:
                        raise Hold("Not now")

                with patch.object(Job, "pause", pause):
                    self.press("enter", "p", "y", "q", wait=False)
                    self.assertFalse(self.tui.over)
                    self.assertIn("Leaving after this.", "\n".join(self.glass.rows))
                    gate.set()
                    self.assertTrue(self.glass.ready.wait(20))
                    shown = self.look()
                self.assertEqual(self.tui.over, not refused)
                self.assertEqual("Not now." in shown, refused)

    def test_pasted_text_is_no_command(self):
        job = self.job(TEAM)
        self.open(job.root)
        self.press(Paste("enter"), Paste("\rgy"), Paste("q"))
        self.assertIsNone(self.tui.dialog)
        self.press("enter", Paste("p"), "p", Paste("y"), Paste("enter"))
        self.assertEqual(self.names(), ["yes", "no"])
        self.assertFalse(self.tui.over or job.state()["paused"])
        self.press("esc")
        self.choose("lead")
        self.press("enter", "n", Paste("esc"), Paste("ctrl-z"), Paste("ctrl-c"), "ctrl-d")
        self.assertEqual(views.notes(job)[0]["text"], "escctrl-zctrl-c")

    def test_another_version_on_disk_has_to_be_opened_first(self):
        job = self.job(TEAM)
        self.open(job.root)
        with patch("cluster_arc.tui.package_release", return_value={"job.py": "0" * 64}):
            self.assertIn("Cluster Arc has changed since you opened this window.", self.press("enter", "p", "y"))
        self.assertFalse(job.state()["paused"])
        self.assertIn("Paused.", self.press("enter", "p", "y"))

    def test_an_adapter_that_fails_or_exits_only_ends_its_action(self):
        job = self.job(TEAM, {"writer": OSError("reset")})
        self.leave(job)
        self.open(job.root)
        with patch.object(Job, "settle", side_effect=SystemExit("private words")):
            shown = self.press("enter", "s")
        self.assertIn("SystemExit.", shown)
        self.assertNotIn("private", shown)
        self.assertIn("settle", self.press("enter") and self.names())


class Pieces(unittest.TestCase):
    def test_keys_arrive_in_any_pieces(self):
        for raw, keys in {
                b"a \r\n\t\x7f\x08\x01": ["a", " ", "enter", "enter", "tab", "backspace", "backspace", "ctrl-a"],
                "é漢".encode(): ["é", "漢"], b"\xff": ["\ufffd"],
                b"\x1b[A\x1bOB\x1b[C\x1bOD\x1b[Z\x1bOM": ["up", "down", "right", "left", "backtab", "enter"],
                b"\x1b[H\x1b[4~\x1b[5~\x1b[6~": ["home", "end", "pageup", "pagedown"],
                b"\x1b[3~\x1b[1;5C": ["delete", "right"],
                b"\x1b[200~q\r\x1b[A\x1b[201~q": [Paste("q\r\x1b[A"), "q"],
                b"\x1bx\x1b[<0;1;1M\x1b[99~y": ["enter", "y"]}.items():
            for size in (len(raw), 1, 2, 3):
                keyboard, found = Keys(), []
                for at in range(0, len(raw), size):
                    found += keyboard.feed(raw[at:at + size])
                with self.subTest(raw=raw, size=size):
                    self.assertEqual(found, keys)
                    self.assertEqual([type(key) for key in found], [type(key) for key in keys])
                    self.assertEqual(keyboard.flush(), [])

    def test_only_time_makes_an_escape_a_key(self):
        keyboard = Keys()
        self.assertEqual((keyboard.feed(b"\x1b"), keyboard.flush()), ([], ["esc"]))
        self.assertEqual((keyboard.feed(b"\x1b["), keyboard.flush()), ([], []))
        self.assertEqual(keyboard.feed(b"\x1b[200~half"), [])
        self.assertTrue(keyboard.pasting)
        self.assertEqual(keyboard.flush(), [Paste("half")])

    def test_rows_are_cut_and_filled_by_cells(self):
        self.assertEqual(clip("abc", 2), ("ab", 2))
        self.assertEqual(clip("\x1b[1m漢字\x1b[0m", 3), ("\x1b[1m漢\x1b[0m", 2))
        self.assertEqual(fit("\x1b[1m漢\x1b[0m", 4), "\x1b[1m漢\x1b[0m  ")
        self.assertEqual(monochrome("\x1b[1;31ma\x1b[32mb\x1b[7mc\x1b[0m"), "\x1b[1ma" + "b\x1b[7mc\x1b[0m")

    def test_a_column_follows_until_you_scroll(self):
        made = []

        def entry(n):
            return Entry(lambda width: made.append(n) or [f"{n}.{row}" for row in range(3)])

        scroll, entries = Scroll(), [entry(n) for n in range(1000)]
        scroll.show(entries)
        self.assertEqual(scroll.rows(9, 4), ["998.2", "999.0", "999.1", "999.2"])
        self.assertLess(len(made), 5, "nothing else was laid out")
        scroll.move(-2, 9)
        self.assertEqual(scroll.rows(9, 4), ["998.0", "998.1", "998.2", "999.0"])
        scroll.show([*entries, entry(1000)])
        self.assertEqual((scroll.newer, scroll.rows(9, 4)[0]), (1, "998.0"))
        scroll.move(5, 9)
        self.assertEqual(scroll.rows(9, 4), ["999.2", "1000.0", "1000.1", "1000.2"])
        self.assertIsNone(scroll.top, "at the end it follows again")
        scroll.start()
        self.assertEqual(scroll.rows(9, 2), ["0.0", "0.1"])
        scroll.show(entries[:1])
        scroll.follow()
        self.assertEqual(scroll.rows(9, 9), ["0.0", "0.1", "0.2"])

    def test_an_entry_is_laid_out_again_on_another_day(self):
        entry, days = Entry(lambda width: [tui.moment("2024-04-01T10:02:03Z")]), []
        for day in ("2024-04-01", "2024-04-02"):
            with patch("cluster_arc.panes.today", return_value=day), patch("cluster_arc.tui.today", return_value=day):
                days += entry.rows(20)
        self.assertEqual(days, ["10:02:03", "04-01 10:02"])

    def test_the_editor(self):
        editor = Editor("Title")
        for key in (*"one two three", "home", "X", "end", "enter", *"last", "up", "down", "left", "delete"):
            editor.press(key)
        self.assertEqual(editor.text, "Xone two three\nlas")
        rows, cursor = editor.rows(12, 6)
        self.assertEqual([STYLE.sub("", row) for row in rows], ["Title", " > Xone two ", " > three", " > las"])
        self.assertEqual(cursor, (3, 6))
        editor.press("ctrl-u")
        editor.press("backspace")
        editor.press("ctrl-w")
        self.assertEqual(editor.text, "Xone two ")
        editor.press("ctrl-a")
        editor.press("ctrl-k")
        self.assertEqual(editor.text, "")
        self.assertIsNone(editor.press("ctrl-d"), "an empty text is not sent")
        editor.press(Paste("tab\there\x1b[2J\x00"))
        self.assertEqual(editor.text, "tab\there[2J")
        line = Editor("Title", line=True)
        line.act = "sent"
        line.press(Paste("one\r\ntwo\nthree"))
        self.assertEqual((line.text, line.press("enter")), ("one two three", "sent"))

    def test_the_editor_lays_out_all_of_a_text(self):
        for text in ("", "a", "word " * 9, "漢字" * 9, "x" * 30, "tab\tand\ttabs", "one\n\n two  \n", "漢y漢xx\t"):
            for columns in (8, 9, 13, 60):
                editor = Editor("T")
                editor.insert(text)
                editor.rows(columns, 9)
                spans = editor._spans()
                with self.subTest(text=text, columns=columns):
                    self.assertEqual("".join(text[start:end] + ("\n" if text[end:end + 1] == "\n" else "")
                                             for start, end in spans), text)
                    for start, end in spans:
                        shown = text[start:end].rstrip(" ").replace("\t", " " * 4)
                        self.assertLessEqual(sum(map(layout.cells, shown)), max(4, columns - 4))
                    for at in range(len(text) + 1):
                        editor.at = at
                        rows, (row, column) = editor.rows(columns, 9)
                        self.assertTrue(0 < row < len(rows) and column < columns)

    def test_durations_and_amounts_stay_short(self):
        self.assertEqual([tui.span(n) for n in (-1, 59, 60, 3661, 90061)], ["0s", "59s", "1m00s", "1h01m", "1d01h"])
        self.assertEqual([tui.amount(n) for n in (None, 0, 999, 1500, 2_000_000)], ["?", "0", "999", "1.5k", "2.0M"])


if __name__ == "__main__":
    unittest.main()
