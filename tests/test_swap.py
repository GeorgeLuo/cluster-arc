"""A new agent takes the seat of a role, never its conversation. All agents here are local scripts."""
import json
import shutil
import sys
from unittest.mock import patch

from cluster_arc import Continue, Done, Hold, Job, Limited, Pending, Refused, Unsent, history, views
from cluster_arc.messages import JobMessages
from cluster_arc.records import exclusive, sha
from support import DESK, FLOW, TEAM, JobTest, done, plan

TARGET = {"provider": "other", "model": "artist", "effort": "high", "options": {"cache": False}}
HEADER = b"You take over the seat of another agent"
OLD = b"From reviewer."


class Seats(JobTest):
    def test_independent_named_worker_swaps_between_operator_rounds(self):
        sample = plan(TEAM, roles__arbiter=None, worker_efforts={"writer": "low", "tester": "high"},
                      roles__worker__backup={"model": "spare"})
        two = done("assign", workers=("writer", "tester"))
        job = self.job(sample, {("lead", 1): two, ("lead", 3): two, ("lead", 5): two,
                               "tester": done("return", "Independent evidence.")})
        job.decide("dispatch", b"First round.")
        job.run()
        job.pause()
        old = job.state()
        prior = self.events(job)
        job.swap("writer", TARGET, history=True)
        job = self.reopen(job)
        pending = job.state()
        self.assertEqual(self.events(job)[:-1], prior)
        for key in ("latest", "seen", "usage", "notes", "reports", "snapshot", "stops", "turns"):
            self.assertEqual(pending[key], old[key])
        self.assertEqual(pending["sessions"], {r: v for r, v in old["sessions"].items() if r != "writer"})
        self.assertEqual(job.rules.worker_profile(pending, "writer"), TARGET)
        self.assertNotIn("backup", job.rules.role(pending, "writer"))
        self.assertIn("backup", job.rules.role(pending, "tester"))
        self.assertEqual(pending["plan"]["worker_efforts"], {"tester": "high"})
        self.assertEqual(views.status(job)["replacements"]["writer"]["profile"], TARGET)
        for change in (lambda: job.effort("writer", "low"), lambda: job.configure(sample)):
            with self.assertRaisesRegex(Hold, "writer waits for the first turn of a new agent. Use swap"):
                change()
        self.assertEqual(len(self.agents.of("writer")), 1)
        job.resume()
        job.decide("dispatch", b"Second round.")
        job.run()
        job.effort("writer", "medium")
        job.decide("dispatch", b"Third round.")
        job.run()
        first, second, third = self.agents.of("writer")
        self.assertEqual(first.profile["effort"], "low")
        self.assertIsNone(second.session)
        self.assertIsNone(second.position)
        self.assertEqual(second.profile, TARGET)
        self.assertIn(HEADER, second.prompt)
        self.assertIn(b'"text":"Work on writer."', second.prompt)
        self.assertIn(b'"text":"From writer."', second.prompt)
        self.assertNotIn(b"Independent evidence.", second.prompt)
        self.assertIn(b"Second round.", second.prompt)
        self.assertNotIn(b"First round.", second.prompt)
        self.assertNotIn(HEADER, third.prompt)
        self.assertEqual(third.profile, TARGET | dict(effort="medium"))
        self.assertNotEqual(sha(third.session.encode()), old["sessions"]["writer"]["id"])
        for role in ("lead", "tester"):
            for turn in self.agents.of(role)[1:]:
                self.assertEqual(sha(turn.session.encode()), old["sessions"][role]["id"])
                self.assertNotIn(HEADER, turn.prompt)
        job.effort("writer", None)
        self.assertEqual(job.rules.worker_profile(job.state(), "writer"), TARGET)
        self.assertTrue(views.verify(self.reopen(job))["verified"])

    def test_swapping_a_controller_keeps_instructions_and_unread_work(self):
        job = self.job(plan(TEAM, roles__arbiter=None))
        job.decide("dispatch", b"Work here.")
        job.run(once=True)
        job.run(once=True)
        self.assertEqual(job.pause()["unread"], ["writer"])
        job.swap("lead", TARGET)
        self.assertEqual(job.state()["unread"], ["writer"])
        job.resume()
        self.assertEqual(job.run()["phase"], "review")
        turn = self.agents.of("lead")[-1]
        self.assertIsNone(turn.session)
        self.assertIn(b"From writer.", turn.prompt)
        self.assertIn(TEAM["roles"]["lead"]["instructions"].encode(), turn.prompt)
        self.assertNotIn(HEADER, turn.prompt)
        self.assertEqual(turn.profile, TARGET)

    def test_unread_result_cannot_restore_a_replaced_worker(self):
        job = self.job(TEAM)
        for _ in range(3):
            job.run(once=True)
        job.pause()
        job.swap("writer", TARGET)
        with self.assertRaises(Hold):
            job.retry("writer", confirmed="Operator request")
        job.resume()
        approved = job.run()["approval"]
        job.ask("writer", b"How did it go?")
        job.run()
        self.assertIsNone(self.agents.of("writer")[-1].session)
        self.assertEqual(self.agents.of("writer")[-1].profile, TARGET)
        self.assertEqual(job.state()["approval"], approved)
        views.verify(job)

    def test_flow_chronology_repeated_replacement_and_fresh_step_guard(self):
        job = self.job(FLOW, {("author", 1): done("ok", "Outline."), ("author", 2): done("ok", "Draft.")})
        job.run()
        job.pause()
        with self.assertRaises(Hold):
            job.swap("editor", TARGET)
        for i in (1, 2):
            job.swap("author", TARGET, history=True, include_inputs=True)
            job.resume()
            job.ask("author", b"What remains?")
            job.run()
            job.pause()
        first, second = self.agents.of("author")[-2:]
        self.assertLess(first.prompt.index(b"Outline."), first.prompt.index(b"Draft."))
        self.assertIn(FLOW["steps"]["draft"]["task"].encode(), first.prompt)
        self.assertNotIn(b"Outline.", second.prompt)
        self.assertIn(b"From author.", second.prompt)
        self.assertIsNone(second.session)
        views.verify(job)


class Choice(JobTest):
    """Nothing is final before the new agent has answered. A typo must not cost the seat."""

    def test_a_profile_that_does_not_work_can_be_corrected(self):
        job = self.job(DESK, {"reviewer": done(text="Seven.")})
        job.ask("reviewer", b"Which number?")
        job.run()
        job.pause()
        first = job.swap("reviewer", {"model": "tpyo"})
        job.resume()
        self.agents.table["reviewer"] = Refused("There is no such model")
        job.ask("reviewer", b"Lost question.")
        self.assertEqual(job.run()["active"]["reviewer"]["status"], "held")
        job.drop("reviewer", "The model does not exist")
        job.pause()
        self.assertRaisesRegex(Hold, "Use swap", job.enroll, "reviewer", {"profiles": {"default": TARGET}})
        again = job.swap("reviewer", TARGET, history=True, include_inputs=True)
        self.assertEqual(again["former"], first["former"], "it still follows the same conversation")
        job.resume()
        self.agents.table["reviewer"] = done(text="Seven again.")
        key, _ = job.ask("reviewer", b"And now?")
        job.run()
        turn = self.agents.calls[-1]
        self.assertEqual((job.answer(key), turn.profile, turn.session), ("Seven again.", TARGET, None))
        for part in (b"Which number?", b"Seven.", b"And now?"):
            self.assertIn(part, turn.prompt)
        job.pause()
        self.assertNotEqual(job.swap("reviewer", {"model": "third"})["former"], first["former"])
        self.assertTrue(views.verify(self.reopen(job))["verified"])

    def test_every_kind_of_seat_can_be_corrected(self):
        for sample, role in ((TEAM, "lead"), (TEAM, "arbiter"), (TEAM, "writer"), (FLOW, "author")):
            with self.subTest(role=role):
                job = self.job(sample, name=role)
                job.run()
                job.pause()
                job.swap(role, {"model": "tpyo"})
                job.swap(role, TARGET, history=True, include_inputs=True)
                job.resume()
                job.ask(role, b"Who are you?")
                job.run()
                turn = self.agents.calls[-1]
                self.assertEqual((turn.role, turn.profile, turn.session), (role, TARGET, None))
                self.assertIn(HEADER, turn.prompt)
                self.assertTrue(views.verify(job)["verified"])

    def test_a_seat_can_be_given_up_instead(self):
        job = self.job(DESK)
        job.ask("reviewer", b"One?")
        job.run()
        job.pause()
        job.swap("reviewer", TARGET)
        s = job.retire("reviewer", "Nobody needs it")
        self.assertEqual((s["replacements"], views.status(job)["members"]), ({}, {"reviewer": "retired"}))
        job.enroll("reviewer", {"profiles": {"default": {"model": "later"}}})
        job.resume()
        job.ask("reviewer", b"Two?")
        job.run()
        self.assertEqual(self.agents.calls[-1].profile, {"model": "later"})
        self.assertTrue(views.verify(job)["verified"])

    def test_a_program_needs_no_model(self):
        """The command adapter knows an agent by its program. It says itself if that is missing."""
        agent = self.base / "agent.py"
        agent.write_text("import json, sys\nturn = json.load(sys.stdin)\nprint(json.dumps(dict(id=turn['id'], "
                         "session=turn['session'] or turn['id'], profile=turn['profile'], text=sys.argv[1])))\n")
        old, new = ({"command": [sys.executable, str(agent), word]} for word in ("old", "new"))
        job = Job.create(self.base / "job", plan(DESK, members__reviewer__profiles={"default": old}),
                         adapter="command", poll=0.01)
        job.ask("reviewer", b"Who?")
        job.run()
        job.pause()
        for bad, reason in (({"effort": "high"}, "complete profile"), ({"model": "x"}, "needs a command")):
            self.assertRaisesRegex(Hold, reason, job.swap, "reviewer", bad)
        job.swap("reviewer", new)
        job.resume()
        key, _ = job.ask("reviewer", b"Who?")
        job.run()
        self.assertEqual(job.answer(key), "new")

    def test_the_meter_of_the_new_agent_shows_before_its_first_turn(self):
        job = self.job(DESK)
        job.ask("reviewer", b"One?")
        job.run()
        job.pause()
        job.swap("reviewer", TARGET)
        self.agents.meter = lambda profile: [{"name": profile["model"], "remaining": 0.5}]
        self.assertEqual([row["meters"][0]["name"] for row in views.usage(job, meters=True)["meters"]],
                         ["example", TARGET["model"]])

    def test_a_seat_without_a_conversation_says_what_to_use(self):
        for sample, role, tool in ((DESK, "reviewer", "enroll"), (TEAM, "lead", "configure"),
                                   (TEAM, "ann", "configure")):
            job = self.job(sample, name=f"{sample['kind']}-{role}")
            job.pause()
            self.assertRaisesRegex(Hold, f"Use {tool}", job.swap, role, TARGET)


class PlanInForce(JobTest):
    """The file that a job was created from is out of date after a swap."""

    def test_an_older_plan_cannot_take_the_seat_back(self):
        for sample, role in ((plan(TEAM, max_turns=5), "writer"), (plan(TEAM, max_turns=5), "lead"),
                             (plan(FLOW, max_turns=3), "author")):
            with self.subTest(role=role):
                job = self.job(sample, name=role)
                job.run()
                job.pause()
                job.swap(role, TARGET)
                with self.assertRaisesRegex(Hold, f"{role} waits for the first turn"):
                    job.configure(sample | dict(max_turns=50))
                job.resume()
                job.ask(role, b"Who are you?")
                before = job.run()["sessions"][role]
                job.pause()
                with self.assertRaisesRegex(Hold, f"has the seat of {role} now.*use swap"):
                    job.configure(sample | dict(max_turns=50))
                s = job.configure(job.state()["plan"] | dict(max_turns=50))
                self.assertEqual((s["plan"]["max_turns"], s["sessions"][role]), (50, before))
                self.assertTrue(views.verify(job)["verified"])

    def test_without_a_swap_a_new_profile_still_starts_over(self):
        job = self.job(TEAM)
        job.run()
        job.pause()
        self.assertNotIn("writer", job.configure(plan(TEAM, roles__worker__profile={"model": "other"}))["sessions"])

    def test_a_backup_at_work_stays_in_the_plan(self):
        """A plan without it used to end in a crash at the next turn."""
        sample = plan(FLOW, roles__author__backup={"model": "spare"})
        job = self.job(sample, {("author", 1, 1): lambda turn: Limited(int(self.clock()))})
        job.run(once=True)
        job.run(once=True)
        job.pause()
        for backup in (None, {"model": "another"}):
            changed = plan(FLOW, roles__author__backup=backup) if backup else FLOW
            self.assertRaisesRegex(Hold, "seat of author now", job.configure, changed)
        job.configure(plan(sample, max_turns=50))
        job.resume()
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual({turn.profile["model"] for turn in self.agents.of("author")[1:]}, {"spare"})

    def test_a_job_that_lost_its_backup_can_be_repaired(self):
        """An earlier version accepted such a plan, and the job could not go on."""
        sample = plan(FLOW, roles__author__backup={"model": "spare"})
        job = self.job(sample, {("author", 1, 1): lambda turn: Limited(int(self.clock()))})
        job.run(once=True)
        job.run(once=True)
        job.pause()
        with patch.object(job, "_keep_seats"):
            job.configure(FLOW)
        job.configure(sample)
        job.resume()
        self.assertEqual(job.run()["phase"], "done")


class Log(JobTest):
    """The history that a new agent gets with its first request, and only with that."""

    def lines(self, job, role):
        """What the log holds, as (kind, text)."""
        raw = job.objects.read(job.state()["replacements"][role]["sha256"])
        return [(row["kind"], row["text"]) for row in map(json.loads, raw.splitlines())]

    def test_ordinary_text_does_not_stand_in_the_way(self):
        """One message that looks like a secret is withheld. It used to cost the whole log."""
        texts = {"emoji": ("Agreed \U0001F469\u200d\U0001F4BB.", "Agreed \U0001F469\ufffd\U0001F4BB."),
                 "code": ('I set token = settings["token"].', "[possible credential withheld]"),
                 "bar": ("50%\r100%", "[terminal control content withheld]")}
        for name, (text, shown) in texts.items():
            with self.subTest(text=name):
                job = self.job(DESK, {("reviewer", 1): done(text=text), ("reviewer", 2): done(text="Fine.")},
                               name=name)
                job.ask("reviewer", b"One?")
                job.ask("reviewer", b"Two?")
                job.run()
                job.pause()
                job.swap("reviewer", TARGET, history=True, include_inputs=True)
                self.assertEqual(self.lines(job, "reviewer"), [
                    ("input", "One?"), ("answer", shown), ("input", "Two?"), ("answer", "Fine.")])

    def test_history_keeps_only_dropped_questions_that_could_have_arrived(self):
        for case in ("issued", "limited", "refused", "received"):
            with self.subTest(case=case):
                job = self.seat(name=case)
                job.ask("reviewer", b"Withdrawn question.")
                if case == "limited":
                    self.agents.table["reviewer"] = lambda turn: Limited(int(self.clock()))
                    job.run(once=True)
                elif case in ("refused", "received"):
                    self.agents.table["reviewer"] = lambda turn: Refused(
                        "Offline", session=turn.session if case == "received" else None)
                    job.run()
                expected = "held" if case in ("refused", "received") else case
                self.assertEqual(job.state()["active"]["reviewer"]["status"], expected)
                job.drop("reviewer", "Withdrawn")
                job.pause()
                job.swap("reviewer", TARGET, history=True, include_inputs=True)
                lines = [("input", "Earlier instruction."), ("answer", "From reviewer.")]
                if case == "received":
                    lines.extend([("input", "Withdrawn question."), ("status", history.ENDS["drop"])])
                self.assertEqual(self.lines(job, "reviewer"), lines)

    def test_work_that_has_no_answer_is_part_of_it(self):
        """A new agent has to know what was begun and never finished, since the files may show it."""
        def steps(turn):
            return {2: lambda: OSError("lost"), 3: lambda: Continue(turn.session, turn.profile),
                    4: lambda: Limited(int(self.clock()), session=turn.session)}.get(
                        turn.number if turn.attempt == 1 else 0, lambda: done(text=f"Result {turn.number}.")(turn))()

        def writer(turn):
            if turn.number == 3:
                job.interrupt("writer")
            return steps(turn)

        job = self.job(TEAM, {"writer": writer} | {("lead", n): done("assign") for n in range(1, 5)},
                       {("writer", 3): lambda turn: Continue(turn.session, turn.profile)})
        self.agents.interrupt = lambda turn, force: None
        job.run()
        job.drop("writer", "Its log is gone")
        job.run()
        job.drop("writer", "Not needed")
        self.assertEqual(job.run()["phase"], "approved")
        job.pause()
        job.swap("writer", TARGET, history=True)
        task = ("assignment", "Work on writer.")
        unknown = ("omitted", "Progress was not kept for some of these turns.")
        ended = {kind: ("status", text) for kind, text in history.ENDS.items()}
        self.assertEqual(self.lines(job, "writer"), [
            ("dispatch", "dispatch 1"), task, ("answer", "Result 1."), task, ended["drop"], task, unknown,
            ended["cancel"], task, ended["limit"], ("answer", "Result 4.")])

    def test_it_says_that_there_was_an_agent_before(self):
        job = self.job(DESK)
        for number in range(3):
            job.ask("reviewer", f"Question {number}?".encode())
            job.run()
            job.pause()
            job.swap("reviewer", {"model": f"agent-{number}"}, history=True, include_inputs=True)
            found = self.lines(job, "reviewer")
            job.resume()
            self.assertEqual(found[0][0], "omitted" if number else "input")
            self.assertEqual(found[-2:], [("input", f"Question {number}?"), ("answer", "From reviewer.")])

    def test_a_job_can_move_and_keep_its_tasks(self):
        job = self.job(TEAM, {("lead", 1): done("assign", workers=("ann", "bob"))})
        job.run()
        job.pause()
        shutil.move(job.root, self.base / "archive")
        moved = self.reopen(Job(self.base / "archive", adapter=self.agents))
        said = lambda: [message.text for message in JobMessages(moved, handoffs=True)().messages
                        if getattr(message, "handoff", None) == "assignment"]
        self.assertEqual(said(), ["Work on ann.", "Work on bob."])
        moved.swap("ann", TARGET, history=True)
        self.assertIn(("assignment", "Work on ann."), self.lines(moved, "ann"))

        def forget(key, load=moved.objects.load):       # Earlier versions did not keep the tasks by themselves.
            value = load(key)
            return {k: v for k, v in value.items() if k != "tasks"} if type(value) is dict else value

        with patch.object(type(moved.objects), "load", lambda objects, key: forget(key)):
            self.assertEqual(said(), ["[assignment text unavailable]"] * 2)
            moved.swap("ann", TARGET, history=True)
        self.assertIn(("omitted", history.NO_TASK), self.lines(moved, "ann"))

    def test_verify_does_not_depend_on_the_wording_of_a_version(self):
        job = self.ready()
        job.run()
        with patch.object(history, "OPENING", "Other words."):
            self.assertTrue(views.verify(job)["verified"])

    def test_a_note_waits_while_the_history_check_blocks_the_send(self):
        job = self.job(plan(TEAM, roles__arbiter=None), {
            ("lead", 1): done("assign"), ("lead", 3): done("assign"),
            ("writer", 1): done("return", text="A" * 60000)})
        job.decide("dispatch", b"First.")
        job.run()
        job.pause()
        self.agents.history_path = lambda *args: "/one"
        job.swap("writer", TARGET, history=True)
        job.resume()
        job.decide("dispatch", b"Second.")
        job.note("writer", b"Check the units.", key="units")
        self.agents.history_path = lambda *args: "/two"
        self.assertNotIn("started", job.run()["active"]["writer"])
        note, = views.notes(self.reopen(job), key="units")
        self.assertEqual((note["state"], sorted(note["receipts"])), ("waiting", ["recorded"]))
        self.agents.history_path = lambda *args: "/one"
        job.retry("writer")
        job.run()
        self.assertEqual(views.notes(job, key="units")[0]["state"], "read")

    def test_a_log_that_cannot_be_read_stops_nobody_else(self):
        job = self.job(plan(DESK, members__peer={"profiles": {"default": {"model": "x"}}}),
                       {"reviewer": done(text="A" * 60000)})
        job.ask("reviewer", b"One?")
        job.run()
        job.pause()
        self.agents.history_path = lambda *args: "/one"
        job.swap("reviewer", TARGET, history=True, include_inputs=True)
        job.resume()
        self.agents.history_path = lambda *args: "/two"
        for role in ("reviewer", "peer"):
            job.ask(role, b"Two?", key=role)
        job.run()
        self.assertEqual({key: job.state()["asks"][key]["status"] for key in ("reviewer", "peer")},
                         {"reviewer": "open", "peer": "answered"})
        self.assertEqual(views.status(job)["state"], "held")

    def seat(self, table=None, name="job"):
        job = self.job(DESK, table, name=name)
        job.ask("reviewer", b"Earlier instruction.", key="prior")
        job.run()
        return job

    def ready(self, table=None, name="job"):
        job = self.seat(table, name)
        job.pause()
        job.swap("reviewer", TARGET, history=True, include_inputs=True)
        job.resume()
        job.ask("reviewer", b"Next question.", key="next")
        job.ask("reviewer", b"Final question.", key="final")
        return job

    def test_unsent_then_continuation_then_second_question(self):
        job = self.ready({("reviewer", 2, 1): Unsent({"verified": "empty"}),
                          ("reviewer", 2, 2): lambda t: Continue("new", t.profile, position={"end": 7})})
        self.agents.empty = [[dict(name="period", remaining=0, reset=int(self.clock()) + 60)]]
        job.run(once=True)
        self.assertEqual(len(self.agents.calls), 1)
        self.assertIn("reviewer", job.state()["replacements"])
        self.clock.ahead += 120
        job = self.reopen(job)
        job.run()
        _, unsent, sent, continued, final = self.agents.calls
        self.assertEqual(unsent.prompt, sent.prompt)
        self.assertEqual(sent.prompt.count(HEADER), 1)
        self.assertIn(b"Earlier instruction.", sent.prompt)
        self.assertIn(OLD, sent.prompt)
        self.assertTrue(sent.prompt.endswith(b"Next question."))
        self.assertEqual(continued.position, {"end": 7})
        self.assertEqual(continued.session, "new")
        self.assertNotIn(HEADER, continued.prompt)
        self.assertEqual(final.prompt, b"Final question.")
        self.assertEqual(final.session, "new")
        self.assertEqual(job.answer("prior"), OLD.decode())
        self.assertEqual(job.ask("reviewer", b"Next question.", key="next")[0], "next")
        self.assertFalse(job.state()["active"])
        self.assertTrue(views.verify(job)["verified"])

    def test_a_note_before_the_first_turn_goes_out_with_the_log(self):
        job = self.ready({("reviewer", 2, 1): Unsent({"verified": "empty"})})
        job.note("reviewer", b"Be brief.")
        job.run()
        _, unsent, sent, final = self.agents.calls
        self.assertEqual(unsent.prompt, sent.prompt)
        for part in (HEADER, OLD, b"Next question.", b"[n1] Be brief."):
            self.assertEqual(sent.prompt.count(part), 1)
        self.assertEqual(final.prompt, b"Final question.")
        self.assertEqual(views.notes(job)[0]["state"], "read")
        self.assertTrue(views.verify(job)["verified"])

    def test_retry_with_and_without_a_received_prompt(self):
        for received in (None, "new"):
            with self.subTest(received=received):
                refusal = Refused("offline", proof={"reason": "known"}, session=received)
                job = self.ready({("reviewer", 2, 1): refusal}, name=str(received))
                job.run()
                self.assertEqual(job.state()["active"]["reviewer"]["status"], "held")
                first = self.agents.calls[-1]
                self.assertIn(OLD, first.prompt)
                job = self.reopen(job)
                job.retry("reviewer", check=True)
                job.retry("reviewer")
                job.run()
                retry, last = self.agents.calls[-2:]
                self.assertEqual(retry.session, received)
                if received:
                    self.assertNotIn(HEADER, retry.prompt)
                    self.assertNotIn(b"Next question.", retry.prompt)
                else:
                    self.assertEqual(retry.prompt, first.prompt)
                self.assertNotIn(HEADER, last.prompt)
                views.verify(job)

    def test_no_old_or_wrong_session_no_unverified_profile(self):
        for failure in ("reuse", "profile"):
            job = self.ready(name=failure)
            old = job.objects.read(self.events(job, "swap")[0]["data"]["session"]).decode()
            self.agents.table["reviewer"] = (Done(old, TARGET, "Impossible") if failure == "reuse" else
                                             Done("new", TARGET | {"model": "wrong"}, "Wrong"))
            job.run()
            self.assertEqual(job.state()["active"]["reviewer"]["status"], "held")
            self.assertNotIn("reviewer", job.state()["sessions"])
            self.assertEqual(job.state()["asks"]["final"]["status"], "queued")
            self.assertIn("reviewer", job.state()["replacements"])
            views.verify(job)

    def test_reject_without_changing_the_journal(self):
        job = self.seat()
        with self.assertRaises(Hold):
            job.swap("reviewer", TARGET)
        paused = job.pause()
        with exclusive(job.root / "driver.lock"), self.assertRaises(Pending):
            job.swap("reviewer", TARGET)
        for profile in (None, {}, {"effort": "high"}, {"model": ""}, TARGET | {"session": "old"},
                        TARGET | {"effort": []}, TARGET | {"provider": 1}, TARGET | {"huge": "a" * 17000}):
            with self.assertRaises(Hold):
                job.swap("reviewer", profile)
        with self.assertRaises(Hold):
            job.swap("reviewer", TARGET, history=1)
        with self.assertRaises(Hold):
            job.swap("nobody", TARGET)
        with patch.object(self.agents, "check_profile", side_effect=Hold("Unsupported target")):
            with self.assertRaisesRegex(Hold, "Unsupported target"):
                job.swap("reviewer", TARGET)
        self.assertEqual(job.state(), paused)
        job.ask("reviewer", b"Waiting.")
        with self.assertRaises(Hold):
            job.swap("reviewer", TARGET)
        with self.assertRaises(Hold):
            Job(job.root, adapter=self.agents, expect=paused["receipt"]).swap("reviewer", TARGET)

    def test_swap_checks_the_recorded_pause_even_if_the_caller_edited_its_state(self):
        job = self.seat()
        job.state()["paused"] = True
        with self.assertRaisesRegex(Hold, "Pause"):
            job.swap("reviewer", TARGET)
        self.assertFalse(self.reopen(job).state()["paused"])
        self.assertNotIn("swap", self.kinds(job))

    def test_swap_requires_the_predecessors_sealed_evidence(self):
        job = self.seat()
        paused = job.pause()
        (self.agents.calls[0].folder / "request.json").unlink()
        with self.assertRaisesRegex(Hold, "evidence"):
            job.swap("reviewer", TARGET, history=True, include_inputs=True)
        self.assertEqual(self.reopen(job).state(), paused)

    def test_failed_commit_leaves_original_custody_and_no_send(self):
        job = self.seat()
        before = job.pause()
        with patch.object(job, "record", side_effect=OSError("disk full")), self.assertRaises(OSError):
            job.swap("reviewer", TARGET, history=True, include_inputs=True)
        self.assertEqual(self.reopen(job).state(), before)
        self.assertEqual(len(self.agents.calls), 1)
        views.verify(job)

    def test_fail_closed_for_imported_session_and_bad_export(self):
        job = self.job(plan(DESK, members__reviewer__session="earlier"))
        self.agents.adopt = lambda *_: {"end": 1}
        job.admit("reviewer")
        paused = job.pause()
        good = dict(session="earlier", position={"end": 1}, messages=[
            dict(speaker="user", kind="input", text="Prior request"), dict(speaker="agent", kind="answer", text="First result.")])
        for export in (None, good | dict(session="elsewhere"), good | dict(position={"end": True}),
                       good | dict(messages=[]), good | dict(messages=None),
                       good | dict(messages=good["messages"][::-1]),
                       good | dict(messages=[*good["messages"], dict(speaker="agent", kind="answer",
                                                                    text="access_token=example")]),
                       good | dict(messages=[dict(speaker=[], kind="answer", text="reply")]),
                       good | dict(messages=[dict(speaker="tool", kind="answer", text="reply")]),
                       good | dict(messages=[dict(speaker="agent", kind="answer", text="access_token=example")])):
            self.agents.session_log = lambda *_: export
            with self.assertRaises(Hold):
                job.swap("reviewer", TARGET, history=True, include_inputs=True)
            self.assertEqual(job.state(), paused)
        self.agents.session_log = lambda *_: good
        job.swap("reviewer", TARGET, history=True, include_inputs=True)
        good["messages"].clear()
        job.resume()
        job.ask("reviewer", b"Current")
        job.run()
        first = self.agents.calls[0]
        self.assertIsNone(first.session)
        self.assertIsNone(first.position)
        self.assertLess(first.prompt.index(b"Prior request"), first.prompt.index(b"First result."))
        self.assertTrue(first.prompt.endswith(b"Current"))
        views.verify(job)

    def test_missing_or_unavailable_log_never_starts_without_it(self):
        """The turn is held with the reason. After that is solved, a retry needs no word of yours."""
        job = self.seat({"reviewer": done(text="A" * 60000)})
        paused = job.pause()
        with self.assertRaisesRegex(Hold, "long session log"):
            job.swap("reviewer", TARGET, history=True, include_inputs=True)
        self.assertEqual(job.state(), paused)
        self.agents.history_path = lambda *args: "/read-only/previous.jsonl"
        after = job.swap("reviewer", TARGET, history=True, include_inputs=True)
        key = after["replacements"]["reviewer"]["sha256"]
        job.resume()
        job.ask("reviewer", b"Next question.")
        self.agents.history_path = lambda *args: "/elsewhere/log"
        job.run()
        self.assertIn("cannot read its log at the place", views.status(job)["waiting_for"][0])
        self.agents.history_path = lambda *args: "/read-only/previous.jsonl"
        path = job.objects.root / key
        raw = path.read_bytes()
        path.unlink()
        path.write_bytes(raw + b"!")
        job.retry("reviewer")
        self.reopen(job).run()
        self.assertIn("A saved object changed", views.status(job)["waiting_for"][0])
        with self.assertRaises(Hold):
            views.verify(job)
        self.assertEqual(len(self.agents.calls), 1)
        self.assertEqual(len(self.events(job, "start")), 1)
        path.unlink()
        self.assertEqual(job.objects.save(raw), key)
        self.assertEqual(job.retry("reviewer", check=True)["evidence"], "unsent")
        job.retry("reviewer")
        self.reopen(job).run()
        turn = self.agents.calls[-1]
        self.assertEqual(turn.history["location"], "/read-only/previous.jsonl")
        self.assertIn(b"/read-only/previous.jsonl", turn.prompt)
        self.assertNotIn(str(path).encode(), turn.prompt)
        path.unlink()
        with self.assertRaises(Hold):
            views.verify(job)

    def test_local_program_reads_both_ends_of_long_log_through_first_prompt_only(self):
        tool = self.base / "client.py"
        tool.write_text("""
import hashlib, json, pathlib, sys
request = json.load(sys.stdin)
prompt, session, n = request["prompt"], request["session"], request["number"]
if n <= 2:
    assert "history" not in request
    session = "first"
    result = str(n) + "x" * 32000
elif n == 3:
    assert session is None and not request["position"]
    assert len(prompt) < 1024 and prompt.endswith("Continue.")
    log = request["history"]
    path = pathlib.Path(log["location"])
    assert str(path) in prompt and path.is_absolute() and not path.stat().st_mode & 0o222
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == log["sha256"] and log["sha256"] in prompt
    assert [json.loads(line)["text"] for line in raw.splitlines() if json.loads(line)["speaker"] == "agent"] == ["1" + 32000*"x", "2" + 32000*"x"]
    session, result = "second", "Read the complete log."
else:
    assert session == "second" and prompt == "Then?" and "history" not in request
    result = "Kept going."
print(json.dumps(dict(id=request["id"], session=session, text=result, profile=request["profile"])))
""")
        command = [sys.executable, "-BS", str(tool)]
        old = {"model": "first", "command": command}
        sample = plan(DESK, members__reviewer__profiles__default=old)
        job = Job.create(self.base / "local", sample, adapter="command")
        job.ask("reviewer", b"First.")
        job.ask("reviewer", b"Second.")
        job.run()
        job.pause()
        job.swap("reviewer", TARGET | dict(command=command), history=True, include_inputs=True)
        job = Job(job.root)
        job.resume()
        first, _ = job.ask("reviewer", b"Continue.")
        second, _ = job.ask("reviewer", b"Then?")
        job.run()
        self.assertEqual(job.answer(first), "Read the complete log.")
        self.assertEqual(job.answer(second), "Kept going.")
        self.assertTrue(views.verify(job)["verified"])


class Conversation(JobTest):
    def test_context_controls_meaning_across_turns_and_other_seats_stay_private(self):
        sample = plan(DESK, members__peer={"profiles": {"default": {"model": "different"}}})
        job = self.job(sample, {("reviewer", 1): done(text="B."), ("reviewer", 2): done(text="Yes."),
                                "peer": done(text="Unrelated reply.")})
        scripted = self.agents.run

        def working(turn, say):
            if turn.role == "reviewer":
                say("Checking row " + str(turn.number))
                say("Checked row " + str(turn.number))
            else:
                say("Unrelated progress.")
            return scripted(turn, say)

        with patch.object(self.agents, "run", working):
            job.ask("reviewer", b"Use alphabetical labels. Which label means skip?")
            job.ask("peer", b"Unrelated instruction.")
            job.ask("reviewer", b"Do we omit B on the final pass?")
            job.run()
        paused = job.pause()
        with self.assertRaisesRegex(Hold, "include-inputs"):
            job.swap("reviewer", TARGET, history=True)
        with self.assertRaises(Hold):
            job.swap("reviewer", TARGET, include_inputs=True)
        self.assertEqual(job.state(), paused)
        job.swap("reviewer", TARGET, history=True, include_inputs=True)
        status = views.status(job)["replacements"]["reviewer"]["history"]
        self.assertTrue(status["include_inputs"] and status["partial"])
        job.resume()
        job.ask("reviewer", b"Now apply that rule.")
        job.run()
        prompt = self.agents.of("reviewer")[-1].prompt
        self.assertIn(b"Parts of the log are missing", prompt)
        self.assertNotIn(b"Unrelated", prompt)
        cursor = -1
        for part in (b"alphabetical", b"Checking row 1", b"Checked row 1", b'"B."',
                     b"omit B", b"Checking row 2", b"Checked row 2", b'"Yes."',
                     b"Current assignment", b"Now apply that rule."):
            cursor = prompt.index(part, cursor + 1)
        self.assertEqual(views.log(job, role="reviewer")[-4]["event"], "swap")
        views.verify(job)

    def test_changed_progress_is_left_out_and_later_changes_do_not_matter(self):
        job = self.job(DESK)
        answer = done(text="Blue.")
        with patch.object(self.agents, "run", lambda t, say: (say("Reading."), answer(t))[1]):
            job.ask("reviewer", b"Which color?")
            job.run()
        job.pause()
        spool = job.root / "messages" / "reviewer.jsonl"
        original = spool.read_bytes()
        frozen = lambda s: job.objects.read(s["replacements"]["reviewer"]["sha256"])
        for broken in (original.replace(b"Reading.", b"Changed."), b""):
            spool.write_bytes(broken)
            log = frozen(job.swap("reviewer", TARGET, history=True, include_inputs=True))
            self.assertIn(b"not on record as it was", log)
            self.assertIn(b"Blue.", log)
            self.assertNotIn(b"Changed.", log)
        spool.unlink()
        self.assertIn(b"not on record", frozen(job.swap("reviewer", TARGET, history=True, include_inputs=True)))
        spool.write_bytes(original + original.replace(b"Reading.", b"Foreign."))
        spool.chmod(0o600)
        job.swap("reviewer", TARGET, history=True, include_inputs=True)
        spool.write_bytes(b"Changed after swap.")
        job.resume()
        job.ask("reviewer", b"Repeat.")
        self.reopen(job).run()
        prompt = self.agents.of("reviewer")[-1].prompt
        self.assertIn(b"Reading.", prompt)
        self.assertNotIn(b"Foreign.", prompt)
        views.verify(job)

    def test_controller_starts_from_its_dispatch_and_its_submitted_work(self):
        def assign(turn):
            return Done("original", turn.profile, "I chose a writer.", choice="assign",
                        tasks={"writer": "Apply the revised rule."})

        job = self.job(TEAM, {("lead", 1): assign, "writer": done("return", "Rule applied.")})
        job.run()
        job.ask("lead", b"Private follow-up.")
        job.run()
        job.pause()
        job.swap("lead", TARGET, history=True)
        job.resume()
        job.ask("lead", b"Reread your decision.")
        job.run()
        prompt = self.agents.of("lead")[-1].prompt
        self.assertIn(b"dispatch 1", prompt)
        self.assertIn(b"Apply the revised rule.", prompt)
        self.assertIn(b"Rule applied.", prompt)
        self.assertIn(b"Private operator input withheld.", prompt)
        self.assertNotIn(b"Private follow-up.", prompt)
        self.assertNotIn(b"Working directory", prompt)
        self.assertNotIn(b"ARC TASK", prompt)
        views.verify(job)

    def test_staged_answers_and_acknowledged_steering_stay_with_their_turn(self):
        job = self.job(DESK, {("reviewer", 1, 1): lambda turn: (
            job.note("reviewer", b"Exclude red."), done(text="Provisional choice.")(turn))[1],
                              ("reviewer", 1, 2): done(text="Revised choice.")})
        job.ask("reviewer", b"Select one.")
        job.run()
        job.pause()
        job.swap("reviewer", TARGET, history=True, include_inputs=True)
        job.resume()
        job.ask("reviewer", b"What's next?")
        job.run()
        prompt = self.agents.calls[-1].prompt
        self.assertLess(prompt.index(b"Provisional choice."), prompt.index(b"Exclude red."))
        self.assertLess(prompt.index(b"Exclude red."), prompt.index(b"Revised choice."))
        self.assertEqual(prompt.count(b"Select one."), 1)
        views.verify(job)
