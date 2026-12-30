import argparse
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest

from cluster_arc import cli, messages
from cluster_arc.records import sha
from cluster_arc.streams import JsonLines, reader
from support import TEAM, JobTest, done, plan, routine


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
            messages.Directory(self.root), options.parse_args(list(args) + ([] if human else ["--json"])),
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
                         "\n    first\n\n    second\n", text)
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

    def test_reading_on_from_a_known_position(self):
        class Accumulator(list):
            add = list.append

        known, new = b'{"before":1}\n', b'{"after":1}\n'
        self.file.write_bytes(known + new[:-1])
        stream = JsonLines(Accumulator, start=(len(known), sha(known)))
        self.assertEqual(stream.read(self.file), [])
        with self.file.open("ab") as out:
            out.write(b"\n")
        self.assertEqual(stream.read(self.file), [{"after": 1}])
        for changed in (new, b'{"before":2}\n' + new):
            self.file.write_bytes(changed)
            self.assertRaises(ValueError, stream.read, self.file)
        self.assertRaises(ValueError, JsonLines(Accumulator, start=(2, sha(b'{"'))).read, self.file)

    def test_a_missing_directory_is_reported(self):
        self.root = self.root / "gone"
        out, err = StringIO(), StringIO()
        options = argparse.Namespace(follow=False, last=None, json=False, role=None)
        self.assertEqual(messages.display(messages.Directory(self.root), options, out=out, err=err), 1)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", "coverage unavailable-source=1\n"))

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
            with reader(self.root / "dir" / "a.jsonl"):
                self.fail("followed a link")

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
            self.assertEqual(cli.main(["messages", str(self.root), "--json"]), 0)
            self.assertEqual(json.loads(stream.getvalue())["text"], "hello")
        with contextlib.redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            cli.main(["messages", str(self.root), "-n", "-1"])

        class Closed(StringIO):
            def write(self, value):
                raise BrokenPipeError

        self.assertEqual(messages.display(messages.Directory(self.root),
                         argparse.Namespace(follow=True, last=None, json=False, role=None), out=Closed()), 0)


class JobMessagesTest(JobTest):
    """The viewer needs no adapter code of its own. Every job writes the same records."""

    def seen(self, source, *args):
        parser = argparse.ArgumentParser()
        messages.options(parser)
        out = StringIO()
        messages.display(source, parser.parse_args([*args, "--json"]), out=out, wait=lambda _: False)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_progress_and_finals_of_every_role_in_order(self):
        job = self.job(TEAM)

        def talk(turn, say):
            say(f"{turn.role} begins")
            say("   ")
            return routine(turn)

        self.agents.run = talk
        job.run()
        rows = self.seen(messages.JobMessages(job))
        self.assertEqual([(r["role"], r["phase"]) for r in rows[:4]], [
            ("arbiter", "progress"), ("arbiter", "final"), ("lead", "progress"), ("lead", "final")])
        self.assertEqual(rows[0]["text"], "arbiter begins")
        self.assertEqual({r["segment"] for r in rows}, {"round-0", "round-1"})
        self.assertEqual({r["stream"] for r in rows}, {"job"})
        self.assertFalse(any(r["late"] for r in rows))

    def test_a_reader_that_follows_sees_each_message_once(self):
        job = self.job(TEAM)
        source = messages.JobMessages(job)
        timeline = messages.Timeline()
        found = []
        while job.run(once=True)["phase"] != "approved":
            found += [m.text for m, _ in timeline.merge(source())]
        found += [m.text for m, _ in timeline.merge(source())]
        self.assertEqual(found, [m.text for m, _ in messages.Timeline().merge(
            messages.JobMessages(job)())])
        self.assertEqual(len(found), 5)

    def test_an_answer_that_went_back_is_part_of_the_story(self):
        job = self.job(TEAM, {("arbiter", 1, 1): done(text="Let us begin.")})
        self.agents.table[("arbiter", 1, 2)] = lambda turn: (
            job.note("arbiter", b"Two verses."), done("dispatch", "One verse.")(turn))[1]
        job.run(once=True)
        while job.state()["phase"] == "draft":
            job.run(once=True)
        rows = self.seen(messages.JobMessages(job))
        self.assertEqual([(row["phase"], row["text"].split("\n")[-1]) for row in rows], [
            ("progress", "Let us begin."), ("progress", "One verse."), ("final", "dispatch 1")])

    def test_the_operators_own_dispatch_is_part_of_the_story(self):
        job = self.job(plan(TEAM, roles__arbiter=None))
        job.decide("dispatch", b"Begin with the title.")
        row, = self.seen(messages.JobMessages(job))
        self.assertEqual((row["role"], row["text"]), ("operator", "Begin with the title."))

    def test_one_role_at_a_time(self):
        job = self.job(TEAM)
        job.run()
        source = messages.JobMessages(job)
        self.assertEqual([r["role"] for r in self.seen(source, "--role", "lead")], ["lead", "lead"])
        self.assertEqual([r["role"] for r in self.seen(source, "--role", "lead", "--role", "writer",
                                                       "-n", "2")], ["writer", "lead"])

    def test_progress_is_sanitized_and_private(self):
        job = self.job(TEAM)

        def leak(turn, say):
            say("token=hidden-value")
            return routine(turn)

        self.agents.run = leak
        job.run(once=True)
        path = job.root / "messages/arbiter.jsonl"
        self.assertNotIn(b"hidden-value", path.read_bytes())
        self.assertEqual(path.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
