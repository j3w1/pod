"""How jobs went in review, per model. Derived from every objective's log; only the coordinator's model is recorded.

A job is an objective with at least one review that counts toward the review cap. It is judged as
its first review found it: written by the workers whose results were integrated before that review
was dispatched, or by its coordinator when there were none, and coordinated by whoever dispatched
that review. A model that was not observed is `unknown`.
"""

from datetime import datetime
from pathlib import Path
import re
from statistics import mean, median

from . import log, routefile
from .errors import PodError
from .state import State, fold

SCHEMA = "pod-results/v1"
UNKNOWN = "unknown"
PROGRAMS = {"claude": "claude", "codex": "codex", "agy": "antigravity"}     # an agent's executable and its name in routes
_MODEL = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,119})(?:\[[a-z0-9]+\])?")     # `[1m]` names a context size, not a model


def _model(route: str | None) -> str | None:
    """`agent/model` of a route; effort is left out, so one model is one row."""
    return "/".join(route.split("/")[:2]) if route else None


def observed_coordinator(*, proc: Path = Path("/proc"), pid: str = "self") -> str | None:
    """The model of the agent this command runs under, as that agent's own command line states it.

    Orca reports which agent a terminal holds but not its model. The nearest agent among this
    process's ancestors decides; one started without a model argument leaves the model unknown.
    """
    seen = set()
    while pid not in seen and pid not in ("0", "1"):
        seen.add(pid)
        try:
            argv = [item.decode(errors="replace") for item in (proc / pid / "cmdline").read_bytes().split(b"\0")]
            status = (proc / pid / "status").read_text(errors="replace")
        except OSError:
            return None
        agent = PROGRAMS.get(argv[0].rpartition("/")[2])
        if agent:
            named = [value for flag, value in zip(argv, argv[1:]) if flag == "--model" or (flag == "-m" and agent == "codex")]
            named += [item.removeprefix("--model=") for item in argv if item.startswith("--model=")]
            match = _MODEL.fullmatch(named[0]) if len(named) == 1 else None
            return _model(routefile.canonical_effective({"agent": agent, "model": match[1]})) if match else None
        parent = re.search(r"^PPid:\s*(\d+)$", status, re.MULTILINE)
        if not parent:
            return None
        pid = parent[1]
    return None


def _job(state: State) -> dict | None:
    """One objective's first pass, rounds, minutes and models, or None when no review of it counted."""
    from .commands import _counts
    reviews = [entry for entry in state.entries if _counts(entry)]
    if not reviews:
        return None
    rounds: dict[str, bool] = {}                 # each reviewed commit (or folder plan): whether every review of it passed
    for review in reviews:
        plan = (state.assignments.get(review.get("reviewer")) or {}).get("plan")
        key = str(review.get("commit") or plan or review.get("reviewer"))
        rounds[key] = rounds.get(key, True) and review["verdict"] == "pass"
    asked = next((entry for entry in state.entries if entry.get("kind") == "assignment"
                  and entry["id"] == reviews[0].get("reviewer")), reviews[0])
    writers = set()
    for done in state.of("result"):
        if done["n"] < asked["n"] and done.get("role") == "implement" and done.get("decision") == "integrated":
            row = state.assignments.get(done["assignment"]) or {}
            writers.add(_model(row.get("effective") or (row.get("route") if row.get("effective_seen") else None)))
    minutes = None
    if rounds[key]:                              # `key` is the last round; a job still failing has no finishing time yet
        opened, passed = (datetime.fromisoformat(entry["at"]) for entry in (state.entries[0], reviews[-1]))
        minutes = (passed - opened).total_seconds() / 60
    coordinator = asked.get("coordinator")
    return {"first_pass": next(iter(rounds.values())), "rounds": len(rounds), "minutes": minutes,
            "coordinated": {coordinator}, "wrote": writers or {coordinator}}


def _rows(jobs: list[dict], part: str) -> list[dict]:
    rows = []
    for model in {name for job in jobs for name in job[part]}:
        mine = [job for job in jobs if model in job[part]]
        passed = sum(job["first_pass"] for job in mine)
        timed = [job["minutes"] for job in mine if job["minutes"] is not None]
        rows.append({"model": model or UNKNOWN, "jobs": len(mine), "first_pass": passed,
                     "first_pass_rate": round(passed / len(mine), 2), "rounds": round(mean(job["rounds"] for job in mine), 1),
                     "minutes": round(median(timed)) if timed else None})
    return sorted(rows, key=lambda row: (-row["jobs"], row["model"]))


def _text(row: dict) -> str:
    return (f"{row['model']}: {row['jobs']} jobs, first pass {row['first_pass']} ({row['first_pass_rate']:.0%}), "
            f"{row['rounds']} rounds, " + ("minutes unknown" if row["minutes"] is None else f"{row['minutes']} minutes"))


def per_model(*, typed: bool = False) -> dict:
    """Every objective on this host, open or ended. A log that cannot be read is named, never skipped in silence."""
    jobs, unreadable = [], []
    for target in log.every():
        try:
            entries = log.read(target)
            job = _job(fold(entries)) if entries else None
        except (PodError, KeyError, TypeError, ValueError):
            unreadable.append(f"{target.parent.name}/{target.stem}")
            continue
        if job:
            jobs.append(job)
    tables = {part: _rows(jobs, part) for part in ("wrote", "coordinated")}
    if not typed:
        tables = {part: [_text(row) for row in rows] for part, rows in tables.items()}
    return {"schema": SCHEMA, "jobs": len(jobs), **tables, "unreadable": unreadable}
