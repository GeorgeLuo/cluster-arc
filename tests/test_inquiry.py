"""Offline protocol tests. No installed endpoint or external program is needed."""
from contextlib import closing
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc.cli import parse
from cluster_arc.journal import Ledger
from cluster_arc.records import Hold, Pending, canonical, digest, put, sha
from cluster_arc_team import ask
from cluster_arc_team.inquiry import (Inquiries, InquiryRules, LIMIT, admission, attempt, question,
                                      roster)
from cluster_arc_team.respond import Blocked, Capacity, Final, respond


def team():
    members = {role: dict(session=digest([role]), last=digest(["prior", role]),
                          profile=dict(model="standard", effort=None))
               for role in ("author", "reader", "helper")}
    return dict(team=digest("team"), approval=digest("sealed"),
                members=members, window=100)


class Synthetic:
    def __init__(self):
        self.calls = []
        self.rewrite = lambda r: r
        self.checks = []

    def check(self, item, member):
        return self.checks.pop(0) if self.checks else None

    def prepare(self, item, member, token, body):
        return canonical([item["request"], token, body.decode()])

    def deliver(self, item, member, prompt):
        self.calls.append((item["role"], member, prompt))
        return self.rewrite(Final(request=item["request"], attempt=item["attempt"],
                                  role=item["role"], profile=member["profile"],
                                  session=member["session"], prompt=sha(prompt),
                                  message=digest(["message", item["attempt"]]),
                                  body=b"Visible reply.\n\nSecond line.",
                                  proof={"settled": True}, phase="final", verified=True, exit=0))


class Channel(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.base = self.root / "inquiry"
        (self.base / "kit").mkdir(parents=True)
        (self.base / "sockets").mkdir()
        put(self.base / "kit/manifest.json", b"fixture")
        self.release = sha(b"fixture")
        self.db = Inquiries.create(self.base / "state", self.release, team())
        self.addCleanup(self.db.close)
        self.adapter = Synthetic()

    def cli(self, *args, raw=b""):
        out, err = io.StringIO(), io.StringIO()
        code = ask.command(parse(["ask", str(self.root), *args]), stdin=io.BytesIO(raw),
                           stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def frame(self, key="q1", role="reader", raw=b"Any observations?\n"):
        return ask.packet(self.db.replay(), key, role, raw)[1]

    def accept(self, raw=None):
        return ask.accept(self.db, self.frame() if raw is None else raw, lambda *args: None)[0]

    def finish(self, state=None):
        return respond(self.db, self.accept() if state is None else state, self.adapter)

    def test_roster_extraction_requires_closed_verified_source(self):
        members = team()["members"]
        source = dict(phase="succeeded", approval=True, paused=True, stalls={}, active={},
                      capacity=None, sessions={k: v["session"] for k, v in members.items()},
                      latest={k: dict(v, id=v["last"], verified=True, status="delivered", role=k)
                              for k, v in members.items()})
        self.assertEqual(roster(source), members)
        for k, v in (("phase", "running"), ("approval", None), ("paused", False),
                     ("stalls", [1]), ("active", [1]), ("capacity", 1)):
            with self.assertRaises(Hold):
                roster(source | {k: v})
        source["latest"]["helper"]["verified"] = False
        with self.assertRaises(Hold):
            roster(source)

    def test_bad_manifest_and_ambiguous_bindings(self):
        plan = team()
        plan["members"]["helper"] = plan["members"]["reader"]
        for malformed in (plan, team() | {"allowed": ["missing"]}, team() | {"limit": True}):
            with self.assertRaises(Hold):
                Inquiries.create(self.root / "other", self.release, malformed)
        with closing(Inquiries(self.db.folder, sha(b"other"), readonly=True)) as other:
            with self.assertRaises(Hold):
                other.verify()

    def test_cli_errors_never_connect(self):
        self.assertEqual(json.loads(self.cli("--members")[1])["members"],
                         ["author", "helper", "reader"])
        with patch.object(ask, "_send", side_effect=AssertionError):
            for args in (("ghost", "--id", "a"), ("ghost",), ("author", "--id", ""),
                         ("reader", "--id", "../bad"), ("--read", "bad"),
                         ("--wait", "a", "--no-wait"), ("--verify", "reader")):
                code, out, err = self.cli(*args, raw=b"undisclosed text")
                self.assertEqual((code, out), (2, ""))
                self.assertNotIn("undisclosed", err)
            for bad in (b"", b" ", b"\0", b"\xff", b"a" * (LIMIT + 1)):
                self.assertEqual(self.cli("reader", "--id", "a", raw=bad)[0], 2)
        self.assertEqual(self.db.verify()["seq"], 1)

    def test_upgrade_preserves_answer_and_removes_old_channel_policy(self):
        folder = self.root / "copy"
        (folder / "objects").mkdir(parents=True)
        legacy = team() | {"allowed": ["reader"], "limit": 1}
        with closing(Ledger(folder / "inquiries.sqlite", InquiryRules())) as setup:
            setup.record("initialize", legacy, self.release)
        Inquiries.locks(folder, team()["members"])
        updated = digest("successor")
        with closing(Inquiries(folder, self.release)) as old:
            state, fresh = ask.accept(old, self.frame(), lambda *_: None)
            self.assertTrue(fresh)
            binding = dict(source=self.release, target=updated)
            with self.assertRaises(Hold):
                old.record("upgrade", binding, self.release, expected=state["receipt"])
            state = respond(old, state, self.adapter)
            self.assertTrue(state["legacy"])
            original = ask.result_for(old, "q1", read=True)
            prefix = list(old.events())
            with self.assertRaises(Hold):
                old.record("upgrade", binding | {"source": updated}, self.release,
                           expected=state["receipt"])
            old.record("upgrade", binding, self.release, expected=state["receipt"])
            with self.assertRaises(Hold):
                old.verify()
        with closing(Inquiries(folder, updated)) as db:
            state = db.verify()
            self.assertFalse(state["legacy"])
            self.assertNotIn("limit", state)
            self.assertNotIn("allowed", state)
            for key, role in (("q2", "reader"), ("q3", "helper"), ("q4", "reader")):
                frame = ask.packet(state, key, role, b"Continue")[1]
                accepted, fresh = ask.accept(db, frame, lambda *_: None)
                self.assertTrue(fresh)
                state = respond(db, accepted, self.adapter)
                self.assertEqual(state["last"][role], key)
            self.assertEqual(list(db.events())[:len(prefix)], prefix)
            self.assertEqual(ask.result_for(db, "q1", wait=True), original)
            self.assertEqual(ask.packet(state, "q1", "reader", b"Any observations?\n")[1], None)
            self.assertEqual(len(self.adapter.calls), 4)

    def test_parallel_admission_same_key_has_only_one_winner(self):
        raw = self.frame(role="helper")
        def concurrent(*_):
            self.accept()
        with self.assertRaises(Hold):
            ask.accept(self.db, raw, concurrent)
        state = self.db.verify()
        self.assertEqual(state["active"], {"reader": "q1"})
        self.assertEqual(len(self.finish(state)["responses"]), 1)

    def test_unrelated_settlement_does_not_lose_final(self):
        reader = self.accept()
        helper = self.accept(self.frame(key="q2", role="helper"))
        def deliver(result):
            respond(self.db, helper, Synthetic(), key="q2")
            return result
        self.adapter.rewrite = deliver
        final = self.finish(reader)
        self.assertEqual(final["last"], {"reader": "q1", "helper": "q2"})
        self.assertEqual(self.db.verify(), final)

    def test_stale_or_damaged_packet(self):
        raw = self.frame()
        for bad in (raw[:-1], raw + b"x", raw.replace(b"reader", b"helper"), b"",
                    raw.replace(b'"version":2', b'"version":true'), raw.replace(b"{", b'{ "v":0,', 1)):
            with self.assertRaises(Hold):
                self.accept(bad)
        def refuse(*args):
            raise Hold("changed")
        with self.assertRaises(Hold):
            ask.accept(self.db, raw, refuse)
        self.assertFalse(self.db.verify()["items"])
        other = self.frame(key="second")
        self.finish()
        with self.assertRaises(Hold):
            self.accept(other)

    def test_replay_and_role_selection(self):
        original = self.frame()
        self.finish()
        state, new = ask.accept(self.db, original, lambda *args: self.fail())
        self.assertFalse(new)
        self.assertEqual(state["seq"], 4)
        with patch.object(ask, "_send", side_effect=AssertionError):
            self.assertEqual(self.cli("reader", "--id", "q1", raw=b"Any observations?\n")[0], 0)
            self.assertEqual(self.cli("helper", "--id", "q1", raw=b"Any observations?\n")[0], 2)
            self.assertEqual(self.cli("reader", "--id", "q1", raw=b"Any observations?")[0], 2)
        before = self.cli("--wait", "q1", "--json")
        self.finish(self.accept(self.frame(key="second", role="helper")))
        self.assertEqual([c[:2] for c in self.adapter.calls],
                         [(k, team()["members"][k]) for k in ("reader", "helper")])
        self.assertEqual(before, self.cli("--read", "q1", "--json"))
        for index, role in enumerate(["author", "helper", "reader", "reader", "author"]):
            self.finish(self.accept(self.frame(key="again-" + str(index), role=role)))
        self.assertEqual(json.loads(self.cli("--verify")[1])["answers"], 7)
        self.assertEqual(before, self.cli("--read", "q1", "--json"))

    def test_generated_keys_published_before_send_and_recoverable(self):
        def sender(path, raw):
            header = json.loads(raw.partition(b"\n")[0])
            self.assertEqual(json.loads(err.getvalue())["key"], header["key"])
            self.assertEqual(path.name, "author.sock")
            self.finish(self.accept(raw))
            raise ConnectionResetError
        keys = []
        with patch.object(ask, "_send", side_effect=sender):
            for _ in range(3):
                out, err = io.StringIO(), io.StringIO()
                code = ask.command(parse(["ask", str(self.root), "author", "--json"]),
                                   stdin=io.BytesIO(b"same text"), stdout=out, stderr=err)
                self.assertEqual(code, 0)
                result = json.loads(out.getvalue())
                keys.append(result["key"])
                self.assertEqual(result, json.loads(self.cli("--wait", keys[-1], "--json")[1]))
        self.assertEqual(len(set(keys)), 3)
        history = json.loads(self.cli("--history")[1])["requests"]
        self.assertEqual([item["key"] for item in history], keys)
        self.assertTrue(all(set(v) == {"key", "role", "status"} for v in history))
        self.assertEqual(len(self.adapter.calls), 3)

    def test_member_concurrency(self):
        first = self.accept()
        other = self.frame("q2", "author")
        with self.db.lock(role="reader"), self.db.lock(role="author"):
            second = self.accept(other)
            self.assertEqual(second["active"], {"reader": "q1", "author": "q2"})
            with self.assertRaises(Pending):
                self.frame("q3", "author")
            self.finish(first)
            respond(self.db, second, self.adapter, key="q2")
        self.assertEqual(self.db.verify()["last"], {"reader":"q1", "author":"q2"})
        self.assertEqual(len(self.adapter.calls), 2)

    def test_endpoint_cannot_retarget(self):
        with self.assertRaises(Hold):
            ask.accept(self.db, self.frame(), lambda *_: self.fail(), role="helper")
        self.assertEqual(self.db.verify()["seq"], 1)

    def test_held_role_does_not_block_another(self):
        self.adapter.checks = [Blocked("identity", {"conflict": True})]
        self.finish()
        respond(self.db, self.accept(self.frame("q2", "author")), self.adapter, key="q2")
        self.assertEqual(self.db.verify()["active"], {"reader": "q1"})
        self.assertEqual(self.cli("--read", "q2")[0], 0)

    def test_framing_busy_and_orphan(self):
        with self.db.lock(role="reader"), closing(Inquiries(self.db.folder, self.release)) as other:
            with self.assertRaises(Pending):
                with other.lock(role="reader"):
                    self.fail()
            state = self.accept()
            self.assertEqual(self.cli("--read", "q1")[0], 3)
            self.assertEqual(json.loads(self.cli("--status", "q1")[1])["status"], "accepted")
            with self.assertRaises(Pending):
                admission(state, "q2", "reader", sha(b"other"))
            with self.assertRaises(Hold):
                self.db.append(state, "claim", key="q1", request=digest("other"),
                               attempt=attempt(state), prompt=sha(b"x"))
            self.db.append(state, "claim", key="q1", request=state["items"]["q1"]["request"],
                           attempt=attempt(state), prompt=self.db.save(b"fixed"))
            with self.assertRaises(Hold):
                self.db.append(state, "accept", **{})
        code, out, _ = self.cli("--wait", "q1")
        self.assertEqual((code, json.loads(out)["status"]), (2, "uncertain"))
        with self.assertRaises(Hold):
            self.finish(self.db.replay())

    def test_lost_connection_before_ack(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with a, b:
            a.send(self.frame())
            a.close()
            self.assertTrue(ask.serve_one(b, self.db, lambda *_: None,
                                          lambda db, state, key: self.finish(state)))
        code, out, err = self.cli("--wait", "q1")
        self.assertEqual((code, out), (0, "Visible reply.\n\nSecond line.\n"))
        self.assertNotIn("Visible", err)
        self.assertNotIn("Any observations", out + err)
        self.assertEqual(len(self.adapter.calls), 1)

    def test_truncated_socket_frame(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with a, b:
            a.send(b"x" * (ask.WIRE + 1))
            with self.assertRaises(Hold):
                ask.serve_one(b, self.db, lambda *_: None, lambda *_: self.fail())
            self.assertEqual(a.recv(40), b"held")
        self.assertEqual(self.db.verify()["seq"], 1)

    def test_cli_and_owner_end_to_end(self):
        path = self.base / "sockets/helper.sock"
        args = [sys.executable, "-BS", "-W", "error", "-m", "cluster_arc", "ask", str(self.root)]
        checkout = Path(__file__).resolve().parents[1]
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(1)
            listener.settimeout(10)
            with tempfile.TemporaryFile() as source:
                source.write(b"an offline message\n")
                source.seek(0)
                with subprocess.Popen(args + ["helper", "--id", "topic-1"], stdin=source,
                                      cwd=checkout, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
                    with listener.accept()[0] as conn:
                        ask.serve_one(conn, self.db, lambda *_: None,
                                      lambda db, state, key: respond(db, state, self.adapter, key=key))
                    out, err = p.communicate(timeout=10)
                    self.assertEqual(p.returncode, 0, err)
        path.unlink()
        replay = subprocess.run(args + ["--wait", "topic-1", "--json"], cwd=checkout,
                                stdin=subprocess.DEVNULL, capture_output=True, check=True)
        self.assertEqual(json.loads(replay.stdout)["reply"] + "\n", out.decode())
        self.assertEqual(len(self.adapter.calls), 1)
        self.assertNotIn(b"offline message", err + out + replay.stdout)

    def test_stale_meter_cannot_trigger_retry(self):
        self.adapter.rewrite = lambda _: Capacity({"before": True}, 100, unsubmitted=True)
        result = respond(self.db, self.accept(), self.adapter, clock=lambda: 1000, sleep=self.fail)
        self.assertEqual(result["items"]["q1"]["status"], "held")
        self.assertEqual(len(self.adapter.calls), 1)

    def test_corrupted_prompt_or_proof_blocks_reread(self):
        state = self.finish()
        for key in ("prompt", "evidence"):
            path = self.db.folder / "objects" / state["items"]["q1"][key]
            before = path.read_bytes()
            path.chmod(0o600)
            path.write_bytes(b"replacement")
            self.assertEqual(self.cli("--read", "q1")[0], 2)
            path.write_bytes(before)
            self.assertEqual(self.cli("--read", "q1")[0], 0)

    def test_ack_lost_or_unsubstantiated(self):
        def lose(path, payload):
            self.finish(self.accept(payload))
            raise ConnectionResetError()
        with patch.object(ask, "_send", side_effect=lose):
            code, out, _ = self.cli("reader", "--id", "first", "--no-wait", raw=b"one")
            self.assertEqual((code, json.loads(out)["status"]), (0, "answered"))
        with patch.object(ask, "_send", return_value=b"accepted"):
            self.assertEqual(self.cli("helper", "--id", "second", raw=b"one")[0], 2)
        self.assertEqual(len(self.adapter.calls), 1)

    def test_forged_or_partial_final(self):
        for field, value in (("request", digest(0)), ("role", "helper"), ("session", digest(0)),
                             ("attempt", digest(0)), ("prompt", digest(0)), ("phase", "progress"),
                             ("exit", False), ("exit", 1), ("profile", {"model": "other"}),
                             ("verified", 1), ("message", ""), ("proof", {}), ("body", b""),
                             ("body", b"\x1b[0mcontrol"), ("body", b"token=private"),
                             ("body", b"<analysis>hidden"), ("body", b"\xff")):
            with self.subTest(field=field):
                folder = self.root / str(len(self.adapter.calls))
                with closing(Inquiries.create(folder, self.release, team())) as db:
                    self.adapter.rewrite = lambda r: replace(r, **{field: value})
                    state, _ = ask.accept(db, ask.packet(db.replay(), "q", "reader", b"cold")[1],
                                          lambda *args: None)
                    state = respond(db, state, self.adapter)
                    self.assertEqual(state["items"]["q"]["status"], "held")
                    self.assertNotIn("reply", ask.result_for(db, "q", read=True)[0])

    def test_repeated_response_identity(self):
        self.adapter.rewrite = lambda r: replace(r, message=digest("replay"))
        self.finish()
        self.finish(self.accept(self.frame(key="q2")))
        self.assertEqual(self.cli("--read", "q2")[0], 2)
        self.assertEqual(len(self.db.verify()["responses"]), 1)

    def test_ambiguous_transport(self):
        self.adapter.deliver = lambda *_: (_ for _ in ()).throw(OSError("private failure"))
        self.finish()
        code, out, err = self.cli("--wait", "q1")
        self.assertEqual((code, json.loads(out)["reason"]), (2, "ambiguous"))
        self.assertNotIn("private", out + err)
        self.assertIsNone(self.frame())
        with self.assertRaises(Pending):
            self.frame(key="second")

    def test_capacity_window_and_proved_non_submission(self):
        instant = [1000]
        sleeps = []
        def sleep(n):
            sleeps.append(n)
            self.assertEqual(self.db.verify()["items"]["q1"]["until"], instant[0] + n)
            instant[0] += n
        self.adapter.checks = [Capacity({"meter": "empty"}, 1000, 950, 1020, True),
                               Capacity({"meter": "empty"}, 1050, reset=1300, unsubmitted=True)]
        self.adapter.rewrite = lambda result: (Capacity({"before": True}, 1300, unsubmitted=True)
                                              if len(self.adapter.calls) == 1 else result)
        state = respond(self.db, self.accept(), self.adapter, clock=lambda: instant[0], sleep=sleep)
        self.assertEqual(sleeps, [50, 250, 100])
        self.assertEqual(state["items"]["q1"]["number"], 2)
        self.assertEqual(self.db.verify()["responses"], state["responses"])
        self.assertNotEqual(self.adapter.calls[0][-1], self.adapter.calls[1][-1])

    def test_unproven_denial_never_retries(self):
        self.adapter.rewrite = lambda _: Capacity({"indeterminate": True}, 900)
        result = respond(self.db, self.accept(), self.adapter, clock=lambda: 1000, sleep=self.fail)
        self.assertEqual(result["items"]["q1"]["status"], "held")
        self.assertEqual(len(self.adapter.calls), 1)

    def test_blocked_preflight(self):
        self.adapter.checks = [Blocked("source", {"changed": True})]
        self.finish()
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual(json.loads(self.cli("--status", "q1")[1])["reason"], "source")

    def test_damaged_bytes_cannot_surface(self):
        self.finish()
        target = self.db.folder / "objects" / self.db.replay()["items"]["q1"]["output"]
        os.chmod(target, 0o600)
        target.write_bytes(b"swapped")
        self.assertEqual(self.cli("--read", "q1")[0], 2)
        self.assertEqual(self.cli("--verify")[0], 2)

    def test_hostile_link_and_endpoint(self):
        sock = self.base / "sockets/reader.sock"
        sock.symlink_to(self.db.path)
        with self.assertRaises(Hold):
            ask._send(sock, b"")
        self.assertEqual(self.cli("reader", "--id", "q1", raw=b"hello")[0], 2)
        self.assertFalse(self.db.verify()["items"])
