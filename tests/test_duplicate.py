"""A completed team, an answered question and independent, offline descendants."""
from contextlib import closing
import io
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc.cli import parse, run
from cluster_arc.records import Hold, Pending, canonical, digest, hashfile, load, put, sha
from cluster_arc_team import ask
from cluster_arc_team.duplicate import approved, duplicate, inventory, plan
from cluster_arc_team.inquiry import Inquiries, roster
from cluster_arc_team.respond import Final, respond
from cluster_arc_team.rounds import Rounds, due, session_for, ticket
from cluster_arc_team.streams import JsonLines


class Review:
    def __init__(self, db, initial=None):
        self.db = db
        self.s = db.replay() if initial is None else db.record("initialize", initial, db.release)

    def record(self, kind, **data):
        self.s = self.db.append(self.s["receipt"], kind, **data)

    def begin(self, role):
        s = self.s
        row = dict(role=role, id=ticket(s, role))
        worker = role not in ("arbiter", "lead")
        self.record("claim", **row, request=digest(row), session=session_for(s, role),
                    basis=s["dispatches"][-1]["report"] if worker else s["basis"],
                    by=s["active"]["lead"]["id"] if worker else None,
                    after=s["latest"].get(role, {}).get("id"))
        self.record("started", **row, launch=digest(row),
                    profile=s["profiles"]["worker" if worker else role])
        return row

    def ack(self, row, session=None):
        role = row["role"]
        session = session or session_for(self.s, role) or digest([self.s["run"], role])
        self.record("acknowledge", **row, evidence=digest(["proof", row]), session=session,
                    request=digest(row), basis=self.s["active"][role]["basis"])
        return row

    def settle(self, row, action):
        self.record("deliver", **row, request=digest(row), action=action, exit=0, verified=True,
                    session=self.s["sessions"][row["role"]], report=digest([row, action]),
                    evidence=digest(["delivery", row]), snapshot=self.s["snapshot"],
                    join=self.s["joined"] if action == "candidate" else None)

    def round(self, *, stop=False):
        self.settle(self.ack(self.begin("arbiter")), "dispatch")
        lead = self.ack(self.begin("lead"))
        worker = self.ack(self.begin("writer"))
        if stop:
            self.record("fault", **worker, evidence=digest("counterexample"))
            self.settle(worker, "stop")
            self.settle(lead, "stop")
        else:
            self.settle(worker, "return")
            self.record("join", **lead, reports=self.s["reports"], snapshot=self.s["snapshot"])
            self.settle(lead, "candidate")
            self.settle(self.ack(self.begin("arbiter")), "approve")


class Reply:
    def check(self, item, member):
        return None

    def prepare(self, item, member, token, body):
        return canonical([token, body.decode()])

    def deliver(self, item, member, prompt):
        return Final(item["request"], item["attempt"], item["role"], member["session"],
                     member["profile"], sha(prompt), digest(["reply", item["attempt"]]),
                     b"A prior answer", {"complete": True}, "final", True, 0)


class Site:
    def __init__(self):
        self.activated = []

    def inspect_source(self, src, selected):
        marks = {}
        for role in selected:
            last = src.history["last"].get(role)
            raw = src.channel.get(src.history["items"][last]["output"]) if last else b"history"
            marks[role] = dict(session=src.state["sessions"][role], offset=len(raw),
                               prefix=sha(raw), database=digest(role),
                               last_answer=sha(raw) if last else None)
        return marks, b'{"visible":"previous"}' + b"\n"

    def validate(self, src, root, spec):
        if root.exists():
            raise AssertionError("Premature creation")

    def install(self, src, root, spec, context):
        (root / "kit").mkdir()
        put(root / "kit/release.json", dict(kit={}, context=context))
        (root / "run/objects").mkdir(parents=True)

    def preflight(self, root, spec, state, release):
        return digest([root.name, state["receipt"]])

    def activate(self, root, launch):
        if load(root / "run/launch.once") != launch:
            raise AssertionError("Start without a claim")
        self.activated.append(launch)


class Duplication(unittest.TestCase):
    def setUp(self):
        base = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(base).resolve()
        self.source = root = self.base / "original"
        for name in ("kit", "work", "inputs", "run/rounds", "inquiry/kit"):
            (root / name).mkdir(parents=True)
        put(root / "kit/arc", b"fixture")
        put(root / "kit/release.json", dict(kit=inventory(root / "kit")))
        (root / "arc").symlink_to("kit/arc")
        put(root / "work/result", b"baseline")
        put(root / "inputs/goal.md", b"previous objective")
        put(root / "inputs/files.json", inventory(root / "inputs"))
        put(root / "run/rounds/stop", b"prior counterexample")
        self.release = hashfile(root / "kit/release.json")
        profiles = {r: dict(model=r, effort=None) for r in ("arbiter", "lead", "worker")}
        with closing(Rounds(root / "run/rounds.sqlite", self.release, create=True)) as db:
            r = Review(db, dict(run=digest("previous"), context=hashfile(root / "inputs/files.json"),
                                snapshot=digest(inventory(root / "work")), window=100, profiles=profiles))
            r.round(stop=True)
            r.round()
            self.s = r.s
        channel = root / "inquiry"
        put(channel / "kit/manifest.json", dict(kit={}))
        release = hashfile(channel / "kit/manifest.json")
        plan = dict(team=r.s["run"], approval=r.s["receipt"], members=roster(r.s), window=100)
        with closing(Inquiries.create(channel / "state", release, plan)) as db:
            self.initial = db.verify()["receipt"]
            packet = ask.packet(db.verify(), "first", "arbiter", b"An assessment")[1]
            state, _ = ask.accept(db, packet, lambda *args: None)
            self.history = respond(db, state, Reply())
        put(channel / "seal.json", dict(release=release, initial=self.initial))
        self.site = Site()
        self.dest = self.base / "copy"

    def make(self, selection=("arbiter",), **kw):
        return duplicate(self.source, "copy", selection, b"new objective", self.site, **kw)

    def child(self):
        digest = hashfile(self.dest / "kit/release.json")
        db = Rounds(self.dest / "run/rounds.sqlite", digest)
        return Review(self.enterContext(closing(db)))

    def test_clean_round_lineage_and_independent_success(self):
        data = self.make(approval=self.s["receipt"], inquiry=self.history["receipt"])
        spec = load(self.dest / "lineage.json")
        self.assertEqual(data["plan"], digest(spec))
        self.assertEqual(spec["carry"]["arbiter"]["answer"], sha(b"A prior answer"))
        self.assertEqual(data["initial"], load(self.dest / "run/submitted.json")["initial"])
        self.assertEqual(len(self.site.activated), 1)
        child = self.child()
        self.assertEqual((1, 0, "arbiter"), (child.s["seq"], child.s["round"], due(child.s)))
        for key in ("active", "sessions", "turns", "approval", "joined", "reports", "notes",
                    "stops", "fault", "stalls", "capacity", "dispatches", "paused"):
            self.assertFalse(child.s[key], key)
        child.round(stop=True)
        child.round()
        self.assertEqual(child.s["phase"], "succeeded")
        self.assertEqual(child.s, child.db.replay())
        self.assertNotEqual(child.s["receipt"], self.s["receipt"])
        for role, previous in self.s["sessions"].items():
            self.assertEqual(child.s["sessions"][role] == previous, role == "arbiter")
        with approved(self.source) as src:
            self.assertEqual((src.state, src.history), (self.s, self.history))

    def test_no_mutable_aliasing_or_prior_goal_overwrite(self):
        self.make()
        archive = self.dest / "inputs/ancestry/original"
        new = self.dest / "work/result"
        self.assertFalse(new.samefile(self.source / "work/result"))
        new.write_bytes(b"updated")
        self.assertEqual((self.source / "work/result").read_bytes(), b"baseline")
        self.assertEqual((archive / "work/result").read_bytes(), b"baseline")
        self.assertEqual((archive / "goal.md").read_bytes(), b"previous objective")
        self.assertEqual((archive / "rounds/stop").read_bytes(), b"prior counterexample")
        self.assertEqual((self.dest / "inputs/goal.md").read_bytes(), b"new objective")
        self.assertFalse((self.dest / "inquiry/state").exists())

    def test_multiple_roles_and_deterministic_plan(self):
        with approved(self.source) as src:
            a = ["writer", "lead"]
            marks, visible = self.site.inspect_source(src, a)
            params = src, "copy", a, b"new objective", marks, visible
            expected = digest(plan(*params))
            self.assertNotEqual(expected, digest(plan(src, "other", *params[2:])))
            self.assertNotEqual(expected, digest(plan(src, "copy", a, b"new", marks, visible)))
        self.assertEqual(self.make(a[::-1])["plan"], expected)
        child = self.child()
        child.round()
        for role, previous in self.s["sessions"].items():
            self.assertEqual(child.s["sessions"][role] == previous, role in a)

    def test_wrong_or_recycled_session_blocked(self):
        self.make()
        child = self.child()
        turn = child.begin("arbiter")
        self.assertRaises(Hold, child.ack, turn, digest("replacement"))
        child.settle(child.ack(turn), "dispatch")
        lead = child.begin("lead")
        for previous in self.s["sessions"].values():
            self.assertRaises(Hold, child.ack, lead, previous)
        child.ack(lead)

    def test_empty_selection_reserves_no_prior_member(self):
        self.make([])
        child = self.child()
        child.round()
        self.assertTrue(set(child.s["sessions"].values()).isdisjoint(self.s["sessions"].values()))

    def test_interrupted_first_turn_keeps_exact_identity_and_pause(self):
        self.make()
        child = self.child()
        turn = child.begin("arbiter")
        binding = self.s["sessions"]["arbiter"]
        data = dict(**turn, evidence=digest("limit"), detected=90, started=50, reset=170)
        for other in (None, digest("different")):
            self.assertRaises(Hold, child.record, "capacity", session=other, **data)
        child.record("capacity", session=binding, **data)
        self.assertEqual(child.s["capacity"]["until"], 170)
        self.assertIsNone(due(child.s))
        child.record("pause")
        self.assertRaises(Hold, child.record, "release", id=turn["id"], now=171)
        child.record("resume")
        self.assertRaises(Hold, child.record, "release", id=turn["id"], now=169)
        child.record("release", id=turn["id"], now=170)
        self.assertEqual(session_for(child.s, "arbiter"), binding)
        child.round()
        self.assertEqual(child.s["phase"], "succeeded")
        self.assertEqual(child.s["turns"]["arbiter"], 3)

    def test_shared_inquiry_endpoint_preserves_role_and_readback(self):
        sock = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
        target = self.base / "team"
        (target / "inquiry/kit").mkdir(parents=True)
        sock.bind(str(target / "ask.sock"))
        put(target / "inquiry/kit/manifest.json", dict(kit={}, endpoint="shared"))
        release = hashfile(target / "inquiry/kit/manifest.json")
        plan = dict(team=self.s["run"], approval=self.s["receipt"], members=roster(self.s), window=100)
        db = self.enterContext(closing(Inquiries.create(target / "inquiry/state", release, plan)))

        def send(endpoint, payload):
            self.assertEqual(endpoint, target / "ask.sock")
            self.assertRaises(Hold, ask.accept, db, payload, lambda *a: None, role="lead")
            state, new = ask.accept(db, payload, lambda *a: None, role="writer")
            self.assertTrue(new)
            respond(db, state, Reply())
            return b"accepted"

        with patch.object(ask, "_send", side_effect=send) as transmit:
            for args in (["writer", "--id", "query"], ["--wait", "query"], ["--read", "query"]):
                options = parse(["ask", str(target), *args])
                result, status = ask.run(options, io.BytesIO(b"Example"), io.StringIO())
                self.assertEqual((result["role"], status), ("writer", 0))
            self.assertEqual(transmit.call_count, 1)

    def test_source_pins_names_and_selection(self):
        for bad in (["unknown"], ["lead", "lead"], ["../lead"]):
            self.assertRaises(Hold, self.make, bad)
        self.assertRaises(Hold, self.make, approval=digest("wrong"))
        self.assertRaises(Hold, self.make, inquiry=self.initial)
        for name in ("../copy", "not a name", "original"):
            self.assertRaises(Hold, duplicate, self.source, name, [], b"goal", self.site)
        for goal in (b"", b"\xff", b"x\0y"):
            self.assertRaises(Hold, duplicate, self.source, "copy", [], goal, self.site)
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.site.activated)

    def test_marker_missing_latest_answer(self):
        get = self.site.inspect_source

        def changed(src, roles):
            marks, visible = get(src, roles)
            marks["arbiter"].pop("last_answer")
            return marks, visible

        self.site.inspect_source = changed
        self.assertRaises(Hold, self.make)
        self.assertFalse(self.dest.exists())

    def test_source_writer_prevents_copy(self):
        with approved(self.source) as src:
            db = src.channel
        with closing(Inquiries(db.folder, db.release)) as channel:
            for lock in ("submit", "owner"):
                with channel.lock(lock, role="lead"):
                    self.assertRaises(Pending, self.make)
            raw = ask.packet(channel.verify(), "open", "writer", b"pending")[1]
            ask.accept(channel, raw, lambda *args: None)
            self.assertRaises(Hold, self.make)
        self.assertFalse(self.dest.exists())

    def test_changed_or_linked_evidence(self):
        link = self.source / "work/alias"
        link.symlink_to("result")
        self.assertRaises(Hold, self.make)
        link.unlink()
        put(self.source / "inputs/unpinned", b"added")
        self.assertRaises(Hold, self.make)
        self.assertFalse(self.dest.exists())

    def test_repeat_or_ambiguous_activation(self):
        def uncertain(root, launch):
            self.site.activated.append(launch)
            raise OSError

        self.site.activate = uncertain
        self.assertRaises(OSError, self.make)
        self.assertTrue((self.dest / "run/launch.once").exists())
        self.assertFalse((self.dest / "run/submitted.json").exists())
        self.assertRaises(Hold, self.make)
        self.assertEqual(len(self.site.activated), 1)

    def test_unstable_source_does_not_activate(self):
        install = self.site.install

        def changing(src, root, spec, context):
            install(src, root, spec, context)
            put(self.source / "run/rounds/other", b"unexpected")

        self.site.install = changing
        self.assertRaises(Hold, self.make)
        self.assertFalse((self.dest / "run/launch.once").exists())
        self.assertFalse(self.site.activated)

    def test_host_preflight_cannot_mutate_the_plan(self):
        def change(root, spec, state, release):
            put(root / "lineage.json", {"unexpected": True}, change=True)
            return digest("preflight")

        self.site.preflight = change
        self.assertRaises(Hold, self.make)
        self.assertFalse(self.site.activated)

    def test_cli_selects_the_installed_adapter(self):
        module = self.base / "adapter.py"
        put(module, ("from " + __name__ + " import Site\n"
                     "_site = Site()\ninspect_source = _site.inspect_source\n"
                     "validate = _site.validate\ninstall = _site.install\n"
                     "preflight = _site.preflight\nactivate = _site.activate\n").encode())
        put(self.base / "goal", b"new objective")
        options = parse(["duplicate", str(self.source), "--name", "copy", "--carry", "writer",
                         "--carry", "arbiter", "--goal", str(self.base / "goal"),
                         "--site", str(module)])
        with patch("sys.dont_write_bytecode", False):
            result = run(options)
        self.assertFalse((module.parent / "__pycache__").exists())
        self.assertEqual(result["carried"], ["arbiter", "writer"])
        self.assertTrue(result["submitted"])
        self.assertRaises(Hold, run, options)

    def test_recovery_requires_exact_worker_hold_and_respects_pause(self):
        data = self.make()
        child = self.child()
        module = self.base / "handler.py"
        put(module, b"def recover(root, head, release, role, *, check):\n    return (role, check)\n")

        def invoke(head=None, release=None):
            return run(parse(["recover", str(self.dest), "--head", head or child.s["receipt"],
                              "--site", str(module), "--check", "--release", release or data["release"]]))

        self.assertRaises(Hold, invoke)
        child.settle(child.ack(child.begin("arbiter")), "dispatch")
        lead = child.ack(child.begin("lead"))
        worker = child.begin("writer")
        child.record("stall", **worker, evidence=digest("failure"))
        self.assertRaises(Hold, invoke)
        child.settle(lead, "yield")
        self.assertRaises(Hold, invoke, data["initial"])
        self.assertRaises(Hold, invoke, release=digest("different"))
        self.assertEqual(("writer", True), invoke())
        self.assertEqual(child.s, child.db.replay())
        child.record("pause")
        self.assertRaises(Hold, invoke)
        options = parse(["recover", str(self.dest), "--head", child.s["receipt"], "--keep-paused",
                         "--site", str(module), "--check", "--release", data["release"]])
        self.assertRaisesRegex(Hold, "pause-preserving", run, options)
        paused = self.base / "paused.py"
        put(paused, b"def recover_paused(root, head, release, role, *, check): return role\n")
        options.site = paused
        self.assertEqual(run(options), "writer")
        self.assertTrue(child.db.replay()["paused"])
        child.record("resume")
        options.head = child.s["receipt"]
        self.assertRaises(Hold, run, options)
        self.assertEqual(1, len(self.site.activated))

    def test_recovery_rejects_a_controller_stall(self):
        data = self.make()
        child = self.child()
        child.settle(child.ack(child.begin("arbiter")), "dispatch")
        lead = child.begin("lead")
        child.record("stall", **lead, evidence=digest("failure"))
        module = self.base / "handler.py"
        put(module, b"def recover(*args, **kwargs): return True\n")
        options = parse(["recover", str(self.dest), "--head", child.s["receipt"],
                         "--site", str(module), "--release", data["release"]])
        self.assertRaises(Hold, run, options)
        self.assertEqual(child.s, child.db.replay())

    def test_viewer_excludes_the_approved_prefix(self):
        class Lines(list):
            add = list.append

        path = self.base / "records"
        prefix = b'{"before":1}\n'
        tail = b'{"after":1}\n'
        path.write_bytes(prefix + tail[:-1])
        stream = JsonLines(Lines, start=(len(prefix), sha(prefix)))
        self.assertEqual(stream.read(path), [])
        with path.open("ab") as f:
            f.write(b"\n")
        self.assertEqual(stream.read(path), [{"after": 1}])
        path.write_bytes(tail)
        self.assertRaises(ValueError, stream.read, path)
        path.write_bytes(b'{"before":2}\n' + tail)
        self.assertRaises(ValueError, stream.read, path)
        self.assertRaises(ValueError, JsonLines(Lines, start=(2, sha(b'{"'))).read, path)
