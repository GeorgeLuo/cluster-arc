"""What an operator can see, and what verify notices."""
import json
import unittest

from cluster_arc import Hold, Limited, Running, duplicate, views
from support import DESK, FLOW, TEAM, JobTest, done, plan, routine


class Status(JobTest):
    def state(self, job):
        view = views.status(job)
        return view["state"], " | ".join(view["waiting_for"])

    def test_every_state_says_what_comes_next(self):
        job = self.job(FLOW, name="ready")
        self.assertEqual(self.state(job), ("ready", "a driver. Use start or run"))
        job.pause()
        self.assertEqual(self.state(job), ("paused", "an operator. Use resume"))
        job.resume()
        job.run()
        self.assertEqual(self.state(job), ("finished", ""))
        job = self.job(FLOW, {"author": lambda turn: (job.pause(), Limited(int(self.clock())))[1]},
                       name="limited")
        job.run()
        self.assertEqual(self.state(job)[0], "paused")
        self.assertRegex(self.state(job)[1], r"author turn 1, usage limit until 20\d\d-.* \| an operator")
        job.resume()
        self.assertRegex(self.state(job)[1], r"usage limit until .* \| a driver")
        self.assertEqual(self.state(job)[0], "limited")
        job = self.job(FLOW, {"author": Running()}, {"author": Running()}, name="outside")
        self.leave(job)
        self.assertEqual(self.state(job)[0], "running")
        self.assertIn("nobody drives it", self.state(job)[1])
        self.assertEqual(self.state(self.job(DESK, name="desk")), ("idle", ""))
        self.assertEqual(self.state(self.job(plan(TEAM, roles__arbiter=None), name="seat")),
                         ("operator", "your decision: dispatch"))

    def test_private_text_and_handles_stay_out(self):
        job = self.job(TEAM, {"writer": done(text="SECRET report")}, goal=b"SECRET goal")
        job.run(once=True)
        job.note("lead", b"SECRET note")
        job.run()
        job.ask("writer", b"SECRET question")
        self.agents.table["writer"] = OSError("SECRET failure")
        job.run()
        handles = [job.objects.read(kept["id"]).decode() for kept in job.state()["sessions"].values()]
        shown = json.dumps([views.status(job), views.log(job), views.usage(job, meters=True),
                            views.verify(job), *views.overview(self.base, lambda path: job)])
        for private in ("SECRET", *handles):
            self.assertNotIn(private, shown)
        self.assertIn("SECRET note", json.dumps(views.notes(job)), "notes are shown on request")

    def test_log_can_be_shortened(self):
        job = self.job(TEAM)
        job.run()
        rows = views.log(job)
        self.assertEqual([row["seq"] for row in rows], list(range(1, len(rows) + 1)))
        self.assertEqual((views.log(job, 2), views.log(job, 0)), (rows[-2:], []))
        self.assertEqual([row["workers"] for row in rows if "workers" in row], [["writer"]])

    def test_meters_are_shown_as_known_unknown_or_broken(self):
        job = self.job(FLOW)
        job.run()
        reading = [{"name": "five hours", "remaining": 0.25}]
        for meter, shown in ((lambda profile: reading, reading), (lambda profile: None, "unknown"),
                             (lambda profile: 1 / 0, "unavailable, ZeroDivisionError")):
            self.agents.meter = meter
            self.assertEqual(views.usage(job, meters=True)["meters"][0]["meters"], shown)
        self.assertNotIn("meters", views.usage(job))


class Verify(JobTest):
    def setUp(self):
        super().setUp()

        def write(turn):
            (turn.folder / "log").write_text("evidence")
            (turn.work / "file").write_text("result")
            return routine(turn)

        self.done = self.job(TEAM, {"writer": write})
        self.done.run()

    def test_a_good_job(self):
        report = views.verify(self.done)
        self.assertEqual((report["verified"], report["attempts"]), (True, 5))

    def test_every_kind_of_change_is_noticed(self):
        root, s = self.done.root, self.done.state()
        saved = self.done.objects.load(s["snapshot"])["file"]["sha256"]
        targets = dict(prompt=root / "objects" / s["latest"]["lead"]["request"],
                       report=root / "objects" / s["latest"]["writer"]["report"],
                       snapshot=root / "objects" / saved,
                       listing=root / "objects" / s["snapshot"],
                       evidence=root / "turns" / s["latest"]["writer"]["id"] / "log",
                       copy=min((root / "reports").iterdir()), input=root / "inputs/goal.md")
        for name, path in targets.items():
            with self.subTest(changed=name):
                before = path.read_bytes()
                path.chmod(0o600)
                path.write_bytes(before + b" ")
                self.assertRaises(Hold, views.verify, self.done)
                path.write_bytes(before)
                self.assertTrue(views.verify(self.done)["verified"])
        (root / "turns" / ("0" * 64)).mkdir()
        self.assertRaises(Hold, views.verify, self.done)

    def test_what_is_no_damage(self):
        (self.done.root / "work/file").write_text("edited after the approval")
        min((self.done.root / "reports").iterdir()).unlink()
        (self.done.root / "reports/.pending-1").write_text("left by a killed process")
        self.assertTrue(views.verify(self.done)["verified"])
        second = duplicate(self.done, self.base / "second", b"Next.")
        self.assertFalse(list(second.root.rglob(".pending-*")))

    def test_a_duplicate_verifies_its_carried_conversations(self):
        self.agents.fork = lambda role, session, position, target, new_role: (session, {"at": 1})
        second = duplicate(self.done, self.base / "second", b"Next.", carry=["lead"])
        self.assertTrue(views.verify(second)["verified"])
        kept = second.state()["sessions"]["lead"]
        (second.root / "objects" / kept["position"]).unlink()
        self.assertRaises(Hold, views.verify, second)


if __name__ == "__main__":
    unittest.main()
