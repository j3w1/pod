"""Tidy integrated builders on acceptance and finished workers at closure. Keep and name unsafe work."""

from pathlib import Path

from . import capacity, ending, gitio, orca, proof
from .errors import PodError
from .state import State


def tidy(writer, root: Path, state: State, *, again: str | None = None) -> dict:
    results = {fact["assignment"]: fact for fact in state.of("result")}
    rows = [row for ident, row in state.assignments.items() if row.get("dispatch")
            and (again or (row["role"] == "implement" and results.get(ident, {}).get("decision") == "integrated"))]
    run = state.objective.get("run")
    if not run or not rows:
        return {}
    retry = {"next": f"run `{again}` again to finish cleaning up; the delivery itself is unaffected"} if again else {}
    try:
        workers = {row["dispatch"]: row for row in orca.workers(run)}
    except PodError as exc:
        return {"cleanup": {"kept": [f"everything: Orca could not be read ({exc.code})"]}, **retry}
    safe = [effect["intent"]["head"] for effect in state.merges() if state.merged(effect)]
    target = state.objective.get("target")
    target_ref = f"refs/remotes/origin/{target}" if target else None
    if again and target_ref and not gitio.known(root, target_ref):
        target_ref = f"refs/heads/{target}"
    objective_branch = state.objective.get("branch")
    prior = state.cleanup_paths()
    follow_up = {row.get("dispatch") for row in state.assignments.values() if row["role"] == "investigate"} if not again else set()
    settled, release, remove, kept = [], [], {}, []
    for row in rows:
        dispatch = row["dispatch"]
        worker = workers.get(dispatch)
        name = f"{row['id']} ({row['title'][:40]})"
        if worker and orca.start_attempt_settled(worker):
            settled.append(dispatch)
        result = results.get(row["id"], {})
        if worker is None or orca.live(worker) or (not _finished(worker) and not result.get("runtime_ended")):
            kept.append(f"{name}: " + ("Orca does not list it" if worker is None else "still running" if orca.live(worker)
                                       else f"Orca does not show that it finished ({worker['status']}, {worker['state']})"))
            continue
        place, terminal = worker.get("worktree"), worker["terminal"]
        attempts = [(intent, outcome) for intent, outcome in prior.get(place, ()) if intent["n"] > row["n"]]
        if any(place in outcome.get("removed", ()) for _, outcome in attempts):
            continue
        if row.get("worktree", "").startswith("new-") and place and Path(place).is_dir():
            try:
                path = Path(place)
                identity = gitio.worktree_identity(path)
                branch, head = identity["branch"], identity["head"]
                if attempts and attempts[0][0].get("worktrees", {}).get(place) != identity:
                    raise PodError("worktree_changed", "the original checkout could not be verified after a previous cleanup")
                if path == root or place == state.objective.get("worktree") or (branch and branch == objective_branch):
                    raise PodError("objective_worktree", "it holds the objective branch" if branch == objective_branch else "it is the objective checkout")
                if not worker["owned"]:
                    raise PodError("terminal_owner", "its worker's terminal is not Orca's to release")
                if terminal not in ("reclaimable", "retained", "released"):
                    raise PodError("terminal_state", f"its worker's terminal is {terminal or 'in an unknown state'}")
                _check_worktree(path, branch, state, worker, workers.values(), follow_up)
                if not proof.worker_commit_safe(root, objective_branch, target_ref, head, result, safe, closing=bool(again)):
                    raise PodError("worktree_undelivered", "it holds commits that were not delivered")
                remove.setdefault(place, (identity, dispatch if terminal != "released" else None, result))
            except (PodError, OSError) as exc:
                kept.append(f"worktree {place}: {exc}")
        elif terminal == "reclaimable" and worker["owned"]:
            release.append(dispatch)
        elif terminal != "released":
            reason = ("its terminal is not Orca's to release" if terminal == "reclaimable"
                      else f"its terminal is {terminal or 'in an unknown state'}"
                      + (f" ({worker['retained']})" if worker.get("retained") else ""))
            kept.append(f"{name}: {reason}")
    failed, released, removed = False, [], []
    if release or remove:
        ident = state.next_id("k", state.effects)
        writer.append({"kind": "effect", "effect": "cleanup", "phase": "intent", "id": ident,
                       "release": release + [item[1] for item in remove.values() if item[1]],
                       "remove": list(remove), "worktrees": {place: item[0] for place, item in remove.items()}})
        actions = [(None, ({}, dispatch, {})) for dispatch in release] + list(remove.items())
        for place, (identity, dispatch, result) in actions:
            try:
                if dispatch:
                    if problem := _release(dispatch):
                        raise PodError("release", problem)
                    released.append(dispatch)
                if place is None:
                    continue
                path = Path(place)
                branch, head = identity["branch"], identity["head"]
                if claim := ending.worktree_claim(state, place, branch):
                    raise PodError("worktree_claimed", claim)
                if gitio.worktree_identity(path) != identity:
                    raise PodError("worktree_changed", "its checkout, HEAD or branch changed during cleanup")
                if not proof.worker_commit_safe(root, objective_branch, target_ref, head, result, safe, closing=bool(again)):
                    raise PodError("worktree_changed", "its integration is no longer reachable")
                orca.call("worktree", "rm", "--worktree", f"path:{place}")
                removed.append(place)
            except PodError as exc:
                if place is None:
                    kept.append(f"worker {dispatch}: {exc}")
                elif exc.code == "release":
                    kept.append(f"worktree {place}: its worker's terminal was not released: {exc}")
                else:
                    kept.append(f"worktree {place}: Orca did not remove it ({exc.code}: {str(exc)[:120]})")
                failed = True
                continue
            if branch:
                problem = ending.worktree_claim(state, place, branch)
                if not problem and not proof.worker_commit_safe(root, objective_branch, target_ref, head, result, safe, closing=bool(again)):
                    problem = "its integration is no longer reachable"
                if not problem and gitio.known(root, f"refs/heads/{branch}") == head and gitio.git(root, "branch", "-D", branch, check=False).returncode:
                    problem = "Git did not delete it after worktree removal"
                if problem:
                    kept.append(f"branch {branch}: {problem}")
        writer.append({"kind": "effect", "effect": "cleanup", "phase": "outcome", "id": ident, "released": released,
                       "removed": removed, "kept": kept})
    if settled:
        capacity.wake(settled=settled)
    cleanup = {key: value for key, value in (("released", released), ("removed", removed), ("kept", kept)) if value}
    return {**({"cleanup": cleanup} if cleanup else {}), **(retry if failed else {})}


def _finished(worker: dict) -> bool:
    return worker["status"] == "completed" and worker["state"] in ("succeeded", "failed")


def _release(dispatch: str) -> str | None:
    try:
        state = orca.call("orchestration", "worker-release", "--dispatch", dispatch).get("state")
    except PodError as exc:
        return f"Orca did not release it ({exc.code})"
    return None if state == "released" else f"Orca reports it {state or 'in an unknown state'} after the release was asked"


def _check_worktree(place: Path, branch: str | None, state: State, worker: dict, workers, follow_up: set) -> None:
    if any(other is not worker and other.get("worktree") == str(place)
           and (not _finished(other) or other["dispatch"] in follow_up) for other in workers):
        raise PodError("worktree_shared", "another worker is using it")
    ending.check_worker_checkout(state, place, branch, worker)
