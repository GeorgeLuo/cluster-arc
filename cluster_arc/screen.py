"""A whole terminal window. Rows go out, keys come in, and afterwards everything is as it was.

The message viewer lays out styled rows and knows how wide each character is. This puts such rows
on the screen, with the few escape sequences that all terminals have in common. So it needs
neither curses nor a terminfo entry on the machine. A row is only written if it has changed.
"""
import codecs
from contextlib import suppress
import os
import re
import select
import signal
import sys
import tempfile
import termios
import tty

from . import layout
from .messages import visible_text
from .records import require

_STYLE = re.compile(r"(\x1b\[[0-9;]*m)")
_COLOR = re.compile(r"[349][0-7]|10[0-7]")
_ENTER = "\x1b[?1049h\x1b[?2004h\x1b[?25l"      # a screen of its own, marked pastes, no cursor
_LEAVE = "\x1b[0m\x1b[?25h\x1b[?2004l\x1b[?1049l"
_PASTE, _PASTED = "\x1b[200~", "\x1b[201~"
_KEY = re.compile(r"\x1b{1,2}(?:\[([0-9;<=>?]*)[ -/]*([@-~])|O([ -~]))")
_BEGUN = re.compile(r"\x1b{1,2}(?:\[[0-9;<=>?]*[ -/]*|O)?")
_FINAL = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end", "M": "enter",
          "Z": "backtab"}
_NUMBER = {"1": "home", "3": "delete", "4": "end", "5": "pageup", "6": "pagedown", "7": "home", "8": "end"}
_CONTROL = {"\r": "enter", "\n": "enter", "\t": "tab", "\x7f": "backspace", "\x08": "backspace"}


def clip(row, width):
    """Cut a styled row to a number of cells. Return it with the cells that it takes."""
    if row.isascii() and "\x1b" not in row:
        return row[:width], min(len(row), width)
    kept, used = [], 0
    for piece in _STYLE.split(row):
        if piece.startswith("\x1b"):
            kept.append(piece)
            continue
        for at, char in enumerate(piece):
            size = layout.cells(char)
            if used + size > width:
                return "".join(kept) + piece[:at] + "\x1b[0m", used
            used += size
        kept.append(piece)
    return "".join(kept), used


def fit(row, width):
    """Cut or fill a styled row to exactly a number of cells."""
    row, used = clip(row, width)
    return row + " " * (width - used)


def monochrome(row):
    """Take the colors out of a row. Bold, dim and reversed text stay, since they carry meaning."""
    def keep(style):
        codes = [code for code in style[0][2:-1].split(";") if not _COLOR.fullmatch(code)]
        return f"\x1b[{';'.join(codes)}m" if codes else ""
    return _STYLE.sub(keep, row)


class Paste(str):
    """Text that was pasted. It never acts as a key, whatever it says."""


class Keys:
    """Read what a terminal sends. A character stands for itself, and any other key has a name."""

    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.text = ""      # the beginning of something that has not arrived completely

    @property
    def pasting(self):
        return self.text.startswith(_PASTE)

    def feed(self, raw):
        """Return the keys that are complete. An escape waits, since it may begin a longer sequence."""
        text, at, found = self.text + self.decoder.decode(raw), 0, []
        while at < len(text):
            if text.startswith(_PASTE, at):
                end = text.find(_PASTED, at)
                if end < 0:
                    break
                found.append(Paste(text[at + len(_PASTE):end]))
                at = end + len(_PASTED)
            elif text[at] != "\x1b":
                char, at = text[at], at + 1
                found.append(_CONTROL.get(char) or (char if char >= " " else f"ctrl-{chr(ord(char) + 96)}"))
            elif key := _KEY.match(text, at):
                number, final, short = key.groups()
                name = _NUMBER.get(number.partition(";")[0]) if final == "~" else _FINAL.get(final or short)
                found += [name] if name else []
                at = key.end()
            elif _BEGUN.fullmatch(text, at):
                break
            else:
                at += 2     # Alt with a character, which nothing here uses
        self.text = text[at:]
        return found

    def flush(self):
        """Nothing has followed for a while. So an escape was the key itself, and not a beginning."""
        text, pasted, self.text = self.text, self.pasting, ""
        if pasted:
            return [Paste(text[len(_PASTE):])]
        return ["esc"] if text.strip("\x1b") == "" and text else []


class Screen:
    """The terminal of this process, for as long as the with block lasts."""

    def __init__(self):
        require(os.isatty(0) and os.isatty(1) and os.environ.get("TERM", "dumb") != "dumb",
                "The tui needs a terminal. Without one, use jobs, status and messages")
        self.color = not os.environ.get("NO_COLOR")
        self.decoder = Keys()
        self.window, self.drawn, self.cursor, self.stale = None, {}, None, True

    def __enter__(self):
        self.before = termios.tcgetattr(0)
        self.pipe = os.pipe()       # Signals and other threads end a wait through this.
        for end in self.pipe:
            os.set_blocking(end, False)
        self.handlers = {number: signal.signal(number, handler) for number, handler in (
            (signal.SIGWINCH, lambda *_: None), (signal.SIGCONT, self._continued),
            (signal.SIGTERM, signal.default_int_handler), (signal.SIGHUP, signal.default_int_handler))}
        self.wakeup = signal.set_wakeup_fd(self.pipe[1], warn_on_full_buffer=False)
        # An adapter may run in this process and start others. What they print must not land on the
        # screen, and they must not take keys away. So nobody else gets to see the terminal.
        self._flush()
        self.spill = tempfile.TemporaryFile()
        self.keyboard, self.tty, self.errors = (os.dup(stream) for stream in range(3))
        with open(os.devnull, "rb") as nothing:
            os.dup2(nothing.fileno(), 0)
        for stream in (1, 2):
            os.dup2(self.spill.fileno(), stream)
        self._begin()
        return self

    def __exit__(self, *_):
        self._end()
        signal.set_wakeup_fd(self.wakeup)
        for number, handler in self.handlers.items():
            signal.signal(number, handler)
        self._flush()
        kept = self.keyboard, self.tty, self.errors
        for stream, terminal in enumerate(kept):
            os.dup2(terminal, stream)
        self.spill.seek(0)
        with suppress(OSError):
            output = self.spill.read(1 << 16).decode("utf-8", "replace")
            if output.strip():
                os.write(2, (visible_text(output).rstrip() + "\n").encode())
        self.spill.close()
        for end in (*kept, *self.pipe):
            os.close(end)

    @staticmethod
    def _flush():
        for stream in (sys.stdout, sys.stderr):
            with suppress(OSError, ValueError):
                stream.flush()

    def _begin(self):
        tty.setraw(self.keyboard, termios.TCSAFLUSH)
        self._write(_ENTER)
        self.window, self.cursor, self.stale = None, None, False

    def _end(self):
        # The window may be gone already. Then there is nothing left to put back.
        with suppress(OSError):
            self._write(_LEAVE)
        with suppress(termios.error):
            termios.tcsetattr(self.keyboard, termios.TCSAFLUSH, self.before)

    def _continued(self, *_):
        self.stale = True

    def _write(self, text):
        raw = text.encode("utf-8", "replace")
        while raw:
            raw = raw[os.write(self.tty, raw):]

    def size(self):
        """Columns and rows of the window. Someone may have changed it since the last time."""
        columns, rows = os.get_terminal_size(self.tty)
        return columns or 80, rows or 24

    def redraw(self):
        """Forget what is on the screen, in case another program has written over it."""
        self.window = None

    def draw(self, rows, cursor=None):
        """Show rows from the top down, and the cursor at (row, column) if there is one."""
        if self.stale:
            self._begin()
        window, out = self.size(), []
        if window != self.window:
            self.window, self.drawn = window, {}
            out.append("\x1b[0m\x1b[2J")
        for number in range(window[1]):
            row = rows[number] if number < len(rows) else ""
            if self.drawn.get(number, "") != row:
                self.drawn[number] = row
                row, used = clip(row if self.color else monochrome(row), window[0])
                # After a full row the cursor still stands on the last cell, so nothing is erased.
                out.append(f"\x1b[{number + 1};1H{row}\x1b[0m" + ("\x1b[K" if used < window[0] else ""))
        if out or cursor != self.cursor:
            self.cursor = cursor
            out.append(f"\x1b[{cursor[0] + 1};{cursor[1] + 1}H\x1b[?25h" if cursor else "")
            self._write("\x1b[?25l" + "".join(out))

    def bell(self):
        self._write("\a")

    def wake(self):
        """End the current wait for keys. Any thread may call this."""
        with suppress(OSError):
            os.write(self.pipe[1], b"!")

    def keys(self, timeout):
        """Return what was typed. A signal, wake() and the timeout end the wait with nothing."""
        ready, _, _ = select.select([self.keyboard, self.pipe[0]], [], [], timeout)
        if self.pipe[0] in ready:
            with suppress(OSError):
                os.read(self.pipe[0], 1 << 12)
        found = []
        while self.keyboard in ready:
            try:
                raw = os.read(self.keyboard, 1 << 16)
            except OSError:
                raw = b""
            if not raw:
                raise KeyboardInterrupt     # The window was closed.
            found += self.decoder.feed(raw)
            if not self.decoder.text:
                break
            # Only time tells the escape key from the beginning of a sequence.
            ready, _, _ = select.select([self.keyboard], [], [], 2 if self.decoder.pasting else 0.05)
            if not ready:
                found += self.decoder.flush()
        return found

    def suspend(self):
        """Give the terminal back and stop, as Ctrl-Z does elsewhere. The shell goes on with fg."""
        self._end()
        os.kill(0, signal.SIGTSTP)
        self.stale = True
