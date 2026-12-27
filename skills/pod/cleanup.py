"""Release integrated builders on acceptance and tidy finished workers at closure.

Copied work can justify removing its clean checkout. Only delivery of the exact commit
can justify deleting a branch, and only at closure.
"""

from pathlib import Path

from . import capacity, ending, gitio, orca, proof
from .errors import PodError
from .state import State


def tidy(writer, root: Path, state: State, *, target_head: str | None = None, again: str | None = None, accepted: str | None = None) -> dict:
    """Release and remove what this objective created and no longer needs."""
    run = state.objective.get("run")
    rows = [row for row in state.assignments.values() if row.get("dispatch") and (accepted is None or row["id"] == accepted)]
    if not run or not rows:
        return {}
    retry = {"next": f"run `{again}` again to finish cleaning up; the delivery itself is unaffected"} if again else {}
    try:
        workers = {row["dispatch"]: row for row in orca.workers(run)}
    except PodError as exc:
        return {"cleanup": {"kept": [f"everything: Orca could not be read ({exc.code})"]}, **retry}
    repository = gitio.repository(root)[0] if state.objective.get("workspace_kind") != "folder" else ""
    settled = []
    release, remove, kept = [], {}, []
    for row in rows:
        worker = workers.get(row["dispatch"])
        name = f"{row['id']} ({row['title'][:40]})"
        if worker and orca.start_attempt_settled(worker):
            settled.append(row["dispatch"])
        result = state.result(row["id"]) or {}
        if worker is None or orca.live(worker) or (not _finished(worker) and not result.get("runtime_ended")):
            kept.append(f"{name}: " + ("Orca does not list it" if worker is None else "still running" if orca.live(worker)
                                       else f"Orca does not show that it finished ({worker['status']}, {worker['state']})"))
            continue
        place = worker.get("worktree")
        if row.get("worktree", "").startswith("new-") and place and Path(place).is_dir() and place not in remove:
            try:
                branch, head = gitio.branch(Path(place)), gitio.commit(Path(place))
                if worker["terminal"] == "released":
                    ending.check_cleanup_retry(state, place, row["n"])
                if not worker["owned"]:
                    raise PodError("terminal_owner", "its worker's terminal is not Orca's to release")
                if worker["terminal"] not in ("reclaimable", "retained", "released"):
                    raise PodError("terminal_state", f"its worker's terminal is {worker['terminal'] or 'in an unknown state'}")
                _check_checkout(root, repository, state, Path(place), branch, head, worker, workers, result, target_head, closing=bool(again))
                remove[place] = (branch, head, worker, result)
            except (PodError, OSError) as exc:
                kept.append(f"worktree {place}: {exc}")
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
                   "release": release + [worker["dispatch"] for _, _, worker, _ in remove.values()
                                         if worker["terminal"] != "released"], "remove": list(remove)})
    released, removed, uncertain, failed = [], [], [], 0
    for dispatch in release:
        problem = _release(dispatch)
        released += [] if problem else [dispatch]
        kept += [f"worker {dispatch}: {problem}"] if problem else []
        failed += bool(problem)
    for place, (branch, head, worker, result) in remove.items():
        try:
            if worker["terminal"] != "released":
                if problem := _release(worker["dispatch"]):
                    raise PodError("release", f"its worker's terminal was not released: {problem}")
                released.append(worker["dispatch"])
            _check_checkout(root, repository, state, Path(place), branch, head, worker, workers, result, target_head, closing=bool(again))
            orca.call("worktree", "rm", "--worktree", f"path:{place}")
            removed.append(place)
        except (PodError, OSError) as exc:
            code = getattr(exc, "code", type(exc).__name__)
            reason = str(exc) if code == "release" else f"Orca did not remove it ({code}: {str(exc)[:120]})"
            kept.append(f"worktree {place}: {reason}")
            if code == "orca_unknown":
                uncertain.append(place)
            failed += 1
            continue
        if again and branch and any(gitio.is_ancestor(root, head, commit)
                                    for commit in proof.cleanup_delivery_heads(root, state, target_head)):
            if problem := ending.delete_worker_branch(root, repository, state, Path(place), branch, head):
                kept.append(f"branch {branch}: {problem}")
    writer.append({"kind": "effect", "effect": "cleanup", "phase": "outcome", "id": ident, "released": released,
                   "removed": removed, "kept": kept, **({"uncertain": uncertain} if uncertain else {})})
    if settled:
        capacity.wake(settled=settled)
    result = {"cleanup": {key: value for key, value in (("released", released), ("removed", removed), ("kept", kept)) if value}}
    return {**result, **retry} if failed else result


def _finished(worker: dict) -> bool:
    """Whether Orca positively shows the worker reported and ended. A stopped or abandoned one proves nothing."""
    return worker["status"] == "completed" and worker["state"] in ("succeeded", "failed")


def _release(dispatch: str) -> str | None:
    """Ask Orca to release one worker's terminal. Returns why it is not released, read from Orca's own receipt."""
    try:
        state = orca.call("orchestration", "worker-release", "--dispatch", dispatch).get("state")
    except PodError as exc:
        return f"Orca did not release it ({exc.code})"
    return None if state == "released" else f"Orca reports it {state or 'in an unknown state'} after the release was asked"


def _check_checkout(root, repository, state, place, branch, head, worker, workers, result, fetched, *, closing) -> None:
    if place == root or str(place) == state.objective.get("worktree") or (branch and branch == state.objective.get("branch")):
        raise PodError("objective_worktree", "it holds the objective branch or checkout")
    investigations = {row.get("dispatch") for row in state.assignments.values() if row["role"] == "investigate"} if not closing else set()
    if any(other is not worker and other.get("worktree") == str(place)
           and (not _finished(other) or other["dispatch"] in investigations) for other in workers.values()):
        raise PodError("worker_checkout", "another worker is using it")
    ending.check_worker_checkout(repository, state, place, branch, worker)
    if gitio.branch(place) != branch or gitio.commit(place) != head:
        raise PodError("worktree_changed", "its HEAD or branch changed during cleanup")
    safe = proof.cleanup_delivery_heads(root, state, fetched)
    delivered = closing and any(gitio.is_ancestor(root, head, commit) for commit in safe)
    if not delivered and not proof.integration_reachable(root, state, result, head, safe):
        raise PodError("worktree_undelivered", "it holds commits that were not delivered")
