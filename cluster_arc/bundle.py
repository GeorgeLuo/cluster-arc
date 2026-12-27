"""Deterministic artifact bundles with bounded in-memory validation."""

import gzip
import io
import re
import tarfile
import zlib
from pathlib import PurePosixPath

from .records import Hold, decode, hashfile, require, sha


def relative_name(name):
    require(isinstance(name, str), "Invalid artifact name")
    path = PurePosixPath(name)
    require(name and name != "." and not path.is_absolute()
            and ".." not in path.parts and "\\" not in name
            and "\x00" not in name and path.as_posix() == name,
            "Invalid artifact name")
    return name


def verify(path, pins):
    for name, expected in pins.items():
        require(hashfile(path / relative_name(name)) == expected, f"Pin mismatch {name}")


def manifest(root):
    records = {}
    for item in sorted(root.rglob("*")):
        require(not item.is_symlink(), f"Unexpected symlink {item}")
        if not item.is_file() or "__pycache__" in item.parts or item.suffix in (
            ".pyc", ".o", ".so"
        ):
            continue
        name = relative_name(item.relative_to(root).as_posix())
        require(not name.startswith("-") and not any(c.isspace() for c in name),
                f"Invalid artifact path {name}")
        records[name] = hashfile(item)
    return records


def manifest_lines(data):
    result = {}
    try:
        lines = data.decode().splitlines()
    except UnicodeError as exc:
        raise Hold("Invalid manifest encoding") from exc
    for line in lines:
        parts = line.split(maxsplit=1)
        require(len(parts) == 2, "Invalid manifest row")
        checksum, name = parts
        name = relative_name(name.removeprefix("./"))
        require(re.fullmatch("[a-f0-9]{64}", checksum) and name not in result,
                "Invalid manifest entry")
        result[name] = checksum
    return result


def pack(files):
    stream = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=stream, mode="wb", compresslevel=5, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w|") as archive,
    ):
        for name, content in sorted(files.items()):
            member = tarfile.TarInfo(relative_name(name))
            member.size = len(content)
            member.mode = 0o600
            member.mtime = 0
            archive.addfile(member, io.BytesIO(content))
    return stream.getvalue()


def unpack(data, limit=128 << 20):
    """Read regular files only. Never pass a returned path to an extractor."""
    files = {}
    total = 0
    require(type(limit) is int and limit >= 0, "Invalid size limit")
    # Bound compressed metadata too, before the tar parser reads extended
    # headers. Allow room for names, padding and directory entries.
    ceiling = limit + (8 << 20)
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            raw = stream.read(ceiling + 1)
        require(len(raw) <= ceiling, "Oversized archive")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for index, member in enumerate(archive):
                require(index < 5000, "Too many archive members")
                name = member.name.removeprefix("./")
                if member.isdir() and name in ("", "."):
                    continue
                relative_name(name)
                if member.isdir():
                    continue
                total += member.size
                require(member.isfile() and member.sparse is None
                        and member.size >= 0 and total <= limit
                        and name not in files, "Invalid archive member")
                with archive.extractfile(member) as stream:
                    files[name] = stream.read()
                require(len(files[name]) == member.size, "Short archive member")
    except (OSError, EOFError, ValueError, zlib.error, tarfile.TarError) as exc:
        raise Hold("Unreadable bundle") from exc
    return files


def add_return(files, payload, inventory, *, bundle_digest, inventory_digest):
    """Validate an entire contribution before adding any file to the assembly."""
    require(sha(payload) == bundle_digest and sha(inventory) == inventory_digest,
            "Sealed contribution changed")
    items = unpack(payload)
    require({k: sha(v) for k, v in items.items()} == decode(inventory),
            "Inventory differs from contribution")
    require(not (items.keys() & files.keys()), "Overlapping contributions")
    files.update(items)
