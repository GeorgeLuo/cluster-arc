"""A successful transport can still carry only a withholding notice."""
from dataclasses import asdict
import json

from cluster_arc import Hold, reports, views
from cluster_arc.journal import Journal
from cluster_arc.messages import WITHHELD
from support import JobTest, TEAM, done


class ReportVisibility(JobTest):
    def run_report(self, text, name="job"):
        job = self.job(TEAM, {"writer": done(text=text)}, name=name)
        job.run()
        turn = job.state()["latest"]["writer"]
        with Journal(job.path, job.rules) as journal:
            receipt = next(pin for row, pin in journal.events() if row["seq"] == turn["ended"])
        return job, turn, receipt

    def test_visible_default(self):
        job, turn, receipt = self.run_report("Check one.\n\n    return 0")
        report = reports.read(job, turn)
        self.assertEqual(report.visibility, "visible")
        self.assertEqual(report.text.strip(), "Check one.\n\n    return 0")
        self.assertNotIn("Check one", repr(report))
        self.assertIn(b"Check one", self.agents.of("lead")[-1].prompt)
        self.assertEqual(views.status(job)["last"]["writer"]["report_visibility"], "visible")
        with self.assertRaises(Hold):
            reports.withheld_origin(job, "writer", turn["ended"], receipt)

    def test_marker_in_place_of_report(self):
        for index, notice in enumerate(sorted(WITHHELD | {"[withheld]"})):
            job, turn, receipt = self.run_report(notice + "\n", str(index))
            self.assertEqual(reports.read(job, turn).visibility, "withheld")
            self.assertEqual(views.status(job)["last"]["writer"]["report_visibility"], "withheld")
            for role in ("lead", "arbiter"):
                prompt = self.agents.of(role)[-1].prompt
                self.assertIn(b"Only this notice is available", prompt)
                self.assertNotIn(notice.encode(), prompt)
            before = views.verify(job)
            origin = reports.withheld_origin(self.reopen(job), "writer", turn["ended"], receipt)
            self.assertEqual(origin["report"], turn["report"])
            self.assertEqual(origin["attempt"], turn["attempt"])
            self.assertEqual(views.verify(job), before)

    def test_no_partial_disclosure_or_file_hint_for_large_returns(self):
        body = "Internal example.\n" * 1100 + "\n```\naccess_token=illustration\n```\n"
        job, turn, receipt = self.run_report(body)
        view = reports.read(job, turn)
        origin = reports.withheld_origin(job, "writer", turn["ended"], receipt)
        public = json.dumps([asdict(view), views.status(job), origin])
        self.assertEqual(view.visibility, "withheld")
        for phrase in ("Internal example", "illustration", turn["file"]):
            self.assertNotIn(phrase, public)
            for role in ("lead", "arbiter"):
                self.assertNotIn(phrase.encode(), self.agents.of(role)[-1].prompt)
        self.assertEqual(job.objects.read(turn["report"]).decode().strip(), body.strip())

    def test_a_later_decision_does_not_turn_the_notice_into_a_report(self):
        job = self.job(TEAM, {("lead", 1): done("assign", workers=["writer"]),
                              ("lead", 2): done("assign", workers=["reader"]),
                              "writer": done(text="[withheld]")})
        job.run()
        for lead in self.agents.of("lead")[1:]:
            self.assertNotIn(b"seen the last reports of writer", lead.prompt)
            self.assertIn(b"report of writer at event", lead.prompt)
        latest = job.state()["latest"]
        with self.assertRaises(Hold):
            reports.read(job, latest["writer"] | {"report": "../outside"})
        self.assertEqual(reports.read(job, latest["reader"]).visibility, "visible")

    def test_equal_markers_cannot_transfer_a_receipt(self):
        text = "[possible credential withheld]"
        job = self.job(TEAM, {
            ("lead", 1): done("assign", workers=["reader", "writer"]),
            "writer": done(text=text), "reader": done(text=text)})
        job.run()
        last = job.state()["latest"]
        a, b = last["reader"], last["writer"]
        self.assertEqual(a["report"], b["report"])
        with Journal(job.path, job.rules) as journal:
            pins = {event["seq"]: pin for event, pin in journal.events()}
        for role, seq, pin in (("reader", a["ended"], pins[b["ended"]]),
                               ("writer", a["ended"], pins[a["ended"]]),
                               ("reader", b["ended"], pins[b["ended"]]),
                               ("reader", 1, pins[1]), ("reader", 999, pins[a["ended"]])):
            with self.assertRaises(Hold):
                reports.withheld_origin(job, role, seq, pin)
        with self.assertRaises(Hold):
            reports.read(job, last["lead"])
