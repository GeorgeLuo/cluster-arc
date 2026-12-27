"""Token counters supplied by trusted adapters.

'input' includes cache traffic. 'fresh' excludes reads and writes. Missing
measurements remain None, including in sums that span an unmeasured interval.
"""
from itertools import combinations

from .records import require

PARTS = ("fresh", "cache_read", "cache_write")
FIELDS = ("input", *PARTS, "output")
GROUPS = tuple(group for n in range(1, len(PARTS) + 1) for group in combinations(PARTS, n))


def counts(values):
    """Normalize one sample without guessing whether caching was used."""
    require(isinstance(values, dict) and values.keys() <= set(FIELDS), "Invalid counters")
    row = {key: values.get(key) for key in FIELDS}
    for n in row.values():
        require(n is None or (type(n) is int and n >= 0), "Invalid token count")
    parts = [row[k] for k in PARTS]
    total = row["input"]
    if total is not None:
        require(sum(n for n in parts if n is not None) <= total, "Inconsistent input")
        if None not in parts:
            require(sum(parts) == total, "Input counts disagree")
        if None not in parts[1:]:
            row["fresh"] = total - parts[1] - parts[2]
    elif None not in parts:
        row["input"] = sum(parts)
    return row


def aggregate(rows):
    """Sum known intervals. One missing sample makes that field unknown."""
    samples = list(rows)
    result = {}
    for key in FIELDS:
        column = [sample.get(key) for sample in samples]
        result[key] = sum(column) if column and None not in column else None
    return result


def _bounds(row, selected):
    """Smallest and largest possible sum for a subset of input counters."""
    low = sum(row[key] or 0 for key in selected)
    if all(row[key] is not None for key in selected):
        return low, low
    if row["input"] is None:
        return low, None
    other = [row[key] for key in PARTS if key not in selected]
    high = row["input"] - sum(value or 0 for value in other)
    return (high if None not in other else low), high


def _cover(samples, total):
    # Partial measurements still constrain each other. Check all seven
    # nonempty groups of fresh/read/write against the covering measurement.
    if not samples:
        return
    if total["output"] is not None:
        require(sum(row["output"] or 0 for row in samples) <= total["output"],
                "Output exceeds total")
    for selected in GROUPS:
        minimum, maximum = _bounds(total, selected)
        lows, highs = zip(*(_bounds(row, selected) for row in samples))
        require((maximum is None or sum(lows) <= maximum)
                and (None in highs or sum(highs) >= minimum), "Inconsistent input ranges")


def normalize(report, previous=None):
    """Return one interval and a reason. Pass a prior raw cumulative sample only
    when it is the immediately preceding verified observation of that session.

    A delta report may include both a list of samples and a covering total.
    Cumulative reports must have an explicit session identifier. Never add
    absolute session totals across turns.
    """
    unknown = counts({})
    if report is None:
        return dict(unknown, status="missing")
    require(isinstance(report, dict), "Invalid usage")
    scope = report.get("scope")
    if scope == "delta":
        require(report.keys() <= {"scope", "samples", "total"}
                and ("samples" in report or "total" in report), "Invalid delta fields")
        samples = report.get("samples", [])
        require(isinstance(samples, list) and ("samples" not in report or samples),
                "Missing samples")
        samples = [counts(item) for item in samples]
        interval = aggregate(samples)
        if "total" in report:
            covering = counts(report["total"])
            _cover(samples, covering)
            for field, total in covering.items():
                if total is not None:
                    require(interval[field] in (None, total), "Delta and total disagree")
                    interval[field] = total
        return dict(counts(interval), status="delta")

    current = _counter(report)
    if report.get("reset"):
        return dict(unknown, status="reset")
    require(previous is None or isinstance(previous, dict), "Invalid baseline")
    if previous is None or previous.get("scope") != "cumulative":
        return dict(unknown, status="no_baseline")
    before = _counter(previous)
    if previous["session"] != report["session"]:
        return dict(unknown, status="session_changed")
    # A counter can implicitly decrease even when that field is absent
    # from one report. No subset of cumulative input counters can shrink.
    for selected in GROUPS:
        minimum, _ = _bounds(before, selected)
        _, maximum = _bounds(current, selected)
        if maximum is not None and minimum > maximum:
            return dict(unknown, status="reset")
    interval = {}
    for key in FIELDS:
        a, b = before[key], current[key]
        if a is None or b is None:
            interval[key] = None
        elif b < a:
            return dict(unknown, status="reset")
        else:
            interval[key] = b - a
    return dict(counts(interval), status="difference")


def _counter(report):
    require(report.get("scope") == "cumulative" and "total" in report
            and report.keys() <= {"scope", "session", "total", "reset"}
            and isinstance(report.get("session"), str) and report["session"].strip()
            and type(report.get("reset", False)) is bool, "Invalid cumulative report")
    return counts(report["total"])
