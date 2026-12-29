"""The next team starts from an approved one, with only the members you carry."""
import json
import unittest

from cluster_arc import Hold, Job, duplicate, views
from cluster_arc.records import scan
from support import DESK, FLOW, TEAM, JobTest, Script, done, routine


class Duplicate(JobTest):
    def setUp(self):
        super().setUp()
        given = self.base / "given"
        given.mkdir()
        (given / "spec.md").write_text("The rules.")

        def build(turn):
            (turn.work / "result.txt").write_text("built")
            return done(text="Built it.", position={"at": turn.number})(turn)

        self.first = self.job(TEAM, {"writer": build}, name="first", goal=b"First goal.", inputs=given)
        self.first.run()
        self.forked = []

    def fork(self, role, session, position, target, new_role):
        self.forked.append((role, session, position))
        return session, position

    def copy(self, name="second", goal=b"Second goal.", **options):
        self.agents.fork = self.fork
        self.agents.calls.clear()
        return duplicate(self.first, self.base / name, goal, clock=self.clock, wait=self.clock.wait,
                         **options)

    def test_a_carried_member_remembers_and_the_others_start_fresh(self):
        key, _ = self.first.ask("arbiter", b"What would you do next?")
        self.first.run()
        before = scan(self.first.root)
        old = {role: self.first.objects.read(kept["id"]).decode()
               for role, kept in self.first.state()["sessions"].items()}
        second = self.copy(carry=["arbiter"])
        s = second.state()
        self.assertEqual((s["phase"], s["round"], s["turns"], s["approval"]), ("draft", 0, {}, None))
        self.assertEqual(self.agents.calls, [], "nothing starts on its own")
        self.assertEqual(second.run()["phase"], "approved")
        self.assertEqual(self.agents.of("arbiter")[0].session, old["arbiter"])
        self.assertIn(b"Second goal.", self.agents.of("arbiter")[0].prompt)
        self.assertNotIn(b"First goal.", self.agents.of("arbiter")[0].prompt)
        for role in ("lead", "writer"):
            self.assertIsNone(self.agents.of(role)[0].session)
        self.assertEqual(scan(self.first.root), before, "the first team is untouched")
        self.assertTrue(views.verify(second)["verified"])
        self.assertEqual(self.first.answer(key), "From arbiter.")

    def test_what_moves_along(self):
        second = self.copy()
        self.assertEqual((second.root / "work/result.txt").read_text(), "built")
        (second.root / "work/result.txt").write_text("changed")
        self.assertEqual((self.first.root / "work/result.txt").read_text(), "built")
        inputs = second.root / "inputs"
        self.assertEqual((inputs / "goal.md").read_text(), "Second goal.")
        self.assertEqual((inputs / "spec.md").read_text(), "The rules.")
        past = inputs / "ancestry/first"
        self.assertEqual((past / "goal.md").read_text(), "First goal.")
        self.assertEqual((past / "work/result.txt").read_text(), "built")
        self.assertEqual(sorted(p.name for p in (past / "reports").iterdir()),
                         sorted(p.name for p in (self.first.root / "reports").iterdir()))
        said = [json.loads(line) for line in (past / "messages.jsonl").read_text().splitlines()]
        self.assertEqual([row["role"] for row in said], ["arbiter", "lead", "writer", "lead", "arbiter"])

    def test_later_edits_do_not_reach_the_new_team(self):
        (self.first.root / "work/result.txt").write_text("edited after the approval")
        self.assertEqual((self.copy().root / "work/result.txt").read_text(), "built")

    def test_a_grandchild_keeps_the_whole_ancestry(self):
        second = self.copy()
        second.run()
        third = duplicate(second, self.base / "third", b"Third goal.")
        past = third.root / "inputs/ancestry"
        self.assertEqual(sorted(p.name for p in past.iterdir()), ["first", "second"])
        self.assertEqual((past / "second/goal.md").read_text(), "Second goal.")
        self.assertEqual((past / "first/goal.md").read_text(), "First goal.")

    def test_a_carried_worker_continues_under_its_name(self):
        second = self.copy(carry=["writer"])
        second.run()
        self.assertEqual(self.forked, [("writer", self.agents.of("writer")[0].session, {"at": 1})])
        self.assertEqual(self.agents.of("writer")[0].position, {"at": 1})

    def test_a_member_of_another_job_can_join(self):
        desk = self.job(DESK, {"reviewer": done(text="Noted.")}, name="desk")
        desk.ask("reviewer", b"Remember this.")
        desk.run()
        self.first = self.reopen(self.first)
        second = self.copy(carry={"arbiter": (desk, "reviewer"), "writer": (self.first, "writer")})
        self.assertEqual(views.status(second)["carried"],
                         {"arbiter": "desk:reviewer", "writer": "first:writer"})
        self.assertEqual(second.run()["phase"], "approved")
        self.assertRegex(self.agents.of("arbiter")[0].session, "^reviewer-")

    def test_one_held_question_does_not_block_a_copy(self):
        self.agents.table["lead"] = lambda turn: OSError("lost") if turn.kind == "ask" else routine(turn)
        self.first.ask("lead", b"Anything else?")
        self.assertEqual(self.first.run()["active"]["lead"]["status"], "held")
        self.assertRaises(Hold, self.copy, carry=["lead"])
        self.assertEqual(self.copy(carry=["arbiter"]).run()["phase"], "approved")

    def test_refusals_happen_before_anything_is_written(self):
        for options in (dict(carry=["ghost"]), dict(carry=["lead", "lead"]), dict(goal=b""),
                        dict(goal=b"\xff")):
            with self.subTest(options=options):
                self.assertRaises(Hold, self.copy, **options)
                self.assertFalse((self.base / "second").exists())
        self.assertRaises(Hold, self.copy, name="first")
        unfinished = self.job(TEAM, name="unfinished")
        self.assertRaises(Hold, duplicate, unfinished, self.base / "x", b"goal")
        self.assertRaises(Hold, duplicate, self.job(FLOW, name="flow"), self.base / "x", b"goal")

    def test_a_copy_that_was_cut_short_is_not_a_job(self):
        def fail(*args):
            raise OSError("disk full")

        self.agents.fork = fail
        with self.assertRaises(OSError):
            duplicate(self.first, self.base / "half", b"Goal.", carry=["lead"])
        self.assertRaises(Hold, Job, self.base / "half")
        self.assertRaises(Hold, duplicate, self.first, self.base / "half", b"Goal.")

    def test_conversations_need_an_adapter_that_can_copy_them(self):
        with self.assertRaisesRegex(Hold, "cannot copy"):
            duplicate(self.first, self.base / "plain", b"Goal.", carry=["lead"])

    def test_the_new_team_may_use_another_adapter(self):
        other = Script()
        second = self.copy(adapter=other)
        self.assertEqual(second.run()["phase"], "approved")
        self.assertEqual((len(other.calls), self.agents.calls), (5, []))


if __name__ == "__main__":
    unittest.main()
