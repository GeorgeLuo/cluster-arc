"""The documentation is executed. A command that stops working fails a test."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from cluster_arc import Job, views
from cluster_arc.job import KINDS
from support import FLOW, plan

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
# A CLI of the kind that docs/adapters.md describes, with a limit and a crash on request.
AGENT = """
import json, os, pathlib, sys, time
prompt, args = sys.stdin.read(), sys.argv[1:]
say = lambda **event: print(json.dumps(event), flush=True)
seen = pathlib.Path("seen")
seen.write_text(str(int(seen.read_text() if seen.exists() else 0) + 1))
session = args[args.index("--resume") + 1] if "--resume" in args else "native-1"
say(type="session", id=session)
say(type="message", text="Looking at it")
if "limit" in prompt and seen.read_text() == "1":
    say(type="limit", at=int(time.time()), reset=int(time.time()) + 1)
    sys.exit(1)
if "crash" in prompt:
    os.abort()
code = prompt.split("ARC OK ")[1][:12] if "ARC OK " in prompt else ""
say(type="result", text=(f"ARC OK {code}\\n" if code else "") + f"Done in {session}.",
    model=args[args.index("--model") + 1], usage={"input": len(prompt), "output": 3})
"""


def blocks(page, language):
    return re.findall(rf"(?ms)^```{language}\n(.*?)^```$", page.read_text(encoding="utf-8"))


class Documentation(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tools = self.base / "bin"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        (tools / "agent").write_text(AGENT)
        for name, command in (("cluster-arc", "-m cluster_arc"), ("my-agent", tools / "agent")):
            (tools / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" {command} "$@"\n')
            (tools / name).chmod(0o755)
        self.environment = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", PYTHONPATH=str(ROOT),
                                PYTHONDONTWRITEBYTECODE="1")

    def shell(self, script, folder):
        return subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=folder, text=True,
                              env=self.environment, capture_output=True, timeout=300)

    def folder(self, page):
        """Prepare a directory with the files that a page shows."""
        folder = self.base / page.stem
        folder.mkdir()
        for block in blocks(page, "python"):
            name = re.match(r"# (\w+\.py)\n", block)
            self.assertTrue(name, f"{page.name} has a Python block without a file name")
            (folder / name[1]).write_text(block)
            (folder / name[1]).chmod(0o600)
        return folder

    def test_every_shell_block_runs_in_order(self):
        for page in PAGES:
            with self.subTest(page=page.name):
                script = "\n".join(blocks(page, "sh"))
                script = re.sub(r"(?m)^python3 -m pip .*$", "", script)
                found = self.shell(script, self.folder(page))
                self.assertEqual(found.returncode, 0, found.stderr[-600:])

    def test_every_plan_is_valid(self):
        checked = 0
        for page in PAGES:
            for block in blocks(page, "json"):
                value = json.loads(block)
                if "kind" in value:
                    KINDS[value["kind"]].check(value)
                    checked += 1
        self.assertGreaterEqual(checked, 3)

    def test_links_lead_somewhere(self):
        def anchors(page):
            titles = re.findall(r"(?m)^#+ (.+)$", re.sub(r"(?ms)^```.*?^```$", "", page.read_text()))
            return {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-") for title in titles}

        for page in PAGES:
            for target in re.findall(r"\]\(([^)]+)\)", page.read_text()):
                path, _, anchor = target.partition("#")
                found = (page.parent / path).resolve() if path else page
                with self.subTest(page=page.name, target=target):
                    self.assertTrue(found.is_file())
                    self.assertTrue(not anchor or anchor in anchors(found), anchors(found))

    def test_the_example_adapter_handles_what_it_claims(self):
        folder = self.folder(ROOT / "docs/adapters.md")
        sample = plan(FLOW, steps={"one": {"role": "author", "task": "Say hello.", "next": {"ok": "two"}},
                                   "two": {"role": "author", "task": "Again.", "next": {"ok": "done"}}},
                      start="one", roles={"author": {"profile": {"model": "small"}}})
        os.environ.update(PATH=self.environment["PATH"])
        for word, state in (("hello", "finished"), ("limit", "finished"), ("crash", "held")):
            with self.subTest(word=word):
                sample["steps"]["one"]["task"] = f"Say {word}."
                job = Job.create(folder / word, sample, adapter=str(folder / "adapter.py"), poll=0.05)
                s = job.run()
                self.assertEqual(views.status(job)["state"], state, views.status(job))
                self.assertIn("Looking at it", (job.root / "messages/author.jsonl").read_text())
                if state == "finished":
                    self.assertEqual(job.objects.read(s["latest"]["author"]["report"]), b"Done in native-1.")
                if word == "limit":
                    self.assertEqual((job.root / "work/seen").read_text(), "3")
                    self.assertEqual(s["turns"], {"author": 2})

    def test_the_overview_mentions_every_command(self):
        text = "\n".join(page.read_text() for page in PAGES)
        from cluster_arc.cli import parser
        for verb in parser()._subparsers._group_actions[0].choices:
            self.assertTrue(re.search(rf"(cluster-arc {verb}\b|`{verb}\b)", text), f"{verb} is undocumented")


if __name__ == "__main__":
    unittest.main()
