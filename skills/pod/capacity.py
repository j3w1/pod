"""Host cap admission and the Runs that asked for a retry wake."""

from collections import Counter
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from uuid import uuid4

from . import log, orca, paths, routefile
from .errors import PodError
from .state import ROLES, State, fold

WAIT_SECONDS = 24 * 60 * 60


def _limits(preferences: routefile.Preferences, role: str) -> tuple[int | None, int | None]:
    role_cap = preferences.max_active_workers_by_role.get(role)
    total_cap = preferences.max_active_workers if role != "investigate" or role_cap is not None else None
    return total_cap, role_cap


def _census(preferences: routefile.Preferences, target: Path | None = None, state: State | None = None) -> Counter:
    running = orca.active_workers()
    if not running:
        return Counter()

    roles = {}

    def match(candidate: State) -> None:
        run = candidate.objective.get("run")
        for assignment in candidate.assignments.values():
            key = (run, assignment.get("dispatch"))
            role = assignment.get("role")
            if key in running and role in ROLES:
                roles[key] = role

    if state is not None:
        match(state)
    for path in log.every():
        if running == roles.keys():
            break
        if path != target:
            try:
                match(fold(log.read(path)))
            except (OSError, PodError):
                continue               # an unclassified assignment can still count toward the total
    return Counter(roles.get(key) for key in running
                   if roles.get(key) != "investigate" or "investigate" in preferences.max_active_workers_by_role)


def _full(preferences: routefile.Preferences, counts: Counter, role: str) -> tuple[int, int, str] | None:
    total_cap, role_cap = _limits(preferences, role)
    for count, cap, scope in ((counts.total(), total_cap, "host"), (counts[role], role_cap, role)):
        if cap is not None and count >= cap:
            return count, cap, scope
    return None


def check(preferences: routefile.Preferences, role: str, target: Path | None, state: State | None) -> Counter | None:
    if _limits(preferences, role) == (None, None):
        return None
    counts = _census(preferences, target, state)
    if full := _full(preferences, counts, role):
        count, cap, scope = full
        raise PodError("worker_cap", f"{count} running (cap {cap}), retry later",
                       {"scope": scope}, fix="end your turn and wait for a worker to finish, then retry when Orca wakes this Run")
    return counts


def _file() -> Path:
    return paths.state_home() / "worker-cap-waiting.json"


def _read(path: Path, now: float) -> dict:
    try:
        previous = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(previous, dict):
        raise ValueError("invalid worker cap waiting list")
    waiting = {}
    for run, row in previous.items():
        if (not isinstance(row, dict) or type(row.get("at")) not in (int, float) or row["at"] <= now - WAIT_SECONDS
                or row.get("role") not in ROLES or not isinstance(row.get("repository"), str)
                or not isinstance(row.get("objective"), str)):
            continue
        try:
            target = log.path(row["repository"], row["objective"])
            state = fold(log.read(target))
        except (OSError, PodError):
            waiting[run] = row        # a read failure does not prove closure
            continue
        if state.objective.get("run") == run and not state.closed:
            waiting[run] = row
    if waiting != previous:
        _save(path, waiting)
    return waiting


def _save(path: Path, waiting: dict) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".worker-cap-waiting-", delete=False) as out:
        temporary = Path(out.name)
        try:
            json.dump(waiting, out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def enqueue(run: str, role: str, target: Path) -> bool:
    """One position per Run. A new refusal updates its role without making it wait longer."""
    path = _file()
    try:
        with log.locked(path.with_suffix(".lock")):
            now = time()
            waiting = _read(path, now)
            previous = waiting.get(run, {"at": now})
            waiting[run] = {**previous, "role": role, "repository": target.parent.name, "objective": target.stem}
            if waiting[run] != previous:
                _save(path, waiting)
    except (OSError, PodError, ValueError):
        return False
    return True


def wake(*, started: str | None = None, role: str | None = None, counts: Counter | None = None,
         preferences: routefile.Preferences | None = None) -> None:
    """Use one observation to wake one eligible Run. A dispatch clears its own wait first."""
    path = _file()
    if not path.is_file():
        return
    try:
        with log.locked(path.with_suffix(".lock")):
            waiting = _read(path, time())
            if waiting.pop(started, None) is not None:
                _save(path, waiting)
            if not waiting:
                return
            preferences = preferences or routefile.load()
            if not (preferences.max_active_workers or preferences.max_active_workers_by_role):
                return
            if counts is None:
                counts = _census(preferences)
            elif role != "investigate" or "investigate" in preferences.max_active_workers_by_role:
                counts = counts.copy()
                counts[role] += 1     # the successful start was not in the admission census
            for run, row in list(waiting.items()):
                if _full(preferences, counts, row["role"]):
                    continue
                recovering = "request" in row
                if not recovering:
                    row["request"] = str(uuid4())
                    _save(path, waiting)   # persist the request before allowing the external effect
                try:
                    if not orca.wake_for_capacity(run, row["request"], recover=recovering):
                        return
                except PodError as exc:
                    if exc.code != "run_not_found":
                        return
                    del waiting[run]
                    _save(path, waiting)
                    continue
                del waiting[run]
                _save(path, waiting)
                return
    except (OSError, PodError, ValueError):
        pass                          # a wake failure cannot undo a dispatch or an accepted result
