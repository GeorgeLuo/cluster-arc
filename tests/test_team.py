"""Synthetic launches only. No terminal, external commands or service dependencies."""

from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from cluster_arc import Hold
from cluster_arc.records import digest, sha
from cluster_arc_team.team import Team


def ref(label):
    body = label.encode()
    return dict(location=label, sha256=sha(body), bytes=len(body))


def profile(model):
    return dict(model=model, instructions="sample", limit_mib=None, effort=None)


def plan():
    return dict(common="Initial contract", lead=profile("a"), worker=profile("b"),
                minimum_workers=2, checks=["quality", "scope"],
                recoveries=[[digest("transient"), digest("reconnected")]])


def witness(meta):
    """Simulate independent evidence captured at the adapter, before publication."""
    return deepcopy([
        dict(event="started", **{k: meta[k] for k in (
            "id", "role", "identity", "request", "claim", "start")}),
        *[dict(event="warning", sha256=h) for h in meta["warnings"]],
        dict(event="final", sha256=sha(meta["report"].encode())),
        dict(event="completed", verified=True, settled=True, exit=0,
             transcript=meta["transcript"], diagnostics=meta["diagnostics"],
             artifacts=meta["artifacts"], usage=meta["usage"]),
    ])


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "example"
        self.release = digest("package")
        self.observed = {}
        self.team = Team.create(self.root, self.release, plan(), "start", reader=self.observed.get)
        self.state = self.team.state()
        self.packets = {}
        self.launch("lead")
        self.by = self.turn("lead")["start"]

    @property
    def head(self):
        return self.state["receipt"]

    def turn(self, role):
        return self.state["latest"][role]

    def apply(self, kind, **kwargs):
        self.state = self.team.record(self.head, kind, **kwargs)

    def refuse(self, kind, **kwargs):
        with self.assertRaises(Hold):
            self.team.record(self.head, kind, **kwargs)
        self.assertEqual(self.head, self.team.state()["receipt"])

    def dispatch(self, *roles):
        jobs = []
        for role in roles:
            j = dict(role=role, task="assignment")
            if role in self.state["latest"]:
                j["after"] = self.turn(role)["result"]
            jobs.append(j)
        self.apply("dispatch", by=self.by, jobs=jobs)

    def claim(self, role):
        turn = self.turn(role)
        head, token, payload = self.team.claim(self.head, role, turn["id"], turn["request"])
        self.assertEqual(sha(payload), turn["request"])
        self.packets[role] = json.loads(payload)
        self.state = self.team.state()
        self.assertEqual(head, self.head)
        self.assertEqual(token, self.turn(role)["claim"])

    def start_fields(self, role):
        turn = self.turn(role)
        identity = dict(role=role, model="a" if role == "lead" else "b", effort=None,
                        limit_mib=None, session=f"handle-{role}")
        return dict(role=role, id=turn["id"], claim=turn["claim"],
                    launch=digest(["launch", turn["id"]]), identity=identity)

    def launch(self, role):
        self.claim(role)
        self.apply("start", **self.start_fields(role))

    def result(self, role, *, recovered=False):
        ticket = self.turn(role)
        body = "sample result\n"
        meta = {k: ticket[k] for k in ("role", "identity", "id", "claim", "request", "start")}
        meta.update(verified=True, settled=True, exit=0, outcome="completed",
                    transcript=ref("capture"), diagnostics=ref("diagnostic"), report=body,
                    artifacts=[ref("sample")], output=sha(body.encode()),
                    warnings=plan()["recoveries"][0] if recovered else [],
                    usage=dict(scope="delta", total=dict(output=3)))
        self.observed[ticket["id"]] = witness(meta)
        return deepcopy(meta)

    def work(self, *roles, recovered=False):
        self.dispatch(*roles)
        for role in roles:
            self.launch(role)
            self.apply("return", **self.result(role, recovered=recovered))

    def reports(self):
        return {r: t["result"] for r, t in self.state["latest"].items() if r != "lead"}

    def join(self):
        self.apply("join", by=self.by, results=self.reports())

    def finish_fields(self):
        return dict(by=self.by, join=self.state["joined"], summary="judged",
                    checks=dict(quality="reviewed", scope="reviewed"))

    def authorize(self):
        self.workspace = digest("snapshot")
        self.authority = digest("approval")
        self.apply("authorize", halt=self.state["stops"][-1], workspace=self.workspace,
                   authority=self.authority, amendment="Revised contract\n")

    def present(self):
        cut = self.head
        receipt, message = self.team.present(cut, self.workspace)
        self.assertEqual(message, b"Revised contract\n")
        self.state = self.team.state()
        self.assertEqual(receipt, self.head)
        self.ack = dict(by=self.by, workspace=self.workspace, presentation=receipt, text=sha(message))


class Dispatch(Fixture):
    def test_fan_out_and_join_in_reverse_order(self):
        self.dispatch("first", "second")
        self.launch("first")
        self.launch("second")
        self.assertNotEqual(self.turn("first")["id"], self.turn("second")["id"])
        self.apply("return", **self.result("second"))
        self.refuse("join", by=self.by, results={"second": self.turn("second")["result"]})
        self.apply("return", **self.result("first"))
        self.refuse("join", by=self.by, results={})
        self.refuse("finish", **self.finish_fields())
        self.join()
        for checks in (dict(quality="a"), dict(quality="a",scope=""),
                       dict(quality="a",scope="b",extra="c")):
            self.refuse("finish", **(self.finish_fields() | dict(checks=checks)))
        self.apply("finish", **self.finish_fields())
        self.assertEqual(self.state["phase"], "finished")
        self.refuse("halt", reason="too late")
        self.assertEqual(self.team.state(), self.state)

    def test_bound_follow_and_progress(self):
        self.work("first")
        self.join()
        self.refuse("finish", **self.finish_fields())
        for job in (dict(role="first", task="next"),
                    dict(role="first", task="next", after=digest("wrong")),
                    dict(role="second", task="next", after=self.turn("first")["result"])):
            self.refuse("dispatch", by=self.by, jobs=[job])
        self.dispatch("first", "second")
        self.assertIsNone(self.state["joined"])
        self.launch("first")
        self.assertEqual(self.packets["first"]["resume"], "handle-first")
        first = self.turn("first")
        self.assertEqual(first["turn"], 2)
        self.apply("note", by=self.by, role="first", id=first["id"], text="new note")
        self.apply("progress", id=first["id"], role="first", start=first["start"],
                   checkpoint=ref("one"))
        self.assertEqual(self.turn("first")["notes"], ["new note"])
        self.assertEqual(self.turn("first")["checkpoint"], ref("one"))
        self.refuse("note", by=self.by, role="second", id=first["id"], text="crossed")

    def test_batch_is_atomic_and_coordinator_bound(self):
        job = dict(role="first", task="work")
        for batch in ([], [job, job], [job, dict(role="lead", task="work")],
                      [job, dict(role="second", task="")], [job, dict(role="../job", task="x")]):
            self.refuse("dispatch", by=self.by, jobs=batch)
        self.refuse("dispatch", by=digest("other"), jobs=[job])
        self.assertEqual(list(self.team.state()["latest"]), ["lead"])

    def test_no_reclaim_after_crash_or_second_writer(self):
        self.dispatch("first")
        cut = self.head
        t = self.turn("first")
        other = Team(self.root, self.release)
        self.refuse("claim", role="first", id=t["id"], request=digest("unbound"))
        self.claim("first")
        for head in (cut, self.head):
            with self.assertRaises(Hold):
                other.claim(head, "first", t["id"], t["request"])
        self.refuse("dispatch", by=self.by, jobs=[dict(role="first", task="repeat")])
        self.assertEqual(other.state()["latest"]["first"]["status"],"claimed")

    def test_no_identity_drift_or_session_aliases(self):
        self.work("first")
        self.dispatch("second", "first")
        self.claim("first")
        self.claim("second")
        for role, unexpected in (("first", "new"), ("second", "handle-first"),
                                 ("second", "handle-lead")):
            for changes in (dict(session=unexpected),dict(effort="other"),dict(role="other"),
                            dict(model="other"),dict(limit_mib=True),dict(session="")):
                fields = self.start_fields(role)
                fields["identity"].update(changes)
                self.refuse("start", **fields)
        self.refuse("start", **(self.start_fields("first") | dict(claim=digest("wrong"))))

    def test_pause_accepts_return_but_blocks_effects(self):
        self.dispatch("first","second")
        self.launch("second")
        self.apply("pause")
        t = self.turn("first")
        self.refuse("claim", role="first", id=t["id"], request=t["request"])
        self.apply("return", **self.result("second"))
        self.apply("unpause")
        self.launch("first")
        self.apply("halt", reason="operator stop")
        self.refuse("unpause")
        self.refuse("resume")

    def test_missing_evidence_and_wrong_identity(self):
        self.dispatch("first")
        self.launch("first")
        report = self.result("first")
        for key in report:
            if key != "usage":
                self.refuse("return", **{k:v for k,v in report.items() if k != key})
        for changes in (dict(request=digest("elsewhere")), dict(claim=digest("elsewhere")),
                        dict(start=digest("elsewhere")), dict(id=digest("wrong")),
                        dict(settled=1), dict(verified=1), dict(exit=False), dict(report="other"),
                        dict(identity=self.turn("lead")["identity"]), dict(artifacts=[ref("capture")]),
                        dict(transcript=ref("x") | dict(bytes=0)),dict(usage=None),
                        dict(warnings=["invalid"]), dict(usage_note="extra"),
                        dict(usage=dict(scope="cumulative",session="other",total=dict(output=4)))):
            self.refuse("return", **(report | changes))
        self.apply("return", **(report | dict(usage=None,usage_note="not measured")))
        self.assertEqual(self.turn("first")["usage"]["status"], "missing")
        self.refuse("return", **report)

    def test_cumulative_counters_follow_role(self):
        for value, expected in [(10,None),(18,8)]:
            self.dispatch("first")
            self.launch("first")
            report = self.result("first")
            report.update(usage=dict(scope="cumulative",session="handle-first",total=dict(output=value)))
            self.apply("return", **report)
            self.assertEqual(self.turn("first")["usage"]["output"], expected)


class Admission(Fixture):
    def test_collection_is_pinned_and_status_contains_no_private_record(self):
        self.work("first", recovered=True)
        t = self.turn("first")
        cut = self.head
        with self.assertRaises(Hold):
            self.team.collect(cut, "first", t["id"])
        self.state = self.team.admit(cut, ["first"])
        status = self.team.status()
        self.assertTrue(status["roles"]["first"]["recovered"])
        for token in ("handle-first", "sample result", "capture", "Initial contract"):
            self.assertNotIn(token, str(status))
        self.assertEqual(self.team.collect(self.head,"first",t["id"]), t["delivery"])
        for head,key in ((cut,t["id"]), (self.head, self.turn("lead")["id"])):
            with self.assertRaises(Hold):
                self.team.collect(head,"first",key)

    def test_recovery_rechecks_each_proof_and_retains_holds(self):
        self.work("first","second", recovered=True)
        key = self.turn("first")["id"]
        self.refuse("join", by=self.by, results=self.reports())
        original = self.team.history()
        self.state = self.team.admit(self.head, ["second","first"])
        self.assertEqual(self.state["phase"], "open")
        for role in ("first","second"):
            self.assertEqual(self.turn(role)["original_status"], "held")
            self.assertEqual(self.turn(role)["status"], "delivered")
            self.assertEqual(self.turn(role)["delivery"]["warnings"],plan()["recoveries"][0])
        self.assertEqual(self.team.history()[:-1], original)
        with self.assertRaises(Hold):
            self.team.admit(self.head, ["first"])
        self.join()
        self.work("first")
        self.assertEqual(self.packets["first"]["resume"], "handle-first")
        self.join()
        self.apply("finish", **self.finish_fields())
        self.assertEqual(self.team.state(), self.state)
        self.observed[key][-1]["verified"] = False
        with self.assertRaises(Hold):
            self.team.state()
        with self.assertRaises(Hold):
            Team(self.root,self.release).state()

    def test_genuine_failure_and_unrecognized_warnings(self):
        self.dispatch("first","second","third")
        for role, change in (("first", dict(exit=1)),("second",dict(outcome="failed")),
                             ("third",dict(warnings=[digest("new warning")]))):
            self.launch(role)
            self.apply("return", **(self.result(role,recovered=True) | change))
            with self.assertRaises(Hold):
                self.team.admit(self.head,[role])
        self.assertEqual(self.turn("first")["status"], "failed")
        self.assertEqual(self.turn("second")["status"], "failed")
        self.assertEqual(self.turn("third")["status"], "held")
        self.refuse("join", by=self.by, results=self.reports())

    def test_ambiguity_in_either_proof_blocks_entire_cohort(self):
        self.work("first","second", recovered=True)
        key = self.turn("second")["id"]
        original = self.observed[key]
        bad = [None, [], original[::-1], original + [original[1]], original[1:],
               original[:-1], original[:2]+[dict(event="failed")]+original[2:]]
        for i, frame in enumerate(original):
            for field in frame:
                broken = deepcopy(original)
                broken[i][field] = False if field == "exit" else None
                bad.append(broken)
        for proof in bad:
            self.observed[key] = proof
            with self.assertRaises(Hold):
                self.team.admit(self.head, ["first","second"])
        self.assertEqual(self.team.state(), self.state)
        self.observed[key] = original
        for roles in ([],["first","first"],["other"],["lead"]):
            with self.assertRaises(Hold):
                self.team.admit(self.head,roles)
        with self.assertRaises(Hold):
            self.team.admit(digest("old"),["second"])
        self.refuse("admit", roles={})

    def test_halt_and_late_return_do_not_mean_success(self):
        self.dispatch("first","second")
        self.launch("first")
        self.launch("second")
        self.apply("return", **self.result("first",recovered=True))
        self.apply("halt",reason="stop")
        stops = self.state["stops"]
        self.apply("return", **self.result("second",recovered=True))
        self.state = self.team.admit(self.head,["first","second"])
        self.assertEqual(self.state["phase"],"halted")
        self.assertEqual(self.state["stops"], stops)
        self.assertNotIn("outcome",self.state)
        self.refuse("finish", **self.finish_fields())
        self.refuse("join",by=self.by,results=self.reports())
        self.refuse("dispatch",by=self.by,jobs=[dict(role="new",task="work")])


class Continuation(Fixture):
    def halt(self):
        self.work("first", "second", recovered=True)
        self.apply("halt", reason="counterexample")
        self.state = self.team.admit(self.head,["first","second"])

    def test_lineage_and_retained_coordinator(self):
        self.halt()
        previous = self.team.history()
        carried = self.turn("first")
        self.authorize()
        self.present()
        self.apply("acknowledge",**self.ack)
        self.assertEqual(self.state["segment"], 2)
        self.assertEqual(self.state["phase"], "open")
        self.assertEqual(self.turn("lead")["start"], self.by)
        self.assertEqual(self.turn("first"), carried)
        self.refuse("join", by=self.by, results=self.reports())
        self.refuse("finish", **self.finish_fields())
        self.work("second")
        self.assertIn("Initial contract\nRevised contract\n", self.packets["second"]["prompt"])
        self.assertEqual(self.packets["second"]["resume"],"handle-second")
        self.assertEqual(self.turn("second")["turn"],2)
        self.assertEqual(self.turn("first"),carried)
        self.join()
        self.apply("finish", **self.finish_fields())
        self.assertEqual(self.team.state(),self.state)
        self.assertEqual(self.team.history()[:len(previous)],previous)

    def test_no_implicit_resume_or_stale_authority(self):
        self.halt()
        self.refuse("resume")
        self.refuse("authorize", halt=digest("other"), workspace=digest("cut"),
                    authority=digest("authority"), amendment="new task")
        self.authorize()
        self.refuse("acknowledge", by=self.by, text=digest("extra"), presentation=self.head,
                    workspace=self.workspace)
        self.refuse("dispatch", by=self.by, jobs=[dict(role="extra",task="work")])
        self.present()
        self.apply("acknowledge",**self.ack)
        self.refuse("acknowledge",**self.ack)
        self.apply("halt", reason="second stop")
        with self.assertRaises(Hold):
            self.authorize()
        self.assertEqual(len(self.team.state()["stops"]), 2)

    def test_no_repeated_presentation_even_after_lost_receipt(self):
        self.halt()
        self.authorize()
        cut = self.head
        with self.assertRaises(Hold):
            self.team.present(cut,digest("different snapshot"))
        self.present()
        reopened = Team(self.root, self.release, reader=self.observed.get)
        self.assertEqual(reopened.state()["phase"], "presented")
        for head in (cut,self.head):
            with self.assertRaises(Hold):
                reopened.present(head,self.workspace)
        for field in self.ack:
            self.refuse("acknowledge",**(self.ack | {field:digest("wrong")}))
        self.refuse("dispatch",by=self.by,jobs=[dict(role="extra",task="work")])
        self.apply("halt",reason="uncertain presentation")
        self.refuse("acknowledge",**self.ack)
        self.refuse("authorize", halt=self.state["stops"][-1], workspace=self.workspace,
                    authority=digest("new approval"), amendment="next task")

    def test_outstanding_prevents_authorization(self):
        self.dispatch("first")
        self.claim("first")
        self.apply("halt",reason="stop")
        with self.assertRaises(Hold):
            self.authorize()
        self.refuse("start", **self.start_fields("first"))

    def test_no_follow_before_admission(self):
        self.work("first",recovered=True)
        self.refuse("dispatch",by=self.by,jobs=[
            dict(role="first",task="follow",after=self.turn("first")["result"])])
        self.apply("halt",reason="stop")
        with self.assertRaises(Hold):
            self.authorize()


class Integrity(Fixture):
    def test_unauthorized_evidence_key_never_reaches_reader(self):
        self.work("first",recovered=True)
        self.state = self.team.admit(self.head,["first"])
        self.observed.clear()
        seen = []
        self.team.reader = seen.append
        with closing(sqlite3.connect(self.team.path)) as db, db:
            raw, = db.execute("SELECT raw FROM events ORDER BY seq DESC LIMIT 1").fetchone()
            row = json.loads(raw)
            row["data"]["roles"]["first"]["id"] = "../other"
            fake = json.dumps(row,sort_keys=True,separators=(",",":")).encode()
            db.execute("UPDATE events SET raw=?,digest=? WHERE seq=?",(fake,sha(fake),row["seq"]))
        with self.assertRaises(Hold):
            self.team.history()
        self.assertEqual(seen,[])

    def test_create_once_and_no_recreation(self):
        with self.assertRaises(Hold):
            Team.create(self.root,self.release,plan(),"again")
        missing = self.root / "missing"
        with self.assertRaises(Hold):
            Team(missing,self.release).state()
        self.assertFalse(missing.exists())
        db = self.team.path
        db.unlink()
        with self.assertRaises(Hold):
            self.team.record(self.head,"halt",reason="missing")
        self.assertFalse(db.exists())

    def test_invalid_plan(self):
        for changes in (dict(minimum_workers=True),dict(checks=["x","x"]),dict(recoveries=[[]]),
                        dict(worker=profile("m") | dict(limit_mib=False)),dict(common="")):
            with self.assertRaises(Hold):
                Team.create(self.root.parent / "bad",self.release,plan() | changes,"start")
        self.assertFalse((self.root.parent / "bad").exists())

    def test_wrong_release_and_tamper(self):
        with self.assertRaises(Hold):
            Team(self.root,digest("different")).state()
        with closing(sqlite3.connect(self.team.path)) as db, db:
            db.execute("UPDATE events SET raw=? WHERE seq=1",(b"{}",))
        with self.assertRaises(Hold):
            self.team.state()

    def test_symlinks_hardlinks_and_permissions(self):
        root = self.root.parent
        (root / "alias").symlink_to(self.root)
        with self.assertRaises(Hold):
            Team(root / "alias",self.release).state()
        link = root / "linked"
        link.hardlink_to(self.team.path)
        with self.assertRaises(Hold):
            self.team.state()
        link.unlink()
        os.chmod(self.root,0o755)
        with self.assertRaises(Hold):
            self.team.state()
