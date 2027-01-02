"""A review team. An arbiter writes each dispatch and judges the result. A lead
carries it out through named workers.

    draft --dispatch--> work --candidate or stop--> review --approve--> approved
                          ^                           |
                          +---------dispatch----------+

The lead continues when every worker has returned. It can also ask to continue as
soon as one has. Then it gives idle workers their next task or waits on, and the
round only ends once everybody is back. An operator can steer a waiting lead, which
then gets a turn at once, whatever it waits for.

The arbiter seat belongs to an agent, or to the operator when the plan leaves
it empty. The rules check order, identity and evidence. They cannot tell
whether a report is true, which is the arbiter's job.
"""
from datetime import datetime

from . import scheduling
from .asks import Asks
from .checks import count, fields, name, pin
from .records import require
from .turns import SWAPPED, filename, role_settings, steered, target, without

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


def _worker(plan, role):
    shared = plan["roles"]["worker"]
    profile = plan.get("worker_profiles", {}).get(role)
    return without(shared, "backup") | dict(profile=profile) if profile else shared


def check(plan):
    fields(plan, ("kind", "roles"), ("parallel", "window", "max_turns", "ignore",
                                    "worker_efforts", "worker_profiles", "independent",
                                    "lead_check_seconds"))
    fields(plan["roles"], (*CONTROLLERS, "worker"))
    for role, spec in plan["roles"].items():
        if role != "arbiter" or spec is not None:
            role_settings(spec)
    count(plan.get("parallel", 1), 1)
    seats = plan.get("independent", [])
    require(type(seats) is list and all(name(r) not in RESERVED for r in seats)
            and len(seats) == len(set(seats)), "Give distinct worker names for independent seats")
    if "lead_check_seconds" in plan:
        count(plan["lead_check_seconds"], 1)
    ignored = plan.get("ignore", [])
    require(type(ignored) is list and all(type(part) is str for part in ignored),
            "Ignore is a list of file or directory names")
    profiles = plan.get("worker_profiles", {})
    require(type(profiles) is dict, "Worker profiles map worker names to settings")
    for role, profile in profiles.items():
        require(name(role) not in RESERVED, "That name is reserved")
        target(profile)
    efforts = plan.get("worker_efforts", {})
    require(type(efforts) is dict, "Worker efforts map worker names to levels")
    for role, level in efforts.items():
        require(name(role) not in RESERVED, "That name is reserved")
        worker = _worker(plan, role)
        # Validate the merged settings, including size and distinctness from the backup.
        role_settings(worker | dict(profile=worker["profile"] | dict(effort=name(level))))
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
                       until="all", fault=None, dispatches=[], stops=[])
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
        require(role in s["turns"] or role in s["sessions"] or role in s.get("replacements", {}),
                "Unknown worker")
        return _worker(s["plan"], role)

    def replace(self, s, role, profile):
        if role in CONTROLLERS:
            return super().replace(s, role, profile)
        plan = s["plan"]
        profiles = plan.get("worker_profiles", {}) | {role: profile}
        if role in plan.get("worker_efforts", {}):
            plan = plan | dict(worker_efforts=without(plan["worker_efforts"], role))
        return s | dict(plan=check(plan | dict(worker_profiles=profiles)))

    def worker_profile(self, s, role):
        """The profile of a worker's next task. The plan may name a worker before its first one.

        role() omits effort overrides, so another effort does not end a conversation.
        """
        levels = s["plan"].get("worker_efforts", {})
        require(name(role) not in RESERVED and
                (role in levels or role in s["turns"] or role in s["sessions"]
                 or role in s["plan"].get("independent", ())
                 or role in s["plan"].get("worker_profiles", {})), "Unknown worker")
        spec = _worker(s["plan"], role)
        if role in s["switched"]:
            require(spec.get("backup"), "This worker needs its backup profile")
            return spec["backup"]
        profile = spec["profile"]
        return profile | dict(effort=levels[role]) if role in levels else profile

    def resolved_profile(self, s, role):
        """The actual issued settings take precedence over next-task defaults."""
        if role in s["active"]:
            return s["active"][role]["profile"]
        if role not in CONTROLLERS:
            return self.worker_profile(s, role)
        return self.role(s, role)["backup" if role in s["switched"] else "profile"]

    def check_at(self, s):
        if s["phase"] == "work" and not self.due(s) and not self.closed(s):
            return scheduling.deadline(s, s["plan"].get("lead_check_seconds"), scheduling.workers(s))
        return None

    def issue(self, s, role, *args, **about):
        if role not in CONTROLLERS and role not in s["turns"]:
            s = s | dict(turns=s["turns"] | {role: 0})
        if role in s["plan"].get("worker_efforts", {}) and role not in s["switched"]:
            about.update(profile=self.worker_profile(s, role), effort_override=True)
        return super().issue(s, role, *args, **about)

    def due(self, s):
        if s["phase"] == "work" and s["active"]:
            # A stop ends the round for everyone, so then the lead waits for all in any case.
            early = s["until"] == "any" and s["unread"] or steered(s, "lead")
            seats = s["plan"].get("independent", ())
            if seats and (set(seats).intersection(s["unread"]) or scheduling.opportunity(s, seats)):
                early = True
            return "lead" if early and not s["fault"] and "lead" not in s["active"] else None
        if s["active"] or s["phase"] == "approved":
            return None
        if s["phase"] == "work":
            return "lead"
        return "arbiter" if s["plan"]["roles"]["arbiter"] else None

    def wakes(self, s, role):
        return role == "lead" and s["phase"] == "work"

    def decisions(self, s, turn):
        if turn["role"] == "arbiter":
            return self.verdicts(s)
        if turn["role"] != "lead":
            return ("return", "stop")
        if turn.get("busy"):
            return ("assign", "wait")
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
        due = self.due(s)
        if due is None:
            when = self.check_at(s)
            if when is not None and datetime.fromisoformat(at).timestamp() >= when:
                due = "lead"
        require(d["role"] == due and not self.closed(s), "No turn is due for this role")
        about = {}
        if d["role"] == "lead":
            # Who was at work decides what the lead can do now, even if they return meanwhile.
            about["busy"] = sorted(s["active"])
            s = s | dict(unread=[])
        elif s["phase"] == "draft":
            s = s | dict(snapshot=pin(d["snapshot"]))
        else:
            require(d["snapshot"] == s["snapshot"], "The work changed before the review")
        return self.issue(s, d["role"], "decision", d["request"], notes=d["notes"], round=s["round"],
                          **about)

    def members(self, s):
        if s["phase"] != "approved":
            return {}
        return self.retained(s)

    def current(self, s, role):
        # After a reset, don't let the last answer's override leak into the next
        # question. Members without an override keep the historical rule.
        if role not in s["switched"] and (role in s["plan"].get("worker_efforts", {})
                                          or s["latest"].get(role, {}).get("effort_override")):
            return self.worker_profile(s, role)
        return super().current(s, role)

    def advanced(self, s, turn, d):
        fields(d, ("choice", "snapshot"), ("tasks", "until", "told"))
        choice, role = d["choice"], turn["role"]
        require(choice in self.choices(s, turn), "This role cannot decide that now")
        require((choice == "assign") == ("tasks" in d), "Only an assignment has tasks")
        require(choice in ("assign", "wait") or not d.keys() & {"until", "told"},
                "Only a lead that goes on can say when, or write to workers")
        require(d.get("until", "any") == "any", "The lead continues after all workers, or after any")
        if d["snapshot"] is not None:
            pin(d["snapshot"])
        if role == "arbiter":
            return self._judge(s, choice, turn["report"], d["snapshot"], turn["file"], "arbiter")
        if role != "lead":
            return self._report(s, turn, choice, d["snapshot"])
        require(bool(s["active"]) == (d["snapshot"] is None), "Snapshot the work once it is quiet")
        s = s | dict(snapshot=d["snapshot"] or s["snapshot"], until=d.get("until", "all"))
        for worker, body in (d.get("told") or {}).items():
            # Whoever returned meanwhile cannot hear it. The note then ends with that turn.
            require(worker in turn["busy"], "The lead can only write to a worker at work")
            s = self.write_note(s, None, worker, body, turn["settled"], only=True, by="lead")
        if choice == "wait":
            return s
        if choice == "assign":
            return self._assign(s, d["tasks"], turn["busy"])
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
                        until="all", fault=None, dispatches=[*s["dispatches"], entry])

    def on_decide(self, s, d, at):
        """The operator decides for a team without an arbiter agent."""
        fields(d, ("choice", "report", "snapshot"))
        require(s["plan"]["roles"]["arbiter"] is None, "An agent holds the arbiter seat")
        require(not s["active"] and not self.closed(s), "Admission is closed")
        file = filename(s, "operator", name(d["choice"]))
        return self._judge(s, d["choice"], pin(d["report"]), pin(d["snapshot"]), file, "operator")

    def _assign(self, s, tasks, busy):
        require(type(tasks) is dict and 1 <= len(tasks) <= 64, "Assign between 1 and 64 tasks")
        for worker, task in tasks.items():
            require(name(worker) not in RESERVED, "That name is reserved")
            require(worker not in busy, "The lead has not seen this worker's last report")
            fields(task, ("request", "notes"))
            if not s["fault"]:
                s = self.issue(s, worker, "work", task["request"], notes=task["notes"],
                               round=s["round"])
        if s["fault"]:
            # A worker stopped the round while the lead decided. These tasks never start.
            return s | dict(missing=[*s["missing"], *(role for role in tasks if role not in s["missing"])])
        return s | dict(reports=without(s["reports"], *tasks),
                        missing=[role for role in s["missing"] if role not in tasks])

    def _report(self, s, turn, choice, snapshot):
        role = turn["role"]
        s = s | dict(reports=s["reports"] | {role: turn["report"]}, unread=[*s["unread"], role])
        if choice == "stop":
            # Nothing else starts in a stopped round. Running workers still settle.
            idle = self.idle(s)
            s = s | dict(fault=s["fault"] or turn["report"], active=without(s["active"], *idle),
                         missing=s["missing"] + idle)
        require(bool(s["active"]) == (snapshot is None), "Snapshot the work once it is quiet")
        return s | dict(snapshot=snapshot or s["snapshot"])

    @staticmethod
    def idle(s):
        """Workers with a task that a stop keeps from starting. The lead is not one of them."""
        return [role for role, turn in s["active"].items()
                if role != "lead" and turn["status"] in ("issued", "limited")]

    def withdraw(self, s, role):
        """A paused operator may take back a worker's result before the lead sees it."""
        turn = s["latest"].get(role)
        require(role not in s.get("replacements", {}), "This result belongs to the agent that was replaced")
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

    def on_configure(self, s, d, at):
        """Only a named idle worker's effort can change without pausing the team."""
        if "plan" in d:
            return super().on_configure(s, d, at)
        fields(d, ("role", "effort"))
        role, level = d["role"], d["effort"]
        require(role not in CONTROLLERS, "Only workers have an effort of their own. "
                f"Change the profile of the {role} with swap or configure")
        self.worker_profile(s, role)
        require(role not in s["active"], "This worker has an unfinished turn")
        require(role not in s.get("replacements", {}), SWAPPED.format(role))
        require(role not in s["switched"], "This worker is using its backup")
        levels = s["plan"].get("worker_efforts", {})
        levels = without(levels, role) if level is None else levels | {role: level}
        return s | dict(plan=check(s["plan"] | dict(worker_efforts=levels)))

    def reconfigure(self, s, plan):
        check(plan)
        old, new = s["plan"].get("worker_efforts", {}), plan.get("worker_efforts", {})
        for r in s.get("replacements", {}):
            require(old.get(r) == new.get(r), SWAPPED.format(r))
        require(all(old.get(r) == new.get(r) for r in s["active"]),
                "A worker with an unfinished turn keeps its effort")
        require(all(old.get(r) == new.get(r) for r in s["switched"]),
                "A worker using its backup keeps its effort")
        return s

    @staticmethod
    def summary(s):
        return dict(phase=s["phase"], round=s["round"], reports=sorted(s["reports"]),
                    stopped=bool(s["fault"]), finished=s["phase"] == "approved")
