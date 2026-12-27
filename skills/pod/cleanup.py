"""Tidy integrated builders on acceptance and finished workers at closure.
Keep and name unsafe work. The next integrated acceptance or closure retries worktree cleanup.
"""

from pathlib import Path

from . import capacity, gitio, log, orca, proof
from .errors import PodError
from .state import State, fold


def tidy(writer, root: Path, state: State, *, target_head: str | None, again: str | None = None) -> dict:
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
    if target_head:
        safe.append(target_head)
    objective_branch, closing = state.objective.get("branch"), bool(again)
    removed_at = {place: entry["n"] for entry in state.entries
                  if entry.get("effect") == "cleanup" and entry.get("phase") == "outcome"
                  for place in entry.get("removed", ())}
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
        if place and removed_at.get(place, 0) > row["n"]:
            continue
        if row.get("worktree", "").startswith("new-") and place and Path(place) != root and Path(place).is_dir():
            path = Path(place)
            branch, head = gitio.branch(path), gitio.known(path, "HEAD")
            reason = ("its worker's terminal is not Orca's to release" if not worker["owned"]
                      else f"its worker's terminal is {terminal or 'in an unknown state'}"
                      if terminal not in ("reclaimable", "retained", "released") else
                      "it holds the objective branch" if branch and branch == objective_branch else
                      "it holds commits that were not delivered"
                      if not proof.worker_commit_safe(root, objective_branch, head, result, safe, closing=closing) else
                      _why_keep(path, worker, workers.values(), follow_up, state.id))
            if reason:
                kept.append(f"worktree {place}: {reason}")
            elif place not in remove:
                remove[place] = (branch, head, dispatch if terminal != "released" else None, result)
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
                       "release": release + [item[2] for item in remove.values() if item[2]], "remove": list(remove)})
        actions = [(None, (None, None, dispatch, {})) for dispatch in release] + list(remove.items())
        for place, (branch, head, dispatch, result) in actions:
            try:
                if dispatch:
                    if problem := _release(dispatch):
                        raise PodError("release", problem)
                    released.append(dispatch)
                if place is None:
                    continue
                path = Path(place)
                if gitio.known(path, "HEAD") != head or gitio.branch(path) != branch:
                    raise PodError("worktree_changed", "its HEAD or branch changed during cleanup")
                if not proof.worker_commit_safe(root, objective_branch, head, result, safe, closing=closing):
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
            if branch and gitio.known(root, f"refs/heads/{branch}") == head and gitio.git(root, "branch", "-D", branch, check=False).returncode:
                kept.append(f"branch {branch}: Git did not delete it after worktree removal")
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


def _why_keep(place: Path, worker: dict, workers, follow_up: set, objective: str) -> str | None:
    try:
        if any(other is not worker and other.get("worktree") == str(place)
               and (not _finished(other) or other["dispatch"] in follow_up) for other in workers):
            return "another worker is using it"
        for other in log.every():
            claim = fold(log.read(other))
            if claim.entries and not claim.closed and claim.id != objective and claim.objective.get("worktree") == str(place):
                return f"objective {claim.id} works in it"
        if gitio.dirty(place):
            return "it has uncommitted or untracked files"
        open_ = orca.call("terminal", "list", "--worktree", f"path:{place}").get("terminals")
        if not isinstance(open_, list) or any(not isinstance(item, dict) or not item.get("handle") for item in open_):
            return "the terminals open in it could not be read"
        if any(item["handle"] != worker.get("handle") for item in open_):
            return "a terminal other than its worker's is open in it"
    except (PodError, OSError) as exc:
        return f"its state could not be read ({getattr(exc, 'code', type(exc).__name__)})"
    return None
