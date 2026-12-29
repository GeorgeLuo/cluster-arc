import unittest

from cluster_arc import Hold
from cluster_arc.usage import aggregate, counts, normalize


def cumulative(session, **total):
    return dict(scope="cumulative", session=session, total=total)


class Usage(unittest.TestCase):
    def test_cumulative_is_differenced_and_cache_is_inside_input(self):
        first = cumulative("alpha", input=350, cache_read=200, output=12)
        second = cumulative("alpha", input=420, cache_read=255, output=21)
        self.assertEqual(normalize(first)["status"], "no_baseline")
        self.assertIsNone(normalize(first)["input"])
        row = normalize(second, first)
        self.assertEqual((row["input"], row["cache_read"], row["output"]), (70, 55, 9))
        self.assertIsNone(row["cache_write"])
        self.assertIsNone(row["fresh"])
        self.assertEqual(normalize(second, second)["input"], 0)

    def test_session_switch_reset_missing_and_scope_break(self):
        start = cumulative("alpha", input=10, output=10)
        for report, status in (
            (cumulative("beta", input=90), "session_changed"),
            (cumulative("alpha", input=9, output=18), "reset"),
            (dict(start, reset=True), "reset"),
            (None, "missing"),
        ):
            with self.subTest(status=status):
                result = normalize(report, start)
                self.assertEqual(result["status"], status)
                self.assertIsNone(result["input"])
                self.assertIsNone(result["output"])
        previous = dict(scope="delta", total={"input": 7})
        self.assertEqual(normalize(start, previous)["status"], "no_baseline")

    def test_samples_and_covering_total_count_once(self):
        rows = [
            {"fresh": 5, "cache_read": 12, "cache_write": 2, "output": 1},
            {"fresh": 6, "cache_read": 9, "cache_write": 1, "output": 3},
        ]
        report = dict(scope="delta", samples=rows, total={"input": 35, "output": 4})
        result = normalize(report)
        self.assertEqual(result, dict(input=35, output=4, fresh=11, cache_read=21,
                                      cache_write=3, status="delta"))
        with self.assertRaises(Hold):
            normalize(dict(report, total={"input": 36}))

    def test_missing_fields_are_not_zero_or_implicit_cache_hits(self):
        report = dict(scope="delta", samples=[{"fresh": 4}, {"fresh": 5, "output": 0}])
        row = normalize(report)
        self.assertEqual(row["fresh"], 9)
        for key in ("input", "cache_read", "cache_write", "output"):
            self.assertIsNone(row[key])
        self.assertIsNone(aggregate([row, normalize(None)])["fresh"])
        self.assertIsNone(aggregate([])["output"])
        self.assertEqual(counts({"input": 8, "cache_read": 0, "cache_write": 2})["fresh"], 6)

    def test_partial_delta_cannot_exceed_its_total(self):
        for sample, total in (
            ({"input": 12}, {"input": 4}),
            ({"cache_read": 8}, {"cache_read": 3}),
            ({"fresh": 7, "cache_write": 2}, {"input": 8}),
            ({"output": 2}, {"output": 1}),
        ):
            with self.subTest(sample=sample), self.assertRaises(Hold):
                normalize(dict(scope="delta", samples=[sample, {}], total=total))
        self.assertEqual(normalize(dict(scope="delta", samples=[{"input": 12}, {}],
                                        total={"input": 21}))["input"], 21)

    def test_partial_fields_still_constrain_other_counters(self):
        for samples, total in (
            ([{"input": 10, "cache_read": 7}, {}], {"input": 12, "fresh": 6}),
            ([{"input": 10, "cache_write": 7}, {"fresh": 1}], {"fresh": 7}),
            ([{"input": 10, "cache_read": 2, "fresh": 3}, {}], {"cache_write": 2}),
        ):
            with self.subTest(total=total), self.assertRaises(Hold):
                normalize(dict(scope="delta", samples=samples, total=total))
        result = normalize(dict(scope="delta", samples=[{"input": 10, "cache_read": 7}, {}],
                                total={"input": 12, "fresh": 5}))
        self.assertIsNone(result["cache_read"])

    def test_cumulative_pairs_with_different_missing_fields(self):
        prior = cumulative("sample", input=10, fresh=8)
        impossible = normalize(cumulative("sample", input=13, cache_read=7), prior)
        self.assertEqual(impossible["status"], "reset")
        self.assertIsNone(impossible["input"])
        possible = normalize(cumulative("sample", input=13, cache_read=5), prior)
        self.assertEqual(possible["status"], "difference")
        self.assertEqual(possible["input"], 3)
        self.assertIsNone(possible["cache_read"])
        self.assertIsNone(possible["fresh"])

    def test_malformed_reports_fail_closed(self):
        for report in (
            [],
            {"total": {"input": 1}},
            {"scope": "delta"},
            {"scope": "delta", "samples": []},
            {"scope": "delta", "total": {}, "cost": 1},
            {"scope": "delta", "samples": [{"output": 1}], "total": {"output": 2}},
            {"scope": "delta", "total": {"input": 9, "fresh": 1, "cache_read": 1, "cache_write": 1}},
            {"scope": "delta", "total": {"input": True}},
            {"scope": "delta", "total": {"input": 1, "cache_read": 2}},
            {"scope": "delta", "total": {"output": -1}},
            {"scope": "delta", "total": {"cached": 1}},
            {"scope": "cumulative", "total": {}},
            {"scope": "cumulative", "session": "a", "total": {}, "samples": [{}]},
        ):
            with self.subTest(report=report), self.assertRaises(Hold):
                normalize(report)
        self.assertRaises(Hold, normalize, cumulative("a", input=1), [])


if __name__ == "__main__":
    unittest.main()
