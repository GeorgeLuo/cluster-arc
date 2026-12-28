import argparse
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest

from cluster_arc_team import messages
from cluster_arc_team.streams import JsonLines, read_small


def event(identity="a", **changes):
    return dict(id=identity, time="2021-01-01T00:00:10Z", turn=1, role="alpha",
                stream="writer", phase="progress", text="hello") | changes


def line(*args, **kwargs):
    return json.dumps(event(*args, **kwargs), ensure_ascii=False).encode() + b"\n"


class MessagesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "a.jsonl"

    def read(self, *args, action=None, human=False):
        options = argparse.ArgumentParser()
        messages.options(options)
        out, err = StringIO(), StringIO()
        self.assertEqual(0, messages.display(
            messages.Directory(self.root), options.parse_args(list(args) + ([] if human else ["--jsonl"])),
            wait=action, out=out, err=err))
        self.issues = err.getvalue()
        if human:
            return out.getvalue()
        return [json.loads(s) for s in out.getvalue().splitlines()]

    def test_clock_order_source_ties_and_global_tail(self):
        self.file.write_bytes(line("second", time="2021-01-01T02:00:00.000000012+02:00")
                              + line("last", role="writer") + line("third", role="beta"))
        (self.root / "b.jsonl").write_bytes(line("first", time="2020-12-31T19:00:00.000000011-05:00"))
        data = self.read()
        self.assertEqual([r["time"] for r in data[:2]], [
            "2021-01-01T00:00:00.000000011Z", "2021-01-01T00:00:00.000000012Z"])
        self.assertEqual([r["role"] for r in data[2:]], ["beta", "writer"])
        self.assertEqual(self.read("--last", "2"), data[-2:])
        self.assertEqual(self.read("-n", "0"), [])
        self.assertEqual(self.issues, "")

    def test_identity_per_stream_and_conflict(self):
        self.file.write_bytes(line() * 2 + line(role="beta") + line("b", turn=2))
        self.assertEqual(len(self.read()), 3)
        (self.root / "copy.jsonl").write_bytes(line(text="other"))
        self.assertEqual(len(self.read()), 2)
        self.assertIn("conflicting-identity=1", self.issues)

    def test_multiline_one_message_and_no_internal_id(self):
        self.file.write_bytes(line("invisible", text="first\r\n\nsecond\n", segment="next", step=0))
        self.assertEqual(self.read()[0]["text"], "first\n\nsecond\n")
        text = self.read(human=True)
        self.assertEqual("2021-01-01 00:00:10Z  writer/alpha  progress  segment next  turn 1  step 0\n"
                         "  | first\n  | \n  | second\n", text)
        self.assertNotIn("invisible", text)
        self.assertNotIn("invisible", str(self.read()))

    def test_bad_rows_fail_closed(self):
        invalid = [
            dict(phase="reasoning"), dict(text=""), dict(time="2021-01-01"),
            dict(turn=True), dict(step=-1), dict(role="a\nb"), dict(stream="a/b"),
            dict(extra="input"), dict(time="2021-02-30T11:00:01Z"), dict(turn=0),
            dict(time="2021-02-26T11:00:01+00:61"), dict(segment=[]),
        ]
        self.file.write_bytes(b"".join(line(str(i), **bad) for i, bad in enumerate(invalid))
                              + b'{"a":1,"a":2}\n{"a": NaN}\n\xff\n[]\n' + line())
        self.assertEqual(len(self.read()), 1)
        self.assertIn(f"invalid-record={len(invalid)+4}", self.issues)

    def test_controls_and_obvious_credentials(self):
        self.file.write_bytes(b"".join(line(str(i), text=body) for i, body in enumerate([
            "a\x1b]0;control\x07", "overprint\rredraw", "Authorization: Bearer hidden-data",
            "token=hidden", '{"password":"hidden"}', "-----BEGIN PRIVATE KEY-----\nhidden",
            "https://example:hidden@example.invalid", "pass\u200bword: hidden",
            "x\x00x\u202ey\u2028z",
        ])))
        for output in (self.read(human=True), str(self.read())):
            for secret in ("control\x07", "overprint", "hidden", "\x00", "\u202e", "\u2028"):
                self.assertNotIn(secret, output)
            self.assertIn("withheld", output)
            self.assertIn("x\ufffdx\ufffdy\ufffdz", output)

    def test_foreground_partial_new_files_and_late(self):
        old, new = line(), line("b", text="one\n\N{SNOWMAN}")
        cut = new.index(b"\xe2") + 1
        self.file.write_bytes(old + new[:cut])

        def changes():
            self.file.write_bytes(old + new)
            (self.root / "b.jsonl").write_bytes(old + line("c", role="beta", phase="final"))
            yield True
            with self.file.open("ab") as file:
                file.write(line("d", time="2021-01-01T00:00:00Z"))
            yield True
            self.file.replace(self.root / "renamed.jsonl")
            yield True
            yield False

        steps = changes()
        rows = self.read("-f", "-n", "0", action=lambda out: next(steps))
        self.assertEqual([m["text"] for m in rows], ["one\n\N{SNOWMAN}", "hello", "hello"])
        self.assertEqual([m["late"] for m in rows], [False, False, True])
        self.assertIn("partial-line=1", self.issues)
        self.assertIn("coverage restored", self.issues)

    def test_oversize_and_partial_tail(self):
        class Accumulator(list):
            add = list.append

        reader = JsonLines(Accumulator, limit=12)
        self.file.write_bytes(b'{"a":1}\n' + b" " * 40)
        self.assertEqual(reader.read(self.file), [{"a": 1}])
        self.assertTrue(reader.partial)
        with self.file.open("ab") as output:
            output.write(b'{"b":2}\n{"c":3}\n')
        self.assertEqual(reader.read(self.file), [{"a": 1}, {"c": 3}])
        self.assertFalse(reader.partial)
        self.assertEqual(reader.invalid, 1)
        self.file.write_bytes(b'{"d":4}\n')
        self.assertEqual(reader.read(self.file), [{"d": 4}])
        self.file.write_bytes(b'{"e":5}\n{"f":6}\n')
        self.assertEqual(reader.read(self.file), [{"e": 5}, {"f": 6}])

    def test_links_and_special_files(self):
        self.file.write_bytes(line())
        (self.root / "link.jsonl").symlink_to(self.file)
        os.mkfifo(self.root / "pipe.jsonl")
        self.assertEqual(len(self.read()), 1)
        (self.root / "other.jsonl").hardlink_to(self.file)
        self.assertEqual(self.read(), [])
        self.assertIn("unavailable-stream=2", self.issues)
        (self.root / "dir").symlink_to(self.root)
        with self.assertRaises(OSError):
            read_small(self.root / "dir" / "a.jsonl")

    def test_no_replay_on_reset_and_identical_separate_messages(self):
        self.file.write_bytes(line() + line("b"))

        def replace(_):
            if self.file.stat().st_size < len(line()) * 3:
                p = self.root / "new"
                p.write_bytes(line("b") + line("a") + line("c"))
                p.replace(self.file)
                return True
            raise KeyboardInterrupt

        self.assertEqual(len(self.read("-f", action=replace)), 3)

    def test_cli_and_broken_consumer(self):
        self.file.write_bytes(line())
        with contextlib.redirect_stdout(StringIO()) as stream:
            self.assertEqual(messages.main([str(self.root), "--json"]), 0)
            self.assertEqual(json.loads(stream.getvalue())["text"], "hello")
        with contextlib.redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            messages.main([str(self.root), "-n", "-1"])

        class Closed(StringIO):
            def write(self, value):
                raise BrokenPipeError

        self.assertEqual(messages.display(messages.Directory(self.root),
                         argparse.Namespace(follow=True, last=None, jsonl=False), out=Closed()), 0)
