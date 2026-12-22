"""How jobs went in review, per model. Derived from every objective's log; only the coordinator's model is recorded.

A job is an objective with at least one review that counts toward the review cap. It is judged as
the review dispatched first found it: written by the workers whose work it read, or by its
coordinator when there were none, and coordinated by whoever dispatched that review. A model that
was not observed, and a worker whose work it may or may not have read, is `unknown`.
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


def _writers(state: State, started: dict[str, dict], asked: int, read: str | None) -> set[str | None]:
    """The models of the workers whose work was in the commit `read` when entry `asked` sent it to review.

    Every implementer dispatched before that is settled from the log alone. One whose work may or may not
    have been in that commit counts as an unknown writer; so an empty set means that no worker wrote any of it."""
    found = set()
    for ident, row in state.assignments.items():
        if row.get("role") != "implement" or row.get("void") or started[ident]["n"] > asked:
            continue
        done, base = state.result(ident) or {}, row.get("base")
        if done and done.get("decision") != "integrated":
            continue
        if base and base in (read, done.get("commit")):      # it started from the reviewed commit, or changed nothing
            continue
        held = read and (done.get("commit") == read or (done.get("integrated_at") == read and done.get("contained")))
        if done and (done["n"] < asked or held):
            found.add(_model(row.get("effective") or (row.get("route") if row.get("effective_seen") else None)))
        else:
            found.add(None)
    return found


def _job(state: State) -> dict | None:
    """One objective's first pass, rounds, minutes and models, or None when no review of it counted."""
    from .commands import _counts
    started: dict[str, dict] = {}                # each assignment as it was first recorded, at its dispatch
    for entry in state.entries:
        if entry.get("kind") == "assignment":
            started.setdefault(entry["id"], entry)
    # In the order they were dispatched; results can be accepted in another. A carried review has only its own entry.
    reviews = sorted(((started.get(entry.get("reviewer"), entry), entry) for entry in state.entries if _counts(entry)),
                     key=lambda pair: pair[0]["n"])
    if not reviews:
        return None
    rounds: dict[str, list[dict]] = {}           # the reviews of each commit (or folder plan)
    for asked, review in reviews:
        rounds.setdefault(str(review.get("commit") or asked.get("plan") or review.get("reviewer")), []).append(review)
    passed = [all(review["verdict"] == "pass" for review in found) for found in rounds.values()]
    asked, first = reviews[0]
    minutes = None
    if passed[-1]:                               # a job still failing has no finishing time yet
        opened = datetime.fromisoformat(state.entries[0]["at"])
        minutes = (max(datetime.fromisoformat(review["at"]) for review in [*rounds.values()][-1]) - opened).total_seconds() / 60
    coordinator = asked.get("coordinator")
    return {"first_pass": passed[0], "rounds": len(rounds), "minutes": minutes, "coordinated": {coordinator},
            "wrote": _writers(state, started, asked["n"], first.get("commit")) or {coordinator}}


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
