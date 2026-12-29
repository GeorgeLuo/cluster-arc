"""A review team. An arbiter writes each dispatch and judges the result. A lead
carries it out through named workers.

    draft --dispatch--> work --candidate or stop--> review --approve--> approved
                          ^                           |
                          +---------dispatch----------+

The arbiter seat belongs to an agent, or to the operator when the plan leaves
it empty. The rules check order, identity and evidence. They cannot tell
whether a report is true, which is the arbiter's job.
"""
from .asks import Asks
from .checks import count, fields, name, pin
from .records import require
from .turns import filename, role_settings, without

CONTROLLERS = ("arbiter", "lead")
RESERVED = (*CONTROLLERS, "worker", "operator")     # never the name of a worker

SAMPLE = {
    "kind": "team",
    "roles": {
        "arbiter": {"profile": {"model": "example-reviewer"},
                    "instructions": "Hold the work to the goal. Ask for evidence, not claims."},
        "lead": {"profile": {"model": "example-planner"},
                 "instructions": "Split the dispatch into small tasks that workers can finish."},
        "worker": {"profile": {"model": "example-builder"},
                   "instructions": "Change only what your task names. Report what you ran."},
    },
    "parallel": 4,
    "window": 18000,
    "max_turns": 60,
}


def check(plan):
    fields(plan, ("kind", "roles"), ("parallel", "window", "max_turns", "ignore"))
    fields(plan["roles"], (*CONTROLLERS, "worker"))
    for role, spec in plan["roles"].items():
        if role != "arbiter" or spec is not None:
            role_settings(spec)
    count(plan.get("parallel", 1), 1)
    ignored = plan.get("ignore", [])
    require(type(ignored) is list and all(type(part) is str for part in ignored),
            "Ignore is a list of file or directory names")
    return plan


class Team(Asks):
    kind = "team"
    check = staticmethod(check)
    sample = SAMPLE

    def open(self, d):
        fields(d, ("run", "adapter", "work", "plan", "goal", "inputs", "snapshot"),
               ("carry", "origin"))
        check(d["plan"])
        for key in ("goal", "inputs", "snapshot"):
            pin(d[key])
        s = self.begin(d, phase="draft", round=0, goal=d["goal"], inputs=d["inputs"],
                       snapshot=d["snapshot"], origin=None, reports={}, unread=[], missing=[],
                       fault=None, dispatches=[], stops=[])
        if d.get("origin") is None:
            return s
        origin = fields(d["origin"], ("name", "approval", "members"))
        pin(origin["approval"])
        # The earlier conversations are known, so that a fresh role cannot reuse one.
        past = {pin(session): role for role, session in origin["members"].items()}
        return s | dict(origin=origin, seen=past | s["seen"])

    def accepts(self, plan, role):
        return bool(plan["roles"][role]) if role in CONTROLLERS else role not in RESERVED

    def role(self, s, role):
        roles = s["plan"]["roles"]
        if role in CONTROLLERS:
            require(roles[role], "The operator holds the arbiter seat")
            return roles[role]
        require(role in s["turns"] or role in s["sessions"], "Unknown worker")
        return roles["worker"]

    def issue(self, s, role, *args, **about):
        if role not in CONTROLLERS and role not in s["turns"]:
            s = s | dict(turns=s["turns"] | {role: 0})
        return super().issue(s, role, *args, **about)

    def due(self, s):
        if s["active"] or s["phase"] == "approved":
            return None
        if s["phase"] == "work":
            return "lead"
        return "arbiter" if s["plan"]["roles"]["arbiter"] else None

    def decisions(self, s, turn):
        if turn["role"] == "arbiter":
            return self.verdicts(s)
        if turn["role"] != "lead":
            return ("return", "stop")
        if s["fault"]:
            return ("stop",)
        return ("assign", "candidate", "stop") if s["reports"] else ("assign", "stop")

    @staticmethod
    def verdicts(s):
        """Only a candidate can be approved. Anything else needs another dispatch."""
        if s["phase"] == "review" and s["stops"][-1]["choice"] == "candidate":
            return ("dispatch", "approve")
        return ("dispatch",) if s["phase"] in ("draft", "review") else ()

    def closed(self, s, turn=None):
        # One unexplained attempt closes the round. Members of a finished team
        # are independent of each other.
        if s["phase"] != "approved" and any(t["status"] == "held" for t in s["active"].values()):
            return "held"
        return super().closed(s, turn)

    def on_issue(self, s, d, at):
        fields(d, ("role", "request", "notes", "snapshot"))
        require(d["role"] == self.due(s) and not self.closed(s), "No turn is due for this role")
        if d["role"] == "lead":
            s = s | dict(unread=[])
        elif s["phase"] == "draft":
            s = s | dict(snapshot=pin(d["snapshot"]))
        else:
            require(d["snapshot"] == s["snapshot"], "The work changed before the review")
        return self.issue(s, d["role"], "decision", d["request"], notes=d["notes"], round=s["round"])

    def members(self, s):
        if s["phase"] != "approved":
            return {}
        return {role: {"default": self.current(s, role)} for role in s["sessions"]}

    def advanced(self, s, turn, d):
        fields(d, ("choice", "snapshot"), ("tasks",))
        choice, role = d["choice"], turn["role"]
        require(choice in self.choices(s, turn), "This role cannot decide that now")
        require((choice == "assign") == ("tasks" in d), "Only an assignment has tasks")
        if d["snapshot"] is not None:
            pin(d["snapshot"])
        if role == "arbiter":
            return self._judge(s, choice, turn["report"], d["snapshot"], turn["file"], "arbiter")
        if role != "lead":
            return self._report(s, turn, choice, d["snapshot"])
        require(d["snapshot"], "The lead's result needs a snapshot of the work")
        s = s | dict(snapshot=d["snapshot"])
        if choice == "assign":
            return self._assign(s, d["tasks"])
        stop = dict(choice=choice, round=s["round"], report=turn["report"], file=turn["file"],
                    reports=s["reports"], fault=s["fault"], snapshot=d["snapshot"])
        return s | dict(phase="review", stops=[*s["stops"], stop])

    def _judge(self, s, choice, report, snapshot, file, by):
        require(choice in self.verdicts(s), "The team has nothing to decide on")
        if by == "operator" and choice == "dispatch":
            s = s | dict(snapshot=snapshot)     # You may edit the work between rounds.
        require(snapshot == s["snapshot"], "The work changed during the review")
        if choice == "approve":
            approval = dict(by=by, report=report, file=file, round=s["round"], snapshot=snapshot,
                            seq=s["seq"] + 1)
            return s | dict(phase="approved", approval=approval)
        require(report not in [item["report"] for item in s["dispatches"]],
                "This dispatch was already issued")
        entry = dict(by=by, report=report, file=file, round=s["round"] + 1)
        return s | dict(phase="work", round=s["round"] + 1, reports={}, unread=[], missing=[],
                        fault=None, dispatches=[*s["dispatches"], entry])

    def on_decide(self, s, d, at):
        """The operator decides for a team without an arbiter agent."""
        fields(d, ("choice", "report", "snapshot"))
        require(s["plan"]["roles"]["arbiter"] is None, "An agent holds the arbiter seat")
        require(not s["active"] and not self.closed(s), "Admission is closed")
        file = filename(s, "operator", name(d["choice"]))
        return self._judge(s, d["choice"], pin(d["report"]), pin(d["snapshot"]), file, "operator")

    def _assign(self, s, tasks):
        require(type(tasks) is dict and 1 <= len(tasks) <= 64, "Assign between 1 and 64 tasks")
        for worker, task in tasks.items():
            require(name(worker) not in RESERVED, "That name is reserved")
            fields(task, ("request", "notes"))
            s = self.issue(s, worker, "work", task["request"], notes=task["notes"],
                           round=s["round"])
        return s | dict(reports=without(s["reports"], *tasks),
                        missing=[role for role in s["missing"] if role not in tasks])

    def _report(self, s, turn, choice, snapshot):
        role = turn["role"]
        s = s | dict(reports=s["reports"] | {role: turn["report"]}, unread=[*s["unread"], role])
        if choice == "stop":
            # Nothing else starts in a stopped round. Running workers still settle.
            idle = [r for r, t in s["active"].items() if t["status"] in ("issued", "limited")]
            s = s | dict(fault=s["fault"] or turn["report"], active=without(s["active"], *idle),
                         missing=s["missing"] + idle)
        require(bool(s["active"]) == (snapshot is None), "Snapshot the work once it is quiet")
        return s | dict(snapshot=snapshot or s["snapshot"])

    def withdraw(self, s, role):
        """A paused operator may take back a worker's result before the lead sees it."""
        turn = s["latest"].get(role)
        require(s["phase"] == "work" and s["paused"] and not s["active"] and role in s["unread"],
                "Only a paused, unread worker result can be retried")
        reports = without(s["reports"], role)
        fault = None if s["fault"] == turn["report"] else s["fault"]
        return s | dict(reports=reports, unread=[r for r in s["unread"] if r != role], fault=fault,
                        latest=without(s["latest"], role)), turn

    def dropped(self, s, turn):
        if turn["kind"] == "work":
            return s | dict(missing=[*s["missing"], turn["role"]])
        return super().dropped(s, turn)

    def on_restore(self, s, d, at):
        """The working directory matches the last snapshot again."""
        fields(d, ("evidence",))
        pin(d["evidence"])
        require(all(turn["status"] != "running" for turn in s["active"].values()),
                "Wait for running turns to settle")
        return s

    def reconfigure(self, s, plan):
        check(plan)
        return s

    @staticmethod
    def summary(s):
        return dict(phase=s["phase"], round=s["round"], reports=sorted(s["reports"]),
                    stopped=bool(s["fault"]), finished=s["phase"] == "approved")
