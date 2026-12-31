"""What a full window is made of: styled rows, a column that scrolls, a menu and an editor.

Nothing here knows about jobs. A menu and an editor lay themselves out with rows(width, height),
which returns the rows and the place of the cursor. press(key) returns what to do next, once that
is decided.
"""
from datetime import datetime, timezone
import re

from . import layout
from .screen import Paste, fit

BOLD, DIM, UNDERLINE, REVERSE, GOOD, WARN, BAD = "1", "2", "4", "7", "32", "33", "1;31"


def paint(text, style):
    return f"\x1b[{style}m{text}\x1b[0m" if text and style else text


def clean(text):
    """One line from anywhere, without anything that a terminal would obey."""
    return "".join(c if c.isprintable() else " " if c.isspace() else "\ufffd" for c in str(text))


def today():
    """The current date in UTC."""
    return datetime.now(timezone.utc).date().isoformat()


class Entry:
    """One thing in a column. It is laid out when it first shows, and again for another width or day."""

    def __init__(self, compose):
        self.compose, self.made, self.kept = compose, None, []

    def rows(self, width):
        if self.made != (width, today()):
            self.made, self.kept = (width, today()), self.compose(width) or [""]
        return self.kept


class Scroll:
    """A window on a long column. Only what shows is laid out, so the length does not matter."""

    def __init__(self):
        self.entries = []
        self.top = None         # (entry, row) that shows first, or None to follow the end
        self.first = (0, 0)     # where the window begins while it follows
        self.known = 0          # how many entries there were when it stopped to follow

    def show(self, entries):
        self.entries = entries
        if self.top and self.top[0] >= len(entries):
            self.top = None

    @property
    def newer(self):
        return len(self.entries) - self.known if self.top else 0

    def rows(self, width, height):
        if self.top:
            at, skip = self.top
            found = []
            while at < len(self.entries) and len(found) <= skip + height:
                found += self.entries[at].rows(width)
                at += 1
            if len(found) > skip + height:
                return found[skip:skip + height]
            self.top = None     # Nothing is left below the window, so follow the end again.
        found, at = [], len(self.entries)
        while at and len(found) < height:
            at -= 1
            found = self.entries[at].rows(width) + found
        cut = max(0, len(found) - height)
        self.first = at, cut
        return found[cut:]

    def move(self, count, width):
        """Scroll by a number of rows. At the end the window follows again."""
        if not self.top:
            if count >= 0 or not self.entries:
                return
            self.known = len(self.entries)
        at, skip = self.top or self.first
        skip += count
        while skip < 0 and at:
            at -= 1
            skip += len(self.entries[at].rows(width))
        while at < len(self.entries) - 1 and skip >= len(self.entries[at].rows(width)):
            skip -= len(self.entries[at].rows(width))
            at += 1
        self.top = at, max(0, skip)

    def start(self):
        if self.entries:
            self.known = self.known if self.top else len(self.entries)
            self.top = 0, 0

    def follow(self):
        self.top = None


class Menu:
    """A few choices. Each has a letter that means the same in every menu, so that hands can learn it."""

    hints = "Up/Down and Enter, or the letter   Esc back"

    def __init__(self, title, items, more="", at=0):
        self.title, self.items, self.more, self.at = title, items, more, at     # (letter, name, about, act)

    def rows(self, width, height):
        head = [paint(row, BOLD) for row in layout.fold(self.title, width)]
        head += layout.fold(self.more, width) if self.more else []
        head = head[:max(0, height - 2)]
        room = height - len(head)
        first = max(0, min(self.at - room // 2, len(self.items) - room))
        size = max(len(name) for _, name, _, _ in self.items)
        rows = [fit(f" {letter}  {name:<{size}}  {about}", width) for letter, name, about, _ in self.items]
        rows[self.at] = paint(rows[self.at], REVERSE)
        return head + rows[first:first + room], None

    def press(self, key):
        if key in ("up", "down"):
            self.at = (self.at + (1 if key == "down" else -1)) % len(self.items)
        elif key == "enter":
            return self.items[self.at][3]
        return next((act for letter, _, _, act in self.items if key == letter), None)


class Editor:
    """A place to write one line or a longer text, and to choose between a few options besides.

    It keeps the text while it is out of sight. Whoever opens it sets more, act and options.
    """

    def __init__(self, title, *, line=False, empty=False):
        self.title, self.line, self.empty = title, line, empty
        self.text, self.at, self.width, self.chosen = "", 0, 80, 0
        self.more, self.act, self.options = "", None, ()

    @property
    def hints(self):
        change = "   Tab other profile" if len(self.options) > 1 else ""
        return ("Enter send" if self.line else "Ctrl-D send   Enter new line") + change + "   Esc back"

    @property
    def option(self):
        return self.options[self.chosen % len(self.options)] if self.options else None

    # The text on the screen

    def _cells(self, start, end):
        return sum(4 if char == "\t" else layout.cells(char) for char in self.text[start:end])

    def _spans(self):
        """Return (start, end) of each row. Long lines break after a space, if there is one."""
        spans, start, used, soft = [], 0, 0, 0
        for at, char in enumerate(self.text):
            size = self._cells(at, at + 1)
            if char == "\n":
                spans.append((start, at))
                start, used, soft = at + 1, 0, at + 1
                continue
            while used + size > self.width and char != " " and at > start:
                cut = soft if soft > start else at
                spans.append((start, cut))
                start, used, soft = cut, self._cells(cut, at), cut
            used += size
            if char == " ":
                soft = at + 1
        return [*spans, (start, len(self.text))]

    def _row(self, spans):
        """Which row has the cursor."""
        return max(row for row, (start, _) in enumerate(spans) if start <= self.at)

    @staticmethod
    def _last(spans, row):
        """The last place in a row. One step further is the first place in the next row."""
        start, end = spans[row]
        return max(start, end - 1) if row + 1 < len(spans) and spans[row + 1][0] == end else end

    def rows(self, width, height):
        title = self.title + (f", profile {self.option}" if self.options else "")
        head = [paint(row, BOLD) for row in layout.fold(title, width)]
        head += layout.fold(self.more, width) if self.more else []
        head = head[:max(0, height - 2)]
        room = height - len(head)
        self.width = max(4, width - 4)      # Room for the margin, and for a cursor behind a full row.
        spans = self._spans()
        row = self._row(spans)
        first = max(0, row - room + 1)
        rows = [paint(" > ", DIM) + self.text[start:end].replace("\t", " " * 4) for start, end in spans]
        column = min(self._cells(spans[row][0], self.at), self.width)
        return head + rows[first:first + room], (len(head) + row - first, 3 + column)

    # Keys

    def insert(self, text):
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if self.line:
            text = text.replace("\n", " ")
        text = "".join(c for c in text if c in "\n\t" or c >= " " and c != "\x7f")
        self.text = self.text[:self.at] + text + self.text[self.at:]
        self.at += len(text)

    def _delete(self, start, end):
        self.text, self.at = self.text[:start] + self.text[end:], start

    def press(self, key):
        text, at = self.text, self.at
        if isinstance(key, Paste) or len(key) == 1:
            self.insert(key)
        elif key == ("enter" if self.line else "ctrl-d"):
            return self.act if self.empty or text.strip() else None
        elif key == "enter":
            self.insert("\n")
        elif key == "tab" and self.options:
            self.chosen += 1
        elif key == "tab" and not self.line:
            self.insert("\t")
        elif key == "backspace":
            self._delete(max(0, at - 1), at)
        elif key == "delete":
            self._delete(at, at + 1)
        elif key == "ctrl-w":
            self._delete(len(re.sub(r"\S*\s*$", "", text[:at])), at)
        elif key == "ctrl-u":
            self._delete(text.rfind("\n", 0, at) + 1, at)
        elif key == "ctrl-k":
            end = text.find("\n", at)
            self._delete(at, len(text) if end < 0 else end)
        elif key in ("left", "right"):
            self.at = min(len(text), max(0, at + (1 if key == "right" else -1)))
        elif key in ("up", "down", "home", "end", "ctrl-a", "ctrl-e"):
            self._go(key)
        return None

    def _go(self, key):
        spans = self._spans()
        row = self._row(spans)
        if key in ("up", "down"):
            column = self.at - spans[row][0]
            row = min(len(spans) - 1, max(0, row + (1 if key == "down" else -1)))
            self.at = min(spans[row][0] + column, self._last(spans, row))
        else:
            self.at = spans[row][0] if key in ("home", "ctrl-a") else self._last(spans, row)
