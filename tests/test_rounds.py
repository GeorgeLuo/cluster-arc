"""Synthetic handoffs only. The clock and launch evidence are supplied as data."""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from cluster_arc import cli
from cluster_arc.records import Hold, canonical, digest
from cluster_arc_team.retry import preview
from cluster_arc_team.rounds import Rounds, due, reset_at, ticket


class ReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "run/rounds.sqlite"
        self.path.parent.mkdir()
        self.release = digest("release")
        self.log = self.enterContext(closing(Rounds(self.path, self.release, create=True)))
        self.profiles = {k: dict(model=k, effort=None) for k in ("arbiter", "lead", "worker")}
        self.s = self.log.record("initialize", dict(run=digest("trial"), profiles=self.profiles,
                                 context=digest("history"), snapshot=digest("initial"), window=300),
                                 self.release)

    def event(self, kind, **data):
        self.s = self.log.append(self.s["receipt"], kind, **data)
        return self.s

    def replay(self):
        with closing(Rounds(self.path, self.release, readonly=True)) as other:
            self.assertEqual(self.s, other.replay())

    def claim(self, role, **overrides):
        s = self.s
        child = role not in ("arbiter", "lead")
        args = dict(id=ticket(s, role), role=role, session=s["sessions"].get(role),
                    request=digest([s["seq"], role]),
                    basis=s["dispatches"][-1]["report"] if child else s["basis"],
                    by=s["active"]["lead"]["id"] if child else None,
                    after=s["latest"].get(role, {}).get("id"))
        self.event("claim", **(args | overrides))
        return dict(id=args["id"], role=role)

    def start(self, role):
        who = self.claim(role)
        self.event("started", **who, launch=digest(who),
                   profile=self.profiles.get(role, self.profiles["worker"]))
        return who

    def accept(self, who, **overrides):
        turn = self.s["active"][who["role"]]
        args = dict(**who, request=turn["request"], basis=turn["basis"],
                    session=digest(["session", who["role"]]), evidence=digest("received"))
        self.event("acknowledge", **(args | overrides))
        return who

    def turn(self, role):
        return self.accept(self.start(role))

    def done(self, who, action, **overrides):
        turn = self.s["active"][who["role"]]
        args = dict(**who, action=action, verified=True, exit=0, request=turn["request"],
                    session=turn["session"], evidence=digest("verified"),
                    report=digest([action, self.s["seq"]]), snapshot=self.s["snapshot"],
                    join=self.s["joined"] if action == "candidate" else None)
        self.event("deliver", **(args | overrides))

    def work(self):
        self.done(self.turn("arbiter"), "dispatch")
        return self.turn("lead")

    def join(self, who, snapshot):
        self.event("join", **who, reports=self.s["reports"], snapshot=snapshot)

    def test_stop_rectify_followup_and_independent_acceptance(self):
        lead = self.work()
        worker = self.turn("writer")
        self.event("fault", **worker, evidence=digest("counterexample"))
        self.assertRaises(Hold, self.claim, "extra")
        self.done(worker, "stop")
        self.assertRaises(Hold, self.join, lead, self.s["snapshot"])
        self.done(lead, "stop", snapshot=digest("cut"))
        self.replay()
        self.assertEqual(due(self.s), "arbiter")
        reviewer = self.turn("arbiter")
        self.assertRaises(Hold, self.done, reviewer, "approve")
        self.assertRaises(Hold, self.done, reviewer, "dispatch",
                          report=self.s["dispatches"][0]["report"])
        self.assertRaises(Hold, self.done, reviewer, "dispatch", snapshot=digest("other"))
        self.done(reviewer, "dispatch")
        lead = self.turn("lead")
        self.assertFalse(self.s["reports"])
        self.assertRaises(Hold, self.join, lead, digest("old"))
        self.assertRaises(Hold, self.claim, "writer", session=None)
        self.assertRaises(Hold, self.claim, "writer", after=None)
        self.done(self.turn("writer"), "return")
        cut = digest("changed")
        self.join(lead, cut)
        self.assertRaises(Hold, self.done, lead, "candidate", snapshot=digest("drift"))
        self.done(lead, "candidate", snapshot=cut)
        self.assertEqual(due(self.s), "arbiter")
        self.done(self.turn("arbiter"), "approve")
        self.assertIsNone(due(self.s))
        self.assertEqual(self.s["phase"], "succeeded")
        self.assertEqual([x["action"] for x in self.s["stops"]], ["stop", "candidate"])
        self.assertEqual(self.s["turns"], dict(arbiter=3, lead=2, writer=2))
        self.assertRaises(Hold, self.event, "resume")
        self.replay()

    def test_reviewer_can_reject_a_proposed_pass(self):
        lead = self.work()
        self.done(self.turn("writer"), "return")
        self.join(lead, self.s["snapshot"])
        self.done(lead, "candidate")
        self.done(self.turn("arbiter"), "dispatch")
        self.assertEqual(self.s["round"], 2)
        self.assertEqual(due(self.s), "lead")
        self.assertFalse(self.s["joined"])

    def test_interrupted_arbiter_and_paused_reset(self):
        who = self.turn("arbiter")
        self.event("capacity", **who, session=self.s["sessions"]["arbiter"],
                   evidence=digest("rejection"), detected=123, started=100, reset=None)
        self.assertEqual(self.s["capacity"]["until"], 400)
        self.assertRaises(Hold, self.claim, "arbiter")
        self.event("pause")
        self.assertRaises(Hold, self.event, "release", id=who["id"], now=500)
        self.event("resume")
        self.assertRaises(Hold, self.event, "release", id=who["id"], now=399)
        self.assertRaises(Hold, self.event, "release", id=digest("different"), now=500)
        self.event("release", id=who["id"], now=400)
        self.assertRaises(Hold, self.claim, "arbiter", session=None)
        again = self.turn("arbiter")
        self.assertNotEqual(who["id"], again["id"])
        self.done(again, "dispatch")
        self.replay()

    def test_interrupted_lead_can_collect_late_result_without_repeating(self):
        who = self.work()
        worker = self.turn("writer")
        self.event("capacity", **who, session=self.s["sessions"]["lead"],
                   evidence=digest("rejection"), detected=140, started=None, reset=None)
        self.assertIsNone(due(self.s))
        self.done(worker, "return")
        self.assertIsNone(due(self.s))
        self.event("release", id=who["id"], now=440)
        lead = self.turn("lead")
        self.join(lead, self.s["snapshot"])
        self.done(lead, "candidate")
        self.assertEqual(self.s["turns"]["writer"], 1)
        self.replay()

    def test_observed_limit_before_launch_consumes_no_turn(self):
        hold = dict(role="arbiter", id=ticket(self.s, "arbiter"), detected=140,
                    evidence=digest("empty meter"), started=100, reset=450)
        self.assertRaises(Hold, self.event, "defer", **(hold | dict(role="lead")))
        self.event("defer", **hold)
        self.assertIsNone(due(self.s))
        self.assertRaises(Hold, self.event, "defer", **hold)
        self.assertRaises(Hold, self.event, "release", id=hold["id"], now=400)
        self.event("release", id=hold["id"], now=450)
        self.assertRaises(Hold, self.event, "defer", **hold)
        self.assertEqual(self.s["turns"], {})
        self.turn("arbiter")
        self.assertEqual(self.s["turns"], {"arbiter": 1})
        self.replay()

    def test_renewal_boundaries(self):
        self.assertEqual(reset_at(120, 300, started=100, reset=500), 500)
        self.assertEqual(reset_at(120, 300, started=100, reset=150), 400)
        self.assertEqual(reset_at(120, 300, reset=150), 150)
        self.assertEqual(reset_at(400, 300, started=100, reset=399), 700)
        for value in (False, -1, 0, 1.5, "100"):
            self.assertRaises(Hold, reset_at, 120, 300, reset=value)
        self.assertRaises(Hold, reset_at, 120, 300, started=130)

    def test_lost_claim_and_lost_launch_are_not_reissued(self):
        old = self.s["receipt"]
        who = self.claim("arbiter")
        self.replay()
        self.assertRaises(Hold, self.claim, "arbiter")
        self.assertRaises(Hold, self.log.append, old, "pause")
        self.assertRaises(Hold, self.event, "started", **who, profile=self.profiles["lead"],
                          launch=digest(who))
        self.event("started", **who, profile=self.profiles["arbiter"], launch=digest(who))
        self.event("stall", **who, evidence=digest("ambiguous"))
        self.assertRaises(Hold, self.claim, "arbiter")
        self.event("pause")
        self.event("resume")
        self.assertIsNone(due(self.s))
        self.replay()

    def test_input_receipts_and_identity(self):
        self.assertRaises(Hold, self.claim, "lead")
        who = self.start("arbiter")
        self.assertRaises(Hold, self.accept, who, basis=digest("stale"))
        self.accept(who)
        self.assertRaises(Hold, self.accept, who)
        for k, v in (("request", digest("stale")), ("verified", 1), ("exit", False),
                     ("exit", 1), ("session", digest("alien"))):
            self.assertRaises(Hold, self.done, who, "dispatch", **{k: v})
        self.done(who, "dispatch")
        lead = self.start("lead")
        self.assertRaises(Hold, self.claim, "writer")
        self.assertRaises(Hold, self.accept, lead, session=self.s["sessions"]["arbiter"])
        self.accept(lead)
        self.assertRaises(Hold, self.done, lead, "yield")
        self.assertRaises(Hold, self.done, lead, "approve")
        self.assertRaises(Hold, self.done, lead, "candidate")
        self.replay()

    def test_explicit_yield_waits_for_all_workers(self):
        lead = self.work()
        first, second = self.turn("one"), self.turn("two")
        self.event("note", role="one", by=lead["id"], message=digest("more"))
        self.assertRaises(Hold, self.join, lead, self.s["snapshot"])
        self.done(lead, "yield")
        self.done(first, "return")
        self.assertIsNone(due(self.s))
        self.event("pause")
        self.done(second, "return")
        self.assertIsNone(due(self.s))
        self.assertRaises(Hold, self.claim, "lead")
        self.event("resume")
        self.assertEqual(due(self.s), "lead")
        self.replay()

    def test_pause_checkpoint_is_neither_stop_nor_decision(self):
        lead = self.work()
        self.assertRaises(Hold, self.done, lead, "checkpoint")
        self.event("pause")
        self.done(lead, "checkpoint")
        self.assertEqual(self.s["stops"], [])
        self.assertIsNone(due(self.s))
        self.event("resume")
        self.assertEqual(due(self.s), "lead")
        self.assertRaises(Hold, self.claim, "lead", session=None)
        self.done(self.turn("lead"), "stop")
        self.replay()

    def test_paused_upgrade_and_one_use_reconciliation(self):
        active = self.turn("arbiter")
        entry = self.s["active"]["arbiter"]
        new = digest("successor")
        change = dict(source=self.release, target=new, evidence=digest("migration"))
        self.assertRaises(Hold, self.event, "upgrade", **change)
        self.event("pause")
        self.assertRaises(Hold, self.event, "upgrade", **change)
        held = digest("unrecognized projection")
        self.event("stall", **active, evidence=held)
        self.assertRaises(Hold, self.event, "upgrade", **(change | dict(source=new)))
        self.assertRaises(Hold, self.done, active, "dispatch")
        prior = list(self.log.events())
        self.event("upgrade", **change)
        self.assertRaises(Hold, self.log.replay)
        self.release = new
        self.log = self.enterContext(closing(Rounds(self.path, new)))
        self.replay()
        self.assertEqual(list(self.log.events())[:-1], prior)
        self.assertEqual(self.s["turns"]["arbiter"], 1)
        response = dict(**active, request=entry["request"], session=entry["session"],
                        report=digest("decision"), evidence=digest("settled"), snapshot=self.s["snapshot"],
                        exit=0, verified=True, action="dispatch", join=None)
        args = dict(held=held, evidence=digest("independent"), delivery=response)
        self.assertRaises(Hold, self.event, "reconcile", **(args | dict(held=digest("other"))))
        for wrong in (dict(id=digest("other")), dict(exit=1), dict(verified=False),
                      dict(session=digest("other")), dict(action="approve")):
            self.assertRaises(Hold, self.event, "reconcile", **(args | dict(delivery=response | wrong)))
        self.event("resume")
        self.assertIsNone(due(self.s))
        self.assertRaises(Hold, self.event, "reconcile", **args)
        self.event("pause")
        self.event("reconcile", **args)
        self.assertRaises(Hold, self.event, "reconcile", **args)
        self.assertIsNone(due(self.s))
        self.event("resume")
        self.assertEqual(due(self.s), "lead")
        self.replay()

    def test_release_and_history_are_required(self):
        self.claim("arbiter")
        with closing(Rounds(self.path, digest("different"), readonly=True)) as other:
            self.assertRaises(Hold, other.replay)
        self.assertRaises(FileExistsError, Rounds, self.path, self.release, create=True)
        self.log.db.execute("update events set raw=x'00' where seq=1")
        self.assertRaises(Hold, self.log.replay)

    def interruption(self, *, returned=False, before_start=False):
        lead = self.work()
        worker = (self.claim if before_start else self.start)("writer")
        self.done(lead, "yield")
        self.event("stall", **worker, evidence=digest("held"))
        pause = None
        if returned:
            pause = self.event("pause")["receipt"]
            self.accept(worker)
            active = self.s["active"]["writer"]
            entry = dict(**worker, action="return", request=active["request"], exit=0,
                         session=active["session"], verified=True, evidence=digest("checked"),
                         report=digest("interruption"), snapshot=self.s["snapshot"], join=None)
            self.event("reconcile", delivery=entry, held=digest("held"), evidence=digest("review"))
        return pause

    def retry_data(self, pause=None, role="writer", *, before_start=False):
        return preview(self.log, self.s, role, pause, evidence=digest("verified absent effects"),
                       discarded=None if before_start else digest(["session", role]))

    def test_retry_supersedes_before_any_decision(self):
        pause = self.interruption(returned=True)
        before = list(self.log.events())
        old = self.s["latest"]["writer"]
        self.assertRaises(Hold, self.retry_data)
        self.assertRaises(Hold, self.retry_data, digest("other"))
        retry = self.retry_data(pause)
        for key in ("request", "replaces", "id", "pause", "discarded"):
            self.assertRaises(Hold, self.event, "retry", **(retry | {key: digest("wrong")}))
        self.event("retry", **retry)
        current = self.s["active"]["writer"]
        self.assertNotEqual(current["id"], old["id"])
        self.assertEqual(current["logical"], old["id"])
        for key in ("request", "basis", "by", "after", "number", "round"):
            self.assertEqual(current[key], old[key])
        self.assertEqual(self.s["turns"]["writer"], 1)
        self.assertFalse(self.s["reports"] or self.s["paused"])
        self.assertNotIn("writer", self.s["latest"])
        self.assertNotIn("writer", self.s["sessions"])
        self.assertIsNone(due(self.s))
        self.assertRaises(Hold, self.claim, "lead")
        self.assertRaises(Hold, self.event, "retry", **retry)
        self.assertEqual(list(self.log.events())[:-1], before)
        who = dict(role="writer", id=current["id"])
        self.assertRaises(Hold, self.event, "started", **who, launch=digest("start"),
                          profile=self.profiles["lead"])
        self.event("started", **who, launch=digest("start"), profile=self.profiles["worker"])
        self.assertRaises(Hold, self.accept, dict(role="writer", id=old["id"]))
        self.assertRaises(Hold, self.accept, who)
        self.accept(who, session=digest("clean"))
        self.done(who, "return", report=digest("actual result"))
        self.assertEqual(self.s["reports"], {"writer": digest("actual result")})
        self.assertEqual(due(self.s), "lead")
        lead = self.turn("lead")
        self.assertRaises(Hold, self.event, "join", **lead, snapshot=self.s["snapshot"],
                          reports={"writer": old["report"]})
        self.join(lead, self.s["snapshot"])
        self.done(lead, "candidate")
        self.done(self.turn("arbiter"), "approve")
        self.replay()

    def test_cli_binds_head_and_pause_and_verifies_site_reservation(self):
        pause = self.interruption(returned=True)
        root = self.path.parent.parent
        (root / "kit").mkdir()
        (root / "kit/release.json").write_bytes(canonical("release"))
        site = root / "site.py"
        site.write_text("def retry(*args, **kwargs): return True\n")
        site.chmod(0o600)
        head = self.s["receipt"]
        args = ["retry", str(root), "writer", "--site", str(site), "--head", head]
        self.assertRaises(Hold, cli.run, cli.parse(args + ["--check"]))
        args.extend(["--pause", pause])
        self.assertRaises(Hold, cli.run, cli.parse(args + ["--install"]))
        self.assertRaises(Hold, cli.run, cli.parse(args))
        site.write_text("""
from contextlib import closing
from cluster_arc.records import digest, hashfile
from cluster_arc_team.retry import preview
from cluster_arc_team.rounds import Rounds

def retry(root, role, *, head, pause, check, install):
    release = hashfile(root / 'kit/release.json')
    with closing(Rounds(root / 'run/rounds.sqlite', release, readonly=check)) as db:
        data = preview(db, db.replay(), role, pause, discarded=digest(['session', role]),
                       evidence=digest('fixture'))
        if not check:
            db.append(head, 'retry', **data)
        return data['id']
""")
        expected = ticket(self.s, "writer")
        self.assertEqual(cli.run(cli.parse(args + ["--check"])), expected)
        self.replay()
        self.assertEqual(cli.run(cli.parse(args)), expected)
        self.assertRaises(Hold, cli.run, cli.parse(args))
        self.assertEqual(self.log.replay()["active"]["writer"]["id"], expected)

    def test_direct_retry_requires_no_report_or_controller_cycle(self):
        self.interruption()
        self.assertRaises(Hold, self.retry_data, None, "lead")
        self.assertRaises(Hold, self.retry_data, None, "arbiter")
        self.assertRaises(Hold, self.retry_data, None, "missing")
        old = self.s["active"]["writer"]
        self.event("retry", **self.retry_data())
        self.assertEqual(self.s["active"]["writer"]["logical"], old["id"])
        self.assertFalse(self.s["stalls"] or self.s["reports"])
        self.assertEqual(self.s["turns"], dict(arbiter=1, lead=1, writer=1))
        self.assertIsNone(due(self.s))
        self.replay()

    def test_prelaunch_retry_and_later_pause(self):
        self.interruption(before_start=True)
        self.assertRaises(Hold, self.retry_data)
        attempt = self.retry_data(before_start=True)
        self.event("retry", **attempt)
        self.event("pause")
        self.assertRaises(Hold, self.event, "started", role="writer", id=attempt["id"],
                          launch=digest("start"), profile=self.profiles["worker"])
        self.assertTrue(self.s["paused"])
        self.replay()

    def test_retry_cannot_release_another_pause_or_ignore_steering(self):
        pause = self.interruption(returned=True)
        self.event("resume")
        self.event("pause")
        self.assertRaises(Hold, self.retry_data, pause)
        self.assertRaises(Hold, self.retry_data, self.s["receipt"])
        self.replay()

    def test_new_control_invalidates_retry(self):
        pause = self.interruption(returned=True)
        args = self.retry_data(pause)
        self.event("note", role="lead", by=None, message=digest("direction"))
        self.assertRaises(Hold, self.retry_data, pause)
        self.assertRaises(Hold, self.event, "retry", **args)
        self.replay()

    def test_live_or_ordinary_return_ineligible_even_if_paused(self):
        lead = self.work()
        worker = self.turn("writer")
        self.done(lead, "yield")
        self.assertRaises(Hold, self.retry_data)
        self.done(worker, "return")
        pause = self.event("pause")["receipt"]
        self.assertRaises(Hold, self.retry_data, pause)
        self.replay()

    def test_no_retry_after_worker_acknowledgement_or_fault(self):
        lead = self.work()
        worker = self.turn("writer")
        self.done(lead, "yield")
        self.event("stall", **worker, evidence=digest("unknown"))
        self.assertRaises(Hold, self.retry_data)
        self.event("fault", **worker, evidence=digest("task stop"))
        self.assertRaises(Hold, self.retry_data)
        self.replay()
