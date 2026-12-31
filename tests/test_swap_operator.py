"""Drive two real replacements from a terminal. The demo answers by echoing its prompt."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys

from cluster_arc import Job, cli
from support import JobTest


class Operator(JobTest):
    def arc(self, *args, body=None, code=0):
        library = str(Path(__file__).resolve().parents[1])
        result = subprocess.run([sys.executable, "-BS", "-W", "error", "-m", "cluster_arc", *args],
                                cwd=self.base, input=body, capture_output=True, text=True,
                                env=dict(os.environ, PYTHONPATH=library))
        self.assertEqual(result.returncode, code, result.stderr)
        if code:
            return json.loads(result.stderr)["hold"]
        return result.stdout if args[0] in ("ask", "answer") else json.loads(result.stdout)

    def test_bad_profile_files_do_not_disclose_contents_or_move_the_job(self):
        (self.base / "plan.json").write_text(json.dumps(self.arc("example", "desk")))
        self.arc("create", "office", "--plan", "plan.json", "--adapter", "demo")
        self.arc("ask", "office", "reviewer", "--id", "one", body="Original.")
        cut = self.arc("drain", "office")
        for raw, reason in ((None, "Invalid record"),
                            ('{"model":"private-value","model":"other"}', "Duplicate"),
                            ('{"model":"private-value"', "Invalid JSON"),
                            ('{"model":"private-value","value":NaN}', "Invalid JSON"),
                            ('["private-value"]', "runtime settings")):
            with self.subTest(reason=reason):
                if raw:
                    (self.base / "bad.json").write_text(raw)
                error = self.arc("swap", "office", "reviewer", "bad.json", code=2)
                self.assertIn(reason, error)
                self.assertNotIn("private-value", error)
                self.assertEqual(self.arc("verify", "office")["receipt"], cut["receipt"])

    def test_ambiguous_arguments_cannot_opt_into_sharing(self):
        parser = cli.parser()
        required = ["swap", "office", "reviewer", "target.json"]
        for args in (required[:-1], [*required, "extra"], [*required, "--res"],
                     [*required, "--resume", "--include"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as failure:
                parser.parse_args(args)
            self.assertEqual(failure.exception.code, 2)

    def test_operator_selects_exactly_which_private_inputs_can_cross(self):
        (self.base / "plan.json").write_text(json.dumps(self.arc("example", "desk")))
        self.arc("create", "office", "--plan", "plan.json", "--adapter", "demo")
        member = ("office", "reviewer")
        assignment = "Rule one means choose the square."
        first = self.arc("ask", *member, "--id", "one", body=assignment)
        cut = self.arc("drain", "office")
        target = dict(provider="other", model="reasoner", effort="high", settings={"layers": 3})
        (self.base / "profile.json").write_text(json.dumps(target))
        swap = ("swap", *member, "profile.json", "--expect", cut["receipt"])
        self.assertIn("--include-inputs", self.arc(*swap, "--resume", code=2))
        self.assertIn("--resume", self.arc(*swap, "--include-inputs", code=2))
        pending = self.arc(*swap, "--resume", "--include-inputs")
        self.assertTrue(pending["paused"])
        self.assertNotIn(assignment, json.dumps(pending))
        self.assertEqual(pending["seq"], cut["seq"] + 1)
        self.assertIn("moved on", self.arc(*swap, code=2))
        info = pending["replacements"]["reviewer"]
        self.assertRegex(info.pop("sha256"), r"^[0-9a-f]{64}$")
        self.assertEqual(info, dict(profile=target, source="journal", resume=True,
                                    partial=True, include_inputs=True))
        self.assertEqual(self.arc("answer", "office", "one"), first)
        self.arc("resume", "office")
        result = self.arc("ask", *member, "--id", "two", body="Apply rule one.")
        self.assertIn("I remember 0 earlier turns", result)
        self.assertIn("partial projection", result)
        self.assertIn(assignment, result)
        self.assertIn("Current assignment\n\nApply rule one.", result)
        self.assertEqual(self.arc("ask", *member, "--id", "two", body="Apply rule one."), result)
        again = self.arc("ask", *member, "--id", "three", body="Anything else?")
        self.assertIn("I remember 1 earlier turns", again)
        self.assertNotIn(assignment, again)
        self.assertEqual(self.arc("drain", "office")["last"]["reviewer"]["profile"], target)
        self.assertFalse(self.arc(*swap[:4])["replacements"]["reviewer"]["resume"])
        self.arc("resume", "office")
        clean = self.arc("ask", *member, "--id", "four", body="Begin anew.")
        self.assertIn("I remember 0 earlier turns", clean)
        self.assertNotIn("session log", clean)
        self.arc("drain", "office")
        self.assertEqual(len(Job(self.base / "office").state()["seen"]), 3)
        self.assertTrue(self.arc("verify", "office")["verified"])
