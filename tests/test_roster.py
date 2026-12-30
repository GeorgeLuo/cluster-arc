import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc import cli
from cluster_arc.records import Hold, Pending, digest, exclusive, put
from cluster_arc_team import roster_cli
from cluster_arc_team.roster import Team


class Site:
    binding = dict(name="example", member="reader", owner="writer",
                   profile=dict(size=100, effort="full", model="first"),
                   release="a" * 64, source="b" * 64, identity="c" * 64)

    def __init__(self, root):
        self.root = root
        self.launches, self.calls, self.steps = [], [], ["answer"]
        self.epoch = 100

    def status(self, verify):
        return dict(checked=verify)

    def admit(self, key, body, state):
        pass

    def available(self):
        return True

    def start(self, key):
        self.launches.append(key)

    def delay(self, seconds):
        self.epoch += seconds

    def activate(self, start, body, state):
        self.calls.append((start.copy(), body))
        kind = self.steps.pop(0)
        if callable(kind):
            kind = kind(start)
        evidence = {**start, "profile": self.binding["profile"], "proof": digest(start)}
        if kind == "answer":
            evidence.update(text="completed")
        if kind == "capacity":
            evidence.update(wake=self.epoch + 50)
        return kind, evidence

    def verify(self, evidence):
        require_keys = ("id", "attempt", "at", "identity")
        if digest({k: evidence[k] for k in require_keys}) != evidence["proof"]:
            raise Hold("Changed proof")

    def delegate(self, args):
        return 41


class AttachedMember(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Site(Path(tmp.name))
        self.team = Team(self.site)
        self.initial = self.team.enroll()

    def serve(self):
        self.team.serve("first", lambda: self.site.epoch)

    def submit(self):
        return self.team.submit("first", b"work")

    def test_no_activation_on_enrollment_or_readback(self):
        self.assertEqual(self.initial, self.team.enroll())
        self.assertEqual(self.initial["members"], ["writer", "reader"])
        self.assertEqual([], self.site.launches)
        self.submit()
        self.assertRaises(Pending, self.team.answer, "first")
        self.assertFalse(self.submit()["accepted"])
        self.serve()
        self.assertFalse(self.submit()["accepted"])
        self.serve()
        self.assertEqual(["first"], self.site.launches)
        self.assertEqual(1, len(self.site.calls))
        self.assertEqual("completed", self.team.answer("first"))
        self.assertTrue(self.team.status(True)["site"]["checked"])

    def test_same_conversation_followup(self):
        self.site.steps = ["continue", "answer", "answer"]
        self.submit()
        self.serve()
        self.team.submit("second", b"another")
        self.team.serve("second")
        self.assertEqual([b"work", b"work", b"another"], [x[1] for x in self.site.calls])
        self.assertEqual({self.site.binding["identity"]}, {x[0]["identity"] for x in self.site.calls})
        self.assertEqual(1, self.team.status()["verified_turns"])
        self.assertEqual(3, self.team.status()["lifetime_verified_turns"])

    def test_read_replays_only_the_requested_chain(self):
        self.site.steps = ["continue", "capacity", "answer", "answer"]
        self.submit()
        self.serve()
        old = self.team.state()
        self.team.submit("second", b"next")
        self.team.serve("second")
        with patch.object(self.site, "verify", wraps=self.site.verify) as verify:
            self.assertEqual("completed", self.team.answer("first"))
            self.assertEqual([1, 2, 3], [call.args[0]["attempt"] for call in verify.call_args_list])
            self.assertRaises(Hold, self.team.answer, "first", old)
        self.assertEqual(len(self.site.calls), 4)

    def test_read_and_wait_refuse_ambiguous_stored_answer(self):
        self.submit()
        self.serve()
        initial = self.team.state()
        self.site.changes = lambda _: contextlib.nullcontext()
        with patch.object(self.site, "verify", side_effect=Hold("Contradictory evidence")):
            for verb in ("read", "wait"):
                with self.subTest(verb=verb), contextlib.redirect_stdout(io.StringIO()) as out:
                    args = cli.parse(["team", "--site", "local", verb, "reader", "first"])
                    self.assertRaises(Hold, roster_cli.command, args, self.site)
                    self.assertEqual(out.getvalue(), "")
        self.assertEqual(initial, self.team.state())
        self.assertEqual(len(self.site.calls), 1)

    def test_read_rechecks_original_input(self):
        self.submit()
        self.serve()
        put(self.site.root / "first.request", b"different", change=True)
        self.assertRaises(Hold, self.team.answer, "first")

    def test_conflicting_or_concurrent_input(self):
        self.submit()
        for key in ("first", "second", "../other"):
            self.assertRaises(Hold, self.team.submit, key, b"different")
        with exclusive(self.site.root / "writer.lock"):
            self.assertRaises(Pending, self.serve)
        self.assertFalse(self.site.calls)

    def test_capacity_returns_to_same_task_without_resubmission(self):
        self.site.steps = ["capacity", "answer"]
        self.submit()
        self.serve()
        self.assertEqual([100, 150], [x[0]["at"] for x in self.site.calls])
        self.assertEqual(["first"], self.site.launches)
        self.assertEqual(1, self.team.status(True)["verified_turns"])

    def test_changed_capacity_evidence_blocks_wake_before_reservation(self):
        self.site.steps = ["capacity", "answer"]
        self.submit()
        saved = []
        delay = self.site.delay

        def verify(event):
            if saved:
                raise Hold("Input unconfirmed")

        def wait(seconds):
            saved.append(self.team.state())
            delay(seconds)

        with patch.object(self.site, "verify", verify), patch.object(self.site, "delay", wait):
            self.assertRaisesRegex(Hold, "Input unconfirmed", self.serve)
        self.assertEqual([self.team.state()], saved)
        self.assertEqual("capacity", saved[0]["phase"])
        self.assertEqual(1, len(self.site.calls))
        self.serve()
        self.assertEqual("completed", self.team.answer("first"))
        self.assertEqual(2, len(self.site.calls))

    def test_restart_rechecks_earliest_segment_before_wait_or_delivery(self):
        self.site.steps = ["continue", "capacity", "answer"]
        self.submit()
        with patch.object(self.site, "delay", side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt, self.serve)
        state = self.team.state()
        self.assertEqual("capacity", state["phase"])
        checked = self.site.verify

        def reject_earliest(event):
            if event["attempt"] == 1:
                raise Hold("Unconfirmed first input")
            checked(event)

        with patch.object(self.site, "verify", reject_earliest), patch.object(self.site, "delay") as wait:
            for at in [state["wake"] - 1, state["wake"]]:
                self.site.epoch = at
                self.assertRaisesRegex(Hold, "Unconfirmed first input", self.serve)
                self.assertEqual(state, self.team.state())
            wait.assert_not_called()
        self.assertEqual(2, len(self.site.calls))
        self.serve()
        self.assertEqual("completed", self.team.answer("first"))
        self.assertEqual(3, len(self.site.calls))

    def test_resume_requires_proof_before_unpausing_or_starting(self):
        def pause(_):
            self.team.control("pause")
            return "capacity"

        self.site.steps = [pause, "answer"]
        self.submit()
        self.serve()
        state = self.team.state()
        self.assertTrue(state["paused"])
        self.assertEqual("capacity", state["phase"])
        with patch.object(self.site, "verify", side_effect=Hold("Unattributed limit")):
            self.assertRaisesRegex(Hold, "Unattributed limit", self.team.control, "resume")
        self.assertEqual(state, self.team.state())
        self.assertEqual(["first"], self.site.launches)
        self.assertEqual(1, len(self.site.calls))
        self.team.control("resume")
        self.serve()
        self.assertEqual("completed", self.team.answer("first"))

    def test_wake_checks_only_the_new_admission_even_for_identical_bodies(self):
        self.submit()
        self.serve()
        self.team.submit("second", b"work")
        self.site.steps = ["capacity", "answer"]
        with patch.object(self.site, "verify", wraps=self.site.verify) as check:
            self.team.serve("second", lambda: self.site.epoch)
            self.assertEqual([("second", 2), ("second", 2), ("second", 3)],
                             [(c.args[0]["id"], c.args[0]["attempt"]) for c in check.call_args_list])
        self.assertEqual(["first", "second"], self.site.launches)
        self.assertEqual("completed", self.team.answer("second"))

    def test_operator_pause_between_steps(self):
        def checkpoint(_):
            self.team.control("pause")
            return "continue"
        self.site.steps = [checkpoint, "answer"]
        self.submit()
        self.serve()
        self.serve()
        self.assertEqual(1, len(self.site.calls))
        self.assertTrue(self.team.status()["paused"])
        self.team.control("resume")
        self.serve()
        self.assertEqual("completed", self.team.answer("first"))

    def test_paused_owner_cannot_accept_work(self):
        self.team.control("pause")
        self.assertRaises(Hold, self.submit)
        self.assertFalse(self.site.launches)

    def test_parent_closes_admission_after_delivery(self):
        self.submit()
        with patch.object(self.site, "available", return_value=False):
            self.serve()
            self.assertTrue(self.team.status()["paused"])
            self.assertRaises(Hold, self.team.control, "resume")
            self.assertIsNone(self.team.status()["attempt"])
        self.team.control("resume")
        self.serve()
        self.assertEqual(1, len(self.site.calls))

    def test_wrong_identity_held(self):
        def change(start):
            start["identity"] = "e" * 64
            return "answer"
        self.site.steps = [change]
        self.submit()
        self.assertRaises(Hold, self.serve)
        self.assertEqual("held", self.team.status()["phase"])
        self.assertRaises(Hold, self.serve)
        self.assertRaises(Hold, self.team.answer, "first")

    def test_profile_downgrade_held(self):
        self.submit()
        with patch.object(self.site, "binding", {**self.site.binding, "profile": {"size": 20}}):
            self.assertRaises(Hold, self.serve)
        self.assertEqual("held", self.team.status()["phase"])
        self.assertRaises(Hold, self.serve)

    def test_process_loss_after_reservation(self):
        self.submit()
        with patch.object(self.site, "activate", side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt, self.serve)
        self.assertRaises(Hold, self.serve)
        self.assertFalse(self.submit()["accepted"])
        self.assertFalse(self.site.calls)

    def test_binding_replacement_or_body_damage(self):
        self.submit()
        with patch.object(self.site, "binding", {**self.site.binding, "identity": "e" * 64}):
            self.assertRaises(Hold, Team(self.site).state)
        (self.site.root / "first.request").unlink()
        self.assertRaises(Hold, self.serve)
        self.assertFalse(self.site.calls)

    def test_router(self):
        def command(*args):
            return roster_cli.command(cli.parse(["team", "--site", "example", *args]), self.site)
        self.assertEqual(41, command("read", "writer", "first"))
        self.assertRaises(Hold, command, "send", "other")
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(b"task"))), \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, command("send", "reader", "--id", "first", "--no-wait"))
            self.serve()
            self.assertEqual(0, command("read", "reader", "first"))
        self.assertIn("completed", out.getvalue())
        self.assertNotIn(self.site.binding["identity"], out.getvalue())


class Refusal(Exception):
    pass


class Checked(Site):
    def __init__(self, root):
        super().__init__(root)
        self.refusals = {}

    def activate(self, start, body, state):
        if self.steps[0] == "reject":
            self.steps.pop(0)
            self.calls.append((start.copy(), body))
            self.refusals[start["attempt"]] = dict(start=start, body=digest(body.hex()), work=0)
            raise Refusal()
        return super().activate(start, body, state)

    def refusal(self, state, body):
        if state["diagnostic"] != "Refusal":
            raise Hold("Unresolved")
        return self.refusals[state["attempt"]].copy()

    def verify_refusal(self, event):
        proof = self.refusals[event["attempt"]]
        if proof["work"] or event["proof"] != digest(proof) or proof["start"]["id"] != event["id"]:
            raise Hold("Uncertain delivery")

    def verify(self, evidence):
        super().verify(evidence)
        return dict(tools=2, messages=3)


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Checked(Path(tmp.name))
        self.team = Team(self.site)
        self.team.enroll()
        self.first = self.team.submit("original", b"one")["receipt"]
        self.team.serve("original")
        self.admission = self.team.submit("follow", b"two")["receipt"]
        self.assertIsNone(self.team.progress()["attempt"])
        self.assertIsNone(self.team.status()["attempt"])
        self.reject()

    def reject(self):
        self.site.steps = ["reject"]
        self.assertRaises(Refusal, self.team.serve, "follow")
        self.hold = self.team.state()["receipt"]
        self.token = self.team.recover(self.hold, True, key="follow", admission=self.admission)["evidence"]

    def commit(self):
        return self.team.recover(self.hold, key="follow", admission=self.admission, evidence=self.token)

    def test_read_requires_refusal_evidence_on_its_own_chain(self):
        self.commit()
        self.site.steps = ["answer"]
        self.team.serve("follow")
        self.assertEqual("completed", self.team.answer("follow"))
        self.site.refusals[2]["work"] = 1
        self.assertRaises(Hold, self.team.answer, "follow")
        self.assertEqual("completed", self.team.answer("original"))
        self.assertEqual(len(self.site.calls), 3)

    def test_proof_and_counters_are_scoped(self):
        info = self.team.progress("follow", self.admission)
        self.assertFalse(info["served"])
        self.assertFalse(info["current_attempt"]["verified"])
        self.assertEqual((0, 0), (info["tools"], info["messages"]))
        self.assertEqual(self.team.submit("follow", b"two")["receipt"], self.admission)
        self.assertEqual(self.team.submit("original", b"one")["receipt"], self.first)
        self.assertEqual(self.team.progress("original")["verified_segments"], 1)
        self.assertRaises(Hold, self.team.progress, "follow", self.first)
        self.assertEqual(["original", "follow"], self.site.launches)
        recovery = self.commit()
        self.assertTrue(recovery["recovered"])
        self.assertEqual(recovery["receipt"], self.team.progress()["reconciled"])
        self.assertIsNone(self.team.progress()["current_attempt"])
        self.assertRaises(Hold, self.commit)
        self.site.steps = ["continue", "answer"]
        self.team.serve("follow")
        self.team.serve("follow")
        facts = self.team.progress("follow", self.admission)
        self.assertTrue(facts["served_since_recovery"])
        self.assertEqual((4, 6), (facts["tools"], facts["messages"]))
        self.assertEqual(4, facts["current_attempt"]["attempt"])
        self.assertEqual(2, facts["current_attempt"]["tools"])
        self.assertEqual(2, self.team.status(True)["verified_turns"])
        self.assertEqual(3, self.team.status(True)["lifetime_verified_turns"])
        self.assertEqual(["original", "follow", "follow"], self.site.launches)
        self.assertEqual(4, len(self.site.calls))
        self.assertRaises(Hold, self.commit)

    def test_later_refusal_has_a_new_guard(self):
        old = self.token
        self.commit()
        self.reject()
        self.assertNotEqual(old, self.token)
        self.assertRaises(Hold, self.team.recover, self.hold, evidence=old)
        self.assertEqual(self.hold, self.team.state()["receipt"])
        self.commit()
        self.site.steps = ["answer"]
        self.team.serve("follow")
        self.assertEqual(self.team.answer("follow"), "completed")
        self.team.submit("third", b"three")
        self.assertNotIn("reconciled", self.team.progress())
        self.assertFalse(self.team.progress()["served"])
        self.assertEqual(self.team.progress("follow")["last_attempt"], 4)

    def test_partial_work_not_counted_as_progress_after_reconciliation(self):
        self.commit()
        self.site.steps = ["continue", "reject"]
        self.assertRaises(Refusal, self.team.serve, "follow")
        st = self.team.state()
        self.assertEqual(1, self.team.progress()["verified_segments"])
        self.assertFalse(self.team.progress()["current_attempt"]["verified"])
        token = self.team.recover(st["receipt"], True)["evidence"]
        self.team.recover(st["receipt"], evidence=token)
        self.assertFalse(self.team.progress()["served_since_recovery"])

    def test_no_commit_on_changed_binding_evidence_or_control(self):
        for wrong in (dict(admission=self.first), dict(key="original"), dict(evidence="0"*64)):
            self.assertRaises(Hold, self.team.recover, self.hold, **({"evidence": self.token} | wrong))
        for name in ("writer", "inbox"):
            with exclusive(self.site.root / (name + ".lock")):
                self.assertRaises(Pending, self.commit)
        with patch.object(self.site, "available", return_value=False):
            self.assertRaises(Hold, self.commit)
        self.assertRaises(Hold, self.team.recover, self.hold)
        self.site.refusals[2]["extra"] = 1
        self.assertRaises(Hold, self.commit)
        self.site.refusals[2]["work"] = 1
        self.assertRaises(Hold, self.team.recover, self.hold, True)
        self.assertEqual(self.hold, self.team.state()["receipt"])
        self.team.control("pause")
        self.assertRaises(Hold, self.commit)
        self.team.control("resume")
        self.assertRaises(Hold, self.commit)
        self.assertEqual(["original", "follow"], self.site.launches)

    def test_unacknowledged_start_never_reserves_another_recovery(self):
        with patch.object(self.site, "start", side_effect=OSError):
            self.assertRaises(OSError, self.commit)
        progress = self.team.progress()
        self.assertEqual(progress["phase"], "ready")
        self.assertIn("reconciled", progress)
        self.assertRaises(Hold, self.commit)
        self.assertFalse(self.team.submit("follow", b"two")["accepted"])
        self.assertEqual(2, len(self.site.calls))

    def test_corrupt_prior_evidence_blocks_actual_activation(self):
        self.commit()
        self.site.refusals[2]["work"] = 1
        self.assertRaises(Hold, self.team.status, True)
        self.assertRaises(Hold, self.team.progress)
        self.assertRaises(Hold, self.team.serve, "follow")
        self.assertEqual(2, len(self.site.calls))

    def test_repeated_refusal_cannot_mask_the_first_recovery(self):
        self.commit()
        self.reject()
        self.commit()
        ready = self.team.state()
        self.site.refusals[2]["work"] = 1
        self.site.steps = ["answer"]
        self.assertRaises(Hold, self.team.serve, "follow")
        self.assertEqual(ready, self.team.state())
        self.team.control("pause")
        paused = self.team.state()
        self.assertRaises(Hold, self.team.control, "resume")
        self.assertEqual(paused, self.team.state())
        self.assertEqual(3, len(self.site.calls))
        self.assertEqual(4, len(self.site.launches))

    def test_wrong_journal_release_or_changed_answer(self):
        with self.team.ledger(False) as db:
            self.assertRaises(Hold, db.record, "pause", {}, "e" * 64)
        (self.site.root / "original.reply").unlink()
        self.assertRaises(Hold, self.commit)
        self.assertEqual(self.hold, self.team.state()["receipt"])

    def test_cli_preflight_then_commit_and_readback(self):
        def command(*args):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                parsed = cli.parse(["team", "--site", "local", *args])
                self.assertEqual(0, roster_cli.command(parsed, self.site))
                self.assertNotIn(self.site.binding["identity"], out.getvalue())
                return json.loads(out.getvalue())
        args = ("recover", "--id", "follow", "--hold", self.hold, "--admission", self.admission)
        plan = command(*args, "--check")
        self.assertFalse(plan["recovered"])
        self.assertEqual(self.hold, self.team.state()["receipt"])
        result = command(*args, "--evidence", plan["evidence"])
        self.assertEqual(command("progress", "follow", "--admission", self.admission)["reconciled"],
                         result["receipt"])
        self.assertRaises(Hold, command, *args, "--evidence", plan["evidence"])

    def test_verifier_denial_prevents_commit_and_launch(self):
        with patch.object(self.site, "verify_refusal", return_value=False):
            self.assertRaises(Hold, self.commit)
            self.assertRaises(Hold, self.team.recover, self.hold, True)
        self.assertEqual(self.hold, self.team.state()["receipt"])
        with patch.object(self.site, "verify", return_value={"tools": False}):
            self.assertRaises(Hold, self.commit)
        self.commit()
        with patch.object(self.site, "verify_refusal", return_value=False):
            self.assertRaises(Hold, self.team.serve, "follow")
        self.assertEqual(len(self.site.calls), 2)
