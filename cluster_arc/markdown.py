"""Render a conservative Markdown subset as terminal rows.

Input is already sanitized. Styling only adds SGR codes, never changes the visible text.
Anything ambiguous or unfinished stays literal, except a fence, which runs to the end."""

import re

from . import layout, tables

# Emphasis flags equal the number of delimiters. Three means bold and italic.
_ITALIC, _BOLD, _CODE = 1, 2, 4
_SGR = (_BOLD, "1"), (_ITALIC, "3"), (_CODE, "36")
_RESET = "\x1b[0m"
_DIM = "2"
_ITEM = re.compile(" *" + layout.MARKER)
_HEADING = re.compile(r" {0,3}#{1,6} +(?=[^ ])")
_FENCE = re.compile(rf"( *(?:{layout.MARKER})*)(`{{3,}}(?=[^`]*$)|~{{3,}}) *(.*)")
_DELIMITER = re.compile(r"`+|\*+|_+")
# Bounding the length bounds the number of failed scans for a closing run.
_CLOSERS = {size: re.compile(rf"(?<!`)`{{{size}}}(?!`)") for size in range(1, 9)}


def _word(char):
    """Scripts without spaces put emphasis directly beside wide characters."""
    return char == "_" or char.isalnum() and layout.cells(char) == 1


def _opens(before, after):
    """Reject products, powers, globs, regular expressions and comment marks."""
    return bool(after[:1].strip()) and after[0] not in ".,;:/)]" and not (
        before and (_word(before) or before in ")]./"))


def _closes(before, after):
    return bool(before.strip()) and before not in "/(" and not (
        after and (_word(after[0]) or after[0] in "([/")
        or after[:1] == "." and after[1:] and _word(after[1]))


def _marks(text):
    """Find matched delimiters as sorted (start, end, style), with style 0 to close."""
    marks, opened, unclosed, end = [], {}, set(), 0
    while match := _DELIMITER.search(text, end):
        start, end = match.span()
        size = end - start
        before, after = text[start - 1:start], text[end:end + 2]
        if before == "\\":
            continue
        if text[start] == "`":
            if size not in _CLOSERS or size in unclosed:
                continue
            close = _CLOSERS[size].search(text, end)
            if not close:
                unclosed.add(size)
                continue
            left, right = end, close.start()
            # Spaces are padding only where they separate a literal backtick.
            if right - left > 2 and text[left] == text[right - 1] == " " and (
                    "`" in (text[left + 1], text[right - 2])):
                left, right = left + 1, right - 1
            end = close.end()
            marks += (start, left, _CODE), (right, end, 0)
            continue
        if size > 3:
            continue
        token = match[0]
        # Nested emphasis can end on the same word, as in **outer *inner***.
        endings = [token]
        if size == 3 and token not in opened:
            endings = [token[:1], token[:2]]
        if _closes(before, after) and all(key in opened for key in endings):
            for key in sorted(endings, key=opened.get, reverse=True):
                first = opened.pop(key)
                marks += (first, first + len(key), len(key)), (start, start + len(key), 0)
                start += len(key)
                # Discard crossing, unmatched openings, never their literal text.
                opened = {k: at for k, at in opened.items() if at < first}
        elif _opens(before, after):
            opened[token] = start
    return sorted(marks)


def _inline(text, style=0):
    """Return visible text and its (offset, style) changes."""
    pieces, changes, outer = [], [(0, style)], []
    source = offset = 0
    for start, end, added in _marks(text):
        pieces.append(text[source:start])
        offset += start - source
        source = end
        if added:
            outer.append(style)
            style |= added
        else:
            style = outer.pop()
        changes.append((offset, style))
    pieces.append(text[source:])
    return "".join(pieces), changes


def _paint(text, style):
    codes = ";".join(code for flag, code in _SGR if style & flag)
    return f"\x1b[{codes}m{text}{_RESET}" if codes and text else text


def _wrap(text, changes, width, styled):
    """Fold visible text first, so that styling cannot move a break."""
    rows = layout.fold(text, width)
    if not styled:
        return rows
    result = []
    offset = index = 0
    for row in rows:
        # Folding only drops or replaces spaces before the content of a row.
        content = row.lstrip(" ")
        while offset < len(text) and text[offset] == " ":
            offset += 1
        end = offset + len(content)
        pieces = [row[:len(row) - len(content)]]
        while offset < end:
            while index + 1 < len(changes) and changes[index + 1][0] <= offset:
                index += 1
            stop = min(end, changes[index + 1][0]) if index + 1 < len(changes) else end
            pieces.append(_paint(text[offset:stop], changes[index][1]))
            offset = stop
        result.append("".join(pieces))
    return result


def _cut(line, width):
    """Split code exactly at the width. Joining the rows restores the line."""
    rows, start, used = [], 0, 0
    for i, char in enumerate(line):
        size = layout.cells(char)
        if used + size > width:
            rows.append(line[start:i])
            start, used = i, 0
        used += size
    return rows + [line[start:]]


def _heading(line):
    match = _HEADING.match(line)
    if not match:
        return None
    title = line[match.end():].rstrip()
    bare = title.rstrip("#")
    return bare.rstrip() if bare.endswith(" ") else title


def render(text, width, styled=False):
    """Return rows without the outer indent. Outer blank rows are dropped."""
    width = max(2, width)

    def plain(source):
        return _inline(source)[0]

    def wrap(source, columns, style=0):
        return _wrap(*_inline(source, style), columns, styled)

    lines = [line.expandtabs() for line in text.split("\n")]
    rows = []
    fence = None  # (character, least closing length, greatest closing indent)
    listed, fresh = False, True  # Only a fresh block outside a list can be indented code.
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        content = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if fence:
            char, size, deepest = fence
            if len(content) >= size and not content.strip(char) and indent <= deepest:
                fence, fresh = None, True
            elif content:
                rows += [_paint(row, _CODE if styled and row.strip() else 0) for row in _cut(line, width)]
            else:
                rows.append("")
            continue
        if not content:
            rows.append("")
            fresh = True
            continue
        item = _ITEM.match(line)
        if item:
            listed = True
        elif indent < 2:
            listed = False
        if opening := _FENCE.fullmatch(line):
            prefix, run, info = opening.groups()
            fence = run[0], len(run), len(prefix) + 3
            # Keep a list marker or language, which are not part of the fence.
            if label := (prefix + info).rstrip():
                for row in layout.fold(label, width):
                    rows.append(f"\x1b[{_DIM}m{row}{_RESET}" if styled else row)
        elif fresh and indent >= 4 and not listed:
            rows += _wrap(line, [(0, _CODE)], width, styled)
        elif title := _heading(line):
            rows += wrap(title, width, _BOLD)
            fresh = True
        elif "|" in line and (
                table := tables.table(lines, index - 1, width, plain, wrap, styled)):
            index, table_rows = table
            rows += table_rows
            fresh = True
        else:
            rows += wrap(line, width)
            fresh = False
    first, last = 0, len(rows)
    while first < last and not rows[first]:
        first += 1
    while last > first and not rows[last - 1]:
        last -= 1
    return rows[first:last]
