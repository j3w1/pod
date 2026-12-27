"""Tidy integrated builders on acceptance and finished workers at closure.

Orca proves ownership and release. Git checks cleanliness and a reachable delivery or integration.
Unsafe work stays and is named. The next integrated acceptance or closure retries failures.
"""

from pathlib import Path

from . import capacity, gitio, log, orca
from .errors import PodError
from .state import State, fold


def tidy(writer, root: Path, state: State, *, target_head: str | None, again: str | None = None) -> dict:
    run = state.objective.get("run")
    results = {row["id"]: state.result(row["id"]) or {} for row in state.assignments.values() if row.get("dispatch")}
    rows = [row for ident, row in state.assignments.items() if ident in results
            and (again or (row["role"] == "implement" and results[ident].get("decision") == "integrated"))]
    if not run or not rows:
        return {}
    retry = {"next": f"run `{again}` again to finish cleaning up; the delivery itself is unaffected"} if again else {}
    try:
        workers = {row["dispatch"]: row for row in orca.workers(run)}
    except PodError as exc:
        return {"cleanup": {"kept": [f"everything: Orca could not be read ({exc.code})"]}, **retry}
    delivered = [effect["intent"]["head"] for effect in state.merges() if state.merged(effect)]
    safe = delivered + ([target_head] if target_head else [])
    branch = state.objective.get("branch")
    branch_head = gitio.known(root, f"refs/heads/{branch}") if branch else None
    integration_heads = safe + ([branch_head] if branch_head else [])
    settled = []
    release, remove, kept = [], {}, []
    for row in rows:
        worker = workers.get(row["dispatch"])
        name = f"{row['id']} ({row['title'][:40]})"
        if worker and orca.start_attempt_settled(worker):
            settled.append(row["dispatch"])
        result = results[row["id"]]
        if worker is None or orca.live(worker) or (not _finished(worker) and not result.get("runtime_ended")):
            kept.append(f"{name}: " + ("Orca does not list it" if worker is None else "still running" if orca.live(worker)
                                       else f"Orca does not show that it finished ({worker['status']}, {worker['state']})"))
            continue
        place = worker.get("worktree")
        made = str(row.get("worktree", "")).startswith("new-") and place and Path(place) != root   # Orca made it for this assignment
        if made and Path(place).is_dir() and place not in remove:
            reason = (None if worker["owned"] and worker["terminal"] in ("reclaimable", "retained", "released")
                      else "its worker's terminal is not Orca's to release" if not worker["owned"]
                      else f"its worker's terminal is {worker['terminal'] or 'in an unknown state'}")
            head = gitio.known(Path(place), "HEAD") if not reason else None
            reason = reason or _why_keep(Path(place), head, safe if again else (), integration_heads,
                                         result, worker, workers.values(), state.id)
            if reason:
                kept.append(f"worktree {place}: {reason}")
            else:               # its terminal goes with it: released first, and the worktree only if that succeeds
                remove[place] = (gitio.branch(Path(place)), head, row["dispatch"] if worker["terminal"] != "released" else None)
            continue
        if worker["terminal"] == "reclaimable" and worker["owned"]:
            release.append(row["dispatch"])
        elif worker["terminal"] == "reclaimable":
            kept.append(f"{name}: its terminal is not Orca's to release")
        elif worker["terminal"] != "released":
            kept.append(f"{name}: its terminal is {worker['terminal'] or 'in an unknown state'}"
                        + (f" ({worker['retained']})" if worker.get("retained") else ""))
    if not release and not remove:
        if settled:
            capacity.wake(settled=settled)
        return {"cleanup": {"kept": kept}} if kept else {}
    ident = state.next_id("k", state.effects)
    writer.append({"kind": "effect", "effect": "cleanup", "phase": "intent", "id": ident,
                   "release": release + [dispatch for _, _, dispatch in remove.values() if dispatch], "remove": list(remove)})
    released, removed, failed = [], [], 0
    for dispatch in release:
        problem = _release(dispatch)
        released += [] if problem else [dispatch]
        kept += [f"worker {dispatch}: {problem}"] if problem else []
        failed += bool(problem)
    for place, (branch, head, dispatch) in remove.items():
        try:
            problem = _release(dispatch) if dispatch else None
            if problem:
                raise PodError("release", f"its worker's terminal was not released: {problem}")
            released += [dispatch] if dispatch else []
            if gitio.known(Path(place), "HEAD") != head:
                raise PodError("worktree_changed", "its HEAD changed during cleanup")
            orca.call("worktree", "rm", "--worktree", f"path:{place}")     # never forced: Orca and Git refuse what is not clean
            removed.append(place)
        except PodError as exc:
            kept.append(f"worktree {place}: " + (str(exc) if exc.code == "release"
                                                 else f"Orca did not remove it ({exc.code}: {str(exc)[:120]})"))
            failed += 1
            continue
        if branch and gitio.known(root, f"refs/heads/{branch}") == head:    # its commits are delivered: the name is all that is left
            gitio.git(root, "branch", "-D", branch, check=False)
    writer.append({"kind": "effect", "effect": "cleanup", "phase": "outcome", "id": ident, "released": released,
                   "removed": removed, "kept": kept})
    if settled:
        capacity.wake(settled=settled)
    result = {"cleanup": {key: value for key, value in (("released", released), ("removed", removed), ("kept", kept)) if value}}
    return {**result, **retry} if failed else result


def _finished(worker: dict) -> bool:
    return worker["status"] == "completed" and worker["state"] in ("succeeded", "failed")


def _release(dispatch: str) -> str | None:
    try:
        state = orca.call("orchestration", "worker-release", "--dispatch", dispatch).get("state")
    except PodError as exc:
        return f"Orca did not release it ({exc.code})"
    return None if state == "released" else f"Orca reports it {state or 'in an unknown state'} after the release was asked"


def _why_keep(place: Path, head: str | None, safe, integration_heads: list[str], result: dict,
              worker: dict, workers, objective: str) -> str | None:
    try:
        if any(other is not worker and other.get("worktree") == str(place) and not _finished(other) for other in workers):
            return "another worker is using it"
        for other in log.every():
            claim = fold(log.read(other))
            if claim.entries and not claim.closed and claim.id != objective and claim.objective.get("worktree") == str(place):
                return f"objective {claim.id} works in it"
        if gitio.dirty(place):
            return "it has uncommitted or untracked files"
        if head is None:
            return "its HEAD could not be read"
        integrated = (result.get("decision") == "integrated" and result.get("contained") is True
                      and head == result.get("commit") and (at := result.get("integrated_at"))
                      and any(gitio.is_ancestor(place, at, commit) for commit in integration_heads))
        if not integrated and not any(gitio.is_ancestor(place, head, commit) for commit in safe):
            return "it holds commits that were not delivered"
        open_ = orca.call("terminal", "list", "--worktree", f"path:{place}").get("terminals")
        if not isinstance(open_, list) or any(not isinstance(item, dict) or not item.get("handle") for item in open_):
            return "the terminals open in it could not be read"
        if any(item["handle"] != worker.get("handle") for item in open_):
            return "a terminal other than its worker's is open in it"
    except (PodError, OSError) as exc:
        return f"its state could not be read ({getattr(exc, 'code', type(exc).__name__)})"
    return None
