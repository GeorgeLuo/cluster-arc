"""One driver at a time, a record before every effect, and no guessing after a crash."""
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

from cluster_arc import Done, Hold, Job, Limited, Pending, Running, Unsent, views
from cluster_arc.driver import Driver
from cluster_arc.records import exclusive
from support import DESK, FLOW, TEAM, JobTest, done, plan, routine


def turn_view(job, turn):
    return job.view(job.state() | dict(sessions={}), turn)


class Order(JobTest):
    def test_the_start_is_recorded_before_the_adapter_runs(self):
        job = self.job(FLOW)

        def check(turn):
            s = job.state()
            self.assertEqual(s["active"]["author"]["status"], "running")
            self.assertEqual(s["active"]["author"]["id"], turn.id)
            self.assertTrue(turn.folder.is_dir())
            return routine(turn)

        self.agents.table = {("author", 1): check}
        job.run()
        self.assertEqual(self.kinds(job)[:4], ["open", "issue", "start", "settle"])

    def test_once_starts_a_single_step(self):
        job = self.job(FLOW)
        self.assertEqual(job.run(once=True)["phase"], "draft")
        self.assertEqual(job.run(once=True)["phase"], "check")
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual(len(self.agents.calls), 3)

    def test_a_second_driver_is_turned_away(self):
        job = self.job(FLOW)
        self.agents.table = {("author", 1): lambda turn: (
            self.assertRaises(Pending, self.reopen(job).run), routine(turn))[1]}
        job.run()
        self.assertEqual(len(self.agents.calls), 3)

    def test_a_driver_whose_lock_was_removed_stops_after_its_turns(self):
        """Someone who deletes a stale-looking lock makes room for a second driver."""
        job = self.job(FLOW)
        self.agents.table = {("author", 1): lambda turn: (
            (job.root / "driver.lock").unlink(), time.sleep(0.05), routine(turn))[2]}
        with self.assertRaisesRegex(Hold, "Another driver may be at work"):
            job.run()
        self.assertEqual((job.state()["phase"], job.state()["active"]), ("draft", {}), "its turn was taken in")
        self.assertEqual(job.run()["phase"], "done")

    def test_workers_run_in_parallel_up_to_the_cap(self):
        running, most, lock = [0], [0], threading.Lock()
        pair = threading.Barrier(2, timeout=60)

        def work(turn):
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            if turn.role in ("a", "b"):
                pair.wait()
            time.sleep(0.01)
            with lock:
                running[0] -= 1
            return routine(turn)

        names = ("a", "b", "c", "d", "e")
        job = self.job(plan(TEAM, parallel=2), {("lead", 1): done("assign", workers=names)}
                       | {name: work for name in names})
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual(most[0], 2)

    def test_the_cap_counts_workers_that_run_elsewhere(self):
        """An earlier driver left them running, or a person does the work."""
        names, looks, most = ("a", "b", "c", "d", "e"), Counter(), []

        def outside(turn):
            looks[turn.role] += 1
            most.append(sum(about["status"] == "running" for about in job.state()["active"].values()))
            return Running() if looks[turn.role] < 3 else routine(turn)

        job = self.job(plan(TEAM, parallel=2), {("lead", 1): done("assign", workers=names)}
                       | dict.fromkeys(names, Running()), dict.fromkeys(names, outside))
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual(max(most), 2)

    def test_the_turn_budget_stops_an_endless_loop(self):
        sample = plan(FLOW, steps__outline__next={"ok": "outline"}, max_turns=5)
        job = self.job(plan(sample, steps__check__next={"ok": "done"}))
        job.run()
        self.assertEqual(len(self.agents.calls), 5)
        self.assertEqual(views.status(job)["state"], "spent")


class Controls(JobTest):
    def test_a_pause_during_a_turn_lets_it_finish(self):
        job = self.job(TEAM)
        self.agents.table = {("arbiter", 1): lambda turn: (job.pause(), routine(turn))[1]}
        s = job.run()
        self.assertTrue(s["paused"])
        self.assertEqual((s["phase"], s["active"]), ("work", {}))
        self.assertEqual(len(self.agents.calls), 1)
        job.resume()
        self.assertEqual(job.run()["phase"], "approved")

    def test_a_pause_that_wins_the_race_prevents_the_start(self):
        job = self.job(FLOW)

        def meter(profile):
            job.pause()

        self.agents.meter = meter
        s = job.run()
        self.assertEqual((s["active"]["author"]["status"], self.agents.calls), ("issued", []))

    def test_drain_waits_for_the_driver(self):
        job, seen = self.job(FLOW), []

        def slow(turn):
            waiter = threading.Thread(target=lambda: seen.append(self.reopen(job).drain()))
            waiter.start()
            self.addCleanup(waiter.join)
            while not job.state()["paused"]:
                time.sleep(0.01)
            time.sleep(0.05)
            self.assertEqual(seen, [], "drained while a turn was running")
            return routine(turn)

        self.agents.table = {("author", 1): slow}
        job.run()
        for _ in range(500):
            if seen:
                break
            time.sleep(0.01)
        self.assertEqual((seen[0]["phase"], seen[0]["active"]), ("draft", {}))

    def test_drain_notices_a_competing_resume(self):
        job = self.job(FLOW)
        with exclusive(job.root / "driver.lock"):
            found = []
            waiter = threading.Thread(target=lambda: found.append(
                self.assertRaisesRegex(Hold, "resumed", self.reopen(job).drain)))
            waiter.start()
            while not job.state()["paused"]:
                time.sleep(0.01)
            job.resume()
        waiter.join()
        self.assertEqual(found, [None])

    def test_pause_and_resume_can_repeat(self):
        job = self.job(FLOW)
        self.assertEqual(job.pause()["receipt"], job.pause()["receipt"])
        self.assertEqual(job.resume()["receipt"], job.resume()["receipt"])
        self.assertEqual(self.kinds(job), ["open", "pause", "resume"])

    def test_configure_needs_a_pause_and_keeps_the_kind(self):
        job = self.job(FLOW)
        changed = plan(FLOW, roles__author__profile={"model": "larger"})
        self.assertRaises(Hold, job.configure, changed)
        job.run(once=True)
        job.pause()
        self.assertRaises(Hold, job.configure, TEAM)
        job.configure(changed)
        job.resume()
        job.run()
        self.assertEqual([turn.profile["model"] for turn in self.agents.of("author")],
                         ["example", "larger"])
        self.assertIsNone(self.agents.of("author")[1].session)
        job.pause()
        without = plan(FLOW, steps={"last": {"role": "editor", "task": "x", "next": {"ok": "done"}}},
                       start="last", roles={"editor": FLOW["roles"]["editor"]})
        job.configure(without)
        self.assertEqual(list(job.state()["sessions"]), ["editor"])
        self.assertRaises(Hold, self.job(DESK, name="desk").configure, DESK)


class Limits(JobTest):
    def test_any_role_can_wait_for_its_window_and_continue(self):
        for role, number in (("arbiter", 1), ("lead", 2), ("writer", 1)):
            with self.subTest(role=role):
                job = self.job(TEAM, name=role)
                self.agents.table = {(role, number, 1): lambda turn: Limited(
                    int(self.clock()), reset=int(self.clock()) + 3000,
                    session=turn.session or "cut-off", position={"at": 3}, proof={"code": 429})}
                self.assertEqual(job.run()["phase"], "approved")
                first, second = self.agents.of(role)[number - 1:number + 1]
                self.assertEqual((first.number, second.number, second.attempt), (number, number, 2))
                self.assertEqual(second.session, first.session or "cut-off")
                self.assertEqual(second.position, {"at": 3})
                self.assertIn(b"Do not repeat a step that already took effect", second.prompt)
                self.assertIn(second.code.encode(), second.prompt)

    def test_five_workers_can_hit_the_same_limit(self):
        names = ("a", "b", "c", "d", "e")
        reset = int(self.clock()) + 5000
        limited = {(name, 1, 1): lambda turn: Limited(int(self.clock()), reset=reset,
                                                      session="s-" + turn.role) for name in names}
        job = self.job(plan(TEAM, parallel=5), {("lead", 1): done("assign", workers=names)} | limited)
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual([len(self.agents.of(name)) for name in names], [2] * 5)
        self.assertEqual(len(self.agents.of("lead")), 2)
        self.assertGreaterEqual(self.clock(), reset)

    def test_a_refused_request_is_sent_again_unchanged(self):
        job = self.job(FLOW, {("author", 1, 1): lambda turn: Limited(int(self.clock()))})
        job.run()
        first, second = self.agents.of("author")[:2]
        self.assertEqual((second.prompt, second.session, second.attempt), (first.prompt, None, 2))
        self.assertNotEqual(second.id, first.id)
        self.assertGreaterEqual(self.clock.ahead, FLOW["window"] - 5, "no reset known, so a full window")

    def test_an_empty_meter_defers_without_spending_an_attempt(self):
        job = self.job(FLOW)
        reset = int(self.clock()) + 1500
        self.agents.empty = [[{"name": "weekly", "remaining": 0.4},
                              {"name": "five hours", "remaining": 0, "reset": reset}]]
        job.run()
        self.assertEqual(self.kinds(job)[1:5], ["issue", "limit", "release", "start"])
        self.assertEqual(self.agents.calls[0].attempt, 1)
        self.assertGreaterEqual(self.clock(), reset)

    def test_a_broken_meter_blocks_nothing(self):
        job = self.job(FLOW)
        self.agents.meter = lambda profile: [{"remaining": "none"}]
        self.assertEqual(job.run()["phase"], "done")

    def test_old_limit_evidence_holds_instead_of_retrying(self):
        for detected in (0, 2**40):
            with self.subTest(detected=detected):
                job = self.job(FLOW, {"author": Limited(detected)}, name=f"job{detected}")
                self.assertEqual(job.run()["active"]["author"]["status"], "held")
                self.assertEqual(len(self.agents.calls), 1)

    def test_a_backup_goes_on_at_once(self):
        job = self.job(plan(TEAM, roles__worker__backup={"model": "spare"}), {
            ("writer", 1, 1): lambda turn: Limited(int(self.clock()), session="primary")})
        self.assertEqual(job.run()["phase"], "approved")
        first, second = self.agents.of("writer")
        self.assertEqual((second.profile, second.session), ({"model": "spare"}, None))
        self.assertIn(first.prompt, second.prompt)
        self.assertIn(b"have taken effect elsewhere", second.prompt)
        self.assertLess(self.clock.ahead, TEAM["window"])
        for failure in (OSError("timeout"), Hold("signed out")):
            job = self.job(plan(TEAM, roles__worker__backup={"model": "spare"}), {"writer": failure},
                           name=type(failure).__name__)
            job.run()
            self.assertEqual(len(self.agents.of("writer")), 1, "only a usage limit switches")

    def test_a_question_never_moves_to_a_backup(self):
        job = self.job(plan(TEAM, roles__worker__backup={"model": "spare"}))
        job.run()
        job.ask("writer", b"Why?")
        self.agents.table = {("writer", 2, 1): lambda turn: Limited(int(self.clock()))}
        job.run()
        self.assertEqual({turn.profile["model"] for turn in self.agents.of("writer")},
                         {TEAM["roles"]["worker"]["profile"]["model"]})

    def test_a_question_waits_for_its_limit_even_at_the_turn_cap(self):
        job = self.job(plan(TEAM, max_turns=5), {("writer", 2, 1): lambda turn: Limited(int(self.clock()))})
        self.assertEqual(job.run()["phase"], "approved")
        self.assertEqual(views.status(job)["state"], "finished")
        key, _ = job.ask("writer", b"Why?")
        job.run()
        self.assertEqual(job.answer(key), "From writer.")

    def test_a_pause_outlasts_the_reset(self):
        job = self.job(FLOW, {("author", 1, 1): lambda turn: (
            job.pause(), Limited(int(self.clock()), reset=int(self.clock()) + 10))[1]})
        job.run()
        self.clock.ahead += 10**6
        self.assertEqual(job.run()["active"]["author"]["status"], "limited")
        self.assertEqual(len(self.agents.calls), 1)
        job.resume()
        self.assertEqual(job.run()["phase"], "done")


class Answers(JobTest):
    def test_an_unreadable_decision_goes_back_to_its_author(self):
        job = self.job(TEAM, {("arbiter", 1, 1): done(text="The lead should begin."),
                              ("arbiter", 1, 2): done("approve")})
        self.assertEqual(job.run()["phase"], "approved")
        first, second, third = self.agents.of("arbiter")[:3]
        self.assertIn(b"no decision line", second.prompt)
        self.assertIn(b"approve is not one of the choices", third.prompt)
        self.assertEqual((third.number, third.attempt, third.code), (1, 3, first.code))
        self.assertEqual(second.session, third.session)

    def test_an_answer_that_stays_unreadable_is_held_with_the_reason(self):
        job = self.job(TEAM, {"arbiter": done(text="Hm.")})
        job.run()
        self.assertEqual(len(self.agents.calls), 3)
        view = views.status(job)
        self.assertEqual(view["state"], "held")
        self.assertIn("no decision line", view["waiting_for"][0])

    def test_unusable_results_are_held(self):
        for name, outcome in dict(
                empty=done(text=" "), alien=lambda t: Done("x", {"model": "other"}, "text"),
                nameless=lambda t: Done("", t.profile, "text"), nothing=lambda t: None,
                text=lambda t: "Done!",
                huge=done(text="x" * (4 << 20) + "x")).items():
            with self.subTest(name=name):
                job = self.job(FLOW, {"author": outcome}, name=name)
                self.assertEqual(job.run()["active"]["author"]["status"], "held")
                self.assertEqual(len(self.agents.calls), 1)
                reason = {"nothing": "Nothing explains", "text": "Nothing explains", "empty": "no usable",
                          "nameless": "did not identify"}.get(name, "held")
                self.assertIn(reason, views.status(job)["waiting_for"][0])

    def test_an_attempt_that_provably_did_nothing_is_sent_again(self):
        def refused(turn):
            return Unsent({"exit": 2}, session=f"empty-{turn.attempt}")

        job = self.job(FLOW, {("author", 1, 1): refused, ("author", 1, 2): refused}, name="twice")
        self.assertEqual(job.run()["phase"], "done")
        first, second, third = self.agents.calls[:3]
        self.assertEqual({first.prompt, second.prompt}, {third.prompt})
        self.assertEqual((third.number, third.attempt, third.session), (1, 3, None))
        job = self.job(FLOW, {("author", 1): refused}, name="always")
        self.assertEqual(job.run()["active"]["author"]["status"], "held")
        self.assertEqual(len(self.agents.calls), 3)
        self.assertIn("never ran", views.status(job)["waiting_for"][0])

    def test_a_pause_also_stops_an_attempt_that_is_sent_again(self):
        job = self.job(FLOW)
        self.agents.table[("author", 1, 1)] = lambda turn: (job.pause(), Unsent({}))[1]
        self.assertEqual(job.run()["active"]["author"]["status"], "issued")
        self.assertEqual(len(self.agents.calls), 1)

    def test_a_broken_usage_report_does_not_cost_the_turn(self):
        job = self.job(FLOW, {("author", 1): done("ok", usage={"scope": "delta", "total": {"input": "many"}})})
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual(views.usage(job)["roles"]["author"]["unmeasured"], 2)

    def test_private_details_of_an_error_stay_out_of_the_status(self):
        job = self.job(FLOW, {"author": ValueError("password hunter2")})
        job.run()
        self.assertNotIn("hunter2", json.dumps(views.status(job)))
        self.assertNotIn("hunter2", json.dumps(views.log(job)))


class Crashes(JobTest):
    def crash(self, job, moment):
        """Stop like a killed process does: nothing after this point is recorded."""
        class Killed(BaseException):
            pass

        def die(*args, **kwargs):
            raise Killed

        with patch.object(threading, "excepthook"), patch.object(*moment, die):
            driver = Driver(job)
            turn = None
            job.check_release()
            with job.change() as (journal, s):
                s = driver._issue(journal, s)
                turn, = s["active"].values()
            thread = threading.Thread(target=driver._attempt, args=(turn["role"], turn["id"]))
            thread.start()
            thread.join()

    def test_a_crash_after_the_start_is_explained_or_held(self):
        for name, evidence, sent in (
                ("unknown", None, []), ("nothing", Unsent({"log": "empty"}), [(1, 2), (2, 1)]),
                ("finished", done("ok"), [(2, 1)])):
            with self.subTest(evidence=name):
                job = self.job(FLOW, evidence={("author", 1): evidence}, name=name)
                self.crash(job, (self.agents, "run"))
                self.assertEqual(job.state()["active"]["author"]["status"], "running")
                s = self.reopen(job).run()
                self.assertEqual([(t.number, t.attempt) for t in self.agents.of("author")], sent)
                if sent:
                    self.assertEqual(s["phase"], "done")
                else:
                    self.assertEqual(s["active"]["author"]["status"], "held")

    def test_a_crash_before_the_adapter_was_called_is_no_mystery(self):
        job = self.job(FLOW)
        self.crash(job, (Path, "rename"))
        self.assertEqual(job.state()["active"]["author"]["status"], "running")
        self.assertEqual(self.reopen(job).run()["phase"], "done")
        self.assertEqual([(t.number, t.attempt) for t in self.agents.of("author")], [(1, 2), (2, 1)])
        self.assertEqual(self.agents.inspected, [], "the adapter knows nothing about it")
        self.assertTrue(views.verify(job)["verified"])

    def test_draining_takes_in_what_a_dead_driver_left_behind(self):
        job = self.job(FLOW, evidence={("author", 1): done("ok")})
        self.crash(job, (self.agents, "run"))
        s = self.reopen(job).drain()
        self.assertEqual((s["phase"], s["paused"], s["active"], self.agents.calls), ("draft", True, {}, []))

    def test_new_code_can_explain_what_a_dead_driver_left_behind(self):
        job = self.job(FLOW)
        self.crash(job, (self.agents, "run"))
        other = type("Other", (type(self.agents),), {})({}, {("author", 1): done("ok")})
        job = self.reopen(job)
        job.pause()
        self.assertRaises(Hold, job.configure, FLOW)
        job.upgrade(other)
        job.resume()
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual([turn.number for turn in other.inspected], [1])

    def test_a_crash_before_the_start_costs_nothing(self):
        job = self.job(FLOW)
        self.crash(job, (self.agents, "meter"))
        self.assertEqual(job.state()["active"]["author"]["status"], "issued")
        self.assertEqual(self.reopen(job).run()["phase"], "done")
        self.assertEqual(self.agents.calls[0].attempt, 1)

    def test_an_owner_outside_the_driver_is_asked_until_it_answers(self):
        answers = [Running(), Running(), None]

        def inspect(turn):
            return answers.pop(0) or routine(turn)

        job = self.job(FLOW, {("author", 1): Running()}, {("author", 1): inspect})
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual(answers, [])
        self.assertEqual(len(self.agents.calls), 3)

    def test_an_operator_can_be_faster_than_a_result(self):
        job = self.job(FLOW, {("author", 1): Running()}, {("author", 1): lambda turn: Running()})
        turn = self.leave(job)["active"]["author"]
        self.agents.evidence.clear()
        job.drop("author", "Too slow")
        before = job.state()
        self.assertEqual(Driver(job).absorb("author", turn["id"], done("ok")(turn_view(job, turn))), before)

    def test_an_inspection_that_fails_holds_the_turn(self):
        job = self.job(FLOW, {"author": Running()}, {"author": OSError("log unreadable")})
        self.assertEqual(job.run()["active"]["author"]["status"], "held")

    def test_a_driver_that_does_not_come_up_is_reported(self):
        job = self.job(FLOW)
        self.agents.start = lambda command, log: None
        with patch("cluster_arc.job.time.sleep"), self.assertRaisesRegex(Hold, "not reported"):
            job.start()
        events = []
        job.notify = events.append
        job.pause()
        with patch("cluster_arc.job.time.sleep"):
            self.assertFalse(job.resume()["paused"], "the control itself succeeded")
        self.assertEqual(events[-1]["event"], "driver not started")
        with exclusive(job.root / "driver.lock"):
            self.assertIsNone(job.start())

    def test_a_driver_that_refuses_says_why(self):
        """The reason used to be in driver.log only, and the status said: use start or run."""
        job = self.job(TEAM)
        while job.state()["phase"] != "review":
            job.run(once=True)
        (job.root / "work/extra").write_text("edited")

        def drive(command, log):
            with log.open("a") as out:
                print('{"seq": 1, "event": "note"}', file=out)
                try:
                    self.reopen(job).run()
                except Hold as exc:
                    print(json.dumps({"hold": str(exc)}), file=out)

        self.agents.start = drive
        with self.assertRaisesRegex(Hold, "The work changed after the last report. Run restore"):
            job.start()
        events = []
        job.notify = events.append
        job.pause()
        job.resume()
        self.assertIn("Run restore", events[-1]["reason"])
        job.restore()
        self.assertIsNone(job.start())
        self.assertEqual(job.state()["phase"], "approved")

    def test_a_look_at_the_job_does_not_keep_its_driver_from_starting(self):
        job = self.job(FLOW)
        lock = job.root / "driver.lock"
        lock.touch(mode=0o600)
        with open(lock, "rb") as reader:
            fcntl.flock(reader, fcntl.LOCK_SH)      # The moment in which busy() holds it.
            with patch("cluster_arc.records.time.sleep", lambda seconds: fcntl.flock(reader, fcntl.LOCK_UN)):
                self.assertEqual(job.run()["phase"], "done")

    def test_an_error_outside_the_adapter_stops_the_driver(self):
        job = self.job(FLOW)
        with patch.object(Driver, "_event", side_effect=MemoryError), \
                patch.object(Job, "evidence", side_effect=OSError(28, "No space left")):
            self.assertRaises(OSError, job.run)
        self.assertEqual(job.state()["active"]["author"]["status"], "running")

    def test_a_killed_driver_does_not_take_its_agent_along(self):
        agent = self.base / "agent.py"
        agent.write_text(textwrap.dedent("""
            import json, pathlib, sys, time
            turn = json.load(sys.stdin)
            count = pathlib.Path(__file__).with_name("count")
            count.write_text(str(int(count.read_text() if count.exists() else 0) + 1))
            print(json.dumps({"say": "working"}), flush=True)
            release = pathlib.Path(__file__).with_name("release")
            while turn["number"] == 1 and not release.exists():
                time.sleep(0.02)
            print(json.dumps({"id": turn["id"], "session": turn["session"] or turn["role"],
                              "profile": turn["profile"], "text": "ARC OK " + turn["code"] + "\\nDone."}))
        """))
        command = {"command": [sys.executable, str(agent)]}
        sample = plan(FLOW, roles={"author": {"profile": command}},
                      steps={"outline": {"role": "author", "task": "One.", "next": {"ok": "again"}},
                             "again": {"role": "author", "task": "Two.", "next": {"ok": "done"}}})
        job = Job.create(self.base / "job", sample, adapter="command", poll=0.05)
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        run = [sys.executable, "-B", "-m", "cluster_arc", "run", str(job.root)]
        driver = subprocess.Popen(run, env=environment, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        spool = job.root / "messages/author.jsonl"
        for _ in range(500):
            if spool.exists():
                break
            time.sleep(0.02)
        driver.send_signal(signal.SIGKILL)
        driver.wait()
        turn = job.state()["active"]["author"]
        self.assertEqual(turn["status"], "running")
        with self.assertRaisesRegex(Hold, "still runs"):
            job.retry("author", confirmed="The driver died")
        (self.base / "release").touch()
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual((self.base / "count").read_text(), "2", "each step ran exactly once")
        self.assertTrue(views.verify(job)["verified"])

    def test_a_team_survives_repeated_kills_without_repeating_a_turn(self):
        agent, runs = self.base / "agent.py", self.base / "runs"
        agent.write_text(textwrap.dedent(f"""
            import json, pathlib, sys, time
            turn = json.load(sys.stdin)
            with open({str(runs)!r}, "a") as log:
                log.write(f"{{turn['role']}}-{{turn['number']}}\\n")
            time.sleep(0.1)
            first = ("approve", "candidate", "dispatch", "assign", "return")
            choice = next(c for c in first if c in turn["choices"])
            body = "\\n".join(f"ARC TASK w{{i}} {{turn['code']}}\\nPart {{i}}." for i in range(3))
            print(json.dumps({{"id": turn["id"], "session": turn["session"] or turn["role"],
                              "profile": turn["profile"],
                              "text": f"ARC {{choice.upper()}} {{turn['code']}}\\n{{body}}"}}))
        """))
        profile = {"command": [sys.executable, str(agent)]}
        sample = plan(TEAM, roles={role: {"profile": profile} for role in ("arbiter", "lead", "worker")})
        job = Job.create(self.base / "job", sample, adapter="command", goal=b"Goal.", poll=0.05)
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        run = [sys.executable, "-B", "-m", "cluster_arc", "run", str(job.root)]
        kills, deadline = 0, time.time() + 300
        while job.state()["phase"] != "approved" and time.time() < deadline:
            driver = subprocess.Popen(run, env=environment, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
            time.sleep(0.15 * 1.1 ** kills)     # Later on, even a slow machine gets a step further.
            if driver.poll() is None:
                driver.kill()
                kills += 1
            driver.wait()
        self.assertEqual(job.state()["phase"], "approved")
        self.assertGreater(kills, 2)
        self.assertEqual(sorted(runs.read_text().split()), [
            "arbiter-1", "arbiter-2", "lead-1", "lead-2", "w0-1", "w1-1", "w2-1"])
        self.assertTrue(views.verify(job)["verified"])

    def test_ctrl_c_waits_for_turns_that_run_here(self):
        job, interrupts = self.job(FLOW), []

        def wait(seconds):
            if len(interrupts) < 1 and job.state()["active"].get("author", {}).get("status") == "running":
                interrupts.append(1)
                raise KeyboardInterrupt
            time.sleep(0.002)

        job.wait = wait
        self.agents.table = {("author", 1): lambda turn: (time.sleep(0.1), routine(turn))[1]}
        s = job.run()
        self.assertEqual((s["phase"], s["active"], len(self.agents.calls)), ("draft", {}, 1))


class Release(JobTest):
    def test_changed_code_needs_an_upgrade(self):
        adapter = self.base / "adapter.py"
        adapter.write_text("from cluster_arc.demo import Demo\nclass Adapter(Demo): pass\n")
        adapter.chmod(0o600)
        job = Job.create(self.base / "job", FLOW, adapter=str(adapter), poll=0.01)
        job.run(once=True)
        adapter.write_text(adapter.read_text() + "# changed\n")
        job = Job(job.root, poll=0.01)
        for act in (job.run, job.start):
            with self.assertRaisesRegex(Hold, "other code"):
                act()
        self.assertRaises(Hold, job.upgrade)
        job.pause()
        self.assertEqual(views.status(job)["state"], "paused", "controls work without the adapter")
        source = job.state()["release"]
        s = job.upgrade()
        self.assertNotEqual(s["release"], source)
        self.assertRaises(Hold, job.upgrade)
        job.resume()
        self.assertEqual(job.run()["phase"], "done")

    def test_an_upgrade_waits_for_the_driver_and_keeps_an_unfinished_turn(self):
        job = self.job(FLOW, {"author": OSError("?")})
        job.run()
        held = job.pause()["active"]["author"]
        other = type("Other", (type(self.agents),), {})({}, {"author": Unsent({"seen": "nothing"})})
        with exclusive(job.root / "driver.lock"):
            self.assertRaises(Pending, job.upgrade, other)
            self.assertTrue(job.upgrade(other, check=True)["driver"])
        self.assertIs(self.reopen(job).adapter, self.agents)
        before = self.reopen(job)
        self.assertNotEqual(before.upgrade(other, check=True)["installed"], before.state()["release"])
        self.assertIs(before.adapter, self.agents, "a look changes nothing")
        job.upgrade(other)
        self.assertEqual(job.state()["active"]["author"], held)
        job.retry("author")
        job.resume()
        self.assertEqual(job.run()["phase"], "done")
        self.assertEqual(other.calls[0].prompt, self.agents.calls[0].prompt)


if __name__ == "__main__":
    unittest.main()
