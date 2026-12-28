"""An ending belongs to one closure. Git owns the folder lock shared by its users."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import time
from time import time_ns

from . import github, gitio, log, orca, routefile
from .errors import PodError
from .state import State, apply, fold

LOCK = "Pod job open"
UNREADABLE = (PodError, OSError, KeyError, TypeError, ValueError)      # a log, or an answer, that is not what it should be


def recorded(state: State, *, through: int | None = None) -> list[str]:
    """The commits that hold this objective's own changes, oldest first: reviewed, checked, integrated or delivered. A
    commit it only read, authorized or was opened on may be the target's own, and proves nothing."""
    rows = [(fact["n"], fact.get("integrated_at") or fact.get("commit")) for fact in state.facts
            if fact["fact"] in ("review", "ci") or (fact.get("decision") == "integrated" and fact.get("paths"))]
    rows += [(effect["outcome"]["n"], effect["intent"]["head"]) for effect in state.merges() if state.merged(effect)]
    return [commit for n, commit in sorted(rows, key=lambda row: row[0])
            if (through is None or n <= through) and commit and commit != state.objective.get("base")]


def _same_repo(info, slug):
    return (info.get("repository") or "").lower() == (slug or "").lower()


def home(state: State, root: Path, namespace: str | None = None) -> Path:
    """Use the caller's checkout if the original folder is gone or has changed repositories."""
    own = Path(state.objective.get("worktree") or root)
    if own == root or not own.is_dir():
        return root
    try:
        repository, slug = gitio.repository(own)
        if not slug and repository != (namespace or gitio.repository(root)[0]):
            return root
        return own if _same_repo(state.objective, slug) else root
    except PodError:
        return root


def landed(root: Path, state: State, heads: dict | None = None, *, checkout: Path | None = None) -> str | None:
    """The recorded commit whose work is on the target now, or None; a branch that went on has not landed. `heads` caches fetches."""
    commits, info, heads = recorded(state), state.objective, {} if heads is None else heads
    if not commits or info.get("workspace_kind") == "folder":
        return None
    if checkout is None:
        root = home(state, root)
    key = (checkout or root, info["target"])
    detail = None
    try:
        head = heads[key] = heads[key] if key in heads else gitio.fetch(root, "origin", info["target"], check=True)
    except PodError as exc:
        detail = exc.detail
        head = heads[key] = None
    if not head or not gitio.SHA.fullmatch(head):
        raise PodError("target_unreadable", f"The target branch {info['target']} could not be read.", detail,
                       fix="retry when it can be fetched")
    tip = gitio.branch_tip(root, info.get("branch"))
    if any(state.merged(effect) and effect["intent"].get("target") == info["target"]
           and effect["intent"]["head"] == commits[-1] for effect in state.merges()):
        if not tip or tip == commits[-1] or gitio.is_ancestor(root, tip, commits[-1], strict=True) or gitio.holds(root, head, tip, strict=True):
            return commits[-1]
        return None
    contained = [gitio.holds(root, head, one, strict=True) for one in {commits[-1], tip or commits[-1]}]
    if not all(contained):
        return None
    return tip if tip in commits else commits[-1]


@contextmanager
def branch_locks(root: Path | None, *folders: str | None):
    """Serialize branch claims and deletion across linked checkouts, in resolved path order."""
    with ExitStack() as locks:
        if root is not None:
            checkouts = (root, gitio.main_checkout(root), *folders)
            for path in sorted({Path(item).resolve() for item in checkouts if item}):
                locks.enter_context(log.checkout_lock(path))
        yield


def closures(state: State):
    """Ignore temporary reopening by a merge intent and its refusal or observation."""
    replay, closed, heads = State(), False, set()
    for entry in state.entries:
        apply(replay, entry)
        if entry["kind"] == "criterion" and entry.get("state") == "open" and not replay.dropped:
            closed = False
        fresh = False
        if entry.get("effect") == "merge" and entry.get("merged"):
            intent = replay.effects[entry["id"]]["intent"]
            fresh = not intent.get("performed_by") and intent["head"] not in heads
            heads.add(intent["head"])
        if (not closed or fresh) and (replay.criteria or replay.dropped or heads) and replay.closed:
            yield entry["n"]
            closed = True


def append_closing(writer, *entries):
    """Even a prefix ending exactly at closure must carry the preference."""
    start = len(writer.entries)
    state = fold(writer.entries + [dict(e, n=start + i, at=None) for i, e in enumerate(entries)])
    n = max(closures(state), default=-1)
    if n >= start:
        entries[n - start]["close_out"] = on = routefile.load().close_out
        if on and state.objective.get("workspace_kind") != "folder" and recorded(state):
            return writer.append(*entries, {"kind": "effect", "effect": "ending", "phase": "intent",
                                            "step": "target", "id": state.next_id("e", state.effects)})[:-1]
    return writer.append(*entries)


def _ending(state):
    n = max(closures(state), default=0)
    history = {}
    for effect in state.effects.values():
        intent = effect["intent"]
        if intent["effect"] == "ending" and intent["step"] != "lock" and intent["n"] >= n:
            history.setdefault(intent["step"], []).append(effect["outcome"] or intent)
    return state.entries[n].get("close_out"), history, n


def closes_issue(state):
    return state.closed and routefile.load().close_out and _ending(state)[0] is True


def _folders(state):
    return set(state.objective.get("folders") or [])


def _uses(state):
    return (_folders(state) | {state.objective.get("worktree")}) - {None}


def _decided(history):
    return any(a.get("status") == "done" for a in history.get("target", ()))


def _held_folders(state):
    if not state.closed:
        return _uses(state)
    enabled, history, n = _ending(state)
    # A review accepted after closure cannot reclaim a folder during another job's unlock.
    if (enabled or "target" in history) and not _decided(history) and recorded(state, through=n):
        return _uses(state)
    return set()


def _names(info: dict, source: dict) -> bool:
    """Whether an objective is opened from this issue, or from text that may name it: `#5`, `issue 5`, `gh-5`, a link."""
    own, repository, home_ = info["source"], source["repository"].lower(), str(info.get("repository") or "").lower()
    if own["kind"] == "issue":
        return (own["repository"].lower(), own["number"]) == (repository, source["number"])
    named = re.finditer(rf"(?:([\w.-]+/[\w.-]+)(?:#|/issues/)|([\w.-]*)#|\bissues?\W{{0,3}}(?:no\.?\s*|number\s*)?|\bgh-){source['number']}(?!\d)",
                        own["text"].lower())
    return any(found[1] == repository if found[1] else found[2] == repository.split("/")[1] or home_ == repository or "/" not in home_
               for found in named)


def _lock(root: Path, folders: list[str], listed: list[dict] | None = None, *, take: bool) -> list[str]:
    """Take or give back Pod's own lock on these worktrees; any other lock is left alone. Says what changed or could not."""
    said = []
    rows = {row["worktree"]: row.get("locked") for row in (listed or gitio.worktrees(root))[1:]}      # Git cannot lock the main checkout
    for folder in folders:
        if take and not Path(folder).is_dir():
            said.append(f"{folder} is missing and was skipped")
        elif rows.get(folder) not in (None, LOCK):
            said.append(f"{folder} has another lock ({rows[folder] or 'no reason given'}), left as it is")
        elif folder in rows and take == (rows[folder] is None):
            done = gitio.git(root, "worktree", *(("lock", "--reason", LOCK) if take else ("unlock",)), folder, check=take)
            if done.returncode:
                raise github.classify(done, git=True).failure("unlock_failed")
            said.append(f"{folder} {'locked' if take else 'unlocked'}")
    return said


def hold(cwd: Path, objective: str | None, arrived: bool) -> dict:
    """Lock an open objective's worktree, and the one of this repository its coordinator's terminal sits in."""
    from .commands import locate
    if not routefile.load().close_out:
        return {}
    said = []
    try:
        target, root, _, _ = locate(cwd, objective)
        with log.writer(target) as writer, ExitStack() as locks:
            state = fold(writer.entries)
            if state.closed or state.objective.get("workspace_kind") == "folder":
                return {}
            known, seat = state.objective.get("folders") or [], None
            if arrived or not known:
                try:
                    handle = os.environ.get("ORCA_TERMINAL_HANDLE")
                    seat = handle and (orca.call("terminal", "show", "--terminal", handle).get("terminal") or {}).get("worktreePath")
                except PodError as exc:
                    seat = said.append(f"the folder of this terminal could not be read ({exc.code})")
            for folder in sorted({Path(item).resolve() for item in [*known, state.objective["worktree"], seat] if item}):
                locks.enter_context(log.checkout_lock(folder))
            state, listed = fold(log.read(target)), gitio.worktrees(root)
            if state.closed:
                return {}
            ours = [row["worktree"] for row in listed if row["worktree"] == seat]      # another repository's folder is its own
            folders = list(dict.fromkeys([*known, state.objective["worktree"], *ours]))
            free = [r["worktree"] for r in listed[1:] if r["worktree"] in folders and "locked" not in r]
            if folders != known or free:
                writer.append({"kind": "objective", "folders": folders, **({"free_ns": dict.fromkeys(free, time_ns())} if free else {})})
            said += _lock(root, folders, listed, take=True)
    except UNREADABLE as exc:                   # a lock that failed never fails the command
        said.append(f"not locked: {exc}")
    return {"lock": said} if said else {}


PAUSES = (10, 60, 360, 1440)


class _Scan:
    """One snapshot for planning. Release takes another inside each checkout lock."""

    def __init__(self, repository=None, *, beside=None):
        self.states, self.unreadable, self.used, self.checkouts = {}, {}, {}, {}
        self.recorded, self.reported = set(), set()
        self.free, self.failed = {}, {}
        self.on = routefile.load_raw().close_out
        for path in log.every():
            if beside and (path.parent != beside.parent or path == beside):
                continue
            try:
                state = fold(log.read(path))
                if not state.entries:
                    continue
                for folder in _held_folders(state):
                    self.used.setdefault(folder, []).append(path)
                if repository is not None and path.parent.name != repository:
                    continue
                self.recorded.update(_folders(state))
                for entry in state.entries:
                    for folder, ns in entry.get("free_ns", {}).items():
                        self.free[folder] = max(ns, self.free.get(folder, 0))
                    if entry.get("step") == "lock" and entry.get("status") == "failed":
                        self.failed.setdefault(entry["path"], []).append(entry)
                self.states[path] = state
            except UNREADABLE as exc:
                self.unreadable[path] = exc

    def holders(self, folder, *, proving=None):
        return [*self.unreadable, *(p for p in self.used.get(folder, ()) if p != proving)]

    def failures(self, folder):
        return sorted((e for e in self.failed.get(folder, ()) if e["ns"] > self.free.get(folder, 0)), key=lambda e: e["ns"])

    def listing(self, target, state, root):
        """Share one Git listing among all linked worktrees of the same checkout."""
        own = Path(state.objective.get("worktree") or root)
        namespace = target.parent.name
        if (namespace, own) in self.checkouts:
            return self.checkouts[namespace, own]
        folder = home(state, root, namespace)
        if (namespace, folder) not in self.checkouts:
            try:
                listed = gitio.worktrees(folder)
                if not listed:
                    raise PodError("git_unavailable", "Folder locks unreadable.")
                held = {r["worktree"] for r in listed[1:] if r.get("locked") == LOCK}
                main = Path(listed[0]["worktree"])
                for row in listed:
                    self.checkouts[namespace, Path(row["worktree"])] = main, held
                self.checkouts[namespace, folder] = main, held
            except UNREADABLE:
                self.checkouts[namespace, folder] = folder, None
        self.checkouts[namespace, own] = self.checkouts[namespace, folder]
        return self.checkouts[namespace, own]


def _row(target, state, step, folder=None):
    folders = state.objective.get("folders") or []
    folder = folders.index(folder) if folder in folders else None
    return {"objective": state.id, "repository": state.objective.get("repository") or target.parent.name,
            "step": step, **({"folder": folder} if folder is not None else {})}


def _complete(state, attempts, named=False):
    last = attempts[-1] if attempts else {}
    status = last.get("status")
    if last.get("step") == "issue" and status in ("done", "skipped") and not state.dropped:
        from .gate import issue_owed
        if status == "skipped" and not any(e["kind"] == "criterion" and e.get("state") == "met"
                                           for e in state.entries[last["n"] + 1:]):
            return not named
        if any(issue_owed(state)):  # a dropped criterion can be proved without reopening
            return False
    return status == "done" or (status == "skipped" and not named)


def _schedule(state, attempts):
    last = attempts[-1] if attempts else {}
    count = sum(a.get("status") == "failed" for a in attempts)
    if last.get("reason") or count > len(PAUSES):
        return {"reason": last.get("reason") or "five failures"}
    at = datetime.fromisoformat(last.get("at", state.entries[-1]["at"]))
    if last.get("status") == "failed":
        at += timedelta(minutes=PAUSES[count - 1])
    return {"next_at": at.isoformat().replace("+00:00", "Z")}


def _due(row):
    return "next_at" in row and row["next_at"] <= log.now()


def _pending(target, state, step, attempts, folder=None):
    last = attempts[-1] if attempts else {}
    row = {**_row(target, state, step, folder), "error_class": last.get("error_class"), **_schedule(state, attempts)}
    if last.get("exit_code") is not None:
        row["exit_code"] = last["exit_code"]
    return row


def pending(target, root, state, *, named=False, scan=None, writing=False, aggregate=False):
    if not state.entries or not state.closed or state.objective.get("workspace_kind") == "folder":
        return []
    enabled, history, n = _ending(state)
    work = bool(recorded(state, through=n if enabled is None else None))
    # Across jobs, report a shared lock once through a recorder with a folder index.
    folders = _folders(state) if aggregate or enabled is None else _uses(state)
    scan = scan or _Scan(target.parent.name)
    folders &= scan.recorded
    locks, rows = [], []
    held = scan.listing(target, state, root)[1] if folders else set()
    needs_proof = enabled is None and work and not _decided(history)
    if (writing and held is None) or (needs_proof and not scan.on and held is not None):
        folders.clear()
    for folder in sorted(folders - scan.reported):
        if scan.holders(folder, proving=target if needs_proof else None) or (held is not None and folder not in held):
            continue
        failures = scan.failures(folder)
        row = _pending(target, state, "lock", failures, folder)
        if held is None and not failures:
            row.pop("next_at")
            row.update(reason="lock state unknown", error_class="unavailable")
        scan.reported.add(folder)
        locks.append(row)
    if needs_proof:
        if held is None or not locks:
            return locks
        if not named and not any(map(_due, locks)):
            return locks
        return [_pending(target, state, "target", history.get("target", []))]
    if enabled and scan.on:
        steps = ["target"] if work else []
        if state.objective["source"]["kind"] == "issue":
            steps.append("issue")
        for step in [*steps, "branch"]:
            attempts = history.get(step, [])
            if not _complete(state, attempts, named and work):
                if writing or attempts or not rows or rows[0]["step"] != "target":
                    rows.append(_pending(target, state, step, attempts))
    return rows + locks


def summary(rows, done=()):
    return {"schema": "pod-endings/v1", "done": list(done), "due": [r for r in rows if "reason" not in r],
            "held": [r for r in rows if "reason" in r]}


def _due_steps(rows, named):
    steps = {r["step"] for r in rows if (named and r.get("reason") != "lock state unknown") or _due(r)}
    if any(r["step"] == "target" for r in rows) and "target" not in steps:
        steps &= {"lock"}
    return steps


def retry(cwd: Path, objective: str | None) -> dict:
    deadline, root = time.monotonic() + 60, gitio.root(cwd)
    repository, slug = gitio.repository(root)
    selected = log.path(repository, objective) if objective is not None else None
    tried, done, note = set(), [], {}
    while True:
        scan = _Scan(repository)
        rows, candidate = [], None
        if selected:
            if selected in scan.unreadable:
                raise scan.unreadable[selected]
            state = scan.states.get(selected)
            if not state or not _same_repo(state.objective, slug) or state.id != objective:
                raise PodError("objective_unknown", f"There is no objective {objective} in this repository.")
            if not state.closed:
                raise PodError("objective_open", f"Objective {objective} is still open.")
        for path in ([selected] if selected else scan.states):
            state = scan.states[path]
            if not _same_repo(state.objective, slug) or state.id != path.stem:
                continue
            named = bool(selected and not tried)
            try:
                missing = pending(path, root, state, named=named, scan=scan, aggregate=not selected)
            except UNREADABLE:
                if selected:
                    raise
                continue
            if named and not missing and _ending(state)[:2] == (None, {}):
                held = scan.listing(path, state, root)[1] if _folders(state) else set()
                note["note"] = ("no free Pod lock could be confirmed" if held is None or held & _folders(state)
                                else "already finished before ending records; no Pod lock remains")
            rows.extend(missing)
            if not candidate and path not in tried and _due_steps(missing, named):
                candidate = path
        if not candidate or len(tried) >= 5:
            return {**summary(rows, done), **note}
        with log.writer(candidate) as writer:
            state = fold(writer.entries)
            missing = pending(candidate, root, state, named=bool(selected), writing=True, aggregate=not selected)
            due = _due_steps(missing, bool(selected))
            if not selected and time.monotonic() >= deadline:
                return summary(rows, done)
            tried.add(candidate)
            if due and _same_repo(state.objective, slug) and candidate.stem == state.id:
                finish(writer, candidate, root, only=due, named=bool(selected), done=done)


def release(target, root, state, attempt, said, *, automatic):
    """Release only live Pod locks. No other writer is acquired here."""
    scan = _Scan(target.parent.name)
    folders = _folders(state) if automatic or _ending(state)[0] is None else _uses(state)
    for folder in sorted(folders & scan.recorded):
        failures = scan.failures(folder)
        with ExitStack() as guard:
            try:
                guard.enter_context(log.checkout_lock(folder))
                listed = gitio.worktrees(root)
                if not listed:
                    raise PodError("git_unavailable", "Folder locks unreadable.")
                current = _Scan(target.parent.name)
                if users := current.holders(folder):
                    names = ", ".join(f"{p.parent.name}/{p.stem}" for p in users)
                    said["lock"].append(f"{folder} is still used by {names}")
                    continue
                reason = next((r.get("locked") for r in listed[1:] if r["worktree"] == folder), None)
                if reason != LOCK:
                    if reason is not None:
                        said["lock"] += _lock(root, [folder], listed, take=False)
                    continue
                failures = current.failures(folder)
            except UNREADABLE as exc:
                held = scan.listing(target, state, root)[1]
                if held and folder in held and not scan.holders(folder) and (not automatic or _due(_schedule(state, failures))):
                    with attempt("lock", folder, failures):
                        raise exc
                else:
                    said["lock"].append(f"{folder}: lock state unknown")
                continue
            if not automatic or _due(_schedule(state, failures)):
                with attempt("lock", folder, failures):
                    said["lock"] += _lock(root, [folder], listed, take=False)


def finish(writer, target, root, *, only=None, named=False, done=None):
    from . import gate
    state = fold(writer.entries)
    info, (enabled, history, n) = state.objective, _ending(state)
    on = routefile.load().close_out
    if info.get("workspace_kind") != "folder":
        root = home(state, root, target.parent.name)
    said = {"lock": []}
    reply = {"ended": said}

    @contextmanager
    def attempt(step, folder=None, failures=None):
        prior = history.get(step, []) if failures is None else failures
        latest = fold(writer.entries)
        effect = {"kind": "effect", "effect": "ending", "step": step, "id": latest.next_id("e", latest.effects)}
        if folder:
            effect["path"] = folder
        if step == "target" and prior and prior[-1]["phase"] == "intent":
            effect["id"] = prior[-1]["id"]
        else:
            writer.append({**effect, "phase": "intent"})
        outcome = {} if folder else {"status": "done"}
        try:
            yield outcome
        except UNREADABLE as exc:
            failure = {"step": step, **github.classify(exc).detail()}
            if sum(a.get("status") == "failed" for a in prior) >= len(PAUSES):
                failure.setdefault("reason", "five failures")
            outcome.update(status="failed", **failure)
            said.setdefault("failed", []).append(failure)
            reply["next"] = f"run `pod record --finish --objective {state.id}` to finish"
        else:
            if done is not None and (folder or step in only):
                done.append(_row(target, state, step, folder))
        if folder:
            if "status" in outcome:
                outcome["ns"] = time_ns()
            else:
                outcome["free_ns"] = {folder: time_ns()}
        writer.append({**effect, "phase": "outcome", **outcome})

    if enabled is None and recorded(state, through=n) and not _decided(history):
        if not on or not any(row["step"] == "target" for row in pending(target, root, state, named=only is None or named)):
            return {}
        with attempt("target"):
            landed(root, state)
        if "failed" in said:
            return reply
    if enabled and on:
        gate.finish_remote(writer, target, root, state, history, only, attempt, reply)
    if info.get("workspace_kind") != "folder":
        release(target, root, state, attempt, said, automatic=only is not None and not named)
    return reply if enabled and on or said != {"lock": []} else {}


def landed_open(cwd: Path, *, beside: Path | None = None) -> dict:
    """Open objectives whose recorded work is on their target, and what ends each one. Reads only. `beside` is one
    objective's log: then only the others of its repository."""
    scan = _Scan(beside=beside)
    rows, heads, missing = [], {}, []
    problems = scan.unreadable.copy()
    for path, state in scan.states.items():
        try:
            if not beside and state.closed:
                missing.extend(pending(path, cwd, state, scan=scan, aggregate=True))
            if not state.entries or state.closed or state.seat or not recorded(state):
                continue
            root = gitio.root(home(state, cwd, path.parent.name))
            if gitio.repository(root)[0] != path.parent.name:
                raise PodError("checkout_missing", "Its folder is gone and this is no checkout of its repository.")
            checkout, _ = scan.listing(path, state, root)
            if commit := landed(root, state, heads, checkout=checkout):
                rows.append({"objective": state.id, "repository": state.objective.get("repository") or path.parent.name,
                             "commit": commit, "open_criteria": len(state.open_criteria()), **_way(state, scan.on)})
        except UNREADABLE as exc:
            problems[path] = exc
    unread = [{"objective": path.stem, "repository": path.parent.name, "problem": getattr(exc, "code", type(exc).__name__)}
              for path, exc in sorted(problems.items())]
    return {"schema": "pod-landed/v1", "objectives": rows, "unreadable": unread, "endings": summary(missing)}


def _way(state: State, on: bool) -> dict:
    """One of: its recorded waits, the terminal that coordinates it, or the command that ends it."""
    run = state.objective.get("run")
    if waits := [f"{row['type']}:{row['value']}" for row in state.active_waits()]:
        return {"waits": waits}
    try:
        holder = orca.run_show(run)["coordinator_handle"] if run else None
    except PodError as exc:
        holder = None if exc.code == "run_not_found" else f"unknown ({exc.code})"
    end = f'pod drop --objective {state.id} --why "landed on {state.objective["target"]}"'
    return {"held_by": holder} if holder else {"command": end if on or not run else f"pod resume --objective {state.id} && {end}"}
