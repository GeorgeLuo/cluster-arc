import re
import unittest
from unittest import mock

from cluster_arc import layout, markdown

SGR = re.compile(r"\x1b\[[0-9;]*m")


class MarkdownTest(unittest.TestCase):
    def check(self, text, rows, width=60):
        self.assertEqual(markdown.render(text, width), rows)
        styled = markdown.render(text, width, True)
        self.assertEqual([SGR.sub("", row) for row in styled], rows)
        for row in styled:
            self.assertTrue("\x1b" not in row or row.rfind("\x1b[0m") == row.rfind("\x1b"), row)

    def test_inline(self):
        for text, plain, styled in (
                ("a **b** c", "a b c", "a \x1b[1mb\x1b[0m c"),
                ("*b*, c", "b, c", "\x1b[3mb\x1b[0m, c"),
                ("_one_ __two__", "one two", "\x1b[3mone\x1b[0m \x1b[1mtwo\x1b[0m"),
                ("***b***", "b", "\x1b[1;3mb\x1b[0m"),
                ("**outer *inner***", "outer inner", "\x1b[1mouter \x1b[0m\x1b[1;3minner\x1b[0m"),
                ("*outer **inner***", "outer inner", "\x1b[3mouter \x1b[0m\x1b[1;3minner\x1b[0m"),
                ("**a *b* `c*`**", "a b c*",
                 "\x1b[1ma \x1b[0m\x1b[1;3mb\x1b[0m\x1b[1m \x1b[0m\x1b[1;36mc*\x1b[0m"),
                ("`` `x` ``", "`x`", "\x1b[36m`x`\x1b[0m"),
                ("` x `", " x ", "\x1b[36m x \x1b[0m"),
                ("これは**重要**です", "これは重要です", "これは\x1b[1m重要\x1b[0mです")):
            with self.subTest(text):
                self.check(text, layout.fold(plain, 60))
                if not plain.startswith(" "):
                    self.assertEqual(markdown.render(text, 60, True), [styled])

    def test_literal(self):
        for text in (
                "2 * 3 * 4", "a*b*c", "2**3**4", "(a)*b*(c)", "x = *a*b", "f(*args, **kwargs)",
                "__init__() and snake_case_name", "*.py, src/*", "**/*.py, src/**", ".*foo.*",
                "** spaced**", "a * column *value*rest", "x_y_z", "one_ and _two",
                "/*note*/", "*/5 * * * *", "*cache*.py", r"\*kept\*", "**open", "`open", "``a`",
                "***", "****a****", "#1 #tag", "#", "[a](b_c)", "> quoted", "a | b",
                "0123456789abcdef" * 3):
            with self.subTest(text):
                self.check(text, [text])
                self.assertEqual(markdown.render(text, 60, True), [text])

    def test_headings(self):
        self.check("# One\n### Two `x` ##\n## C#", ["One", "Two x", "C#"])
        self.assertEqual(markdown.render("## A", 60, True), ["\x1b[1mA\x1b[0m"])

    def test_prose_and_lists(self):
        self.check("\n- **one** two three\n  1. four five\n\n\n* six\n    * seven\nend\n",
                   ["- one two", "  three", "  1. four", "     five", "", "", "* six",
                    "    * seven", "end"], 11)
        self.check("a\tb", ["a       b"])

    def test_plain_text_matches_layout(self):
        text = "Some words here.\n  - an item that wraps\n\nabcdefghijklmnopqrstuvwxyz 日本語"
        for width in range(2, 40):
            rows = [row for line in text.split("\n") for row in layout.fold(line, width)]
            self.check(text, rows, width)

    def test_style_restarts_on_each_row(self):
        self.assertEqual(markdown.render("- **one two**", 6, True),
                         ["- \x1b[1mone\x1b[0m", "  \x1b[1mtwo\x1b[0m"])

    def test_fences(self):
        self.check("```py\nif x:\n\n    **y**  # |z|\n~~~\n```\n**b**",
                   ["py", "if x:", "", "    **y**  # |z|", "~~~", "b"])
        self.check("~~~~\n```\n~~~\n~~~~\nx", ["```", "~~~", "x"])
        self.check("- ```sh\n  *a*\n  ```\n- *b*", ["- sh", "  *a*", "- b"])
        self.check("```\n# unfinished", ["# unfinished"])
        self.check("```\nab  cd  日本", ["ab  c", "d  日", "本"], 5)
        self.assertEqual("".join(markdown.render("```\n  ab  cd 日本 ef", 5)), "  ab  cd 日本 ef")
        self.assertEqual(markdown.render("`code\n```\nx", 60), ["`code", "x"])

    def test_indented_code(self):
        self.check("Run:\n\n    a **b** # c\n\n- x\n\n    *more*",
                   ["Run:", "", "    a **b** # c", "", "- x", "", "    more"])

    def test_messages_are_independent(self):
        markdown.render("```\n**a", 60)
        self.check("*b*", ["b"])

    def test_tables(self):
        def table(lines, start, width, plain, wrap, styled):
            if lines[start] != "|**a**|":
                return None
            self.assertEqual(plain("**日** `x`"), "日 x")
            return start + 2, wrap("**a** b", 2)
        with mock.patch.object(markdown.tables, "table", side_effect=table) as call:
            self.check("```\n|**a**|\n```\n|**a**|\n|-|\n*z*\nx|y",
                       ["|**a**|", "a", "b", "z", "x|y"])
            self.assertEqual({args.args[1] for args in call.call_args_list}, {3, 6})


if __name__ == "__main__":
    unittest.main()
