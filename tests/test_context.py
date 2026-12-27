import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc import Hold
from cluster_arc.cli import parse, run
from cluster_arc.records import canonical, load
from cluster_arc.runtime import initialize, open_run
from test_runtime import file_plan, returned


def resolution(intent, item, evidence="Table headings match appendix B"):
    delivery = intent["assignment"]["suffix"]["context"]["delivery"]
    return dict(delivery=delivery, items=[dict(id=item["id"], evidence=evidence)])


class Messages(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "job"
        plan = file_plan()
        plan["steps"]["outline"]["routes"]["failed"] = "outline"
        initialize(self.root, plan)
        self.job = self.enterContext(open_run(self.root))
        self.job.control("resume")

    def command(self, op, *args):
        return run(parse([op, str(self.root), *args]))

    def pending(self):
        self.assertTrue(self.job.execute(once=True)["pending"])
        return self.job.db.replay()["intent"]

    def request(self, intent):
        return self.root / "work" / intent["id"] / "request.json"

    def test_targeted_delivery_reopen_and_manual_history(self):
        with patch("sys.stdin", io.StringIO("Check the table headings.")):
            first = self.command("context-add", "author", "--reason", "-")
        second = self.command("context-add", "editor", "--reason", "Check the caption.")
        intent = self.pending()
        body = self.request(intent).read_bytes()
        self.assertIn(first["text"].encode(), body)
        self.assertNotIn(second["text"].encode(), body)
        self.assertNotIn(first["text"], str(self.job.status()))
        self.job.drain()
        third = self.command("context-add", "author", "--reason", "Check the index.")
        with open_run(self.root) as reopened:
            reopened.control("resume")
            self.assertEqual(reopened.execute(once=True)["intent"]["id"], intent["id"])
            self.assertEqual(self.request(intent).read_bytes(), body)
            reopened.receive(canonical(returned(intent)))
            reopened.execute(once=True)
            reopened.execute(once=True)
            middle = reopened.history()["recent"][-1]["id"]
            prompt = load(self.request({"id": middle}))["prompt"]
            self.assertIn(second["text"], prompt)
            self.assertNotIn(first["text"], prompt)
        self.command("context-clear", third["id"], "--reason", "Handled by operator")
        next_intent = self.pending()
        details = next_intent["assignment"]["suffix"]["context"]
        self.assertEqual([item["id"] for item in details["items"]], [first["id"]])
        self.assertNotEqual(details["delivery"], resolution(intent, first)["delivery"])
        items = {item["id"]: item for item in self.command("context-list", "author", "--all")}
        self.assertEqual(items[third["id"]]["resolution"]["source"], "operator")
        self.assertIsNone(items[first["id"]]["resolution"])
        self.assertNotIn(first["text"], str(self.job.history()))

    def test_prepared_without_items_is_immutable(self):
        intent = self.pending()
        self.command("context-add", "author", "--reason", "Check the title.")
        self.job.control("pause")
        self.request(intent).unlink()
        self.job.restore(intent["id"], "Confirmed no external request")
        self.assertNotIn("context", load(self.request(intent))["prompt"])
        self.job.control("resume")
        self.job.receive(canonical(returned(intent)))
        self.job.execute(once=True)
        self.job.execute(once=True)
        self.assertIn("Check the title.", load(self.request(self.pending()))["prompt"])

    def test_only_matching_committed_success_closes_delivered_item(self):
        item = self.job.messages("context-add", "author", "Check the table headings.")
        other = self.job.messages("context-add", "author", "Verify footnotes.")
        intent = self.pending()
        claim = resolution(intent, item)
        raw = canonical(returned(intent, context_resolution=claim))
        self.job.receive(raw)
        self.job.receive(raw)
        with patch.object(self.job.db, "record", side_effect=OSError), self.assertRaises(OSError):
            self.job.execute(once=True)
        self.assertTrue((self.root / "context/resolutions").is_dir())
        self.assertEqual(len(self.command("context-list")), 2)
        self.job.drain()
        with open_run(self.root) as reopened:
            reopened.control("resume")
            reopened.execute(once=True)
            self.assertTrue(reopened.verify()["verified"])
        self.assertEqual([m["id"] for m in self.command("context-list")], [other["id"]])
        history = {m["id"]: m for m in self.command("context-list", "--all")}
        self.assertEqual(history[item["id"]]["resolution"]["evidence"], claim["items"][0]["evidence"])
        with self.assertRaises(Hold):
            self.job.receive(raw)

    def test_untrusted_unrelated_failed_or_stale_claim_cannot_clear(self):
        first = self.job.messages("context-add", "author", "Check the headings.")
        other = self.job.messages("context-add", "editor", "Verify the figures.")
        intent = self.pending()
        late = self.job.messages("context-add", "author", "Check the index.")
        claim = resolution(intent, first)
        result = returned(intent, context_resolution=claim)
        for override in (
            dict(identity=result["identity"] | {"role": "editor"}), dict(outcome="failed"),
            dict(id="wrong"), dict(assignment="wrong"),
            dict(context_resolution=resolution(intent, late)),
            dict(context_resolution=resolution(intent, other)),
            dict(context_resolution=resolution(intent, first, "done")),
            dict(context_resolution=claim | {"items": claim["items"] * 2}),
            dict(context_resolution=claim | {"delivery": "other"}),
        ):
            with self.assertRaises(Hold):
                self.job.receive(canonical(result | override))
        self.assertFalse((self.request(intent).parent / "return.json").exists())
        self.job.receive(canonical(returned(intent, outcome="failed")))
        self.job.execute(once=True)
        retry = self.pending()
        with self.assertRaises(Hold):
            self.job.receive(canonical(returned(retry, context_resolution=claim)))
        self.assertEqual(len(self.command("context-list")), 3)

    def test_limits_and_private_records(self):
        for target, text in (("unknown", "text"), ("author", ""), ("author", "x" * 2049)):
            with self.assertRaises(Hold):
                self.job.messages("context-add", target, text)
        item = self.job.messages("context-add", "author", "Check appendix B.")
        self.pending()
        for path in (self.root / "context").rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o077, 0)
        with self.assertRaises(Hold):
            self.command("context-clear", "../" + item["id"])


    def test_preparation_survives_failure_before_intent_commit(self):
        item = self.job.messages("context-add", "author", "Check appendix A.")
        with patch.object(self.job.db, "record", side_effect=OSError), self.assertRaises(OSError):
            self.job.execute(once=True)
        self.assertIsNone(self.job.db.replay()["intent"])
        self.job.messages("context-clear", item["id"], "Handled elsewhere")
        late = self.job.messages("context-add", "author", "Inspect appendix C.")
        intent = self.pending()
        self.assertIn(item["text"], load(self.request(intent))["prompt"])
        self.assertNotIn(late["text"], load(self.request(intent))["prompt"])
        self.job.receive(canonical(returned(intent)))
        self.job.execute(once=True)
        self.job.execute(once=True)
        future = load(self.request(self.pending()))["prompt"]
        self.assertIn(late["text"], future)
        self.assertNotIn(item["text"], future)

    def test_queued_item_alone_prevents_reinitializing_lost_journal(self):
        root = self.root.parent / "queued"
        initialize(root)
        with open_run(root) as job:
            job.messages("context-add", "author", "Check appendix A.")
        journal = root / "journal.sqlite"
        journal.unlink()
        with self.assertRaises(Hold):
            initialize(root)
        self.assertFalse(journal.exists())


    def test_delivery_timing_does_not_repeat_private_content(self):
        early = self.job.messages("context-add", "author", "Inspect chart one.")
        with patch("cluster_arc.journal.now", return_value="2030-01-01T01:30:00+00:00"):
            intent = self.pending()
        with patch("cluster_arc.context.now", return_value="2030-01-01T01:30:01+00:00"):
            late = self.job.messages("context-add", "author", "Inspect chart two.")
            other = self.job.messages("context-add", "editor", "Inspect chart three.")
        seq = self.job.status()["seq"]
        first = self.command("context-trace")
        rows = {row["id"]: row for row in first["items"]}
        self.assertEqual(rows[early["id"]]["state"], "prepared")
        self.assertEqual(rows[late["id"]]["state"], "deferred")
        self.assertEqual(rows[late["id"]]["deferred"], [seq])
        self.assertEqual(rows[other["id"]]["state"], "queued")
        self.assertNotIn("chart", str(first))
        self.job.drain()
        self.assertTrue(self.command("context-trace")["paused"])
        self.job.control("resume")
        self.assertEqual(self.pending()["id"], intent["id"])
        claim = resolution(intent, early)
        self.job.receive(canonical(returned(intent, context_resolution=claim)))
        self.assertEqual(self.command("context-trace")["items"], first["items"])
        with patch("cluster_arc.journal.now", return_value="2030-01-01T01:31:00+00:00"):
            self.job.execute(once=True)
        second = self.command("context-trace", "author", "--all")
        self.assertNotIn("appendix", str(second))
        rows = {row["id"]: row for row in second["items"]}
        self.assertEqual(set(rows), {early["id"], late["id"]})
        self.assertEqual(rows[early["id"]]["closed_by"], "recipient")
        self.assertEqual(rows[early["id"]]["state"], "closed")
        self.assertEqual([a["verified_return"] for a in rows[early["id"]]["activations"]], [True])
        self.assertEqual(rows[late["id"]]["state"], "queued")
        self.assertEqual(rows[late["id"]]["deferred"], [seq])
        self.job.execute(once=True)
        self.pending()
        current = self.command("context-trace", "author")["items"]
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]["state"], "prepared")
        self.assertEqual(current[0]["id"], late["id"])
        self.assertNotEqual(current[0]["activations"][0]["intent"], seq)

    def test_missing_or_tampered_evidence_cannot_claim_verified_return(self):
        self.job.messages("context-add", "author", "Check the references.")
        intent = self.pending()
        self.job.receive(canonical(returned(intent)))
        self.job.execute(once=True)
        request = self.request(intent)
        request.chmod(0o600)
        request.write_bytes(b"changed")
        with self.assertRaises(Hold):
            self.command("context-trace")

    def test_failed_return_is_never_a_verified_success_or_a_clear(self):
        self.job.messages("context-add", "author", "Check the references.")
        intent = self.pending()
        self.job.receive(canonical(returned(intent, outcome="failed")))
        self.job.execute(once=True)
        row = self.command("context-trace")["items"][0]
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["closed_by"])
        self.assertFalse(row["activations"][0]["verified_return"])
        self.pending()
        self.assertEqual(len(self.command("context-trace")["items"][0]["activations"]), 2)

    @patch("cluster_arc.context.now", return_value="2025-06-02T16:20:00+00:00")
    @patch("cluster_arc.journal.now", return_value="2025-06-02T16:20:00+00:00")
    def test_same_second_receipt_order_and_legacy_uncertainty(self, *_):
        intent = self.pending()
        first_seq = self.job.status()["seq"]
        self.job.control("pause")
        new = self.job.messages("context-add", "author", "New message.")
        legacy = self.job.context.add("author", "Preexisting message format.")
        self.assertEqual(new["timing"]["state"], "deferred")
        self.assertEqual(new["timing"]["receipt"], self.job.status()["receipt"])
        self.job.control("resume")
        self.job.receive(canonical(returned(intent)))
        self.job.execute(once=True)
        rows = {i["id"]: i for i in self.command("context-trace")["items"]}
        self.assertEqual(rows[new["id"]]["deferred"], [first_seq])
        self.assertEqual(rows[legacy["id"]]["deferred"], [])

    def test_inconsistent_timing_does_not_claim_a_delivery(self):
        self.job.context.add("author", "Wrong run.",
                             timing={"seq": 1, "state": "queued", "receipt": "wrong"})
        with self.assertRaises(Hold):
            self.command("context-trace")
