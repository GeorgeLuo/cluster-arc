import argparse
from io import StringIO
import json
import os
from pathlib import Path
import re
import termios
import unittest
from unittest import mock

from cluster_arc import layout, messages


def message(**changes):
    return messages.Message(**dict(uid="private-id", time="2024-04-01T10:02:03Z", stream="worker",
                                   role="editor", phase="progress", text="Ready.") | changes)


STREAM = [
    message(uid="a", turn=2, step=4, text=(
        "Checking the second section. The outline promises three examples but the draft "
        "contains two.\nOne reference remains.\n")),
    message(uid="b", time="2024-04-01T12:02:07.25+02:00", role="reviewer", phase="final",
            segment="notes", turn=2, text=(
                "Approved with two changes:\n- Move the glossary ahead of the index so that "
                "readers meet each term before they need it.\n- Restore the caption.")),
]
LATE = message(uid="c", time="2024-04-01T10:01:58Z", stream="archive", role="librarian",
               phase="message", text="The source list is ready.")

PLAIN = """\
2024-04-01 10:02:03Z  worker/editor  progress  turn 2  step 4

    Checking the second section. The outline promises three examples but the draft contains two.
    One reference remains.

2024-04-01 10:02:07.250Z  worker/reviewer  FINAL  segment notes  turn 2

    Approved with two changes:
    - Move the glossary ahead of the index so that readers meet each term before they need it.
    - Restore the caption.

2024-04-01 10:01:58Z  archive/librarian  message  LATE

    The source list is ready.
"""

# Also the example in docs/messages.md.
AT_72 = """\
2024-04-01 10:02:03Z  worker/editor  progress  turn 2  step 4

    Checking the second section. The outline promises three examples
    but the draft contains two.
    One reference remains.

2024-04-01 10:02:07.250Z  worker/reviewer  FINAL  segment notes  turn 2

    Approved with two changes:
    - Move the glossary ahead of the index so that readers meet each
      term before they need it.
    - Restore the caption.

2024-04-01 10:01:58Z  archive/librarian  message  LATE

    The source list is ready.
"""

AT_36 = """\
2024-04-01 10:02:07.250Z
    worker/reviewer  FINAL
    segment notes  turn 2

    Approved with two changes:
    - Move the glossary ahead of
      the index so that readers
      meet each term before they
      need it.
    - Restore the caption.
"""


class LayoutTest(unittest.TestCase):
    def show(self, out, *scans, jsonl=False, wait=None):
        """Display each scan of a foreground reader in turn."""
        pending = [messages.Snapshot(list(scan)) for scan in scans]
        err = StringIO()
        self.assertEqual(0, messages.display(
            lambda: pending.pop(0), argparse.Namespace(follow=True, last=None, json=jsonl, role=None),
            out=out, err=err, wait=wait or (lambda _: bool(pending))))
        self.assertEqual(err.getvalue(), "")

    def terminal(self, columns, *scans, env=None, resize=None, **kwargs):
        """Return what a real terminal of this width receives."""
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        termios.tcsetwinsize(slave, (24, columns))
        waits = iter(range(1, len(scans) + 1))

        def wait(_):
            if resize:
                termios.tcsetwinsize(slave, (24, resize))
            return next(waits) < len(scans)

        with (os.fdopen(slave, "w", encoding="utf-8") as out,
              mock.patch.dict(os.environ, env or {"TERM": "xterm"}, clear=True)):
            self.show(out, *scans, wait=wait, **kwargs)
            # One read may return only part of the output, so continue to an end mark.
            print("<end>", end="", file=out, flush=True)
            data = b""
            while not data.endswith(b"<end>"):
                data += os.read(master, 1 << 16)
            return data.removesuffix(b"<end>").decode().replace("\r\n", "\n")

    def test_plain_pipe_is_complete_and_unwrapped(self):
        out = StringIO()
        with mock.patch.dict(os.environ, {"TERM": "xterm", "COLUMNS": "20"}):
            self.show(out, STREAM, [LATE])
        self.assertEqual(out.getvalue(), PLAIN)
        self.assertNotIn("private-id", out.getvalue())

    def test_terminal_wraps_and_color_is_only_decoration(self):
        text = self.terminal(72, STREAM, [LATE])
        self.assertEqual(re.sub(r"\x1b\[[0-9;]+m", "", text), AT_72)
        guide = Path(__file__).parents[1] / "docs" / "messages.md"
        self.assertIn(f"```text\n{AT_72}```\n", guide.read_text(encoding="utf-8"))
        for part in ("\x1b[1;36mworker/editor\x1b[0m", "\x1b[1;33mworker/reviewer\x1b[0m",
                     "\x1b[1;35marchive/librarian\x1b[0m", "\x1b[1mFINAL\x1b[0m",
                     "\x1b[1mLATE\x1b[0m"):
            self.assertEqual(text.count(part), 1)
        self.assertEqual(text.count("\x1b"), 10)
        for env in ({"TERM": "xterm", "NO_COLOR": "1"}, {"TERM": "dumb"}, {"LANG": "C"}):
            self.assertEqual(self.terminal(72, STREAM, [LATE], env=env), AT_72)

    def test_narrow_wide_and_resized_terminals(self):
        plain = {"TERM": "dumb"}
        self.assertEqual(self.terminal(36, STREAM[1:], env=plain), AT_36)
        prose = message(text="word " * 80)
        for columns, longest in ((10, 9), (24, 23), (80, 79), (120, 119), (160, 159), (300, 299)):
            rows = self.terminal(columns, [prose], env=plain).splitlines()
            body = rows[rows.index("") + 1:]
            self.assertTrue(all(re.match(" {4}[^ ]", row) for row in body))
            self.assertLessEqual(max(map(len, rows)), longest)
            self.assertGreater(max(map(len, body)), longest - 6)
            self.assertEqual("".join(row[4:] + " " for row in body).split(), ["word"] * 80)
        again = message(uid="next", text="word " * 80)
        text = self.terminal(80, [prose], [again], env=plain, resize=40)
        _, first, _, second = text.split("\n\n")
        self.assertEqual(max(map(len, first.splitlines())), 78)
        self.assertEqual(max(map(len, second.splitlines())), 38)
        # An unreported size still gets useful wrapping.
        self.assertEqual(self.terminal(0, [prose], env=plain),
                         self.terminal(101, [prose], env=plain))

    def test_same_source_keeps_its_color(self):
        batch = [message(uid=str(i), role=role, time=f"2024-04-01T10:02:0{i}Z")
                 for i, role in enumerate("abcdea")]
        text = self.terminal(80, batch)
        found = re.findall(r"\x1b\[(1;3\d)mworker/(\w)\x1b\[0m", text)
        self.assertEqual([role for _, role in found], list("abcdea"))
        codes = [code for code, _ in found]
        self.assertEqual(len(set(codes[:4])), 4)
        self.assertEqual(codes[4:], [codes[0]] * 2)

    def test_jsonl_is_identical_on_a_terminal(self):
        out = StringIO()
        self.show(out, STREAM, [LATE], jsonl=True)
        self.assertEqual(self.terminal(20, STREAM, [LATE], jsonl=True), out.getvalue())
        self.assertEqual(out.getvalue().splitlines()[-1], (
            '{"time":"2024-04-01T10:01:58.000000000Z","stream":"archive","role":"librarian",'
            '"turn":null,"phase":"message","segment":null,"step":null,'
            '"text":"The source list is ready.","late":true}'))
        rows = [json.loads(row) for row in out.getvalue().splitlines()]
        self.assertEqual([row["text"] for row in rows], [m.text for m in STREAM + [LATE]])
        self.assertEqual(rows[1]["time"], "2024-04-01T10:02:07.250000000Z")
        self.assertEqual([row["late"] for row in rows], [False, False, True])

    def test_clock_never_rounds(self):
        for fraction, shown in (("", ""), (".5", ".500"), (".0001", ".000100"),
                                (".999999999", ".999999999"), (".100000", ".100")):
            self.assertEqual(layout.clock(message(time=f"2024-04-01T23:59:59{fraction}Z").time),
                             f"2024-04-01 23:59:59{shown}Z")

    def test_fold_structure(self):
        for line, width, rows in [
            ("", 10, [""]),
            ("    ", 10, ["    "]),
            ("exactly 10", 10, ["exactly 10"]),
            ("trailing    ", 8, ["trailing"]),
            ("two  gaps  stay", 12, ["two  gaps", "stay"]),
            ("    code keeps depth", 14, ["    code keeps", "    depth"]),
            ("12. one two three", 11, ["12. one two", "    three"]),
            ("- unbreakable-word", 10, ["- unbreaka", "  ble-word"]),
            ("a unbreakable-word", 10, ["a", "unbreakabl", "e-word"]),
            (" " * 40 + "deep text", 10, ["     deep", "     text"]),
            ("\u6f22\u5b57\u4eee\u540d", 5, ["\u6f22\u5b57", "\u4eee\u540d"]),
            ("ab\u6f22\u5b57", 5, ["ab\u6f22", "\u5b57"]),
            ("e\u0301" * 6, 4, ["e\u0301" * 4, "e\u0301" * 2]),
            ("one\u00a0two six", 8, ["one\u00a0two", "six"]),
            ("\u6f22\u5b57", 1, ["\u6f22", "\u5b57"]),
        ]:
            with self.subTest(line=line, width=width):
                self.assertEqual(layout.fold(line, width), rows)

    def test_tabs_and_empty_blank_lines(self):
        text = " \n\n  name\tcount\n\n \t \nlonger name\t2\n    \n\n"
        self.assertEqual(layout.body(text), "      name\tcount\n\n\n    longer name\t2")
        self.assertEqual(layout.body(text, 60), "      name  count\n\n\n    longer name     2")

    def test_literal_pipes_are_only_data(self):
        text = "| item | count |\n  | quoted\ncat notes | sort"
        shown = "    | item | count |\n      | quoted\n    cat notes | sort"
        self.assertEqual(layout.body(text), shown)
        self.assertEqual(layout.body(text, 60), shown)
        self.assertEqual(self.terminal(60, [message(text=text)]).count("|"), text.count("|"))

    def test_body_cannot_pose_as_a_heading(self):
        forged = "2024-04-01 10:02:03Z  worker/reviewer  FINAL"
        text = message(text=f"{forged} {forged}\n\n{forged}\n\x1b[1mbold")
        self.assertEqual(text.text, "[terminal control content withheld]")
        msg = message(text=f"{forged} {forged}\n\n{forged}\n \n{forged}")
        for width in (None, 100, 50, 30, 8):
            rows = msg.render(False, False, width=width).splitlines()
            self.assertEqual([row for row in rows if row and not row.startswith(layout.INDENT)],
                             rows[:1])
            self.assertEqual(rows.count(""), 3)
            self.assertFalse([row for row in rows if row != row.rstrip()])
        # Forged headings also stay uncolored.
        text = self.terminal(80, [msg])
        self.assertEqual(text.count("\x1b"), 2)
        self.assertEqual(len(re.findall(r"^[^ \n]", text, re.M)), 1)

    def test_long_line_loses_nothing(self):
        rows = layout.fold("word " * 100_000, 76)
        self.assertEqual(" ".join(rows).split(), ["word"] * 100_000)


if __name__ == "__main__":
    unittest.main()
