"""Local, explicit coordination. The application authenticates actors and runs transports."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import secrets
import sqlite3
import stat

from cluster_arc import Hold, Ledger
from cluster_arc.journal import initial
from cluster_arc.plan import name
from cluster_arc.records import digest, require, syncdir

from .receipts import decision, pin
from .rules import Rules, packet


def _private(path):
    st = path.lstat()
    require(path == path.resolve(strict=True) and stat.S_ISDIR(st.st_mode)
            and st.st_uid == os.getuid() and not st.st_mode & 0o077, "Private directory required")


def _check(reader, entries):
    require(callable(reader), "Independent evidence reader required")
    for entry in entries.values():
        # Only the turn key is provided. Do not pass expected answers to the reader.
        evidence = reader(entry["id"])
        require(type(evidence) is list and digest(evidence) == entry["evidence"],
                "Recovery evidence unavailable or different")


class _Journal(Ledger):
    def __init__(self, path, release, reader, *, create=False, readonly=False):
        self.release, self.reader = release, reader
        if create:
            super().__init__(path, Rules())
        else:
            # Do not let a missing file or schema be initialized on reopen.
            self.path, self.workflow = path, Rules()
            mode = "ro" if readonly else "rw"
            self.db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True,
                                      isolation_level=None)
            if not readonly:
                self.db.execute("pragma synchronous=FULL")

    def replay(self):
        state = initial()
        for row, receipt in self.events():
            require(row.get("release") == self.release and digest(row) == receipt,
                    "Unexpected release or journal encoding")
            state = self.workflow.transition(state, row["kind"], row["data"])
            state.update(seq=row["seq"], receipt=receipt)
            if row["kind"] == "admit":
                # Only consult the reader after checking every id against history.
                _check(self.reader, row["data"]["roles"])
        return state


class Team:
    """An existing private team, fenced by a pinned release and current head.

    The evidence reader must be a trusted, deterministic read-only function of
    the turn key and original retained captures. It runs on every admission replay.
    """

    def __init__(self, directory, release, *, reader=None):
        pin(release)
        self.root = Path(directory).absolute()
        self.path = self.root / "team.sqlite"
        self.release = release
        self.reader = reader

    @classmethod
    def create(cls, directory, release, plan, task, *, reader=None):
        """Create the sole initial request. Any pre-existing directory stops creation."""
        team = cls(directory, release, reader=reader)
        data = dict(run=secrets.token_hex(16), plan=plan, task=task)
        Rules().transition(initial(), "adopt", data)
        require(team.root.parent.resolve(strict=True) == team.root.parent, "Invalid parent")
        try:
            team.root.mkdir(mode=0o700)
        except FileExistsError:
            raise Hold("A team directory already exists") from None
        syncdir(team.root.parent)
        _private(team.root)
        with closing(_Journal(team.path, release, reader, create=True)) as db:
            db.record("adopt", data, release)
        syncdir(team.root)
        return team

    @contextmanager
    def _open(self, *, readonly):
        try:
            _private(self.root)
            st = self.path.lstat()
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size > 0 and
                    st.st_uid == os.getuid() and not st.st_mode & 0o077, "Unsafe team journal")
            with closing(_Journal(self.path, self.release, self.reader, readonly=readonly)) as db:
                if readonly:
                    db.db.execute("begin")
                require(db.db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                        "Journal integrity failure")
                require(db.db.execute("select 1 from events limit 1").fetchone(),
                        "Incomplete initialization")
                yield db
        except (sqlite3.Error, OSError) as exc:
            raise Hold("Team journal or recovery evidence unavailable") from exc

    def state(self):
        """Full private replay, including reports and session bindings."""
        with self._open(readonly=True) as db:
            return db.replay()

    def history(self):
        """Read the full private journal at the same snapshot verified by replay."""
        with self._open(readonly=True) as db:
            db.replay()
            return list(db.events())

    def status(self):
        """Summarize control and delivery separately without returning private text."""
        state = self.state()
        roles = {role: dict(turn=t["turn"], segment=t["segment"], status=t["status"],
                            recovered="admission" in t)
                 for role, t in state["latest"].items()}
        return dict(phase=state["phase"], paused=state["paused"], segment=state["segment"],
                    receipt=state["receipt"], joined=bool(state["joined"]),
                    halts=len(state["stops"]), roles=roles)

    def collect(self, expected, role, key):
        """Retrieve one exact delivered report, including any original warning records."""
        name(role)
        state = self.state()
        turn = state["latest"].get(role)
        require(state["receipt"] == expected and turn and turn["id"] == key
                and turn["status"] == "delivered", "Report unavailable at this cut")
        return turn["delivery"]

    def record(self, expected, kind, **data):
        """Append one checked transition. Never retry a launch on a lost acknowledgement."""
        pin(expected)
        require(kind not in ("adopt", "admit"), "Use create or admit")
        with self._open(readonly=False) as db:
            return db.record(kind, data, self.release, expected=expected)

    def claim(self, expected, role, key, request):
        """Return bytes to the winning caller only after committing the claim."""
        state = self.record(expected, "claim", role=role, id=key, request=request)
        turn = state["latest"][role]
        return state["receipt"], turn["claim"], packet(turn)

    def admit(self, expected, roles):
        """Reconcile a complete cohort at one exact source receipt, even after a halt."""
        pin(expected)
        with self._open(readonly=False) as db:
            state = db.replay()
            require(state["receipt"] == expected, "Journal advanced")
            data = decision(state, roles)
            _check(self.reader, data["roles"])
            return db.record("admit", data, self.release, expected=expected)

    def present(self, expected, workspace):
        """Commit one presentation before returning the exact amendment for transport."""
        state = self.record(expected, "present", authorization=expected, workspace=workspace)
        return state["receipt"], state["pending"]["amendment"].encode()
