"""Markdown tables at every width. Simple callbacks stand in for the Markdown module."""
import re
import unittest

from cluster_arc import layout
from cluster_arc.tables import table

SGR = re.compile(r"\x1b\[[0-9;]*m")


def size(text):
    return sum(map(layout.cells, SGR.sub("", text)))


def show(text, width=80, wrap=layout.fold, styled=False, start=0):
    return table(text.split("\n"), start, width, lambda cell: cell, wrap, styled)


def squash(rows):
    return re.sub(r"\s", "", "".join(rows))


class Reading(unittest.TestCase):
    def test_only_real_tables_are_taken(self):
        for text in ("", "a | b", "a | b\nc | d", "a\n---", "a | b\n---", "| a | b |\n| --- |",
                     "a | b\n--- | x", "a | b\n: | -", "a | b\n--- | - -", "a | b\n|", "|\n|",
                     "a \\| b\n--- | ---", "`a | b`\n--- | ---", "    a | b\n--- | ---",
                     "# a | b\n--- | ---", "- a | b\n--- | ---", "a | b\n\n--- | ---"):
            with self.subTest(text=text):
                self.assertIsNone(show(text))
        self.assertIsNone(show("a | b\n--- | ---", start=1))

    def test_outer_pipes_are_optional_and_the_next_line_is_reported(self):
        expected = ["a  b", "-  -", "1  2"]
        for text in ("| a | b |\n| --- | --- |\n| 1 | 2 |", "a | b\n-|-\n1 | 2",
                     "|a|b\n|-|-\n|1|2", "a\t|\tb\n--|--\n1|2|"):
            for tail in ("", "\n\nx | y", "\nProse.", "\n- x | y", "\n> x | y", "\n```x | y"):
                with self.subTest(text=text, tail=tail):
                    self.assertEqual(show(text + tail), (3, expected))
        self.assertEqual(show("Intro.\n\na | b\n-|-\n1 | 2", start=2), (5, expected))

    def test_escapes_and_code_keep_their_pipes(self):
        _, rows = show("a | b\n-|-\nx \\| y | `p | q`\n``m ` | n`` | `s\\|t`\n\\` | \\`\n` | u\nc\\\\|d")
        self.assertEqual([re.split(" {2,}", row) for row in rows[2:]],
                         [["x | y", "`p | q`"], ["``m ` | n``", "`s|t`"], ["\\`", "\\`"],
                          ["`", "u"], ["c\\\\", "d"]])

    def test_uneven_rows_lose_nothing(self):
        _, rows = show("a | b\n-|-\n1\\|\n")
        self.assertEqual(rows, ["a  b", "-  -"])
        _, rows = show("a | b\n-|-\n| 1 |\n| 1 | 2 | 3 | 4 |\n| 5 | 6 | | |\n| | |\n1 | | 3")
        self.assertEqual(rows, ["a  b", "-  ---------", "1", "1  2 | 3 | 4", "5  6", "", "1  | 3"])


class Drawing(unittest.TestCase):
    def test_alignment(self):
        _, rows = show("left | mid | right\n:-|:-:|-:\na | b | 1\nabcdef | abcde | 1000.50")
        self.assertEqual(rows, ["left     mid     right", "------  -----  -------",
                                "a         b          1", "abcdef  abcde  1000.50"])

    def test_wrap_headings_before_splitting_values(self):
        _, rows = show("Reference | Long Caption | Rate\n:-|-:|-:\ndraft | 12345.6789 | 12", 26)
        self.assertEqual(rows[-1].split(), ["draft", "12345.6789", "12"])
        self.assertGreater(len(rows), 3)
        self.assertFalse(any(":" in row for row in rows))
        self.assertLessEqual(max(map(size, rows)), 26)

    def test_close_the_gap_before_breaking_a_heading_word(self):
        text = "Chapter | Length | Status\n-|-|-\nA | 123456 | ok"
        self.assertEqual(show(text, 21)[1][0], "Chapter Length Status")
        rows = show(text, 20)[1]
        for word in ("Chapter", "Length", "Status", "123456"):
            self.assertIn(word, "\n".join(rows))

    def test_wide_characters_and_marks_line_up(self):
        _, rows = show("k | v\n-|-:\n\u6f22\u5b57 | 1\ne\u0301 | 22")
        self.assertEqual({size(row) for row in rows[1:]}, {8})

    def test_indentation_is_kept(self):
        self.assertEqual(show("  a | b\n  -|-\n  1 | 2")[1], ["  a  b", "  -  -", "  1  2"])

    def test_columns_adapt_and_only_wrapped_rows_are_separated(self):
        text = "id | note\n-|-\n1 | one two three four five six\n2 | x\n3 | y"
        self.assertEqual(show(text, 160)[1][2], "1   one two three four five six")
        self.assertEqual(show(text, 20)[1], ["id  note", "--  " + "-" * 16, "1   one two three",
                                             "    four five six", "", "2   x", "3   y"])

    def test_words_stay_whole_by_falling_back_to_records(self):
        digest = "0123456789abcdef" * 4
        text = f"name | digest | note\n-|-|-\nfirst | {digest} | all good here\nsecond | | fine"
        self.assertEqual(show(text, 100)[1][2], f"first   {digest}  all good here")
        self.assertEqual(show(text, 66)[1], [
            "name: first", "digest:", "  " + digest, "note: all good here", "",
            "name: second", "note: fine"])

    def test_records_show_every_header_and_every_row(self):
        rows = show("a || c\n-|-|-\n|||\n|||\n1 | 2", 4)[1]
        self.assertEqual(rows, ["a:", "#2:", "c:", "", "a:", "", "a: 1", "#2:", "2"])
        self.assertEqual(show("a | b\n-|-", 2)[1], ["a:", "b:"])

    def test_long_headers_are_listed_once(self):
        long = "word " * 20 + "end"
        rows = show(f"{long} | {'x' * 50}\n-|-\n1 | 2\n3 | 4", 40)[1]
        self.assertEqual("\n".join(rows).count("end"), 1)
        self.assertEqual(rows[-5:], ["#1: 1", "#2: 2", "", "#1: 3", "#2: 4"])

    def test_every_width_is_respected_without_loss(self):
        cells = ["alpha beta gamma", "9" * 30, "\u6f22\u5b57" * 6, "- 1234567.89", "e\u0301" * 9]
        text = "h1 | h2 | h3 | h4 | h5\n-|-:|:-:|-|-\n" + "\n".join(["|" + "|".join(cells) + "|"] * 2)
        for width in [*range(2, 90), 160, 240]:
            with self.subTest(width=width):
                after, rows = show(text, width)
                self.assertEqual(after, 4)
                self.assertLessEqual(max(map(size, rows)), width)
                self.assertNotIn("|", "".join(rows))
                self.assertFalse([row for row in rows if row != row.rstrip()])
                if not rows[1].startswith("--"):
                    for cell in cells:
                        self.assertEqual(squash(rows).count(squash([cell])), 2)

    def test_styles_do_not_count_and_bold_survives_a_reset(self):
        def wrap(text, columns):
            return [f"\x1b[36m{row}\x1b[0m" for row in layout.fold(text, columns)]
        text = "a | b\n-|-:\none two three four | 5\nx | 600"
        for width in (5, 14, 20, 80):
            with self.subTest(width=width):
                plain, fancy = show(text, width)[1], show(text, width, wrap, styled=True)[1]
                self.assertEqual([SGR.sub("", row) for row in fancy], plain)
                self.assertIn("\x1b[1m\x1b[36m\x1b[1ma", fancy[0])
                self.assertTrue(all(row.endswith("\x1b[0m") for row in fancy if "\x1b" in row))
                self.assertNotIn("\x1b", "".join(plain))


class Bounds(unittest.TestCase):
    """Count the work and the output instead of the time."""

    def check(self, text, width=80, factor=60):
        work = 0

        def wrap(cell, columns):
            nonlocal work
            work += len(cell) + 1
            return layout.fold(cell, columns)
        found = show(text, width, wrap)
        self.assertLessEqual(work, 4 * len(text))
        if found:
            self.assertLessEqual(sum(map(len, found[1])), factor * len(text))
        return found

    def test_hostile_shapes_stay_linear(self):
        count = 120
        wide = "|" + "a|" * count + "\n|" + "-|" * count
        self.assertIsNotNone(self.check(wide + "\n|" * count))
        self.assertIsNotNone(self.check("a|b\n-|-\n" + "|" * count))
        self.assertIsNotNone(self.check("x" * count + "|b\n-|-" + "\n1|2" * count))
        self.assertIsNotNone(self.check("a|b\n-|-\n" + "|".join("`" * n for n in range(1, 100))))
        self.assertIsNone(self.check(wide + "x"))
        self.assertIsNone(self.check("|" * count + "\n" + "-" * count + "|"))


if __name__ == "__main__":
    unittest.main()
