"""A note is read before the turn it came for counts, whatever the adapter can do."""
import json
import random
import sys
import textwrap
import time
import unittest

from cluster_arc import Continue, Hold, Inbox, Job, Limited, Unsent, views
from cluster_arc.journal import Journal
from cluster_arc.records import digest, private
from cluster_arc.turns import late_notes
from support import DESK, FLOW, TEAM, JobTest, done, plan, routine
from test_turns import Machine


READ = "read by the conversation that this role has now"


class Notes(JobTest):
    def during(self, role, number=1, text=b"Mind the title.", then=routine):
        """Write a note while the first attempt of a turn runs."""
        self.agents.table[(role, number, 1)] = lambda turn: (
            self.running.note(role, text), then(turn) if callable(then) else then)[1]

    def start(self, sample, table=None, **options):
        self.running = self.job(sample, table, **options)
        return self.running

    def states(self, job):
        return {note["note"]: f"{note['state']} {note['about']}" for note in views.notes(job)}

    def test_every_role_reads_it_before_its_turn_counts(self):
        for sample, role in ((FLOW, "author"), (FLOW, "editor"), (TEAM, "arbiter"), (TEAM, "lead"), (TEAM, "writer")):
            with self.subTest(kind=sample["kind"], role=role):
                job = self.start(sample, name=f"{sample['kind']}-{role}")
                self.during(role)
                self.assertIn(job.run()["phase"], ("done", "approved"))
                first, second = self.agents.of(role)[:2]
                self.assertNotIn(b"Mind the title.", first.prompt)
                self.assertIn(b"[n1] Mind the title.", second.prompt)
                self.assertIn(b"does not count yet", second.prompt)
                self.assertEqual((second.number, second.attempt, second.code, second.session),
                                 (1, 2, first.code, f"{role}-{first.id[:8]}"))
                others = b"".join(turn.prompt for turn in self.agents.calls if turn is not second)
                self.assertNotIn(b"Mind the title.", others, "each conversation gets it once")
                self.assertEqual(self.states(job), {"n1": READ})
                self.assertTrue(views.verify(job)["verified"])

    def test_an_answer_that_was_given_without_it_decides_nothing(self):
        job = self.start(TEAM)
        self.during("arbiter", 2, b"The third line is missing.")
        self.agents.table[("arbiter", 2, 2)] = done("dispatch", "Add the third line.")
        self.assertEqual(job.run()["round"], 2)
        self.assertEqual([stop["choice"] for stop in job.state()["stops"]], ["candidate", "candidate"])
        self.assertIn(b"Add the third line.", self.agents.of("lead")[2].prompt)

    def test_a_role_with_fresh_conversations_gets_it_every_time(self):
        job = self.start(FLOW, {("editor", 1): done("revise", "Too long.")})
        job.note("editor", b"Be strict.")
        job.note("author", b"Be brief.")
        job.run()
        self.assertEqual([b"Be strict." in turn.prompt for turn in self.agents.of("editor")], [True, True])
        self.assertEqual([b"Be brief." in turn.prompt for turn in self.agents.of("author")], [True, False, False])
        job.clear("n1", "It was")
        self.assertEqual(self.states(job), {"n1": "read and closed by operator since", "n2": READ})

    def test_a_new_conversation_gets_the_open_notes_again(self):
        job = self.start(FLOW)
        job.note("author", b"Be brief.")
        job.run(once=True)
        job.pause()
        job.configure(plan(FLOW, roles__author__profile={"model": "other"}))
        job.resume()
        job.run()
        self.assertEqual([b"Be brief." in turn.prompt for turn in self.agents.of("author")], [True, True])

    def test_feedback_for_a_held_turn_is_the_way_out_of_it(self):
        """A role that never found an acceptable answer goes on with what the operator told it."""
        job = self.start(TEAM, {("lead", 2): done(text="I described everything in the pull request.")})
        self.assertEqual(job.run()["active"]["lead"]["status"], "held")
        with self.assertRaisesRegex(Hold, "unreadable"):
            job.settle("lead")
        job.note("lead", b"Name the files that changed.")
        self.assertEqual(self.states(job), {"n1": "waiting its turn is held, settle or drop it"})
        self.assertEqual(job.settle("lead", check=True)["leads_to"], "continue")
        self.agents.table.clear()
        s = job.settle("lead")
        self.assertEqual((s["active"]["lead"]["status"], s["active"]["lead"]["number"]), ("issued", 2))
        self.assertEqual(self.states(job), {"n1": "waiting in the request that goes out next"})
        self.assertEqual(job.run()["phase"], "approved")
        *_, before, after = self.agents.of("lead")
        self.assertIn(b"[n1] Name the files that changed.", after.prompt)
        self.assertEqual((after.code, after.session), (before.code, before.session or f"lead-{before.id[:8]}"))

    def test_dropping_a_held_turn_keeps_the_note_for_the_next(self):
        job = self.start(TEAM, {("lead", 1, 1): OSError("lost")})
        job.run()
        job.note("lead", b"Use one worker.")
        job.drop("lead", "Start over")
        job.run()
        self.assertIn(b"[n1] Use one worker.", self.agents.of("lead")[1].prompt)

    def test_a_limit_takes_notes_along_if_the_request_can_change(self):
        for session in ("cut-off", None):
            with self.subTest(session=session):
                job = self.start(TEAM, name=f"limit-{session}")
                self.during("writer", then=lambda turn: Limited(int(self.clock()), session=session))
                self.assertEqual(job.run()["phase"], "approved")
                prompts = [turn.prompt for turn in self.agents.of("writer")]
                self.assertEqual(len(prompts), 2)
                self.assertIn(b"[n1] Mind the title.", prompts[1])
                self.assertEqual(prompts[1].startswith(prompts[0]), session is None,
                                 "a request that did not arrive goes out again, with the note")

    def test_a_turn_that_has_not_started_takes_the_note_along(self):
        """You pause, say what should be different, and resume. The worker used to do the whole task first."""
        for how in ("note", "one turn", "steer"):
            with self.subTest(how=how):
                job = self.start(TEAM, name=how)
                self.agents.table[("lead", 1)] = lambda turn, job=job: (job.pause(), done("assign")(turn))[1]
                self.assertEqual(job.run()["active"]["writer"]["status"], "issued")
                if how == "steer":
                    job.steer("writer", b"Use the new title.", key="title")
                else:
                    job.note("writer", b"Use the new title.", key="title", turn=1 if how == "one turn" else None)
                self.assertEqual(self.states(job), {
                    "title": "waiting it goes out with the next request of the current turn"})
                job.resume()
                self.assertEqual(job.run()["phase"], "approved")
                only, = self.agents.of("writer")
                self.assertIn(b"Work on writer.", only.prompt)
                self.assertTrue(only.prompt.endswith(b"## Notes from the operator\n\n[title] Use the new title.\n"))
                row, = views.notes(job)
                events = {entry["receipt"]: entry["event"] for entry in views.log(job)}
                self.assertEqual((row["state"], events[row["receipts"]["sent"]], events[row["receipts"]["read"]]),
                                 ("read", "start", "settle"))
                self.assertTrue(views.verify(job)["verified"])

    def test_a_question_that_waits_takes_it_along_as_well(self):
        job = self.start(DESK)
        job.ask("reviewer", b"Which one?", key="one")
        job.ask("reviewer", b"And then?", key="two")
        job.note("reviewer", b"I mean the lines.")
        job.run()
        first, second = self.agents.calls
        self.assertEqual((first.prompt, second.prompt),
                         (b"Which one?\n\n## Notes from the operator\n\n[n1] I mean the lines.\n", b"And then?"))

    def test_a_backup_gets_what_the_assignment_took_in(self):
        job = self.start(plan(TEAM, roles__worker__backup={"model": "spare"}))
        self.agents.table = {("lead", 1): lambda turn: (job.pause(), done("assign")(turn))[1],
                             ("writer", 1, 1): lambda turn: Limited(int(self.clock()))}
        job.run()
        job.note("writer", b"Use blue.")
        job.resume()
        self.assertEqual(job.run()["phase"], "approved")
        first, backup = self.agents.of("writer")
        self.assertEqual([turn.prompt.count(b"Use blue.") for turn in (first, backup)], [1, 1])
        self.assertEqual(backup.profile, {"model": "spare"})

    def test_a_pause_holds_the_note_back_as_well(self):
        job = self.start(FLOW)
        self.during("author", then=lambda turn: (job.pause(), routine(turn))[1])
        s = job.run()
        self.assertEqual((s["phase"], s["active"]["author"]["status"]), ("outline", "issued"))
        self.assertEqual(len(self.agents.calls), 1)
        job.resume()
        self.assertEqual(job.run()["phase"], "done")

    def test_a_note_that_nobody_will_read_is_refused(self):
        for sample, role in ((FLOW, "author"), (TEAM, "lead"), (DESK, "reviewer")):
            job = self.start(sample, name=sample["kind"])
            job.run()
            with self.subTest(kind=sample["kind"]), self.assertRaisesRegex(Hold, "Use ask"):
                job.note(role, b"One more thing.")
            self.assertRaises(Hold, job.note, "nobody", b"Hello?")
            self.assertEqual(job.state()["notes"], {})

    def test_a_note_to_a_question_belongs_to_that_question(self):
        for sample, role, number in ((DESK, "reviewer", 1), (TEAM, "lead", 3)):
            with self.subTest(kind=sample["kind"]):
                job = self.start(sample, name=sample["kind"])
                job.run()
                self.during(role, number, b"I mean the second one.")
                key, _ = job.ask(role, b"What about the first one?")
                job.ask(role, b"Something else.")
                job.run()
                asked = [turn for turn in self.agents.of(role) if turn.kind == "ask"]
                self.assertEqual([turn.attempt for turn in asked], [1, 2, 1])
                self.assertIn(b"[n1] I mean the second one.", asked[1].prompt)
                self.assertEqual(asked[2].prompt, b"Something else.")
                self.assertEqual(self.states(job), {"n1": f"read and closed by {role} since"})
                self.assertEqual(job.answer(key), f"From {role}.")

    def test_dropping_a_question_closes_its_notes(self):
        job = self.start(DESK, {"reviewer": OSError("lost")})
        job.ask("reviewer", b"Hello?")
        job.run()
        job.note("reviewer", b"Anyone?")
        job.drop("reviewer", "Never mind")
        self.assertEqual(self.states(job), {"n1": "closed by operator"})
        self.agents.table.clear()
        job.ask("reviewer", b"Hello again?")
        job.run()
        self.assertEqual(self.agents.calls[-1].prompt, b"Hello again?")

    def test_a_role_can_report_a_note_as_settled(self):
        job = self.start(FLOW, {("author", 1): done("ok", resolved={"n1": "The first line has the date."})})
        job.note("author", b"Mention the date.")
        job.run()
        self.assertEqual(self.states(job), {"n1": "read and closed by author since"})
        self.assertTrue(views.verify(job)["verified"])

    def test_no_result_ever_counts_before_its_notes_were_read(self):
        """Notes at random moments, to random roles, and every journal is checked afterwards."""
        for seed in range(12):
            rng = random.Random(seed)
            job = self.start(plan(TEAM, max_turns=60), name=f"seed{seed}")
            written = []

            def interrupt_with_notes(turn, job=job, rng=rng, written=written):
                for role in [turn.role, *job.state()["active"]]:
                    if len(written) < 8 and rng.random() < 0.4:
                        written.append(role)
                        job.note(role, f"Note {len(written)}.".encode())
                return routine(turn)

            self.agents.table = dict.fromkeys(("arbiter", "lead", "ann", "bob"), interrupt_with_notes)
            self.agents.table[("lead", 1, 1)] = done("assign", workers=("ann", "bob"))
            self.assertEqual(job.run()["phase"], "approved")
            with Journal(job.path, job.rules) as journal:
                before = None
                for row, _, s in journal.walk():
                    if row["kind"] == "settle":
                        turn = before["active"][row["data"]["role"]]
                        self.assertEqual(late_notes(before, turn), [], "a result overtook a note")
                    before = s
            self.assertTrue(written)
            for note in job.state()["notes"].values():
                self.assertTrue(note["read"] or not note["turn"], "written during a turn, but never read")


class Conversations(JobTest):
    """Whoever starts a new conversation in the middle of a turn needs the whole assignment."""

    def test_a_backup_gets_the_assignment_and_the_notes_in_between(self):
        job = self.job(plan(TEAM, roles__worker__backup={"model": "spare"}))
        self.agents.table = {
            ("writer", 1, 1): lambda turn: (job.note("writer", b"Use blue."), Continue("w", turn.profile))[1],
            ("writer", 1, 2): lambda turn: (job.note("writer", b"No, green."), Limited(int(self.clock()), session="w"))[1]}
        self.assertEqual(job.run()["phase"], "approved")
        _, second, spare = self.agents.of("writer")
        self.assertIn(b"[n1] Use blue.", second.prompt)
        self.assertEqual((spare.profile, spare.session), ({"model": "spare"}, None))
        for text in (b"Work on writer.", b"dispatch 1", b"have taken effect elsewhere", b"[n1] Use blue.", b"[n2] No, green."):
            self.assertIn(text, spare.prompt)

    def test_an_empty_meter_before_a_later_segment_does_not_lose_the_assignment(self):
        job = self.job(plan(FLOW, roles__author__backup={"model": "spare"}))
        self.agents.table = {("author", 1, 1): lambda turn: (self.agents.empty.append(
            [{"name": "five hours", "remaining": 0}]), Continue("a", turn.profile))[1]}
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual(self.agents.of("author")[1].profile, {"model": "spare"})
        self.assertIn(FLOW["steps"]["outline"]["task"].encode(), self.agents.of("author")[1].prompt)

    def test_a_result_taken_back_starts_from_the_assignment(self):
        job = self.job(TEAM)
        self.agents.table = {
            ("writer", 1, 1): lambda turn: (job.note("writer", b"Use blue."), Continue("w", turn.profile))[1],
            ("writer", 1, 2): lambda turn: (job.pause(), done(text="No tools.")(turn))[1]}
        job.run()
        job.retry("writer", confirmed="No command ran")
        job.resume()
        self.assertEqual(job.run()["phase"], "approved")
        first, _, again = self.agents.of("writer")
        self.assertTrue(again.prompt.startswith(first.prompt))
        self.assertIsNone(again.session)
        self.assertIn(b"[n1] Use blue.", again.prompt, "it was only in the conversation that is gone")
        self.assertTrue(views.verify(job)["verified"])

    def test_a_later_result_taken_back_also_starts_from_its_assignment(self):
        job = self.job(TEAM, {("arbiter", 2): done("dispatch", "Once more.")})
        self.agents.table |= {
            ("writer", 2, 1): lambda turn: Continue(turn.session, turn.profile),
            ("writer", 2, 2): lambda turn: (job.pause(), done(text="No tools.")(turn))[1]}
        job.run()
        job.retry("writer", confirmed="No command ran")
        job.resume()
        self.assertEqual(job.run()["phase"], "approved")
        _, first, _, again = self.agents.of("writer")
        self.assertEqual((again.prompt, again.session), (first.prompt, first.session))

    def test_a_backup_does_not_hear_what_was_cleared(self):
        job = self.job(plan(TEAM, roles__worker__backup={"model": "spare"}))
        self.agents.table = {
            ("writer", 1, 1): lambda turn: (job.note("writer", b"Use blue."), Continue("w", turn.profile))[1],
            ("writer", 1, 2): lambda turn: (job.clear("n1", "A mistake"), Limited(int(self.clock()), session="w"))[1]}
        self.assertEqual(job.run()["phase"], "approved")
        self.assertNotIn(b"Use blue.", self.agents.of("writer")[2].prompt)


class Live(JobTest):
    """An adapter that reaches the running agent says so, which saves a segment."""

    def test_heard_notes_need_no_second_answer(self):
        for kind, outcome in (("done", done("ok", heard=["n1", "n7"], resolved={"n1": "It has one."})),
                              ("continue", lambda turn: Continue("a", turn.profile, heard=("n1",))),
                              ("limit", lambda turn: Limited(int(self.clock()), session="a", heard=("n1",)))):
            with self.subTest(kind=kind):
                job = self.job(FLOW, name=kind)
                self.agents.table[("author", 1, 1)] = lambda turn: (job.note("author", b"Add a date."), outcome(turn))[1]
                self.assertEqual(job.run()["phase"], "done")
                self.assertFalse(any(b"Add a date." in turn.prompt for turn in self.agents.calls))
                self.assertEqual(views.notes(job)[0]["state"], "read")

    def test_a_broken_list_costs_a_segment_and_not_the_turn(self):
        for heard in (None, "n12", {"n1": True}, 7):
            with self.subTest(heard=heard):
                job = self.job(FLOW, name=f"heard-{type(heard).__name__}".lower())
                self.agents.table[("author", 1, 1)] = lambda turn: (
                    job.note("author", b"Add a date."), done("ok", heard=heard)(turn))[1]
                self.assertEqual(job.run()["phase"], "done")
                self.assertIn(b"[n1] Add a date.", self.agents.of("author")[1].prompt)
        self.assertEqual([row.get("notes") for row in views.log(job) if row["event"] == "continue"], [["n1"]])

    def test_a_note_that_could_not_arrive_was_not_heard(self):
        job = self.job(FLOW)
        self.agents.table[("author", 1, 1)] = lambda turn: (
            job.note("author", b"Add a date."), Limited(int(self.clock()), heard=("n1",)))[1]
        job.run()
        first, second = self.agents.of("author")[:2]
        self.assertNotIn(b"Add a date.", first.prompt)
        self.assertIn(b"[n1] Add a date.", second.prompt)

    def test_a_program_can_watch_the_file(self):
        path = self.base / "agent.py"
        path.write_text(textwrap.dedent("""
            import json, pathlib, sys, time
            turn = json.load(sys.stdin)
            notes, seen = pathlib.Path(turn["inbox"]), []
            print(json.dumps({"say": "working"}), flush=True)
            for _ in range(500 if turn["attempt"] == 1 else 0):
                if notes.exists():
                    seen = [json.loads(line) for line in notes.read_text().splitlines()]
                    break
                time.sleep(0.02)
            print(json.dumps({"id": turn["id"], "session": "s", "profile": turn["profile"],
                              "heard": [note["id"] for note in seen],
                              "text": "Read: " + ", ".join(note["text"] for note in seen)}))
        """))
        sample = plan(DESK, members={"reviewer": {"profiles": {"default": {"command": [sys.executable, str(path)]}}}})
        job = Job.create(self.base / "job", sample, adapter="command", poll=0.02)
        key, _ = job.ask("reviewer", b"Wait for me.")
        written = []

        def wait(seconds):
            if not written and (job.root / "messages/reviewer.jsonl").exists():
                written.append(Job(job.root).note("reviewer", b"Here I am."))
            time.sleep(0.01)

        job.wait = wait
        job.run()
        self.assertEqual(job.answer(key), "Read: Here I am.")
        self.assertEqual(self.kinds(job), ["open", "ask", "start", "note", "settle"])
        path, = job.root.glob("turns/*/inbox.jsonl")
        rows = [json.loads(line) for line in private(path).read_text().splitlines()]
        self.assertEqual([(row["id"], row["text"]) for row in rows], [("n1", "Here I am.")])
        self.assertTrue(views.verify(job)["verified"])

    def test_the_file_has_only_what_is_new_for_this_attempt(self):
        job, seen = self.job(FLOW), []

        def look(turn):
            if turn.attempt < 3 and turn.number == 1:
                job.note("author", f"During {turn.attempt}.".encode())
            seen.append([row["text"] for row in Inbox(turn).new()])
            return routine(turn)

        job.note("author", b"Before.")
        self.agents.table["author"] = look
        job.run()
        self.assertEqual(seen, [["During 1."], ["During 2."], [], []])


class Interrupted(JobTest):
    """Interrupting is how a note is read at once when the adapter cannot pass it on."""

    def stopped(self, *notes, outcome=None):
        job = self.job(TEAM)
        self.agents.interrupt = lambda turn, force: None

        def attempt(turn):
            for note in notes:
                job.note("writer", note)
            self.reopen(job).interrupt("writer")
            return (outcome or (lambda turn: Continue("w", turn.profile)))(turn)

        self.agents.table[("writer", 1, 1)] = attempt
        return job

    def test_it_goes_on_with_the_notes_that_wait(self):
        job = self.stopped(b"Use the other file.")
        self.assertEqual(job.run()["phase"], "approved")
        second = self.agents.of("writer")[1]
        self.assertIn(b"[n1] Use the other file.", second.prompt)
        self.assertEqual((second.session, second.attempt), ("w", 2))
        self.assertIn("interrupt", self.kinds(job))

    def test_without_a_note_it_is_held_until_someone_decides(self):
        job = self.stopped()
        self.assertEqual(job.run()["active"]["writer"]["status"], "held")
        self.assertIn("It was interrupted", views.status(job)["waiting_for"][0])
        self.agents.evidence["writer"] = lambda turn: Continue("w", turn.profile)
        job.settle("writer")
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual(self.agents.of("writer")[1].session, "w")

    def test_an_answer_that_was_faster_counts(self):
        job = self.stopped(outcome=done(text="Done already."))
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual(len(self.agents.of("writer")), 1)

    def test_an_attempt_that_never_began_is_not_sent_again_unasked(self):
        job = self.stopped(b"Wait.", outcome=lambda turn: Unsent({"program": "never began"}))
        self.assertEqual(job.run()["active"]["writer"]["status"], "held")
        self.assertIn("interrupted before it began", views.status(job)["waiting_for"][0])
        self.agents.evidence["writer"] = Unsent({"program": "never began"})
        job.retry("writer")
        self.assertEqual(job.run()["phase"], "approved")

    def test_an_adapter_that_cannot_stop_leaves_no_trace(self):
        job = self.job(FLOW)
        self.agents.table[("author", 1)] = lambda turn: (
            self.assertRaises(Hold, self.reopen(job).interrupt, "author"), routine(turn))[1]
        self.assertEqual(job.run()["phase"], "done")
        self.assertNotIn("interrupt", self.kinds(job))


class Rules(unittest.TestCase):
    def setUp(self):
        self.m = Machine(FLOW)
        self.role = self.m.start(self.m.issue())
        self.m("note", role=self.role, text=digest("first"))

    def refuse(self, kind, **data):
        before = self.m.s
        self.assertRaises(Hold, self.m, kind, **data)
        self.assertEqual(self.m.s, before)

    def test_only_waiting_notes_can_be_taken_in(self):
        m, answer = self.m, self.m.answer(self.role, request=digest("go on"), unreadable=False)
        for keys in (["n2"], ["n1", "n1"]):
            self.refuse("continue", **answer, notes=keys)
            self.refuse("continue", **answer, heard=keys)
        self.refuse("continue", **answer, notes=["n1"], heard=["n1"])
        m("continue", **answer, notes=["n1"])
        self.assertEqual(m.s["notes"]["n1"]["read"], [], "not before the answer proves it")
        m.start(self.role)
        self.refuse("settle", **m.answer(self.role, report=digest("r"), choice="ok", heard=["n1"]))
        m.settle(self.role, "ok", resolved={"n1": digest("done")})
        self.assertEqual(m.s["notes"]["n1"]["read"], [m.s["sessions"][self.role]["id"]])

    def test_a_start_changes_the_request_only_for_notes(self):
        m = Machine(DESK)
        m("ask", key="q", role="reviewer", request=digest("q"), profile="default")
        self.assertRaises(Hold, m, "start", **m.at("reviewer"), request=digest("other"))
        m("note", role="reviewer", text=digest("note"))
        for more in (dict(notes=["n1"]), dict(notes=["n1"], request=digest("q")),
                     dict(notes=["n2"], request=digest("both")), dict(notes=["n1", "n1"], request=digest("both"))):
            with self.subTest(**more):
                self.assertRaises(Hold, m, "start", **m.at("reviewer"), **more)
        m("start", **m.at("reviewer"), notes=["n1"], request=digest("both"))
        turn = m.turn("reviewer")
        self.assertEqual((turn["request"], turn["task"], turn["noted"]), (digest("both"), digest("both"), []))
        self.assertEqual(late_notes(m.s, turn), [])

    def test_a_repeated_request_cannot_claim_new_notes(self):
        m = self.m
        self.assertRaises(Hold, m.limit, self.role, heard=["n1"])
        m.limit(self.role, session=digest("begun"))
        self.assertRaises(Hold, m.release, self.role, notes=["n1"])
        m.release(self.role, request=digest("go on"), notes=["n1"])
        self.assertEqual(m.turn(self.role)["noted"], ["n1"])

    def test_starting_anew_needs_a_turn_without_a_conversation(self):
        m = self.m
        m("continue", **m.answer(self.role), request=digest("go on"), unreadable=False, notes=["n1"])
        m("hold", **m.at(m.start(self.role)), evidence=digest("?"))
        session = m.turn(self.role)["session"]
        self.assertRaises(Hold, m.retry, self.role, anew=True)
        m.retry(self.role, discard=session, anew=True, proven=False)
        turn = m.turn(self.role)
        self.assertEqual((turn["request"], turn["session"], turn["noted"]), (turn["task"], None, []))
        self.assertEqual(late_notes(m.s, turn), ["n1"])


if __name__ == "__main__":
    unittest.main()
