"""Tidy finished workers at closure. Keep the original branch when only a copied result qualifies."""

from pathlib import Path

from . import capacity, ending, gitio, log, orca, proof
from .errors import PodError
from .state import State, fold


def tidy(writer, root: Path, state: State, *, target_head: str | None, again: str) -> dict:
    rows = [row for row in state.assignments.values() if row.get("dispatch")]
    if not state.objective.get("run") or not rows:
        return {}
    retry = f"run `{again}` again to finish cleaning up; the delivery itself is unaffected"
    try:
        workers = {row["dispatch"]: row for row in orca.workers(state.objective["run"])}
    except PodError as exc:
        return {"cleanup": {"kept": [f"everything: Orca could not be read ({exc.code})"]}, "next": retry}
    delivered = [effect["intent"]["head"] for effect in state.merges() if state.merged(effect)]
    safe = delivered + ([target_head] if target_head else [])
    settled, release, remove, kept = [], [], {}, []
    for row in rows:
        worker = workers.get(row["dispatch"])
        name = f"{row['id']} ({row['title'][:40]})"
        if worker and orca.start_attempt_settled(worker):
            settled.append(row["dispatch"])
        if worker is None or orca.live(worker) or (not _finished(worker) and not (state.result(row["id"]) or {}).get("runtime_ended")):
            kept.append(f"{name}: " + ("Orca does not list it" if worker is None else "still running" if orca.live(worker)
                                       else f"Orca does not show that it finished ({worker['status']}, {worker['state']})"))
            continue
        place = worker.get("worktree")
        made = str(row.get("worktree", "")).startswith("new-") and place and Path(place) != root
        if made and Path(place).is_dir() and place not in remove:
            reason = (None if worker["owned"] and worker["terminal"] in ("reclaimable", "retained", "released")
                      else "its worker's terminal is not Orca's to release" if not worker["owned"]
                      else f"its worker's terminal is {worker['terminal'] or 'in an unknown state'}")
            result = state.result(row["id"]) or {}
            if not reason:
                reason, copied = _why_keep(Path(place), safe, result, worker, list(workers.values()), state.id)
            if reason:
                kept.append(f"worktree {place}: {reason}")
            else:               # its terminal goes with it: released first, and the worktree only if that succeeds
                branch = None if copied else gitio.branch(Path(place))
                remove[place] = (branch, copied or gitio.commit(Path(place)),
                                 row["dispatch"] if worker["terminal"] != "released" else None,
                                 result["at"] if copied else None)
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
                   "release": release + [dispatch for _, _, dispatch, _ in remove.values() if dispatch], "remove": list(remove)})
    released, removed, failed = [], [], 0
    for dispatch in release:
        problem = _release(dispatch)
        released += [] if problem else [dispatch]
        kept += [f"worker {dispatch}: {problem}"] if problem else []
        failed += bool(problem)
    for place, (branch, head, dispatch, accepted) in remove.items():
        try:
            problem = _release(dispatch) if dispatch else None
            if problem:
                raise PodError("release", f"its worker's terminal was not released: {problem}")
            released += [dispatch] if dispatch else []
            if accepted:
                path = Path(place)
                if claim := ending.investigation_checkout_claim(path):
                    raise PodError("worktree_claimed", claim)
                if (not proof.checkout_predates_acceptance(path, accepted) or gitio.dirty(path)
                        or not proof.shared_checkout_branch(path, head) or gitio.known(path, "HEAD") != head):
                    raise PodError("worktree_changed", "the checkout no longer matches the accepted result on a clean shared branch")
            orca.call("worktree", "rm", "--worktree", f"path:{place}")     # never forced: Orca and Git refuse what is not clean
            removed.append(place)
        except PodError as exc:
            kept.append(f"worktree {place}: " + (str(exc) if exc.code == "release"
                                                 else f"Orca did not remove it ({exc.code}: {str(exc)[:120]})"))
            failed += bool(not accepted or exc.code == "release")
            continue
        if branch and gitio.known(root, f"refs/heads/{branch}") == head:
            gitio.git(root, "branch", "-D", branch, check=False)
    writer.append({"kind": "effect", "effect": "cleanup", "phase": "outcome", "id": ident, "released": released,
                   "removed": removed, "kept": kept})
    if settled:
        capacity.wake(settled=settled)
    result = {"cleanup": {key: value for key, value in (("released", released), ("removed", removed), ("kept", kept)) if value}}
    return {**result, "next": retry} if failed else result


def _finished(worker: dict) -> bool:
    return worker["status"] == "completed" and worker["state"] in ("succeeded", "failed")


def _release(dispatch: str) -> str | None:
    try:
        state = orca.call("orchestration", "worker-release", "--dispatch", dispatch).get("state")
    except PodError as exc:
        return f"Orca did not release it ({exc.code})"
    return None if state == "released" else f"Orca reports it {state or 'in an unknown state'} after the release was asked"


def _why_keep(place: Path, safe: list[str], result: dict, worker: dict, workers: list, objective: str) -> tuple[str | None, str | None]:
    try:
        if any(other is not worker and other.get("worktree") == str(place) and not _finished(other) for other in workers):
            return "another worker is using it", None
        for other in log.every():
            claim = fold(log.read(other))
            if claim.entries and not claim.closed and claim.id != objective and claim.objective.get("worktree") == str(place):
                return f"objective {claim.id} works in it", None
        if gitio.dirty(place):
            return "it has uncommitted or untracked files", None
        head = gitio.commit(place)
        copied = not any(gitio.is_ancestor(place, head, commit) for commit in safe)
        if copied:
            reason = (proof.copied_checkout_reason(place, head, result, safe, worker["terminal"])
                      or ending.investigation_checkout_claim(place))
            if reason:
                return reason, None
        open_ = orca.call("terminal", "list", "--worktree", f"path:{place}").get("terminals")
        if not isinstance(open_, list) or any(not isinstance(item, dict) or not item.get("handle") for item in open_):
            return "the terminals open in it could not be read", None
        if any(item["handle"] != worker.get("handle") for item in open_):
            return "a terminal other than its worker's is open in it", None
        if copied and not any(item["handle"] == worker.get("handle") for item in open_):
            return "its worker's terminal is no longer open in it", None
    except (PodError, OSError) as exc:
        return f"its state could not be read ({getattr(exc, 'code', type(exc).__name__)})", None
    return None, head if copied else None
