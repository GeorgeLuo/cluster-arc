"""Owner-only handoff storage for a single execution lane."""
import os
from pathlib import Path

from ..records import canonical, decode, directory, exclusive, put, read, require, syncdir
from .policy import checked, claim, fingerprint, verify


def _private(path):
    require(path.is_dir() and not path.is_symlink(), "Missing transfer directory")
    st = path.stat()
    require(path.resolve() == path and st.st_uid == os.geteuid()
            and not st.st_mode & 0o077, "Expected an owner-only transfer directory")


def _record(path):
    require(path.is_file() and not path.is_symlink(), "Missing transfer record")
    st = path.lstat()
    require(st.st_uid == os.geteuid() and st.st_nlink == 1
            and not st.st_mode & 0o077, "Invalid transfer record")
    raw = read(path, 32 << 10)
    result = decode(raw)
    require(raw == canonical(result) + b"\n", "Changed transfer encoding")
    return result


class Store:
    """A trusted caller holds its own workflow lock across validation and use.

    Dedicate an existing owner-only directory to one lane. All participants
    must use this same directory and preserve its history. One unresolved
    ticket blocks subsequent tickets. Lost records require reconciliation.
    """

    def __init__(self, root):
        self.root = Path(root).absolute()
        _private(self.root)

    def _locked(self):
        _private(self.root)
        return exclusive(self.root / "transfer.lock")

    def _records(self, only=None):
        primary = set()
        seen = set()
        running = None
        folders = sorted(self.root.iterdir()) if only is None else [self.root / only]
        for folder in folders:
            if folder.name == "transfer.lock":
                continue
            require(fingerprint(folder.name), "Unexpected transfer slot")
            _private(folder)
            contents = {p.name for p in folder.iterdir()}
            require(contents in ({"ticket"}, {"ticket", "taken", "claim"},
                                 {"ticket", "taken", "claim", "result"}),
                    "Partial transfer. Reconcile before proceeding")
            ticket = checked(_record(folder / "ticket"))
            require(ticket["slot"] == folder.name, "Moved transfer")
            original = ticket["attempt"]["instance"]
            require(original not in seen, "Primary reused a backup instance")
            primary.add(original)
            taken = result = None
            if "claim" in contents:
                _private(folder / "taken")
                require(not any((folder / "taken").iterdir()), "Unexpected claim marker contents")
                taken = _record(folder / "claim")
                require(isinstance(taken, dict)
                        and taken == claim(ticket, ticket["attempt"]["checkpoint"], taken.get("at")),
                        "Claim changed")
            if "result" in contents:
                result = _record(folder / "result")
                verify(ticket, taken, result)
                require(result["instance"] not in primary and result["instance"] not in seen,
                        "Backup instance reused")
                seen.add(result["instance"])
            else:
                require(running is None, "Overlapping transfers")
                running = ticket["slot"]
            yield ticket, taken, result

    def _lookup(self, slot):
        require(fingerprint(slot), "Invalid transfer slot")
        found = None
        busy = False
        previous = set()
        primary = set()
        for ticket, taken, result in self._records():
            primary.add(ticket["attempt"]["instance"])
            if ticket["slot"] == slot:
                found = ticket, taken, result
            elif result is None:
                busy = True
            else:
                previous.add(result["instance"])
        return found, busy, previous, primary

    def inspect(self, slot):
        """Return the saved (ticket, claim, result) or None for an unused slot."""
        with self._locked():
            return self._lookup(slot)[0]

    def completed(self, slot):
        """Read one immutable, completed transfer without creating a lock file."""
        require(fingerprint(slot), "Invalid transfer slot")
        _private(self.root)
        record, = self._records(slot)
        require(record[2] is not None, "Incomplete transfer")
        return record

    def entries(self):
        """Return checked snapshots for reconciling the host's own journal."""
        with self._locked():
            return tuple(self._records())

    def outstanding(self):
        """Return the unresolved ticket, claim and empty result, if any."""
        with self._locked():
            unfinished = [row for row in self._records() if row[2] is None]
            return unfinished[0] if unfinished else None

    def publish(self, ticket, *, at):
        """Publish an offer once. A repeated offer is never a fresh delivery."""
        ticket = checked(ticket, at)
        require(at is not None, "Missing time")
        with self._locked():
            old, busy, previous, _ = self._lookup(ticket["slot"])
            if old:
                require(old[0] == ticket, "Competing transfer")
                return False
            require(not busy, "Another transfer is outstanding")
            require(ticket["attempt"]["instance"] not in previous, "Primary reused a backup instance")
            folder = directory(self.root / ticket["slot"])
            _private(folder)
            put(folder / "ticket", ticket)
            return True

    def take(self, ticket, *, checkpoint, at):
        """Return one durable claim. Never reissue following an ambiguous crash."""
        ticket = checked(ticket, at)
        record = claim(ticket, checkpoint, at)
        with self._locked():
            old, busy, _, _ = self._lookup(ticket["slot"])
            require(not busy and old == (ticket, None, None), "Not a fresh transfer")
            folder = self.root / ticket["slot"]
            # A separate durable marker prevents reissue if the claim is lost.
            (folder / "taken").mkdir(mode=0o700)
            syncdir(folder)
            put(folder / "claim", record)
            return record

    def finish(self, ticket, result):
        """Persist a validated result. A late completion can outlive the limit."""
        ticket = checked(ticket)
        with self._locked():
            old, _, prior, primary = self._lookup(ticket["slot"])
            require(old and old[0] == ticket and old[1] is not None, "Missing claim")
            pin = verify(ticket, old[1], result)
            require(result["instance"] not in prior | primary, "Backup instance reused")
            put(self.root / ticket["slot"] / "result", result)
            return pin
