"""Download one visible conversation. No adapter, background driver or terminal formatting."""
import argparse
import hashlib
import io
import json
import tarfile
from contextlib import ExitStack
from itertools import groupby
import os
from pathlib import Path
import re
import sys
import tempfile

from . import catalog, layout, messages
from .records import Hold, require


def _time(value):
    try:
        return messages.timestamp(value)
    except (ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError("use ISO 8601 with seconds and Z or a UTC offset") from exc


_UNITS = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3,
          "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}


def _size(value):
    match = re.fullmatch(r"([0-9]+)([A-Za-z]*)", value)
    if not match or (unit := match[2] or "B") not in _UNITS:
        raise argparse.ArgumentTypeError("use whole bytes or an integer with " + ", ".join(_UNITS))
    size = int(match[1]) * _UNITS[unit]
    if size < 4:
        raise argparse.ArgumentTypeError("at least 4 bytes are needed for UTF-8")
    return size


def options(parser, *, destination=True):
    parser.add_argument("--start", type=_time, metavar="TIME",
                        help="include this instant (ISO 8601 with seconds and Z or +/-HH:MM)")
    parser.add_argument("--end", type=_time, metavar="TIME", help="exclude this instant and later")
    if destination:
        parser.add_argument("-o", "--output", type=Path, metavar="PATH",
                            help="new file, or new directory with --part-size")
    parser.add_argument("--check", action="store_true", help="print counts and hashes only")
    parser.add_argument("--part-size", type=_size, metavar="SIZE",
                        help="split into pt-01.txt, pt-02.txt, ... in a tar stream on stdout or a directory "
                             "(bytes, KB/MB/GB or KiB/MiB/GiB, minimum 4 bytes)")


def _text(snapshot, start, end):
    gap = ""
    for msg, late in messages.Timeline().merge(snapshot):
        if (start and msg.time < start) or (end and msg.time >= end):
            continue
        # As in the viewer, only headings may start in the first column. Keep
        # even outer newlines and whitespace-only lines of the projected text.
        body = "\n".join(layout.INDENT + line if line else "" for line in msg.text.split("\n"))
        yield gap + layout.title(msg, late) + "\n\n" + body + "\n"
        gap = "\n"


def _pieces(blocks, limit):
    """Yield (part number, bytes). Back up at most three bytes to a character boundary."""
    number, used = 1, 0
    for block in blocks:
        data = block.encode("utf-8")
        start = 0
        while start < len(data):
            stop = min(len(data), start + limit - used)
            while stop > start and stop < len(data) and data[stop] & 0xc0 == 0x80:
                stop -= 1
            if stop == start:
                number, used = number + 1, 0
                continue
            yield number, data[start:stop]
            used += stop - start
            start = stop


def _save(path, blocks, limit):
    """Stage on the same filesystem. Link completed files without replacing anything."""
    require(not os.path.lexists(path), "Export destination already exists")
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        stage = Path(folder)
        count = 0
        if limit:
            for count, parts in groupby(_pieces(blocks, limit), key=lambda p: p[0]):
                with (stage / str(count)).open("xb") as out:
                    for _, data in parts:
                        out.write(data)
        if not count:
            # An empty interval still produces one empty file.
            with (stage / "1").open("xb") as out:
                for block in blocks:
                    out.write(block.encode("utf-8"))
            count = 1

        width = max(2, len(str(count)))
        with ExitStack() as cleanup:
            if limit:
                path.mkdir(mode=0o700)
                cleanup.callback(path.rmdir)
            for i in range(1, count + 1):
                target = path / f"pt-{i:0{width}}.txt" if limit else path
                source = stage / str(i)
                source.chmod(0o600)
                os.link(source, target)
                cleanup.callback(target.unlink)
            cleanup.pop_all()


MAX_PART = 64 << 20
MAX_FILES = 9999


class _Counter:
    def __init__(self):
        self.size = 0
        self.hash = hashlib.sha256()

    def write(self, block):
        self.size += len(block)
        self.hash.update(block)
        return len(block)


def _archive(dest, parts, count):
    width = max(2, len(str(count)))
    with tarfile.open(fileobj=dest, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
        for index, data in parts:
            member = tarfile.TarInfo(f"pt-{index:0{width}}.txt")
            member.size = len(data)
            member.mode = 0o600
            archive.addfile(member, io.BytesIO(data))


def render(snapshot, args, dest=None):
    """Stream a single snapshot to a binary writer. In check mode write nothing."""
    require(not args.start or not args.end or args.start <= args.end, "--end precedes --start")
    limit = args.part_size
    total = 0
    if limit:
        require(4 <= limit <= MAX_PART, "Stream parts must be between 4 bytes and 64 MiB")
        # Count on the same data, before writing the first header. This keeps
        # names sortable even after 99 parts and never rereads a live job.
        preview = messages.Snapshot(snapshot.messages)
        for total, _ in _pieces(_text(preview, args.start, args.end), limit):
            require(total <= MAX_FILES, "Over 9999 parts. Increase --part-size or narrow the interval")
    count = 0
    if args.check:
        dest, text = _Counter(), _Counter()

    def blocks():
        nonlocal count
        for block in _text(snapshot, args.start, args.end):
            count += 1
            if args.check:
                text.write(block.encode("utf-8"))
            yield block

    if limit:
        def parts():
            if not total:
                yield 1, b""
            for number, pieces in groupby(_pieces(blocks(), limit), key=lambda part: part[0]):
                yield number, b"".join(data for _, data in pieces)

        _archive(dest, parts(), total)
    else:
        for block in blocks():
            dest.write(block.encode("utf-8"))
    if args.check:
        return dict(messages=count, parts=max(1, total), bytes=text.size, sha256=text.hash.hexdigest(),
                    wire_bytes=dest.size, wire_sha256=dest.hash.hexdigest(), issues=sum(snapshot.issues.values()))


def write(root, args, *, ask_sender=None, check=None):
    """A bound command can pass the same trusted desk router it gives JobMessages."""
    require(not args.start or not args.end or args.start <= args.end, "--end precedes --start")
    if args.part_size is not None:
        require(args.part_size >= 4, "A part must hold at least four bytes")
        if not args.output and not args.check:
            require(hasattr(sys.stdout, "buffer") and not sys.stdout.isatty(),
                    "Redirect the tar stream or supply --output DIRECTORY")
    require(not (args.check and args.output), "--check writes only a summary to stdout")
    source = messages.Transcript.open(root, handoffs=True, ask_sender=ask_sender)
    try:
        snapshot = catalog.guarded(source, check)()
    except (ValueError, OverflowError) as exc:
        raise Hold("Could not read the visible conversation") from exc
    if args.check:
        print(json.dumps(dict(seq=source.state["seq"], **render(snapshot, args)), sort_keys=True))
        return
    if args.output:
        path = args.output.parent.resolve(strict=True) / args.output.name
        require(not path.is_relative_to(source.job.root)
                and not path.is_relative_to(Path(source.state["work"]).resolve()),
                "Save the export outside the job and its work directory")
        _save(path, _text(snapshot, args.start, args.end), args.part_size)
    else:
        binary = getattr(sys.stdout, "buffer", None)
        if binary is None:
            for block in _text(snapshot, args.start, args.end):
                sys.stdout.write(block)
        else:
            render(snapshot, args, binary)
        sys.stdout.flush()
    if snapshot.issues:
        counts = " ".join(f"{k}={n}" for k, n in sorted(snapshot.issues.items()))
        print("coverage", counts, file=sys.stderr)
