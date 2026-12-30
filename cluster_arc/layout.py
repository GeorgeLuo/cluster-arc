"""Lay out sanitized messages for people. Meaning never depends on color or width."""

from functools import lru_cache
import os
import re
import unicodedata

# Headings start in the first column. Indented message lines cannot pass for one.
INDENT = " " * 4
_WIDEST = 100
# Red reads as an error and blue is faint on many dark themes. Colors repeat after four.
_HUES = "1;36", "1;33", "1;35", "1;32"
_BOLD = "1"
_LEAD = re.compile(r"( *)((?:[-*+\u2022]|[0-9]{1,3}[.)]) +)?")


def clock(time):
    """Shorten a normalized UTC time by whole groups of three zeros, without rounding."""
    base, fraction = time.removesuffix("Z").split(".")
    while fraction.endswith("000"):
        fraction = fraction[:-3]
    return base.replace("T", " ") + ("." + fraction if fraction else "") + "Z"


@lru_cache(maxsize=4096)
def cells(char):
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def fold(line, width):
    """Split one source line into rows, aligned under its indentation or list marker.

    Only spaces at a break are dropped. A word longer than a row is cut."""
    indent, marker = _LEAD.match(line).groups("")
    pad = indent[:width // 2]
    hang = pad + " " * len(marker)
    if len(hang) > width // 2:
        hang = pad
    rows = []
    start = i = len(indent)
    first = start + len(marker)  # Never leave a list marker alone on its row.
    used, soft, previous = len(pad), None, 0
    while i < len(line):
        size = cells(line[i])
        if i > first and size and (" " in line[i - 1:i + 1] or 2 in (size, previous)):
            soft = i
        if used + size > width and i > start:
            cut = soft or i
            rows.append(pad + line[start:cut].rstrip(" "))
            while cut < len(line) and line[cut] == " ":
                cut += 1
            start = i = first = cut
            pad, used, soft = hang, len(hang), None
            continue
        used += size
        previous = size
        i += 1
    if start < len(line) or not rows:
        rows.append(pad + line[start:])
    return rows


def heading(parts, width=None, styled=False):
    """Join (text, style) parts, moving whole parts to an indented row as needed."""
    result, used = "", 0
    for text, style in parts:
        if used and width is not None and used + 2 + len(text) > width:
            result += "\n" + INDENT
            used = len(INDENT)
        elif used:
            result += "  "
            used += 2
        used += len(text)
        result += f"\x1b[{style}m{text}\x1b[0m" if styled and style else text
    return result


def body(text, width=None):
    """Indent every row with text. Blank lines are empty, and outer ones are dropped."""
    rows = []
    for line in text.split("\n"):
        if not line.strip():
            rows.append("")
        elif width is None:
            rows.append(INDENT + line)
        else:
            room = max(2, width - len(INDENT))
            rows.extend(INDENT + row for row in fold(line.expandtabs(), room))
    return "\n".join(rows).strip("\n")


def entry(msg, late, width=None, hue=None):
    """Render one self-contained message. A hue also enables bold marks."""
    final = msg.phase == "final"
    parts = [(clock(msg.time), None), (msg.stream + "/" + msg.role, hue)]
    recipient = getattr(msg, "recipient", None)
    if recipient:
        parts.extend([("-> " + recipient, hue), (msg.handoff, None)])
    if final or not recipient:
        parts.append(("FINAL" if final else msg.phase, _BOLD if final else None))
    if late:
        parts.append(("LATE", _BOLD))
    for name in ("segment", "turn", "step"):
        value = getattr(msg, name)
        if value is not None:
            parts.append((f"{name} {value}", None))
    return heading(parts, width, hue is not None) + "\n\n" + body(msg.text, width)


class Terminal:
    """Wrap only on a terminal. A pipe can opt in to color independently."""

    def __init__(self, out, color="auto"):
        self.out = out
        self.color = color
        self.hues = {}

    def style(self, stream, role):
        style = {}
        tty = False
        try:
            tty = self.out.isatty()
            if tty:
                # Recheck for resizes. Leave a spare column for eager wrapping.
                columns = os.get_terminal_size(self.out.fileno()).columns
                if columns > 0:
                    style["width"] = min(columns - 1, _WIDEST)
        except (AttributeError, OSError, ValueError):
            pass
        auto = tty and os.environ.get("TERM", "dumb") != "dumb"
        if not os.environ.get("NO_COLOR") and (
                self.color == "always" or self.color == "auto" and auto):
            style["hue"] = self.hues.setdefault((stream, role), _HUES[len(self.hues) % len(_HUES)])
        return style
