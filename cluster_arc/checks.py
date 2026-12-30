"""Validators shared by every plan, event and return. Each one raises Hold."""
import re

from .records import canonical, require


def fields(value, required, optional=()):
    """Require a mapping with exactly the expected keys."""
    require(type(value) is dict and set(required) <= value.keys()
            and value.keys() <= {*required, *optional}, "Unexpected or missing fields")
    return value


def text(value, limit):
    require(type(value) is str and value.strip() and "\0" not in value
            and len(value.encode()) <= limit, "Empty or oversized text")
    return value


def name(value):
    """A role, step or result label. Safe in a file name and in a reply line."""
    require(type(value) is str and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value),
            "Use a lowercase name with letters, digits, hyphens or underscores")
    return value


def label(value):
    """A caller's request ID. Safe in a file name."""
    require(type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value),
            "Use an ID of up to 64 letters, digits, dots, hyphens or underscores")
    return value


def pin(value):
    require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value), "Invalid digest")
    return value


def count(value, minimum=0):
    require(type(value) is int and minimum <= value < 2**63, "Invalid number")
    return value


def settings(value):
    """Runtime settings are opaque here. The adapter must report the same ones back."""
    require(type(value) is dict and value and len(canonical(value)) <= 16 << 10,
            "Expected runtime settings")
    return value
