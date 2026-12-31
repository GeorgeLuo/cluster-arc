"""The viewer reads compatible jobs without activating them or loading their adapter."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
import re
import sqlite3
import unittest
from unittest import mock

from cluster_arc import cli, layout, messages
from cluster_arc.records import exclusive, scan
from support import JobTest, TEAM, done

SGR = re.compile(r"\x1b\[[0-9;]+m")
DIGEST = "0123456789abcdef" * 4
REPORT = f"""## Inventory

1. **Check** the *sizes* with `show --sizes`.
   - Keep every row, even on a narrow display.

| Entry | Bytes | Detail |
| --- | ---: | --- |
| `x|y` | 250 | two words |
| Résumé | 1780 | **file** |

```py
    print("**raw**")
```

{DIGEST}"""


def read(root, *args):
    with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
        assert cli.main(["messages", str(root), *args]) == 0, errors.getvalue()
        assert not errors.getvalue(), errors.getvalue()
    return output.getvalue()


class Pretty(JobTest):
    def test_read_only_job_even_while_driver_has_lock(self):
        job = self.job(TEAM, {"writer": done(text=REPORT)})
        job.run()
        with (exclusive(job.root / "driver.lock"),
              mock.patch("cluster_arc.job.load_adapter", side_effect=AssertionError),
              mock.patch("sqlite3.connect", wraps=sqlite3.connect) as connect,
              mock.patch.dict(os.environ, {}, clear=True)):
            before = scan(job.root)
            args = "--handoffs", "--role", "writer"
            plain = read(job.root, *args, "--plain")
            raw = read(job.root, *args, "--json")
            self.assertIn("    ## Inventory", plain)
            self.assertIn("    ```py", plain)
            self.assertIn(DIGEST, plain)
            self.assertEqual([m["handoff"] for m in map(json.loads, raw.splitlines())],
                             ["assignment", "reply"])
            self.assertEqual(json.loads(raw.splitlines()[-1])["text"], REPORT)
            for width in (80, 100, 120, 160):
                opts = *args, "--width", str(width)
                styled = read(job.root, *opts, "--color", "always")
                visible = SGR.sub("", styled)
                self.assertEqual(visible, read(job.root, *opts, "--color", "never"))
                self.assertEqual(plain, read(job.root, *opts, "--plain"))
                self.assertEqual(raw, read(job.root, *opts, "--json", "--color", "always"))
                self.assertLess(visible.index("-> writer  assignment"), visible.index("-> lead  reply"))
                self.assertIn("\x1b[1mInventory\x1b[0m", styled)
                self.assertIn("\x1b[3msizes\x1b[0m", styled)
                self.assertIn("\x1b[36mshow --sizes\x1b[0m", styled)
                self.assertIn("    1. Check", visible)
                self.assertIn("       - Keep", visible)
                self.assertIn('        print("**raw**")', visible)
                self.assertIn("x|y", visible)
                self.assertEqual(visible.count("|"), 1)
                self.assertIn(DIGEST, visible)
                self.assertLessEqual(max(sum(map(layout.cells, s)) for s in visible.splitlines()), width)
            self.assertGreater(len(connect.call_args_list), 1)
            for call in connect.call_args_list:
                self.assertTrue(call.kwargs["uri"])
                self.assertTrue(call.args[0].endswith("?mode=ro"))
            self.assertEqual(before, scan(job.root))

    def test_follow_renders_only_new_complete_records(self):
        path = self.base / "messages.jsonl"

        def line(i, text):
            return json.dumps(dict(id=str(i), time=f"2025-06-01T00:00:0{i}Z", stream="demo",
                                   role="editor", phase="progress", text=text)) + "\n"

        first = line(1, "```sh\n  **literal**")
        second = line(2, "**Next**\n\nName | Bytes\n--- | ---:\nGuide | 42")
        path.write_text(first + second[:18])
        output, errors = StringIO(), StringIO()

        def steps():
            self.assertIn("**literal**", output.getvalue())
            self.assertNotIn("Next", output.getvalue())
            prefix = output.getvalue()
            with path.open("a") as stream:
                stream.write(second[18:])
            yield True
            self.assertTrue(output.getvalue().startswith(prefix))
            self.assertEqual(output.getvalue().count("**literal**"), 1)
            self.assertIn("\x1b[1mNext\x1b[0m", output.getvalue())
            self.assertIn("Guide     42", output.getvalue())
            yield False

        args = cli.parser().parse_args(["messages", str(self.base), "--width", "45",
                                        "--color", "always", "--follow"])
        changes = steps()
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(messages.display(messages.Directory(self.base), args, out=output,
                                              err=errors, wait=lambda _: next(changes)), 0)
        self.assertEqual(errors.getvalue(), "coverage partial-line=1\ncoverage restored\n")
        self.assertNotIn("\x1b", SGR.sub("", output.getvalue()))

    def test_long_labels_hashes_and_cjk_even_at_minimum_width(self):
        msg = messages.Handoff(uid="private", time="2025-06-01T12:00:00.123456789Z",
                               stream="a" * 64, role="b" * 64, phase="final", recipient="c" * 64,
                               handoff="reply", segment="d" * 64, turn=15, step=3,
                               text="  漢字\n" + DIGEST + "\n- 漢字")
        complete = "".join(msg.render(True, False).split())
        for width in (6, 7, 10, 20, 37, 80, 100, 120, 160):
            pretty = SGR.sub("", msg.render(True, False, width=width, hue="1;36"))
            self.assertEqual("".join(pretty.split()), complete)
            for i, line in enumerate(pretty.splitlines()):
                self.assertLessEqual(sum(map(layout.cells, line)), width)
                if i and line:
                    self.assertTrue(line.startswith(layout.INDENT))

    def test_invalid_width(self):
        parser = cli.parser()
        for value in ("0", "-1", "5", "2.5", "wide"):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(["messages", "example", "--width", value])


if __name__ == "__main__":
    unittest.main()
