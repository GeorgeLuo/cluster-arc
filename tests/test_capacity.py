"""One-use transfers on synthetic attempts. No external actions."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cluster_arc.capacity import Store, exhaustion, key, offer, verify
from cluster_arc.records import Hold, Pending, canonical, digest, exclusive


def example(role="editor", clock=100):
    primary = dict(adapter="first", model="blue", effort="medium", seat=digest("main"))
    alternate = dict(adapter="second", model="green", effort="medium", seat=digest(role))
    attempt = dict(action=digest(1), role=role, assignment=digest(2), request=digest(3),
                   scope=digest(4), initial=digest(5), checkpoint=digest(6), runtime=primary,
                   instance=digest(7), seal=digest(8))
    proof = dict(attempt=digest(attempt), evidence=digest(9), ended=clock, expires=clock+40,
                 exit=1, verified=True, settled=True, success=False,
                 limit=dict(resource="five_hour", status="rejected", reset=clock+40))
    return attempt, proof, alternate


def returned(ticket, taken, instance="fresh"):
    return dict(claim=digest(taken), runtime=ticket["backup"], instance=digest(instance),
                scope=ticket["attempt"]["scope"], before=taken["checkpoint"], after=digest(10),
                seal=digest(11), verified=True, settled=True, success=True, exit=0)


class Transfers(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = Store(self.folder)
        self.ticket = offer(*example())
        self.slot = self.ticket["slot"]
        self.seat = self.folder / self.slot
        self.base = self.ticket["attempt"]["checkpoint"]

    def take(self):
        self.assertTrue(self.store.publish(self.ticket, at=100))
        return self.store.take(self.ticket, at=101, checkpoint=self.base)

    def test_strict_structured_credits(self):
        a, p, b = example()
        limit = dict(resource="credits", status="rejected", remaining=0)
        self.assertEqual(exhaustion(limit, p["ended"]), "credits")
        self.assertEqual(offer(a, p | dict(limit=limit), b)["slot"], self.slot)
        for change in (dict(remaining=None), dict(remaining=1), dict(remaining=False),
                       dict(remaining=0.0), dict(status="warning"), dict(status="unauthorized"),
                       dict(resource="budget"), dict(error="credits"), dict(reset=999)):
            self.assertIsNone(exhaustion(limit | change, p["ended"]))

    def test_only_the_terminal_limit_counts(self):
        _, p, _ = example()
        limit = p["limit"]
        self.assertEqual(exhaustion(limit, 100), "five_hour")
        for data in (None, False, {}, "out of credits", [limit], limit | dict(reset=True),
                     limit | dict(reset=100), limit | dict(reset=101.0), limit | dict(reset=2**63),
                     limit | dict(resource="requests"), limit | dict(status="allowed"),
                     limit | dict(remaining=0)):
            self.assertIsNone(exhaustion(data, 100))
        self.assertIsNone(exhaustion(limit, False))

    def test_matching_verified_failure_required(self):
        a, p, b = example()
        for k, v in (("exit", True), ("exit", -1), ("exit", 0), ("exit", 256),
                     ("verified", 1), ("success", None), ("success", True), ("settled", False),
                     ("attempt", digest(0)), ("ended", True), ("expires", 141),
                     ("expires", 100), ("evidence", None), ("limit", {})):
            with self.subTest(k=k), self.assertRaises(Hold):
                offer(a, p | {k:v}, b)

    def test_no_retarget_or_transfer_to_self(self):
        a, p, b = example()
        for field in ("role", "action", "request", "scope", "assignment", "initial", "checkpoint",
                      "seal", "instance"):
            with self.assertRaises(Hold):
                offer(a | {field:digest("changed")}, p, b)
        for change in (dict(adapter="first"), dict(seat=a["runtime"]["seat"]),
                       dict(effort=""), dict(model=None), dict(extra=True)):
            with self.assertRaises(Hold):
                offer(a, p, b | change)

    def test_freezes_caller_owned_records(self):
        a, p, b = example()
        value = offer(a, p, b)
        p["limit"]["status"] = "allowed"
        a["runtime"].clear()
        b.clear()
        self.assertEqual(value, self.ticket)

    def test_offer_and_claim_are_time_bounded(self):
        for t in (None, True, 99, 140, 144):
            with self.assertRaises(Hold):
                self.store.publish(self.ticket, at=t)
        self.store.publish(self.ticket, at=139)
        with self.assertRaises(Hold):
            self.store.take(self.ticket, at=140, checkpoint=self.base)
        self.assertIsNone(self.store.inspect(self.slot)[1])

    def test_resume_reconciles_exact_receipt(self):
        self.assertIsNone(self.store.inspect(self.slot))
        self.assertIsNone(self.store.outstanding())
        claim = self.take()
        other = Store(self.folder)
        self.assertEqual(other.outstanding(), (self.ticket, claim, None))
        self.assertFalse(other.publish(self.ticket, at=101))
        self.assertEqual(other.inspect(self.slot), (self.ticket, claim, None))
        data = returned(self.ticket, claim)
        pin = other.finish(self.ticket, data)
        self.assertEqual(self.store.finish(self.ticket, data), pin)
        self.assertIsNone(other.outstanding())
        self.assertEqual(pin, digest(data))
        self.assertEqual(self.store.inspect(self.slot), (self.ticket, claim, data))
        with self.assertRaises(Hold):
            other.take(self.ticket, at=102, checkpoint=self.base)
        with self.assertRaises(Hold):
            self.store.finish(self.ticket, data | dict(after=digest("other")))

    def test_different_profile_cannot_replace_pending_offer(self):
        a, p, b = example()
        self.store.publish(self.ticket, at=100)
        with self.assertRaises(Hold):
            self.store.publish(offer(a, p, b | {"model":"another"}), at=100)
        with self.assertRaises(Hold):
            self.store.take(self.ticket, at=100, checkpoint=a["initial"])

    def test_return_bound_to_actual_runtime_and_preimage(self):
        claim = self.take()
        data = returned(self.ticket, claim)
        for change in (dict(claim=digest(1)), dict(exit=False), dict(verified=1),
                       dict(settled=0), dict(scope=digest(0)), dict(success=False),
                       dict(runtime=example()[0]["runtime"]), dict(instance=digest(7)),
                       dict(before=self.ticket["attempt"]["initial"]), dict(seal=digest(8)),
                       dict(extra="unknown")):
            with self.assertRaises(Hold):
                self.store.finish(self.ticket, data | change)
        for k in claim:
            altered = claim | {k:999}
            with self.assertRaises(Hold):
                verify(self.ticket, altered, data | dict(claim=digest(altered)))
        self.assertIsNone(self.store.inspect(self.slot)[2])

    def test_one_writer_across_grouped_roles(self):
        claim = self.take()
        second = offer(*example("writer"))
        self.assertNotEqual(second["slot"], self.slot)
        with self.assertRaises(Hold):
            self.store.publish(second, at=102)
        self.store.finish(self.ticket, returned(self.ticket, claim))
        self.store.publish(second, at=103)
        other = self.store.take(second, at=104, checkpoint=self.base)
        with self.assertRaises(Hold):
            self.store.finish(second, returned(second, other))
        self.store.finish(second, returned(second, other, instance="another"))

    def test_read_only_completed_result_never_takes_a_lock(self):
        claim = self.take()
        with self.assertRaises(Hold):
            self.store.completed(self.slot)
        result = returned(self.ticket, claim)
        self.store.finish(self.ticket, result)
        with exclusive(self.folder / "transfer.lock"):
            self.assertEqual(self.store.completed(self.slot), (self.ticket, claim, result))
        with self.assertRaises(Hold):
            self.store.completed("../")

    def test_primary_cannot_be_another_assignments_backup(self):
        taken = self.take()
        self.store.finish(self.ticket, returned(self.ticket, taken))
        attempt, proof, backup = example("painter")
        attempt["instance"] = digest("fresh")
        proof["attempt"] = digest(attempt)
        with self.assertRaises(Hold):
            self.store.publish(offer(attempt, proof, backup), at=102)
        attempt["instance"] = digest("another-primary")
        proof["attempt"] = digest(attempt)
        next_ticket = offer(attempt, proof, backup)
        self.store.publish(next_ticket, at=103)
        second = self.store.take(next_ticket, at=104, checkpoint=self.base)
        with self.assertRaises(Hold):
            self.store.finish(next_ticket, returned(next_ticket, second, instance=7))
        self.store.finish(next_ticket, returned(next_ticket, second, instance="another-backup"))

    def test_interrupted_claim_does_not_reissue(self):
        self.store.publish(self.ticket, at=100)
        with patch("cluster_arc.capacity.store.put", side_effect=OSError("stop")):
            with self.assertRaises(OSError):
                self.store.take(self.ticket, at=101, checkpoint=self.base)
        with self.assertRaises(Hold):
            Store(self.folder).take(self.ticket, at=101, checkpoint=self.base)

    def test_missing_claim_blocks_late_result(self):
        taken = self.take()
        (self.seat / "claim").unlink()
        with self.assertRaises(Hold):
            self.store.finish(self.ticket, returned(self.ticket, taken))

    def test_snapshot_is_scoped_and_isolated(self):
        claim = self.take()
        snapshot = self.store.entries()
        self.assertEqual(snapshot, ((self.ticket, claim, None),))
        snapshot[0][0].clear()
        self.assertEqual(self.store.outstanding()[0], self.ticket)
        with self.assertRaises(Hold):
            self.store.completed(digest("missing"))
        (self.seat / "taken" / "extra").write_bytes(b"unexpected")
        with self.assertRaises(Hold):
            self.store.entries()

    def test_lock_is_nonblocking(self):
        with exclusive(self.folder / "transfer.lock"), self.assertRaises(Pending):
            self.store.publish(self.ticket, at=100)
        self.assertIsNone(self.store.inspect(self.slot))

    def test_reject_changed_claim(self):
        taken = self.take()
        target = self.seat / "claim"
        target.unlink()
        target.write_bytes(canonical(taken | dict(at=141)) + b"\n")
        with self.assertRaises(Hold):
            self.store.inspect(self.slot)

    def test_symlink_is_not_a_ticket(self):
        self.take()
        target = self.seat / "ticket"
        target.unlink()
        target.symlink_to(self.seat / "claim")
        with self.assertRaises(Hold):
            self.store.inspect(self.slot)

    def test_foreign_slot_and_invalid_keys(self):
        self.take()
        self.seat.rename(self.folder / digest("foreign"))
        with self.assertRaises(Hold):
            self.store.inspect(self.slot)
        with self.assertRaises(Hold):
            self.store.inspect("../")
        with self.assertRaises(Hold):
            key("x", "writer")
        changed = copy.deepcopy(self.ticket)
        changed["slot"] = digest("foreign")
        with self.assertRaises(Hold):
            self.store.publish(changed, at=100)
