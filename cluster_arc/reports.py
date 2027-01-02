"""The visibility of a worker's settled return is independent of its completion."""
from dataclasses import dataclass, field

from .checks import pin
from .journal import Journal
from .records import Hold, require


@dataclass(frozen=True)
class Report:
    role: str
    number: int
    attempt: int
    sequence: int
    visibility: str
    text: str = field(repr=False)


def read(job, turn):
    """Project one settled worker return. A marker is never evidence of review."""
    from .messages import WITHHELD, visible_text

    require(turn.get("status") == "settled" and turn.get("choice") == "return",
            "Expected a settled worker return")
    text = visible_text(job.objects.read(pin(turn["report"])).decode())
    hidden = text.strip() in WITHHELD or text.strip() == "[withheld]"
    return Report(turn["role"], turn["number"], turn["attempt"], turn["ended"],
                  "withheld" if hidden else "visible", text)


def withheld_origin(job, role, sequence, receipt):
    """Bind an independent review to one withheld return, even after later turns.

    The marker digest can be identical across different jobs, roles and attempts.
    Get the expected receipt from a trusted review. No alternative body is read.
    """
    require(type(sequence) is int and sequence > 0, "Expected a return sequence")
    with Journal(job.path, job.rules) as journal:
        for row, actual, state in journal.walk():
            if state["seq"] != sequence:
                continue
            data = row["data"]
            require(actual == receipt and row["kind"] == "settle" and data["role"] == role,
                    "Different return at this receipt")
            turn = state["latest"][role]
            report = read(job, turn)
            require(report.visibility == "withheld" and report.sequence == sequence
                    and job.objects.load(data["evidence"])["attempt"] == turn["id"],
                    "Expected a withheld return and its evidence")
            return dict(role=role, number=report.number, attempt=report.attempt, sequence=sequence,
                        receipt=receipt, report=turn["report"], evidence=data["evidence"])
    raise Hold("Missing return at this sequence")
