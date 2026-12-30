"""Disposable inbox, native client and service boundary. No live provider."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc.cli import main, parse
from cluster_arc.records import digest, exclusive, Hold, Pending, require
from cluster_arc_team import single, single_cli


class Inbox:
    release = digest("release")
    default_profile = proof_profile = "standard"
    input_limit = 2048

    def __init__(self, root):
        self.store = root
        self.plan = dict(name="sample", role="builder", identity=digest("retained"),
                         source=digest("source"), profiles={"standard": digest(1), "extra": digest(2)},
                         parent=digest("last"), previous=4, prior_through=7,
                         opening=digest("submitted"), through=9)
        self.cut = dict(identity=self.plan["identity"], source=self.plan["source"],
                        number=5, through=9, parent=self.plan["parent"], opening=self.plan["opening"],
                        chain=digest("final"), custody=digest("accepted"))
        self.approvals, self.launches, self.calls, self.requests = [], [], [], {}
        self.wakes = []
        self.during = lambda: None
        self.adjust = {}
        self.closed = False

    def registration(self):
        return self.plan.copy()

    def transition(self):
        return exclusive(self.store/"transition")

    def writer(self):
        return exclusive(self.store/"source")

    def fence(self):
        return exclusive(self.store/"writer")

    def boundary(self, state):
        require(self.closed, "Still open")
        return self.cut, digest(["authority", state["receipt"]])

    def approve(self, state):
        self.approvals.append(state["grant"])

    def launch(self, grant):
        self.launches.append(grant)

    def admit(self, state):
        require(state["grant"] == self.approvals[-1], "No approval")
        return digest(["lease", state["grant"]])

    def inspect(self, state, events, *, verify):
        return {"verified": verify}

    def detached(self):
        with self.fence():
            pass

    def watch(self):
        return nullcontext(self)

    def wait(self):
        self.wakes.pop(0)()

    def submit(self, state, key, body, profile):
        request = dict(reference=digest(key), profile=profile, input=digest(body.decode()))
        duplicate = key in self.requests
        existing = self.requests.setdefault(key, request | dict(through=len(self.requests)+11))
        require(all(existing[k] == v for k, v in request.items()), "Conflict")
        return dict(id=key, duplicate=duplicate)

    def known(self, key):
        return key in self.requests

    def next_request(self, state):
        return next((x for x in self.requests.values() if x["through"] > state["cut"]["through"]),
                    None)

    def activate(self, state, emit):
        a = state["active"]
        self.calls.append(a)
        emit("One visible update")
        self.during()
        n = a["number"]
        self.cut = dict(identity=self.plan["identity"], source=self.plan["source"], number=n,
                        parent=self.cut["chain"], opening=digest(["opening", a["id"]]),
                        chain=digest(["close", n]), custody=digest(["checkpoint", n]),
                        through=a["through"])
        return dict(self.cut, id=a["id"], turn=digest(["turn", n]), profile=a["profile"],
                    input=a["input"], reply=f"Reply {n}", confirmed=True) | self.adjust


class Single(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.host = Inbox(Path(tmp.name))
        self.team = single.Cluster(self.host)
        self.before = self.team.register()["receipt"]

    def arm(self):
        self.host.closed = True
        self.team.takeover(self.before)
        return self.host.launches[-1]

    def run_until_stop(self, *actions):
        self.host.wakes.extend([*actions, lambda: self.team.control("stop")])
        self.team.serve(self.arm())

    def cli(self, *args, data=b""):
        stdout, stderr = StringIO(), StringIO()
        with patch("sys.stdin") as inp, redirect_stdout(stdout), redirect_stderr(stderr):
            inp.buffer = BytesIO(data)
            code = single_cli.main(self.host, args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_registered_does_not_take_the_writer(self):
        self.assertEqual(self.team.inspect()["phase"], "registered")
        self.assertEqual(len(self.host.calls), 0)
        self.assertRaises(Hold, self.team.register)
        self.assertRaises(Hold, self.team.takeover, self.before)
        self.host.closed = True
        for fence in (self.host.transition, self.host.writer, self.host.fence):
            with fence():
                self.assertRaises(Pending, self.team.takeover, self.before)
        self.assertTrue(self.team.takeover(self.before, check=True)["eligible"])
        self.assertEqual(self.team.inspect()["receipt"], self.before)
        self.assertEqual((self.host.approvals, self.host.launches), ([], []))

    def test_exact_final_checkpoint(self):
        self.host.closed = True
        original = self.host.cut
        for key, value in dict(number=4, parent=digest(5), identity=digest(6), through=10,
                               source=digest(7), opening=digest(8), chain=original["parent"]).items():
            with self.subTest(key):
                self.host.cut = original | {key: value}
                self.assertRaises(Hold, self.team.takeover, self.before)
        self.host.cut = original | {"number": 6}
        self.assertRaises(Hold, self.team.takeover, self.before)
        self.assertEqual(self.host.launches, [])

    def test_exactly_one_owner_and_ack(self):
        grant = self.arm()
        self.assertRaises(Hold, self.team.takeover, self.before)
        self.assertRaises(Hold, self.team.serve, digest("other"))
        self.assertRaises(Hold, self.team.submit, "task", b"content", "standard")

        def proof():
            self.assertRaises(Pending, self.team.serve, grant)
            self.assertRaises(Pending, self.team.answer, "takeover")
            self.assertIsNotNone(self.team.inspect()["active"])
            self.assertRaises(Hold, self.team.submit, "task", b"a", "standard")
        self.host.during = proof
        self.host.wakes = [lambda: None, lambda: None, lambda: self.team.control("stop")]
        self.team.serve(grant)
        self.assertEqual(self.team.answer("takeover")["text"], "Reply 6")
        self.assertRaises(Hold, self.team.serve, grant)
        self.assertEqual(len(self.host.calls), 1)
        self.assertTrue(self.host.calls[0]["proof"])
        self.assertEqual(self.host.calls[0]["through"], 9)

    def test_inbox_and_reconnect(self):
        def tasks():
            self.assertRaises(Hold, self.team.submit, "takeover", b"a", "standard")
            self.assertRaises(Hold, self.team.submit, "wrong", b"a", "other")
            self.assertRaises(Hold, self.team.answer, "missing")
            for body in (b"", b"\0", b"\x80", b"a"*2049):
                self.assertEqual(self.cli("send", "--id", "bad", data=body)[0], 2)
            result = self.cli("send", "--no-wait", "--id", "test", data=b"private")
            self.assertFalse(json.loads(result[1])["duplicate"])
            self.assertEqual(self.cli("read", "test")[0], 3)
            self.assertTrue(self.team.submit("test", b"private", "standard")["duplicate"])
            self.assertRaises(Hold, self.team.submit, "test", b"private", "extra")
            self.assertRaises(Hold, self.team.submit, "test", b"conflict", "standard")
            self.team.submit("second", b"other", "extra")
        self.run_until_stop(tasks)
        self.assertEqual([x["number"] for x in self.host.calls], [6, 7, 8])
        self.assertEqual(self.host.calls[-1]["profile"], "extra")
        for op in ("wait", "read"):
            self.assertEqual(self.cli(op, "test")[1], "Reply 7\n")
            self.assertEqual(json.loads(self.cli(op, "second", "--json")[1])["turn"], 8)
        code, lines, err = self.cli("messages", "-n", "2", "--jsonl")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([json.loads(x)["phase"] for x in lines.splitlines()], ["progress", "final"])
        self.assertNotIn("private", lines)
        self.assertNotIn(self.host.plan["identity"], self.cli("verify")[1])
        self.assertEqual(len(self.host.calls), 3)

    def test_drain_finishes_reserved_turn(self):
        def during():
            self.assertEqual(self.team.control("stop")["phase"], "draining")
            self.assertRaises(Hold, self.team.control, "resume")
        self.host.during = during
        self.team.serve(self.arm())
        self.assertEqual(self.team.inspect()["phase"], "stopped")
        self.assertEqual(self.team.wait("takeover")["turn"], 6)
        self.assertTrue(self.team.inspect()["paused"])

    def test_pause_and_resume_does_not_infer(self):
        def pause():
            self.team.control("pause")
            self.assertRaises(Hold, self.team.control, "pause")
            self.assertRaises(Hold, self.team.submit, "ignored", b"ask", "standard")
        self.run_until_stop(pause, lambda: None, lambda: self.team.control("resume"))
        self.assertEqual(len(self.host.calls), 1)

    def test_restart_refuses_drift_or_a_second_proof(self):
        self.run_until_stop()
        self.before = self.team.inspect()["receipt"]
        cut = self.host.cut
        self.host.cut = cut | {"custody": digest("replacement")}
        self.assertRaises(Hold, self.team.takeover, self.before)
        self.host.cut = cut
        self.run_until_stop(lambda: self.team.submit("next", b"question", "standard"))
        self.assertEqual([a["proof"] for a in self.host.calls], [True, False])
        self.assertEqual(len(set(self.host.approvals)), 2)
        self.assertRaises(Hold, self.team.control, "withdraw", expected=self.before)
        head = self.team.inspect()["receipt"]
        self.assertEqual(self.team.control("withdraw", expected=head)["phase"], "withdrawn")
        self.assertRaises(Hold, self.team.takeover, self.team.inspect()["receipt"])

    def test_interruption_retains_reservation(self):
        def failure():
            raise OSError("unknown effect")
        self.host.during = failure
        grant = self.arm()
        self.assertRaises(OSError, self.team.serve, grant)
        self.assertEqual(self.team.inspect()["phase"], "held")
        self.assertEqual(self.team.inspect()["active"], 6)
        self.assertRaises(Hold, self.team.control, "resume")
        self.assertRaises(Hold, self.team.takeover, self.team.inspect()["receipt"])
        self.assertRaises(Hold, self.team.serve, grant)
        self.assertEqual(len(self.host.calls), 1)

    def test_ambiguous_launch_cannot_be_reissued(self):
        self.host.closed = True
        with patch.object(self.host, "launch", side_effect=OSError):
            self.assertRaises(OSError, self.team.takeover, self.before)
        self.assertEqual(self.team.inspect()["phase"], "held")
        self.assertEqual(self.team.inspect()["held_at"], "admission")
        self.assertRaises(Hold, self.team.serve, self.host.approvals[0])
        self.assertRaises(Hold, self.team.wait, "takeover")
        self.assertRaises(Hold, self.team.takeover, self.team.inspect()["receipt"])
        self.assertFalse(self.host.calls)

    def test_bad_join_is_never_exposed(self):
        self.host.adjust = {"identity": digest("other")}
        self.assertRaises(Hold, self.team.serve, self.arm())
        self.assertFalse(self.team.inspect()["acknowledged"])
        self.assertRaises(Hold, self.team.answer, "takeover")
        self.assertNotIn("Reply", self.cli("messages")[1])

    def test_repeated_native_turn_is_not_an_answer(self):
        def change():
            self.host.adjust = {"turn": digest(["turn", 6])}
            self.team.submit("repeat", b"ask", "standard")
        self.assertRaises(Hold, self.run_until_stop, change)
        self.assertEqual(self.team.answer("takeover")["turn"], 6)
        self.assertRaises(Hold, self.team.answer, "repeat")

    def test_wrong_release_or_alias(self):
        self.host.release = digest("wrong")
        self.assertRaises(Hold, self.team.inspect)
        self.team.path.rename(self.host.store/"other")
        self.team.path.symlink_to("other")
        self.assertRaises(Hold, self.team.inspect)

    def test_public_and_fixed_parsers(self):
        self.assertEqual(parse(["single", "--site", "adapter.py", "verify"]).action, "verify")
        self.assertEqual(self.cli("detach")[0], 0)
        self.assertEqual(self.cli("status")[0], 0)
        code, out, err = self.cli("takeover", "--expect", self.before, "--check")
        self.assertEqual(code, 2)
        self.assertNotIn("private", err)
        self.assertEqual(self.team.inspect()["receipt"], self.before)

    def test_portable_adapter(self):
        adapter = self.host.store/"adapter.py"
        adapter.write_text(f"from {__name__} import Inbox\nfrom pathlib import Path\n"
                           "def member(): return Inbox(Path(__file__).parent)\n")
        adapter.chmod(0o600)
        with redirect_stdout(StringIO()) as result:
            self.assertEqual(main(["single", "--site", str(adapter), "verify"]), 0)
        self.assertEqual(json.loads(result.getvalue())["receipt"], self.before)
        self.assertFalse((adapter.parent/"__pycache__").exists())
        adapter.chmod(0o622)
        with redirect_stderr(StringIO()):
            self.assertEqual(main(["single", "--site", str(adapter), "status"]), 2)

    def test_failed_admission_wakes_readers_without_activation(self):
        grant = self.arm()
        with patch.object(self.host, "admit", side_effect=Hold("invalid")):
            self.assertRaises(Hold, self.team.serve, grant)
        self.assertEqual(self.team.inspect()["held_at"], "admission")
        self.assertRaises(Hold, self.team.wait, "takeover")
        self.assertFalse(self.host.calls)

    def test_first_proof_can_be_paused_before_submission(self):
        grant = self.arm()
        original = self.team._step
        def drain(owner):
            self.team.control("stop")
            return original(owner)
        with patch.object(self.team, "_step", side_effect=drain):
            self.team.serve(grant)
        self.assertEqual(self.host.calls, [])
        self.before = self.team.inspect()["receipt"]
        self.run_until_stop()
        self.assertEqual(len(self.host.calls), 1)
        self.assertTrue(self.host.calls[0]["proof"])

    def _live(self, handle):
        def controlled(state, emit, port):
            answer = self.host.activate(state, emit)
            return handle(port, answer)
        self.host.activate_controlled = controlled
        self.host.authorize_control = lambda *_: None
        self.run_until_stop(lambda: self.team.submit("one", b"work", "standard"))

    def test_unavailable_watch_is_explicit_and_preserves_the_original_answer(self):
        def handle(port, answer):
            self.team.direct("steer", 7, "prior", b"message")
            port.unavailable()
            self.assertTrue(self.team.inspect()["controls_unavailable"])
            self.assertRaises(Hold, self.team.direct, "interrupt", 7, "offline")
            return answer
        self._live(handle)
        self.assertEqual(self.team.control_status("prior")["status"], "expired")
        self.assertEqual(self.team.answer("one")["turn"], 7)

    def test_rejected_interrupt_does_not_permanently_close_the_turn(self):
        def handle(port, answer):
            self.team.direct("interrupt", 7, "unsupported")
            port.resolve(port.take(answer["turn"])["key"], accepted=False)
            self.team.direct("steer", 7, "possible", b"note")
            port.resolve(port.take(answer["turn"])["key"], accepted=True)
            return answer
        self._live(handle)
        self.assertEqual(self.team.control_status("unsupported")["status"], "rejected")
        self.assertFalse(self.team.control_status("unsupported")["acknowledged"])
        self.assertEqual(self.team.control_status("possible")["status"], "delivered")

    def test_task_and_control_ids_are_distinct(self):
        def handle(port, answer):
            if answer["number"] == 8:
                return answer
            self.team.submit("two", b"second", "standard")
            for key in ("one", "two", "takeover"):
                self.assertRaises(Hold, self.team.direct, "steer", 7, key, b"note")
            item = self.team.direct("steer", 7, "additional", b"note")
            self.assertEqual(item["registration"], item["receipt"])
            self.assertIsNone(item["response"])
            self.assertRaises(Hold, self.team.submit, "additional", b"note", "standard")
            port.resolve(port.take(answer["turn"])["key"], accepted=True)
            return answer
        self._live(handle)
        item = self.team.control_status("additional")
        self.assertEqual(item["status"], "delivered")
        self.assertEqual(len({item["registration"], item["response"], item["receipt"]}), 3)

    def test_lost_ack_never_requeues_the_command(self):
        def handle(port, answer):
            self.team.direct("steer", 7, "unknown", b"note")
            port.resolve(port.take(answer["turn"])["key"], accepted=None)
            self.assertIsNone(port.take(answer["turn"]))
            return answer
        self._live(handle)
        item = self.team.control_status("unknown")
        self.assertIsNone(item["acknowledged"])
        self.assertEqual(item["status"], "uncertain")
        self.assertTrue(self.team.direct("steer", 7, "unknown", b"note")["duplicate"])

    def test_acknowledged_steer_then_interrupt_keeps_next_request(self):
        def handle(port, answer):
            if answer["number"] == 8:
                self.assertIsNone(port.take(answer["turn"]))
                return answer
            turn = self.team.inspect()["active"]
            self.assertEqual(turn, 7)
            self.assertRaises(Hold, self.team.direct, "interrupt", turn-1, "stale")
            args = ("steer", "--turn", "7", "--id", "first")
            first = self.cli(*args, data=b"private addition")
            self.assertEqual(json.loads(first[1])["status"], "queued")
            again = self.cli(*args, data=b"private addition")
            self.assertTrue(json.loads(again[1])["duplicate"])
            self.assertEqual(self.cli(*args, data=b"changed")[0], 2)
            self.assertEqual(self.cli("interrupt", "--turn", "7", "--id", "stop")[0], 0)
            self.assertRaises(Hold, self.team.direct, "steer", turn, "late", b"input")
            first = port.take(answer["turn"])
            self.assertEqual(first["body"], "private addition")
            self.assertRaises(Hold, port.take, answer["turn"])
            self.assertRaises(Hold, port.resolve, digest("stop"), accepted=True)
            port.resolve(first["key"], accepted=True)
            self.assertEqual(self.team.control_status("first")["status"], "accepted")
            second = port.take(answer["turn"])
            self.assertEqual(second["action"], "interrupt")
            port.resolve(second["key"], accepted=True)
            self.team.submit("two", b"continue", "standard")
            del answer["reply"]
            return answer | dict(interrupt=second["key"], evidence=digest("terminal"))
        self._live(handle)
        self.assertEqual(self.team.control_status("first")["status"], "delivered")
        self.assertEqual(json.loads(self.cli("control", "stop")[1])["status"], "interrupted")
        self.assertTrue(self.team.direct("interrupt", 7, "stop")["duplicate"])
        for op in ("read", "wait"):
            code, data, err = self.cli(op, "one")
            self.assertEqual(code, 4)
            self.assertFalse(json.loads(data)["native_completed"])
            self.assertNotIn("text", json.loads(data))
        self.assertEqual(self.team.wait("two")["text"], "Reply 8")
        self.assertEqual(len(self.host.calls), 3)
        self.assertNotIn("private addition", self.cli("messages", "--jsonl")[1])
        self.assertFalse(any(m.turn == 7 and m.phase == "final" for m in self.team.messages().messages))

    def test_end_wins_and_late_controls_do_not_cross_turns(self):
        def handle(port, answer):
            self.team.direct("steer", 7, "refused", b"update")
            key = port.take(answer["turn"])["key"]
            port.resolve(key, accepted=False)
            self.team.direct("interrupt", 7, "raced")
            return answer
        self._live(handle)
        self.assertEqual(self.team.control_status("refused")["status"], "rejected")
        self.assertEqual(self.team.control_status("raced")["status"], "expired")
        self.assertRaises(Hold, self.team.direct, "interrupt", 7, "late")
        self.assertEqual(self.team.wait("one")["text"], "Reply 7")

    def test_completed_despite_interrupt_ack_is_not_aborted(self):
        def handle(port, answer):
            self.team.direct("interrupt", 7, "raced")
            port.resolve(port.take(answer["turn"])["key"], accepted=True)
            return answer
        self._live(handle)
        self.assertEqual(self.team.control_status("raced")["status"], "completed_first")
        self.assertEqual(self.team.wait("one")["text"], "Reply 7")

    def test_uncertain_active_command_holds_without_resubmission(self):
        def handle(port, answer):
            self.team.direct("interrupt", 7, "lost")
            port.take(answer["turn"])
            return answer
        self.assertRaises(Hold, self._live, handle)
        self.assertEqual(self.team.inspect()["phase"], "held")
        self.assertEqual(self.team.control_status("lost")["status"], "claimed")
        self.assertTrue(self.team.direct("interrupt", 7, "lost")["duplicate"])
        self.assertEqual(len(self.host.calls), 2)

    def test_false_interrupt_unsupported_site_and_tampered_steer(self):
        def handle(port, answer):
            for body in (b"", b" ", b"bad\0", b"x"*2049, b"\xff"):
                self.assertEqual(self.cli("steer", "--id", "bad", "--turn", "7", data=body)[0], 2)
            with patch.object(self.host, "activate_controlled", None):
                self.assertRaises(Hold, self.team.direct, "interrupt", 7, "old")
            self.team.direct("steer", 7, "change", b"original")
            next(self.host.store.glob("steer-*")).unlink()
            self.assertRaises(FileNotFoundError, port.take, answer["turn"])
            del answer["reply"]
            return answer | dict(interrupt=digest("change"), evidence=digest("untrue"))
        self.assertRaises(Hold, self._live, handle)
        self.assertEqual(self.team.inspect()["held_at"], "turn")

    def test_no_active_control_while_acknowledging(self):
        def check():
            self.assertRaises(Hold, self.team.direct, "interrupt", 6, "protected")
        self.host.authorize_control = lambda *_: self.fail("must not authorize")
        self.host.activate_controlled = lambda *_: self.fail("not for proof")
        self.host.during = check
        self.run_until_stop()

    def test_control_never_moves_to_the_next_native_turn(self):
        def handle(port, answer):
            turn = answer["number"]
            if turn == 7:
                self.team.direct("steer", turn, "earlier", b"update")
                self.team.submit("two", b"next", "standard")
                self.assertIsNone(self.team.inspect()["held_at"])
            else:
                self.assertEqual(turn, 8)
                self.assertRaises(Hold, self.team.direct, "interrupt", 7, "arrived-late")
                self.assertRaises(Hold, self.team.direct, "steer", 8, "earlier", b"update")
                self.assertIsNone(port.take(answer["turn"]))
            return answer
        self._live(handle)
        self.assertEqual(self.team.control_status("earlier")["status"], "expired")
        self.assertEqual(self.team.answer("two")["turn"], 8)

    def test_control_preserves_admission_fence_and_scope(self):
        def handle(port, answer):
            self.team.control("pause")
            self.assertRaises(Hold, self.team.direct, "steer", 7, "bad", b"paused")
            self.team.control("resume")
            with patch.object(self.host, "authorize_control", side_effect=Hold("offline")):
                self.assertRaises(Hold, self.team.direct, "interrupt", 7, "refused")
            self.assertRaises(Hold, self.team.control_status, "refused")
            self.team.direct("steer", 7, "first", b"input")
            self.team.direct("steer", 7, "second", b"other")
            key = port.take(answer["turn"])["key"]
            self.assertEqual(key, digest("first"))
            port.resolve(key, accepted=True)
            self.assertRaises(Hold, port.take, digest("other-turn"))
            key = port.take(answer["turn"])["key"]
            self.assertEqual(key, digest("second"))
            port.resolve(key, accepted=True)
            return answer
        self._live(handle)
        self.assertEqual(self.team.control_status("first")["status"], "delivered")
        self.assertEqual(self.team.control_status("second")["status"], "delivered")
