"""One coordinator per private directory. File requests are the submission boundary."""
from contextlib import closing, contextmanager
import fcntl
import os
import secrets
from pathlib import Path

from .driver import advance, describe, drive
from .journal import Ledger
from .plan import assignment, completion, example, text, workflow
from .records import (
    Pending, canonical, decode, digest, directory, exclusive,
    load, put, read, require, sha,
)
from .usage import aggregate

RELEASE = "1"


def _private(root):
    root = Path(root).absolute()
    require(root.resolve() == root and root.is_dir()
            and root.stat().st_uid == os.getuid() and not (root.stat().st_mode & 0o077),
            "Use an owner-only directory without symlinks")
    return root


def _running(path):
    if not path.exists():
        return False
    require(path.resolve() == path and path.is_file(), "Unsafe driver lock")
    with path.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def initialize(root, plan=None):
    """Initialize paused. A partial initialization with identical inputs can resume."""
    plan = plan if plan is not None else example()
    flow = workflow(plan)
    root = _private(directory(Path(root).absolute()))
    with exclusive(root / "advance.lock"):
        put(root / "plan.json", plan)
        _private(directory(root / "work"))
        with closing(Ledger(root / "journal.sqlite", flow)) as db:
            if db.replay()["phase"] == "empty":
                # A unique root event separates otherwise identical same-second runs.
                db.record("adopt", {"rev": plan["revision"], "plan": digest(plan),
                                    "run": secrets.token_hex(16)}, RELEASE)
            return Run(root, db, plan).status()


@contextmanager
def open_run(root, *, readonly=False):
    root = _private(root)
    _private(root / "work")
    plan = load(root / "plan.json")
    journal = root / "journal.sqlite"
    require(journal.is_file(), "Uninitialized journal")
    with closing(Ledger(journal, workflow(plan), readonly=readonly)) as db:
        require(db.replay()["phase"] != "empty", "Finish initialization")
        yield Run(root, db, plan)


def request(intent):
    binding = intent["assignment"]
    profile = binding["profile"]
    prompt = profile["prefix"] + "\n" + canonical(binding["suffix"]).decode()
    return dict(id=intent["id"], assignment=digest(binding), role=binding["role"],
                resume=binding["resume"], prompt=prompt,
                runtime={k: v for k, v in profile.items() if k != "prefix"})


def local_return(intent):
    """A deterministic, side-effect-free word counter used by the example."""
    binding = intent["assignment"]
    suffix = binding["suffix"]
    words = suffix["task"].split()
    identity = dict(role=binding["role"], model=None, effort=None, limit_mib=None,
                    session=binding["resume"] or intent["id"])
    return dict(id=intent["id"], assignment=digest(binding), identity=identity,
                outcome="ok", artifacts=[], summary=f"{len(words)} words, {len(set(words))} unique",
                log={"words": words, "handoffs_read": len(suffix["history"])})


class Run:
    def __init__(self, root, db, plan):
        self.root = root
        self.db = db
        self.steps = plan["steps"]

    def status(self):
        state = self.db.replay()
        info = describe(state)
        intent = state["intent"]
        if intent:
            binding = intent["assignment"]
            info["intent"] = {"id": intent["id"], "role": binding["role"],
                              "adapter": binding["profile"]["adapter"]}
        return dict(info, run=state["run"], running=_running(self.root / "driver.lock"),
                    pending=intent is not None, finished=state["phase"] == "done")

    def control(self, kind, staff=None):
        require(kind in ("pause", "resume", "configure"), "Unknown operation")
        with exclusive(self.root / "advance.lock", wait=True):
            state = self.db.replay()
            if kind == "configure" or state["paused"] != (kind == "pause"):
                self.db.record(kind, staff if kind == "configure" else {}, RELEASE,
                               expected=state["receipt"])
        return self.status()

    def drain(self):
        """Prevent new work and wait for the driver's lease to be released."""
        self.control("pause")
        with exclusive(self.root / "driver.lock", wait=True):
            require(self.db.replay()["paused"], "Run was resumed during drain")
        return self.status()

    def _folder(self, intent):
        return self.root / "work" / intent["id"]

    def _publish(self, state, release):
        # Called only when a new intent has been committed. Never resubmit
        # after an ambiguous crash between the commit and request publication.
        intent = state["intent"]
        if intent:
            folder = _private(directory(self._folder(intent)))
            put(folder / "request.json", request(intent))

    def restore(self, key, evidence):
        """Only the operator may attest that a lost request was never submitted."""
        text(evidence, 2048)
        with exclusive(self.root / "advance.lock", wait=True):
            state = self.db.replay()
            intent = state["intent"]
            require(state["paused"] and intent and key == intent["id"], "Pause with the right key")
            folder = _private(directory(self._folder(intent)))
            require(not (folder / "request.json").exists() and not (folder / "return.json").exists(),
                    "Cannot restore an existing request or return")
            put(folder / "absence.json", {"id": key, "evidence": evidence})
            self._publish(state, RELEASE)
        return self.status()

    def _check(self, intent):
        folder = _private(self._folder(intent))
        require(read(folder / "request.json") == canonical(request(intent)) + b"\n",
                "Lost or altered request. Reconcile the original key")
        return folder / "return.json"

    def _result(self, state, raw):
        response = decode(raw)
        data = completion(state, response, sha(raw))
        kind = "result/" + response["outcome"]
        require((state["phase"], kind) in self.db.workflow.edges, "Invalid result route")
        return kind, data

    def receive(self, raw):
        """Accept one trusted return. Replays must be byte-for-byte identical."""
        require(isinstance(raw, bytes) and len(raw) <= 64 << 20, "Invalid return size")
        with exclusive(self.root / "advance.lock", wait=True):
            state = self.db.replay()
            intent = state["intent"]
            require(intent and intent["assignment"]["profile"]["adapter"] == "file",
                    "No outstanding file request")
            path = self._check(intent)
            self._result(state, raw)
            put(path, raw)
        return self.status()

    def _poll(self, state):
        intent = state["intent"]
        path = self._check(intent)
        if intent["assignment"]["profile"]["adapter"] == "local":
            put(path, local_return(intent))
        elif not path.exists():
            raise Pending("Waiting for a trusted return")
        return self._result(state, read(path))

    def execute(self, *, once=False, delay=1):
        actions = dict.fromkeys(self.steps, self._poll)

        def step():
            return advance(self.db, RELEASE, actions, publish=self._publish,
                           bind=lambda s: assignment(s, self.steps))

        drive(self.root, step, once=once, delay=delay)
        return self.status()


    def history(self, limit=5):
        require(type(limit) is int and 1 <= limit <= 100, "Invalid history limit")
        records = []
        for event, _ in self.db.events():
            if event["kind"].startswith("result/"):
                item = event["data"]
                records.append(dict(item["handoff"], usage=item["usage"]))
                records = records[-limit:]
        return {"recent": records, "window_usage": aggregate(item["usage"] for item in records)}

    def verify(self):
        from .journal import initial

        with exclusive(self.root / "advance.lock", wait=True):
            require(self.db.db.execute("pragma integrity_check").fetchall() == [("ok",)],
                    "Damaged database")
            state = initial()
            for event, checksum in self.db.events():
                kind = event["kind"]
                if kind.startswith("result/"):
                    path = self._check(state["intent"])
                    require((kind, event["data"]) == self._result(state, read(path)),
                            "Recorded return changed")
                state = self.db.workflow.transition(state, kind, event["data"])
                state.update(seq=event["seq"], receipt=checksum)
            if state["intent"]:
                path = self._check(state["intent"])
                if path.exists():
                    self._result(state, read(path))
            require(state == self.db.replay(), "Nonrepeatable replay")
            return {"verified": True, "seq": state["seq"], "receipt": state["receipt"]}
