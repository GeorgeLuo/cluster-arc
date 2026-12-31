"""Journals of earlier versions keep their meaning. This is what makes an upgrade safe.

The files in tests/journals were written by the version in their names, one event
on each line and then the state that this version replayed. For a new version add
files with tests/journals.py. Never change or delete the old ones.

If a test here fails, the rules now read recorded events in another way, and jobs
that are under way would change under the feet of their operators. Give the new
behaviour a new event or a new optional field instead.
"""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc.job import KINDS
from cluster_arc.journal import Journal
from cluster_arc.records import sha
from journals import FOLDER, Examples, write


def examples():
    for path in sorted(FOLDER.glob("*.txt")):
        *rows, end = path.read_bytes().splitlines()
        yield path.stem, rows, json.loads(end)


def missing(old, new, path="state"):
    """List what an earlier state says and a later one does not. Additions are fine."""
    if isinstance(old, dict) and isinstance(new, dict):
        return [found for key in old for found in (
            missing(old[key], new[key], f"{path}.{key}") if key in new else [f"{path}.{key} is gone"])]
    return [] if old == new else [f"{path} was {old!r} and is {new!r}"[:300]]


class Writer(unittest.TestCase):
    """The examples are written by a program, and it must not cost anybody a file."""

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_it_only_adds_files_and_cleans_up_after_itself(self):
        mine, folder = self.base / "cluster-arc-examples", self.base / "journals"
        mine.mkdir()
        (mine / "keep").write_text("precious")
        with patch.object(tempfile, "tempdir", str(self.base)):
            write("7.7.7", folder)
            before = {path.name: path.read_bytes() for path in folder.iterdir()}
            with self.assertRaisesRegex(SystemExit, "has its examples already"):
                write("7.7.7", folder)
        self.assertEqual({path.name: path.read_bytes() for path in folder.iterdir()}, before)
        self.assertGreater(len(before), 8)
        self.assertEqual((mine / "keep").read_text(), "precious")
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), ["cluster-arc-examples", "journals"])

    def test_a_failure_leaves_no_scratch_behind(self):
        with patch.object(tempfile, "tempdir", str(self.base)), \
                patch.object(Examples, "seat", side_effect=OSError(28, "No space left")):
            self.assertRaises(OSError, write, "7.7.7", self.base / "journals")
        self.assertEqual([path.name for path in self.base.iterdir()], ["journals"])


class History(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def journal(self, name, rows):
        """Put the recorded bytes back into a journal file."""
        path = self.root / name
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        db = sqlite3.connect(path)
        db.execute("create table events(seq integer primary key, raw blob not null, digest text not null unique)")
        db.executemany("insert into events values(?,?,?)", [(i, raw, sha(raw)) for i, raw in enumerate(rows, 1)])
        db.commit()
        db.close()
        return Journal(path, KINDS[json.loads(rows[0])["data"]["plan"]["kind"]]())

    def test_earlier_journals_replay_to_the_same_state(self):
        for name, rows, end in examples():
            with self.subTest(journal=name), self.journal(name, rows) as journal:
                state = json.loads(json.dumps(journal.check()))
                self.assertEqual(missing(end["state"], state), [])
                self.assertEqual(journal.rules.checkpoint(state), end["checkpoint"])

    def test_there_is_an_example_of_every_event(self):
        kinds = {"open"} | {name[3:] for rules in KINDS.values() for name in dir(rules) if name.startswith("on_")}
        events = [json.loads(row) for _, rows, _ in examples() for row in rows]
        self.assertEqual(kinds - {event["kind"] for event in events}, set(),
                         "write examples of this version with tests/journals.py")
        later = {("continue", "notes"), ("release", "notes"), ("settle", "heard"), ("settle", "resolved"),
                 ("retry", "anew"), ("open", "carry"), ("open", "origin"), ("settle", "until"),
                 ("settle", "told"), ("note", "key"), ("note", "only"), ("interrupt", "key"),
                 ("continue", "stopped"), ("upgrade", "review"), ("note", "wake"), ("start", "request"),
                 ("start", "notes"), ("continue", "refused"), ("configure", "effort")}
        self.assertLessEqual(later, {(event["kind"], field) for event in events for field in event["data"]})

    def test_a_lost_or_changed_fact_would_be_noticed(self):
        self.assertEqual(missing({"a": {"b": 1}, "c": [1]}, {"a": {"b": 1, "new": 2}, "c": [1]}), [])
        for new in ({"a": {}, "c": [1]}, {"a": {"b": 2}, "c": [1]}, {"a": {"b": 1}, "c": [1, 2]}, {"a": {"b": 1}}):
            self.assertEqual(len(missing({"a": {"b": 1}, "c": [1]}, new)), 1)


if __name__ == "__main__":
    unittest.main()
