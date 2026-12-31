"""A real pseudo-terminal, and a small screen for it that takes nothing it does not know.

A program runs in it like in a shell with job control. What it prints ends up on a grid of cells, so
that a test sees what a person would. A sequence that this terminal does not know is an error, and
so is a character behind the last column, because real terminals disagree about those.
"""
import codecs
import fcntl
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
import unicodedata

PACKAGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SEQUENCE = re.compile(r"\x1b(?:\[([?]?)([0-9;]*)([@-~])|[^\[])")
_PARTIAL = re.compile(r"\x1b(?:\[[?]?[0-9;]*)?")
# What a shell does for one program: put it in the foreground, notice that it stopped, and go on.
_SHELL = """
import fcntl, os, signal, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
signal.signal(signal.SIGTTOU, signal.SIG_IGN)
program = os.fork()
if not program:
    os.setpgid(0, 0)
    os.tcsetpgrp(0, os.getpid())
    signal.signal(signal.SIGTTOU, signal.SIG_DFL)
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
print("program", program, flush=True)
while True:
    _, status = os.waitpid(program, os.WUNTRACED)
    os.tcsetpgrp(0, os.getpgrp())
    if not os.WIFSTOPPED(status):
        print("exit", os.waitstatus_to_exitcode(status), flush=True)
        input()
        break
    print("stopped", flush=True)
    input()
    os.tcsetpgrp(0, program)
    os.killpg(program, signal.SIGCONT)
"""


def width(char):
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


class Display:
    """Cells of (character, style). A wide character leaves an empty cell behind it."""

    def __init__(self, columns, rows):
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.modes, self.bells, self.rest, self.style = {25}, 0, "", ""
        self.columns, self.rows = columns, rows
        self.grids = {False: self.blank(), True: self.blank()}
        self.row = self.column = 0
        self.kept = 0, 0        # where the cursor was before a program took the whole window

    def blank(self):
        return [[(" ", "")] * self.columns for _ in range(self.rows)]

    @property
    def full(self):
        """Whether a program has the whole window, with a screen of its own."""
        return 1049 in self.modes

    @property
    def grid(self):
        return self.grids[self.full]

    def resize(self, columns, rows):
        for grid in self.grids.values():
            grid[:] = [(row + [(" ", "")] * columns)[:columns] for row in grid][:rows]
            grid += [[(" ", "")] * columns for _ in range(rows - len(grid))]
        self.columns, self.rows = columns, rows
        self.row, self.column = min(self.row, rows - 1), min(self.column, columns - 1)

    def text(self):
        return ["".join(char for char, _ in row).rstrip() for row in self.grid]

    def styled(self, text):
        """The styles of the first place where a text stands."""
        for row in self.grid:
            at = "".join(char or "\0" for char, _ in row).find(text)
            if at >= 0:
                return {style for _, style in row[at:at + len(text)]}
        raise AssertionError(f"{text!r} is not on the screen")

    def feed(self, raw):
        text, at = self.rest + self.decoder.decode(raw), 0
        while at < len(text):
            if text[at] != "\x1b":
                self._put(text[at])
                at += 1
            elif found := _SEQUENCE.match(text, at):
                self._obey(*found.groups(), found[0])
                at = found.end()
            elif _PARTIAL.fullmatch(text, at):
                break
            else:
                raise AssertionError(f"unknown sequence {text[at:at + 12]!r}")
        self.rest = text[at:]

    def _put(self, char):
        if char == "\a":
            self.bells += 1
        elif char == "\r":
            self.column = 0
        elif char == "\n":
            assert not self.full, "a full screen must not scroll"
            self.row += 1
            if self.row == self.rows:
                self.grid[:] = [*self.grid[1:], [(" ", "")] * self.columns]
                self.row -= 1
        else:
            assert char.isprintable(), f"unexpected control character {char!r}"
            size = width(char)
            if not size:
                return
            if self.column + size > self.columns:
                assert not self.full, "text behind the last column"
                self._put("\r")
                self._put("\n")
            self.grid[self.row][self.column] = char, self.style
            if size == 2:
                self.grid[self.row][self.column + 1] = "", self.style
            self.column += size

    def _obey(self, private, numbers, final, whole):
        codes = [int(number or 0) for number in (numbers or "").split(";")]
        if private and final in "hl":
            assert set(codes) <= {25, 1049, 2004}, f"unknown mode {whole!r}"
            (self.modes.update if final == "h" else self.modes.difference_update)(codes)
            if codes == [1049] and final == "h":
                self.grids[True], self.kept = self.blank(), (self.row, self.column)
            elif codes == [1049]:
                self.row, self.column = self.kept
        elif final == "H":
            self.row, self.column = (max(1, code) - 1 for code in (*codes, 1)[:2])
            assert self.row < self.rows and self.column < self.columns, f"outside the window: {whole!r}"
        elif final == "J" and codes == [2]:
            self.grids[self.full] = self.blank()
        elif final == "K" and codes == [0]:
            # At the end of a full row this would erase its last character.
            assert self.column < self.columns, "erased behind the last column"
            self.grid[self.row][self.column:] = [(" ", self.style)] * (self.columns - self.column)
        elif final == "m":
            for code in codes:
                self.style = f"{self.style} {code}".strip() if code else ""
        else:
            raise AssertionError(f"unknown sequence {whole!r}")


class Session:
    """A Python program in a terminal of its own. Leaving the block ends both."""

    def __init__(self, *argv, size=(100, 30), **environ):
        self.display = Display(*size)
        self.master, slave = pty.openpty()
        self._size(size)
        self.before = termios.tcgetattr(self.master)
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": PACKAGE, "PYTHONDONTWRITEBYTECODE": "1",
               "TERM": "xterm", **environ}
        self.shell = subprocess.Popen([sys.executable, "-BSc", _SHELL, "-BS", *argv], stdin=slave, stdout=slave,
                                      stderr=slave, start_new_session=True, env=env)
        os.close(slave)

    def __enter__(self):
        self.program = int(re.search(r"program (\d+)", "\n".join(self.until("program ")))[1])
        return self

    def __exit__(self, *_):
        if self.master is not None:
            self.hang_up()
        self.shell.kill()
        self.shell.wait()

    def hang_up(self):
        """Close the window, as if somebody clicked it away."""
        os.close(self.master)
        self.master = None

    def _size(self, size):
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))

    def resize(self, columns, rows):
        self.read(0.1)
        self.display.resize(columns, rows)
        self._size((columns, rows))

    def type(self, *keys):
        for key in keys:
            os.write(self.master, key.encode() if isinstance(key, str) else key)

    def read(self, seconds):
        """Take what the program prints within some time. Return whether there was anything."""
        if not select.select([self.master], [], [], seconds)[0]:
            return False
        try:
            self.display.feed(os.read(self.master, 1 << 16))
        except OSError:     # Nobody has the other end open any more.
            return False
        return True

    def until(self, found, seconds=30):
        """Read until a text is on the screen, or until a function of its rows says so. Return the rows."""
        test = found if callable(found) else lambda rows: any(found in row for row in rows)
        end = time.monotonic() + seconds
        while not test(self.display.text()):
            if time.monotonic() > end:
                raise AssertionError(f"waited for {found}, but there is\n" + "\n".join(self.display.text()))
            self.read(0.1)
        return self.display.text()

    def restored(self):
        """Whether the terminal is as it was before the program."""
        return termios.tcgetattr(self.master) == self.before and self.display.modes == {25} and not self.display.style
