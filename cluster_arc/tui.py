"""Watch and control jobs on one screen. docs/tui.md describes it for those who use it.

Looking is free. The tui reads a job like messages does, without writing to it, starting anything
or loading its adapter. What changes a job is in the menu of actions, and nowhere else.
"""
from datetime import datetime, timezone
from functools import partial
from itertools import zip_longest
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

from . import layout, markdown, messages, views
from .actions import Action, offered
from .adapters import package_release
from .job import Job
from .panes import (BAD, BOLD, DIM, GOOD, REVERSE, UNDERLINE, WARN, Editor, Entry, Menu, Scroll, clean, paint,
                    today)
from .records import Hold, Pending, require
from .screen import Paste, Screen, fit
from .team import CONTROLLERS
from .usage import aggregate

UNREADABLE = (Hold, Pending, OSError, ValueError, OverflowError, sqlite3.Error)
WORKING = "ready", "running", "limited"     # the states that wait does not return for
WIDE = 92       # columns from which the roles stand beside the messages, and not above them
SMALLEST = 40, 10
_MOMENT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)")
HELP = [("Up Down", "choose a role, and see only its messages"),
        ("Enter", 'show what can be done with it now, or with the job at "everyone"'),
        ("Tab", "change between messages, your notes and questions, and the log"),
        ("PgUp PgDn", "scroll, like b and Space. j and k scroll by one row"),
        ("Home End", "go to the beginning, or to the end and follow what is new"),
        ("z", "give the whole window to that column, for example to copy from it"),
        ("n", "go to the next job that needs you"),
        ("q Esc", "go back. At the top, q leaves"),
        ("", ""),
        ("*", "at work"), ("!", "needs you"), ("~", "waits for a usage limit"), (".", "has not started"),
        ("", ""),
        ("", "Only the menu of Enter changes anything, and it asks first. Jobs go on when you leave.")]


def diagnostic(text):
    """Apply the message viewer's protections to text that can come from an adapter, too."""
    text = str(text)
    return clean(messages.visible_text(text)) if text.strip() else ""


def reason(exc):
    """Why something did not work. Only our own errors are known to contain nothing private."""
    if isinstance(exc, (Hold, Pending)):
        return diagnostic(exc).rstrip(".") + "."
    return type(exc).__name__ + (f": {os.strerror(exc.errno)}." if getattr(exc, "errno", None) else ".")


def plural(number, what):
    return f"{number} {what}" + ("" if number == 1 else "s")


def span(seconds):
    """A duration in its two largest units."""
    seconds = max(0, int(seconds))
    for size, big, part, small in ((86400, "d", 3600, "h"), (3600, "h", 60, "m"), (60, "m", 1, "s")):
        if seconds >= size:
            return f"{seconds // size}{big}{seconds % size // part:02d}{small}"
    return f"{seconds}s"


def amount(number):
    """A number of tokens, short enough for a side column."""
    for size, unit in ((10**6, "M"), (10**3, "k")):
        if number is not None and number >= size:
            return f"{number / size:.1f}{unit}"
    return "?" if number is None else str(number)


def moment(value):
    """A time in UTC, like all times here. The date only shows if it is not today."""
    value = messages.timestamp(value)
    return value[11:19] if value[:10] == today() else value[5:16].replace("T", " ")


def later(began, pause=1):
    """When to read again, after a pause of some seconds. What takes long to read is read less often."""
    now = time.monotonic()
    return now + max(pause, 10 * (now - began))


class Watch:
    """What the screen knows about one job. It only ever reads."""

    def __init__(self, root):
        self.root, self.name = root, clean(root.name)
        self.files = self.view = self.s = self.error = None
        self.due = self.calls = 0

    def read(self, pause=1):
        """Look at the job again. Return whether it has begun to need somebody, or has done its work."""
        began, before = time.monotonic(), self.state
        try:
            files = self.files if self.files and not self.error else messages.Observed(self.root)
            self.view, self.s, self.files, self.error = views.status(files), files.known, files, None
        except UNREADABLE as exc:
            self.error = reason(exc)    # What was there before stays on the screen.
        self.due = later(began, pause)
        # Between two drivers a job looks abandoned for a moment. So only the second look counts.
        self.calls = (self.calls + 1 if before != "reading" else 3) if self.needs else 0
        return self.calls == 2 or before in WORKING and self.state in ("finished", "idle")

    @property
    def state(self):
        return "unreadable" if self.error else self.view["state"] if self.view else "reading"

    @property
    def needs(self):
        """Whether the job waits for a person, and not for an agent or for the clock."""
        return self.state in ("unreadable", "held", "operator", "paused", "spent") or (
            self.state in WORKING and not self.view["driver"])

    def waits(self):
        """What it waits for in the words of status, but without what the list of roles shows anyway."""
        if self.error or not self.view:
            return [self.error] if self.error else []
        turns = [turn for turn in self.view["active"].values() if turn["status"] in ("running", "held", "limited")]
        lines = [diagnostic(_MOMENT.sub(lambda found: moment(found[0]), line)) for line in self.view["waiting_for"]]
        return [line for turn, line in zip(turns, lines) if turn["status"] == "held" or not self.view["driver"]] + [
            "Waits for " + line for line in lines[len(turns):]]

    def roles(self):
        """All roles, with the controllers of a team first."""
        if not self.s:
            return []
        if self.files.kind != "team":
            return list(self.s["roster"] if self.files.kind == "desk" else self.s["plan"]["roles"])
        seats = [role for role in CONTROLLERS if self.s["plan"]["roles"][role]]
        return list(dict.fromkeys([*seats, *sorted({
            *self.s["turns"], *self.s["sessions"], *self.s.get("replacements", {})} - {*CONTROLLERS})]))

    def condition(self, role, now):
        """Return (mark, words, style) for what a role is doing."""
        s, turn = self.s, self.s["active"].get(role)
        if turn:
            what, status = "question" if turn["kind"] == "ask" else f"turn {turn['number']}", turn["status"]
            if status == "running" and self.view["driver"]:
                return "*", f"{what}, {span(now - datetime.fromisoformat(turn['started']).timestamp())}", GOOD
            return {"running": ("!", f"{what}, no driver", BAD), "held": ("!", f"{what}, held", BAD),
                    "limited": ("~", f"{what}, limit {span((turn.get('until') or now) - now)}", WARN),
                    }.get(status, (".", f"{what}, not started", None))
        seat = s["roster"][role]["status"] if self.files.kind == "desk" else "open"
        if seat != "open":
            return " ", "not admitted" if seat == "pending" else seat, DIM
        if role in s.get("replacements", {}):
            return " ", "new agent", None
        if role == "lead" and s["phase"] == "work" and s["active"]:
            return " ", f"waits for {len(s['active'])}", None
        if role in s.get("missing", ()):
            return " ", "did not finish", WARN
        return " ", "returned" if role in s.get("reports", {}) else "idle", DIM

    def profile(self, role):
        """The model and the effort that count for a role now, or the program that answers for it."""
        rules, s = self.files.rules, self.s
        try:
            found = s["active"][role]["profile"] if role in s["active"] else (
                rules.worker_profile(s, role) if self.files.kind == "team" and role not in CONTROLLERS
                else rules.role(s, role)["profile"])
        except Hold:
            return ""
        program, model, effort = (found.get(key) for key in ("command", "model", "effort"))
        if not model and isinstance(program, list) and program and isinstance(program[0], str):
            model = Path(program[0]).name   # Arguments can contain private text.
        return diagnostic(" ".join(word for word in (model, effort) if isinstance(word, str)))

    def facts(self, role):
        """A few lines about the role that is chosen, or about the job."""
        s, limit = self.s, self.s["plan"].get("max_turns")
        if role:
            turn, notes = s["active"].get(role), self.view["open_notes"].get(role, ())
            used = [s["usage"][role]] if role in s["usage"] else []
            lines = [self.profile(role), f"turn {turn['number']}, attempt {turn['attempt']}" if turn else "",
                     f"question {turn['key']}" if turn and turn.get("key") else "",
                     f"open notes: {', '.join(notes)}" if notes else ""]
        else:
            used = s["usage"].values()
            lines = [f"round {s['round']}, {s['phase']}" if self.files.kind == "team" else "",
                     f"attempt {s['started']} of {limit}" if limit else plural(s["started"], "attempt"),
                     "driver at work" if self.view["driver"] else "no driver", s["work"]]
        total = aggregate(row["total"] or {} for row in used)
        if total["input"] is not None or total["output"] is not None:
            lines.insert(-1, f"{amount(total['input'])} tokens in, {amount(total['output'])} out")
        return [clean(line) for line in lines if line]


class Page:
    """One job, with its roles in one column and what they said in the other."""

    TABS = "messages", "notes", "log"
    NOTHING = {"messages": "Nothing has been said{} yet", "notes": "You have written nothing{} yet",
               "log": "Nothing has happened{} yet"}

    def __init__(self, watch):
        self.watch, self.role, self.tab, self.zoomed = watch, None, "messages", False
        self.run = self.source = self.listed = self.seen = None
        self.timeline, self.said, self.issues, self.due = messages.Timeline(), [], "", 0
        self.scroll, self.width, self.height = Scroll(), 80, 20
        self.hues = {}

    def turn_to(self, role, tab):
        """Show another role or another list, from its end."""
        self.role, self.tab, self.scroll, self.listed, self.due = role, tab, Scroll(), None, 0

    # What stands in the large column

    def read(self):
        """Take in what is new. Messages arrive one by one. The other lists are made again."""
        began, s = time.monotonic(), self.watch.s
        if not s or self.watch.error or began < self.due and s["receipt"] == self.seen:
            return
        self.seen = s["receipt"]
        if self.run is None:
            self.run = s["run"]
            self.role = next((role for role, turn in s["active"].items() if turn["status"] == "held"), None)
        try:
            self.source = self.source or messages.JobMessages(messages.Observed(self.watch.root), handoffs=True)
            found = self.source()
            self.said += [(msg, Entry(partial(self._message, msg, late))) for msg, late in self.timeline.merge(found)]
            wanted = self.tab, self.role, len(self.said) if self.tab == "messages" else s["receipt"]
            if self.listed != wanted:
                lists = {"messages": self._messages, "notes": self._notes, "log": self._log}
                self.scroll.show(list(lists[self.tab]()))
                self.listed = wanted
            self.issues = " ".join(f"{name}={count}" for name, count in sorted(found.issues.items()))
        except UNREADABLE as exc:
            self.source, self.issues = None, reason(exc)
        self.due = later(began)

    def _messages(self):
        """What the chosen role said and was told. The operator speaks to the lead in place of an arbiter."""
        before = None
        for msg, entry in self.said:
            if self.role in (None, msg.role, getattr(msg, "recipient", "lead" if msg.role == "operator" else None)):
                if before == "progress" != msg.phase:
                    entry = Entry(lambda width, entry=entry: ["", *entry.rows(width)])
                before = msg.phase
                yield entry

    def _message(self, msg, late, width):
        """Progress stays small. Whatever counts stands below a heading."""
        when, to = moment(msg.time), getattr(msg, "recipient", None)
        used = len(when) + len(msg.role) + 4
        if msg.phase == "progress" and used < width // 2:
            first, *more = markdown.render(msg.text, width - used, True)
            return [f"{paint(when, DIM)}  {self._name(msg.role)}  {first}", *(" " * used + row for row in more)]
        about = [msg.handoff if to else paint("FINAL" if msg.phase == "final" else msg.phase, BOLD),
                 "LATE" if late else "", (msg.segment or "").replace("round-", "round "),
                 f"turn {msg.turn}" if msg.turn else ""]
        who = self._name(msg.role) + (f" -> {self._name(to)}" if to else "")
        return self._block(when, who, about, msg.text, width)

    def _block(self, when, who, about, text, width):
        rows = markdown.render(text, max(2, width - 2), True) if text else []
        return ["  ".join([paint(when, DIM), who, *filter(None, about)]), *("  " + row for row in rows), ""]

    def _name(self, role, shown=None):
        """A role in a color of its own, which it keeps when others join."""
        return paint(shown or role, self.hues.setdefault(role, layout.HUES[len(self.hues) % len(layout.HUES)]))

    def _notes(self):
        """What the operator wrote. A question only shows by its ID, like in every other view."""
        rows = views.notes(self.watch.files, self.role)
        rows += [dict(question=key, role=item["role"], state=item["status"], at=item["at"])
                 for key, item in self.watch.s["asks"].items() if self.role in (None, item["role"])]
        return [Entry(partial(self._note, row)) for row in sorted(rows, key=lambda row: row["at"])]

    def _note(self, row, width):
        """How far a note, a steer, an interrupt or a question has got."""
        kind = next(kind for kind in ("question", "interrupt", "note") if kind in row)
        about = [paint(row["state"], BOLD), "verified" if row.get("verified") else "", row.get("about", ""),
                 f"turn {row['turn']}" if kind == "interrupt" else "",
                 f"from {row['by']}" if row.get("by", "operator") != "operator" else ""]
        head = f"{'steer' if row.get('steer') else kind} {clean(row[kind] or '')}".strip()
        text = messages.visible_text(row["text"]) if "text" in row else ""
        return self._block(moment(row["at"]), f"{head} to {self._name(row['role'])}", about, text, width)

    def _log(self):
        """The events of the job, one row each."""
        return [Entry(partial(self._event, row)) for row in views.log(self.watch.files, role=self.role)]

    @staticmethod
    def _event(row, width):
        about = [f"turn {row['turn']}.{row['attempt']}" if "turn" in row else ""]
        about += [row.get(key) for key in ("choice", "key", "note", "effort")]
        about += [" ".join(row.get(key, ())) for key in ("workers", "told", "notes", "heard")]
        about += [key for key in ("backup", "unreadable", "stopped", "proven", "steer") if row.get(key)]
        line = f"  {row['seq']:>4}  {row['event']:<9}  {row.get('role', ''):<10}  " + "  ".join(filter(None, about))
        return layout.fold(moment(row["at"]) + clean(line), width)

    # The window

    def head(self):
        """What kind of job this is, and where it stands."""
        view = self.watch.view or {}
        return [self.watch.name, view.get("kind", ""), self.watch.state,
                f"round {view['round']}" if "round" in view else f"step {view['step']}" if "step" in view else "",
                "pausing" if view.get("paused") and self.watch.state != "paused" else ""]

    def body(self, width, height, now):
        self.height = height
        if not self.watch.s or self.zoomed or height < 6:
            return self._column(width, height)
        seats = len(self.watch.roles()) + 1
        if width < WIDE:
            above = self._roles(width, min(seats, height // 3), now, models=width >= 60)
            return above + self._column(width, height - len(above))
        side = min(38, width // 3)
        facts = [paint(row, DIM) for line in self.watch.facts(self.role) for row in layout.fold(line, side - 1)]
        facts = facts[:max(0, height - 1 - min(seats, height // 2))]
        left = self._roles(side, height - len(facts) - 1, now)
        left += [""] * (height - len(facts) - len(left)) + facts
        return [f"{fit(role, side)} {paint('|', DIM)} {row}" for role, row in zip_longest(
            left, self._column(width - side - 3, height), fillvalue="")]

    def _roles(self, width, height, now, models=False):
        """One row for each role. The first stands for all of them, and for the job."""
        roles = [None, *self.watch.roles()]
        at = roles.index(self.role) if self.role in roles else 0
        size = min(20, max(len(role or "everyone") for role in roles))
        rows = []
        for role in roles:
            mark, words, style = self.watch.condition(role, now) if role else (" ", "", None)
            name = f"{(role or 'everyone')[:size]:<{size}}"
            model = " " * max(2, 24 - len(words)) + self.watch.profile(role) if models and role else ""
            rows.append(paint(fit(f"{mark} {name}  {words}{model}", width), REVERSE) if role == self.role else
                        f"{paint(mark, style)} {self._name(role, name) if role else paint(name, BOLD)}  "
                        f"{paint(words, style)}{model}")
        first = max(0, min(at - height // 2, len(rows) - height))
        return rows[first:first + height]

    def _column(self, width, height):
        """The messages, the notes or the log, below a row that says which of them it is."""
        self.width = width
        rows = self.scroll.rows(width, height - 1)
        hint = f"{self.scroll.newer} newer, press End" if self.scroll.newer else (
            "press End to follow" if self.scroll.top else "")
        if self.watch.error:
            hint = ""
        elif self.listed is None:
            rows = ["", paint("Reading", DIM)]
        elif not self.scroll.entries:
            rows = ["", paint(self.NOTHING[self.tab].format(f" to {self.role}" if self.role else ""), DIM)]
        tabs = " ".join(paint(f" {tab} ", REVERSE if tab == self.tab else DIM) for tab in self.TABS)
        return [f"{tabs}  {paint(clean(self.issues) or hint, WARN)}", *rows[:max(0, height - 1)]]

    def press(self, key):
        roles, page = [None, *self.watch.roles()], max(1, self.height - 3)
        at = roles.index(self.role) if self.role in roles else 0
        steps = {"pageup": -page, "b": -page, "pagedown": page, " ": page, "k": -1, "j": 1}
        if key in ("up", "down"):
            role = roles[min(len(roles) - 1, max(0, at + (1 if key == "down" else -1)))]
            if role != self.role:
                self.turn_to(role, self.tab)
        elif key in ("tab", "backtab"):
            to = self.TABS.index(self.tab) + (1 if key == "tab" else -1)
            self.turn_to(self.role, self.TABS[to % len(self.TABS)])
        elif key in steps:
            self.scroll.move(steps[key], self.width)
        elif key == "home":
            self.scroll.start()
        elif key == "end":
            self.scroll.follow()
        elif key == "z":
            self.zoomed = not self.zoomed


class Task:
    """One action, carried out beside the screen, because it may take a while."""

    def __init__(self, action, page, call, wake):
        self.action, self.page, self.call, self.wake = action, page, call, wake
        self.events = []
        self.name = "Looking at the evidence" if action.look else action.title.rstrip("?")
        self.done, self.result, self.error, self.began = False, None, None, time.monotonic()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            self.result = self.call(self.events)
        except BaseException as exc:    # An adapter may even try to exit.
            self.error = exc
        self.done = True
        self.wake()


class Tui:
    """The jobs in a directory, or a single one. A test puts something else in place of the screen."""

    def __init__(self, path, screen, *, opened=Job, clock=time.time):
        self.path, self.screen, self.opened, self.clock = Path(path).resolve(), screen, opened, clock
        require(self.path.is_dir(), f"There is no directory {clean(path)}")
        self.release = package_release()
        self.single = os.path.exists(self.path / "journal.sqlite")
        self.watches, self.chosen, self.scan = {}, None, 0
        self.page = self.dialog = self.task = self.notice = None
        self.texts = {}         # editors by (directory, run, title), until their text has got where it should
        self.help = self.asked = self.over = False
        if self.single:
            self.watches[self.path] = Watch(self.path)
            self.page = Page(self.watches[self.path])

    def run(self):
        while not self.over:
            if not (self.page and self.page.run):
                self.draw()     # The first look at a long job takes a moment. Say so.
            self.read()
            self.draw()
            for key in self.screen.keys(self.patience()):
                self.press(key)

    # Reading

    def _watched(self):
        """The open job first, even if its directory is gone, and then the one that waits the longest."""
        first = [self.page.watch] if self.page else []
        return first + sorted((watch for watch in self.watches.values() if watch not in first),
                              key=lambda watch: watch.due)

    def patience(self):
        due = min([watch.due for watch in self._watched()] + ([self.page.due] if self.page else []), default=0)
        return min(1, max(0.05, due - time.monotonic()))

    def read(self):
        """Look at what may have changed, but stop before the keys feel slow.

        The open job is read once a second. The others share twenty looks in that time.
        """
        if self.task and self.task.done:
            self._finish()
        began = time.monotonic()
        if not self.single and began >= self.scan:
            self._look()
        for watch in self._watched():
            opened = self.page and self.page.watch is watch
            if watch.due <= time.monotonic() and watch.read(1 if opened else max(1, len(self.watches) / 20)):
                self.screen.bell()
            if opened:
                if self.page.run and self.page.run != watch.s["run"]:
                    self.page, self.dialog = Page(watch), None
                    self.notice = "Another job is here now. Choose again.", WARN
                self.page.read()
            if time.monotonic() - began > 0.1:
                break

    def _look(self):
        """Find the jobs directly below the directory, like the command jobs."""
        try:
            found = [path for path in sorted(self.path.iterdir()) if os.path.exists(path / "journal.sqlite")]
        except OSError:
            found = []
        self.watches = {path: self.watches.get(path) or Watch(path) for path in found}
        if self.chosen not in self.watches:
            self.chosen = found[0] if found else None
        self.scan = time.monotonic() + 2

    # Drawing

    def draw(self):
        self.screen.draw(*self.frame(*self.screen.size()))

    def frame(self, width, height):
        """Return the rows of the window, and the place of the cursor if there is one."""
        if width < SMALLEST[0] or height < SMALLEST[1]:
            return ["The window is too small"], None
        rows, now = self._head(width, height), self.clock()
        foot, cursor = self._foot(width, height)
        room = height - len(rows) - len(foot)
        rows += self._help(width) if self.help else self.page.body(width, room, now) if self.page else (
            self._jobs(width, room, now))
        rows = rows[:height - len(foot)]
        rows += [""] * (height - len(foot) - len(rows))
        return rows + foot, cursor and (len(rows) + cursor[0], cursor[1])

    def _head(self, width, height):
        """The title, and below it what the open job waits for."""
        page = self.page
        others = sum(watch.needs for watch in self.watches.values() if not page or watch is not page.watch)
        words = page.head() if page else [clean(self.path.name), plural(len(self.watches), "job")]
        right = (f"{others} other{'s' if others > 1 else ''} need{'' if others > 1 else 's'} you   " if page else
                 f"{others} need{'' if others > 1 else 's'} you   ") if others else ""
        right += datetime.fromtimestamp(self.clock(), timezone.utc).strftime("%H:%M:%SZ ")
        rows = [paint(fit(" " + "   ".join(filter(None, words)), max(0, width - len(right))) + right, REVERSE)]
        if page and not self.help:
            lines = [row for line in page.watch.waits() for row in layout.fold(line, width - 1)]
            style = BAD if page.watch.state in ("held", "unreadable") else BOLD
            rows += [" " + paint(row, style) for row in lines[:height // 6]]
        return rows

    def _foot(self, width, height):
        """What is asked, what came of the last action, and the keys that work now."""
        rows, cursor = self.dialog.rows(width, (height - 2) // 2) if self.dialog else ([], None)
        if self.dialog:
            rows, cursor = [paint(" " * width, UNDERLINE), *rows], cursor and (cursor[0] + 1, cursor[1])
        notice = self.notice
        if self.task:
            leaving = " Leaving after this." if self.asked else ""
            notice = f"{self.task.name}, {span(time.monotonic() - self.task.began)}.{leaving}", BOLD
        said = layout.fold(notice[0], width)[:1 if self.dialog else height // 3] if notice else []
        hints = self.dialog.hints if self.dialog else "Any key goes back" if self.help else (
            f"Enter actions   ? help   q {'leave' if self.single else 'back'}   Up/Down role   "
            "Tab messages, notes, log   PgUp/PgDn scroll" if self.page else
            "Enter open   ? help   q leave   Up/Down job   n next that needs you")
        return [*rows, *(paint(row, notice[1]) for row in said), paint(fit(hints, width), DIM)], cursor

    @staticmethod
    def _help(width):
        rows = [""]
        for keys, about in HELP:
            first, *more = layout.fold(about, width - 14)
            rows += [f"  {paint(f'{keys:<10}', BOLD)}  {first}", *(" " * 14 + row for row in more)]
        return rows

    def _jobs(self, width, height, now):
        """One row for each job, with what it waits for or who is at work."""
        if not self.watches:
            return ["", " There are no jobs here yet. cluster-arc create makes one."]
        watches = list(self.watches.values())
        size = min(30, max(len(watch.name) for watch in watches))
        rows = []
        for watch in watches:
            busy = [(role, *watch.condition(role, now)) for role in watch.roles()] if watch.view else []
            about = "; ".join(watch.waits()) or ", ".join(
                f"{role} {words}" for role, mark, words, _ in busy if mark != " ")
            row = (f"{'!' if watch.needs else ' '} {watch.name[:size]:<{size}}  "
                   f"{watch.view['kind'] if watch.view else '':<4}  {watch.state:<10}  {about}")
            rows.append(paint(fit(row, width), REVERSE if watch.root == self.chosen else
                              BOLD if watch.needs else ""))
        at = list(self.watches).index(self.chosen)
        first = max(0, min(at - height // 2, len(rows) - height))
        return rows[first:first + height]

    # Keys

    def press(self, key):
        if self.over:
            return
        if isinstance(key, Paste):
            if isinstance(self.dialog, Editor):
                self.dialog.insert(key)
            return      # Even a literal "esc" is text.
        self.notice, self.asked = None, self.asked and key in ("q", "ctrl-c")
        if key == "ctrl-l":
            self.screen.redraw()
        elif key == "ctrl-z":
            if not self.task:       # It could stop while it holds a lock that others wait for.
                self.screen.suspend()
        elif self.help:
            self.help = False
        elif self.dialog:
            self._answer(key)
        elif key == "ctrl-c" or key == "q" and (self.single or not self.page):
            self.leave()
        elif key in ("q", "esc", "left"):
            self.page = self.page if self.single else None
        elif key == "?":
            self.help = True
        elif key == "n":
            self._next()
        elif self.page and key == "enter":
            self.open_menu()
        elif self.page:
            self.page.press(key)
        elif self.watches:
            self._choose_job(key)

    def leave(self):
        """Go, but neither cut an action off nor lose a text without a word. Asked twice, go at once."""
        unsent = [title for (_, _, title), editor in self.texts.items() if editor.text.strip()]
        if self.asked or not (self.task or unsent):
            self.over = True
        elif not self.task:
            self.notice = f"You have not sent this: {', '.join(unsent)}. Leave again to forget it.", WARN
        self.asked = True

    def _choose_job(self, key):
        paths = list(self.watches)
        steps = {"up": -1, "k": -1, "down": 1, "j": 1, "pageup": -10, "b": -10, "pagedown": 10, " ": 10,
                 "home": -len(paths), "end": len(paths)}
        if key in steps:
            self.chosen = paths[min(len(paths) - 1, max(0, paths.index(self.chosen) + steps[key]))]
        elif key in ("enter", "right"):
            self.open(self.chosen)

    def _next(self):
        """Go to the next job that needs somebody, and from the last one to the first."""
        paths, now = list(self.watches), self.page.watch.root if self.page else self.chosen
        at = paths.index(now) if now in paths else -1
        for path in [*paths[at + 1:], *paths[:max(0, at)]]:
            if self.watches[path].needs:
                self.chosen = path
                return self.open(path) if self.page else None
        self.notice = "No other job needs you.", BOLD

    def open(self, path):
        self.chosen, self.page, self.watches[path].due = path, Page(self.watches[path]), 0

    # Actions

    def open_menu(self):
        """Offer what can be done now, with the turn and the decision that are on the screen."""
        page, watch = self.page, self.page.watch
        if self.task:
            self.notice = f"Wait until this is done: {self.task.name}.", WARN
            return
        if watch.error or not page.run:
            self.notice = "This job cannot be read, so there is nothing to choose.", BAD
            return
        try:
            actions = offered(watch.files, watch.s, watch.view, page.role)
        except UNREADABLE as exc:
            self.notice = reason(exc), BAD
            return
        if not actions:
            self.notice = f"There is nothing to do{' for ' + page.role if page.role else ''} now.", BOLD
            return
        self._choose_among(f"{page.role}, {watch.condition(page.role, self.clock())[1]}" if page.role else
                           f"{watch.name}, {watch.state}", actions)

    def _choose_among(self, title, actions):
        self.dialog = Menu(title, [(action.letter, action.name, action.about, partial(self.choose, action))
                                   for action in actions])

    def choose(self, action):
        """Ask for whatever an action still needs before it can be carried out."""
        if action.look:
            self.carry(action)
        elif action.among:
            self._choose_among(action.title, action.among)
        elif action.text:
            key = self.page.watch.root, self.page.run, action.title
            self.dialog = editor = self.texts.setdefault(key, Editor(
                action.title, line=action.text == "line", empty=action.empty))
            editor.more, editor.options, editor.act = action.more, action.profiles, partial(
                self._send, action, editor)
        else:   # "no" comes first to hand, so that a second Enter by accident does nothing.
            self.dialog = Menu(action.title, [("y", "yes", "", partial(self.carry, action)),
                                              ("n", "no", "", lambda: None)], action.more, at=1)

    def _answer(self, key):
        """Give a key to the menu or the editor that is open."""
        if key in ("esc", "ctrl-c") or key in ("q", "left") and not isinstance(self.dialog, Editor):
            self.dialog = None
        elif act := self.dialog.press(key):
            self.dialog = None
            act()

    def _send(self, action, editor):
        text = editor.text.strip() if editor.line else editor.text
        self.carry(action, text, *([editor.option] if editor.options else []))

    def carry(self, action, *given):
        """Carry an action out on the job that is open, if it is still what was on the screen."""
        root, run = self.page.watch.root, self.page.run

        def call(events):
            require(package_release() == self.release,
                    "Cluster Arc has changed since you opened this window. Leave and open it again")
            job = self.opened(root, expect=action.expect, notify=events.append)
            state = job.state()
            require(state["run"] == run, "Another job is here now. Choose again")
            if action.turn:
                role = action.turn["role"]
                now = state["active"].get(role) or {}
                require((now.get("id"), now.get("status")) == (action.turn["id"], action.turn["status"]),
                        f"{role} has moved on since you looked, so nothing was done")
            # Recheck under the journal lock, including when a retry keeps the same turn number.
            job.expect = action.expect or state["receipt"]
            found = (action.look or action.call)(job, *given)
            stuck = [event["reason"] for event in events if event.get("event") == "driver not started"]
            return found if isinstance(found, Action) else stuck

        self.task = Task(action, self.page, call, self.screen.wake)

    def _finish(self):
        """Say what came of an action, or go on with what its evidence allows."""
        task, self.task = self.task, None
        action, here = task.action, self.page is task.page
        place = "" if here else f"{task.page.watch.name}: "
        key = task.page.watch.root, task.page.run, action.title
        if task.error and any("seq" in event for event in task.events):
            # A note, for example, can be committed before writing to a running agent's inbox fails.
            self.texts.pop(key, None)
            self.notice = f"{place}Already recorded. Check the log before acting again. {reason(task.error)}", WARN
            self.asked = False
        elif task.error:
            kept = " Your text is kept." if key in self.texts and self.texts[key].text.strip() else ""
            self.notice, self.asked = (f"{place}{reason(task.error)}{kept}", BAD), False
        elif isinstance(task.result, Action):
            if here:
                self.help = False
                self.choose(task.result)
            else:
                self.notice = f"{place}nothing was done, because you left before the question: {action.title}", WARN
        else:
            self.texts.pop(key, None)
            self.notice = (f"{place}{action.said} But no driver started: {diagnostic(task.result[0])}.", WARN) if (
                task.result) else (place + action.said, GOOD)
        for watch in self._watched():
            watch.due = 0       # Show at once what has changed.
        if self.asked:
            self.asked = False
            self.leave()


def show(path):
    """Open the terminal, and give it back whatever happens."""
    screen = Screen()
    tui = Tui(path, screen)
    with screen:
        tui.run()
