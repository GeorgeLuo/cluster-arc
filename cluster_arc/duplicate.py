"""Start the next team from an approved one.

The new team gets its own journal, a copy of the approved work and a new goal.
Members you carry continue their conversations. Everyone else starts fresh and
can never pick up one of the earlier conversations.
"""
from .job import Job
from .journal import Journal
from .messages import JobMessages, Timeline
from .records import directory, put, require


def duplicate(source, target, goal, *, carry=(), adapter=None, **options):
    """Create the team and return its Job. Nothing starts until you run it.

    carry names members of the source. As a mapping it can also take members of
    other jobs, in the form Job.create uses.
    """
    job = source if isinstance(source, Job) else Job(source)
    s = job.state()
    require(job.kind == "team" and s["phase"] == "approved", "Only an approved team can be duplicated")
    if not isinstance(carry, dict):
        require(len(set(carry)) == len(carry), "Name each carried member once")
        carry = {role: (job, role) for role in carry}
    with Journal(job.path, job.rules) as journal:
        approval = next(receipt for row, receipt in journal.events()
                        if row["seq"] == s["approval"]["seq"])

    def prepare(root, objects):
        job.objects.restore(s["approval"]["snapshot"], root / "work")
        past = directory(directory(root / "inputs/ancestry") / job.root.name)
        for name, entry in job.objects.load(s["inputs"]).items():
            # Earlier material keeps its path. Only the goal is replaced.
            job.objects.write(entry, (past if name == "goal.md" else root / "inputs") / name,
                              writable=False)
        job.objects.restore(s["approval"]["snapshot"], past / "work", writable=False)
        for path in job.reports():
            put(directory(past / "reports") / path.name, path.read_bytes())
        said = [message.render(late, True) for message, late in Timeline().merge(JobMessages(job)())]
        put(past / "messages.jsonl", "".join(line + "\n" for line in said).encode())
        return dict(name=job.root.name, approval=approval,
                    members={role: kept["id"] for role, kept in s["sessions"].items()})

    return Job.create(target, s["plan"], adapter=adapter or job.adapter_name, goal=goal,
                      carry=carry, prepare=prepare, **options)
