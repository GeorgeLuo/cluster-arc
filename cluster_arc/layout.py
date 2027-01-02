"""Lay out sanitized messages for people. Meaning never depends on color or width."""

from functools import lru_cache
import os
import re
import unicodedata

# Headings start in the first column. Indented message lines cannot pass for one.
INDENT = " " * 4
MIN_WIDTH = len(INDENT) + 2  # room for at least one wide character
_FALLBACK = 100
# Red reads as an error and blue is faint on many dark themes. Colors repeat after four.
_HUES = "1;36", "1;33", "1;35", "1;32"
_BOLD = "1"
MARKER = r"(?:[-*+\u2022]|[0-9]{1,9}[.)]) +"
_LEAD = re.compile(rf"( *)({MARKER})?")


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
    # Even on very narrow displays allow a wide character after the indent.
    limit = min(width // 2, max(0, width - 2))
    pad = indent[:limit]
    hang = pad + " " * len(marker)
    if len(hang) > limit:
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
    """Keep each label together when possible, even if it needs its own row."""
    if width is not None:
        width = max(width, MIN_WIDTH)
    rows, line, used = [], "", 0
    for text, style in parts:
        if used and width is not None and used + 2 + len(text) > width:
            rows.append(line)
            line, used = INDENT, len(INDENT)
        elif used:
            line += "  "
            used += 2
        # All header fields are ASCII. Close each style before a line break.
        while text:
            room = width - used if width is not None else len(text)
            chunk, text = text[:room], text[room:]
            chunk = chunk.rstrip()
            line += f"\x1b[{style}m{chunk}\x1b[0m" if styled and style else chunk
            used += len(chunk)
            if text:
                rows.append(line)
                line, used = INDENT, len(INDENT)
                text = text.lstrip()
    return "\n".join([*rows, line])


def body(text, width=None, styled=False):
    """Indent every row with text. Blank lines are empty, and outer ones are dropped."""
    if width is None:
        rows = text.split("\n")
    else:
        from . import markdown
        rows = markdown.render(text, max(2, width - len(INDENT)), styled)
    return "\n".join(INDENT + row if row.strip() else "" for row in rows).strip("\n")


def title(msg, late, width=None, hue=None):
    """One message heading, including the route and provenance when available."""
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
    return heading(parts, width, hue is not None)


def entry(msg, late, width=None, hue=None):
    """Render one self-contained message. A hue also enables bold marks."""
    return title(msg, late, width, hue) + "\n\n" + body(msg.text, width, hue is not None)


class Terminal:
    """Choose dimensions at each entry, without reflowing the scrollback."""

    def __init__(self, out, color="auto", width=None):
        self.out = out
        self.color = color
        self.width = width
        self.hues = {}

    def style(self, stream, role):
        style = {}
        tty, width = False, self.width
        try:
            tty = self.out.isatty()
            if tty and width is None:
                # Leave a spare column for terminals that wrap eagerly.
                columns = os.get_terminal_size(self.out.fileno()).columns
                if columns > 0:
                    width = max(MIN_WIDTH, columns - 1)
        except (AttributeError, OSError, ValueError):
            pass
        if width is not None or tty or self.color == "always":
            style["width"] = width or _FALLBACK
        auto = tty and os.environ.get("TERM", "dumb") != "dumb"
        if not os.environ.get("NO_COLOR") and (
                self.color == "always" or self.color == "auto" and auto):
            style["hue"] = self.hues.setdefault((stream, role), _HUES[len(self.hues) % len(_HUES)])
        return style
