"""Lay out Markdown pipe tables without bars: a grid when it fits, else labelled records."""

from bisect import bisect_right
import re

from . import layout

_GAP = 2
_LABEL = 40  # Longer headers are listed once, and records then name the column number.
_SGR = re.compile(r"\x1b\[[0-9;]*m")
_RULE = re.compile(r":?-+:?")
_TOKEN = re.compile(r"\\.|`+|\|")
_TICKS = re.compile(r"`+")
# These begin another Markdown block, even when the line contains a pipe.
_BLOCK = re.compile(r"(?:[-*+]|[0-9]{1,9}[.)]|#{1,6})(?: |$)|>|~~~|```[^`]*$")


def _split(line):
    """Split at pipes outside code spans and escapes. None means there is no such pipe."""
    line = line.expandtabs().strip(" ")
    if "|" not in line:
        return None
    runs = {}
    for run in _TICKS.finditer(line):
        runs.setdefault(len(run[0]), []).append(run.start())
    parts, start, at = [], 0, 0
    while token := _TOKEN.search(line, at):
        at = token.end()
        if token[0] == "|":
            parts.append(line[start:token.start()])
            start = at
        elif token[0][0] == "`":
            closers = runs.get(len(token[0]), ())
            index = bisect_right(closers, token.start())
            if index < len(closers):
                at = closers[index] + len(token[0])
    if not parts:
        return None
    if not parts[0]:
        del parts[0]  # The outer pipe on the left. The one on the right adds no part.
    if line[start:]:
        parts.append(line[start:])
    return [part.replace("\\|", "|").strip(" ") for part in parts]


def _indent(line):
    line = line.expandtabs()
    return len(line) - len(line.lstrip(" "))


def _row(line):
    """Return the cells of a possible table row, or None."""
    if _indent(line) > 3 or _BLOCK.match(line.expandtabs().lstrip(" ")):
        return None
    return _split(line)


def _read(lines, start):
    """Return (next index, header, alignments, rows), or None unless a table starts here."""
    if start + 1 >= len(lines):
        return None
    rule = lines[start + 1]
    if "|" not in rule or "-" not in rule or rule.strip("|:- \t") or _indent(rule) > 3:
        return None
    rules = _split(rule)
    if not rules or not all(_RULE.fullmatch(cell) for cell in rules):
        return None
    header = _row(lines[start])
    if header is None or len(header) != len(rules):
        return None
    aligns = [(cell[0] == ":") + 2 * (cell[-1] == ":") for cell in rules]
    count, rows, at = len(header), [], start + 2
    while at < len(lines):
        row = _row(lines[at])
        if row is None:
            break
        while len(row) > count and not row[-1]:
            row.pop()
        if len(row) > count:  # Markdown would drop these. Keep them in the last column.
            row[count - 1:] = [" | ".join(row[count - 1:]).strip(" ")]
        rows.append(row)
        at += 1
    return at, header, aligns, rows


def _size(row):
    text = _SGR.sub("", row)
    return len(text) if text.isascii() else sum(map(layout.cells, text))


def _shape(text):
    """Cell width and the longest run between possible word breaks."""
    natural = longest = run = 0
    for char in text:
        size = layout.cells(char)
        natural += size
        run = 0 if char == " " or size == 2 else run + size
        longest = max(longest, run, size)
    return natural, longest


def _bold(row, styled):
    """Embolden a rendered row, also after each of its own resets."""
    return "\x1b[1m" + _SGR.sub("\\g<0>\x1b[1m", row) + "\x1b[0m" if styled and row else row


def _widths(header, rows, width, plain):
    """Protect data values before labels. Give extra space to the wordiest columns."""
    count = len(header)
    if width < 2 * count - 1:
        return None
    headings, words = zip(*(_shape(plain(text)) for text in header))
    natural = list(headings)
    minimum = [1] * count
    for row in rows:
        for index, text in enumerate(row):
            full, longest = _shape(plain(text))
            natural[index] = max(natural[index], full)
            minimum[index] = max(minimum[index], longest, min(full, 8))
    # Reduce the gap before giving up the grid. Neither a heading word
    # nor a data value should be split merely to keep columns side by side.
    widths = [max(m, h) for m, h in zip(minimum, words)]
    gap = _GAP if sum(widths) + _GAP * (count - 1) <= width else 1
    spare = width - gap * (count - 1) - sum(widths)
    if spare < 0:
        return None
    demand = [max(0, n - w) for n, w in zip(natural, widths)]
    remaining = sum(demand)
    for i, want in enumerate(demand):
        if want:
            extra = min(want, spare * want // remaining)
            widths[i] += extra
            spare -= extra
            remaining -= want
    # Don't bury the first data row under a whole paragraph of labels.
    return None if any(h > 3 * w for h, w in zip(headings, widths)) else (widths, gap)


def _grid(header, aligns, rows, widths, gap, wrap, styled):
    def render(row, bold=False):
        columns = [wrap(text, widths[index]) if text else [] for index, text in enumerate(row)]
        result = []
        for level in range(max(map(len, columns), default=0) or 1):
            line, used, left = "", 0, 0
            for index, column in enumerate(columns):
                text = column[level] if level < len(column) else ""
                if text:
                    size = _size(text)
                    spare = max(0, widths[index] - size)
                    shift = {2: spare, 3: spare // 2}.get(aligns[index], 0)
                    line += " " * (left + shift - used) + _bold(text, styled and bold)
                    used = left + shift + size
                left += widths[index] + gap
            result.append(line)
        return result

    result = render(header, True)
    result.append((" " * gap).join("-" * width for width in widths))
    tall = False
    for number, row in enumerate(rows):
        block = render(row)
        if number and (tall or len(block) > 1):
            result.append("")  # Only wrapped rows need a visible boundary.
        tall = len(block) > 1
        result.extend(block)
    return result


def _records(header, rows, width, plain, wrap, styled):
    def title(rendered):
        """Finish a label with a colon. Return its rows and the width of the last one."""
        rendered = list(rendered) or [""]
        size = _size(rendered[-1])
        if not _SGR.sub("", rendered[-1]).endswith(":"):
            if size < width:
                rendered[-1] += ":"
                size += 1
            else:
                rendered.append(":")
                size = 1
        return [_bold(row, styled) for row in rendered], size

    def field(label, text):
        names, size = label
        if not text:
            return names
        natural, longest = _shape(plain(text))
        hang = size + 1
        room = width - hang
        if len(names) == 1 and (
                0 < natural <= room or hang <= width // 3 and longest <= room):
            first, *rest = wrap(text, max(2, room)) or [""]
            return [names[0] + " " + first, *(" " * hang + row for row in rest)]
        pad = " " * (2 if width >= 8 else 0)
        return names + [pad + row for row in wrap(text, width - len(pad))]

    labels, result = [], []
    for number, text in enumerate(header, 1):
        # Repeating a huge header in every record could multiply the size of the message.
        large = len(rows) > 1 and (len(text) > 5 * _LABEL or _size(plain(text)) > _LABEL)
        if text and not large:
            labels.append(title(wrap(text, max(2, width - 1))))
        else:
            labels.append(title(layout.fold(f"#{number}", width)))
        if large:
            result.extend(field(labels[-1], text))
    for number, row in enumerate(rows or [[]]):
        if result:
            result.append("")
        if not number:  # The first record shows every column, even one that is always empty.
            row = row + [""] * (len(header) - len(row))
        shown = [index for index, text in enumerate(row) if text or not number]
        for index in shown or [0]:
            result.extend(field(labels[index], row[index] if row else ""))
    return result


def table(lines, start, width, plain, wrap, styled):
    """Render the table at a possible header line as (next line index, rows), or return None.

    plain(text) removes inline formatting, and wrap(text, columns)
    renders it in rows. A line without a pipe ends the table, so prose is never absorbed."""
    found = _read(lines, start)
    if found is None:
        return None
    after, header, aligns, rows = found
    width = max(2, width)
    pad = " " * min(_indent(lines[start]), width // 4)
    width -= len(pad)
    grid = _widths(header, rows, width, plain)
    if grid:
        result = _grid(header, aligns, rows, *grid, wrap, styled)
    else:
        result = _records(header, rows, width, plain, wrap, styled)
    return after, [pad + row if row else "" for row in result]
