"""An append-only SQLite log. Every event is chained to the one before it.

State is never stored. It is replayed from the events by a pure rules object,
so a copied journal answers the same questions years later. Rules provide
apply(state, kind, data, at) and must not read files, clocks or networks.
"""
import json
import os
import sqlite3
from contextlib import closing, contextmanager

from .checks import pin
from .records import Hold, Pending, canonical, decode, now, private, require, sha, syncdir

EMPTY = {"phase": "empty"}


@contextmanager
def _intact():
    """Report a broken file as a Hold. A busy one, or a full disk, is not broken."""
    try:
        yield
    except sqlite3.DatabaseError as exc:
        name = getattr(exc, "sqlite_errorname", "")
        if name.startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB", "SQLITE_ERROR")):
            raise Hold("Damaged journal file. Restore the original") from exc
        if name in ("SQLITE_READONLY_ROLLBACK", "SQLITE_READONLY_RECOVERY"):
            raise Pending("SQLite needs write access to recover the journal. "
                          "Have the job owner open it with a command such as status") from exc
        if name.startswith("SQLITE_READONLY"):
            raise Hold("SQLite reports a read-only journal. Check the database path "
                       "and access to the file and its directory") from exc
        raise


def _release_after(row):
    """The release that the next event has to carry. Only an upgrade changes it."""
    if row["kind"] != "upgrade":
        return row["release"]
    require(row["data"].get("source") == row["release"], "Upgrade from another release")
    return pin(row["data"].get("target"))


class Journal:
    """Open an existing journal. A missing or replaced file never starts a new one."""

    # Ordinary job reads permit SQLite to recover an interrupted commit.
    # A separate observer can decline even recovery writes with mode=ro.
    _mode = "rw"

    def __init__(self, path, rules, *, readonly=True):
        self.path = private(path)
        self.rules = rules
        self.db = sqlite3.connect(path.as_uri() + "?mode=" + self._mode, uri=True,
                                  timeout=30, isolation_level=None)
        self.db.execute("pragma query_only=on" if readonly else "pragma synchronous=full")
        try:
            with _intact():
                self.db.execute("select 1 from events limit 1")
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    @classmethod
    def create(cls, path, rules, release, data):
        """Write the first event. The file appears complete or not at all."""
        pin(release)
        require(not os.path.lexists(path), "This directory already has a journal")
        staged = path.with_name(".new-" + path.name)
        staged.unlink(missing_ok=True)
        os.close(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        with closing(sqlite3.connect(staged, isolation_level=None)) as db:
            db.execute("pragma synchronous=full")
            db.execute("create table events(seq integer primary key, raw blob not null, "
                       "digest text not null unique)")
        with cls(staged, rules, readonly=False) as journal:
            state = journal._append(dict(EMPTY), "open", data, release)
        os.rename(staged, path)
        syncdir(path.parent)
        return state

    @classmethod
    def first(cls, path):
        """Read the opening event, which says what kind of job this is."""
        with cls(path, None) as journal:
            row, _ = next(journal.events(), (None, None))
        require(row and row["kind"] == "open", "Unknown journal")
        return row["data"]

    def _rows(self, last):
        with _intact():
            yield from self.db.execute(
                "select seq,raw,digest from events where seq>? order by seq", (last,))

    def events(self, after=None):
        """Yield (event, receipt) in order, checking the chain and the pinned release.

        after is a state that was replayed from this journal. Only what followed it
        is read then, so that following a long journal stays cheap.
        """
        last, parent, release = 0, None, None
        if after:
            last, parent, release = after["seq"], after["receipt"], after["release"]
            found = self.db.execute("select digest from events where seq=?", (last,)).fetchone()
            require(found == (parent,), "The journal was replaced while it was in use")
        for expected, (seq, raw, receipt) in enumerate(self._rows(last), last + 1):
            require(type(raw) is bytes and sha(raw) == receipt, "Damaged event")
            row = decode(raw)
            require(type(row) is dict and seq == expected == row.get("seq")
                    and row.get("parent") == parent and type(row.get("kind")) is str
                    and type(row.get("data")) is dict, "Broken event chain")
            require(type(row.get("release")) is str and row["release"] == (release or row["release"]),
                    "Unrecorded release change")
            release = _release_after(row)
            yield row, receipt
            parent = receipt

    def walk(self, after=None):
        """Yield (event, receipt, state after it)."""
        state = after or dict(EMPTY)
        for row, receipt in self.events(after):
            state = self._next(state, row, receipt)
            yield row, receipt, state

    def replay(self, after=None):
        state = after or dict(EMPTY)
        for _, _, state in self.walk(after):
            pass
        require(state["phase"] != "empty", "Empty journal. Restore the original file")
        return state

    def _next(self, state, row, receipt):
        after = self.rules.apply(state, row["kind"], row["data"], row["utc"])
        return after | dict(seq=row["seq"], receipt=receipt, release=_release_after(row))

    def _append(self, state, kind, data, release):
        """Validate the exact bytes a later reader will see, then insert them."""
        row = json.loads(canonical(dict(seq=state.get("seq", 0) + 1, utc=now(), kind=kind,
                                        data=data, release=release, parent=state.get("receipt"))))
        raw = canonical(row)
        after = self._next(state, row, sha(raw))
        self.db.execute("insert into events(seq,raw,digest) values(?,?,?)",
                        (row["seq"], raw, sha(raw)))
        return after

    def record(self, state, kind, data):
        """Append one event if nothing has happened since this state was replayed."""
        self.db.execute("begin immediate")
        try:
            head = self.db.execute("select seq,digest from events order by seq desc limit 1").fetchone()
            require(head == (state["seq"], state["receipt"]),
                    "The journal has moved on. Check status first")
            state = self._append(state, kind, data, state["release"])
            self.db.execute("commit")
        except BaseException:
            self.db.execute("rollback")
            raise
        return state

    def check(self):
        """Verify the database file as well as the events in it."""
        with _intact():
            found = self.db.execute("pragma integrity_check").fetchall()
        require(found == [("ok",)], "Damaged journal file. Restore the original")
        state = self.replay()
        require(state == self.replay(), "The journal does not replay to one state")
        return state
