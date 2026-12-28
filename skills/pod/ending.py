"""What goes with an objective: its folder is locked while it is open, and once its work has landed
its issue is closed, its GitHub branch deleted and the folder released. All that writes is behind the person's
`close_out` preference. Whatever is in doubt stays as it is and is named.
"""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import time

from . import github, gitio, issue, log, orca, routefile
from .errors import PodError
from .state import State, apply, fold

LOCK = "Pod job open"
UNREADABLE = (PodError, OSError, KeyError, TypeError, ValueError)      # a log, or an answer, that is not what it should be


def recorded(state: State) -> list[str]:
    """The commits that hold this objective's own changes, oldest first: reviewed, checked, integrated or delivered. A
    commit it only read, authorized or was opened on may be the target's own, and proves nothing."""
    rows = [(fact["n"], fact.get("integrated_at") or fact.get("commit")) for fact in state.facts
            if fact["fact"] in ("review", "ci") or (fact.get("decision") == "integrated" and fact.get("paths"))]
    rows += [(effect["outcome"]["n"], effect["intent"]["head"]) for effect in state.merges() if state.merged(effect)]
    return [commit for _, commit in sorted(rows, key=lambda row: row[0]) if commit and commit != state.objective.get("base")]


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
    if not head:
        raise PodError("target_unreadable", f"The target branch {info['target']} could not be read.", detail,
                       fix="retry when it can be fetched")
    tip = gitio.known(root, f"refs/heads/{info.get('branch') or ''}")
    if any(state.merged(effect) and effect["intent"].get("target") == info["target"]
           and effect["intent"]["head"] == commits[-1] for effect in state.merges()):
        if not tip or tip == commits[-1] or gitio.is_ancestor(root, tip, commits[-1]) or gitio.holds(root, head, tip):
            return commits[-1]
        return None
    if not all(gitio.holds(root, head, one) for one in {commits[-1], tip or commits[-1]}):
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


def append_closing(writer, *entries):
    """Publish a new closure and its target intent together, before even the worker cleanup fetch."""
    if not any(e["kind"] == "criterion" or e.get("dropped") or e.get("effect") == "merge" for e in entries):
        return writer.append(*entries)
    state = fold(writer.entries)
    if not state.closed and state.objective.get("workspace_kind") != "folder" and routefile.load().close_out:
        for n, entry in enumerate(entries, len(writer.entries)):
            apply(state, {"n": n, "at": None, **entry})
        if state.closed and recorded(state):
            intent = {"kind": "effect", "effect": "ending", "phase": "intent", "step": "target",
                      "id": state.next_id("e", state.effects)}
            return writer.append(*entries, intent)[:-1]
    return writer.append(*entries)


def _held_folders(state: State) -> set[str]:
    folders = state.objective.get("folders") or []
    worktree = state.objective.get("worktree")
    if not state.closed:
        return {folder for folder in (worktree, *folders) if folder}
    history = _history(state)
    attempts = history.get(("target", None))
    if not attempts or attempts[-1].get("status") == "done":
        return set()
    # A fresh target read cannot reclaim a lock this closure already returned.
    held = {folder for index, folder in enumerate(folders)
            if history.get(("lock", index), [{}])[-1].get("status") != "done"}
    if worktree and worktree not in folders:
        held.add(worktree)
    return held


def _inside(folder: str):
    def uses(state):
        info = state.objective
        return folder in (info.get("worktree"), *(info.get("folders") or [])) and folder in _held_folders(state)
    return uses


def _using(target: Path, uses) -> list[str]:
    """The other objectives a test holds for. An unreadable log counts as using everything."""
    found = []
    for path in log.every():
        try:
            state = fold(log.read(path)) if path != target else State()
            used = bool(state.entries) and uses(state)
        except UNREADABLE:
            used = True
        found += [f"{path.parent.name}/{path.stem}"] if used else []
    return found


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
            if folders != known:                # recorded first, so that a lock Pod took is one it can find again
                writer.append({"kind": "objective", "folders": folders})
            said += _lock(root, folders, listed, take=True)
    except UNREADABLE as exc:                   # a lock that failed never fails the command
        said.append(f"not locked: {exc}")
    return {"lock": said} if said else {}


PAUSES = (10, 60, 360, 1440)


class _Scan:
    """One local planning pass. Never use its observations to authorize a push or unlock."""

    def __init__(self, repository=None, *, beside=None):
        self.states, self.unreadable, self.used = {}, {}, {}
        self.checkouts = {}
        self.on = routefile.load().close_out
        for path in log.every():
            if beside and (path.parent != beside.parent or path == beside):
                continue
            try:
                state = fold(log.read(path))
                self.update_holders(path, state)
                if repository is None or path.parent.name == repository:
                    self.states[path] = state
            except UNREADABLE as exc:
                self.unreadable[path] = exc

    def update_holders(self, path, state):
        if state.entries:
            held = _held_folders(state)
            for folder in (state.objective.get("worktree"), *(state.objective.get("folders") or [])):
                users = self.used.setdefault(folder, set())
                if folder in held:
                    users.add(path)
                else:
                    users.discard(path)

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
                held = {row["worktree"] for row in listed[1:] if row.get("locked") == LOCK}
                main = Path(listed[0]["worktree"]) if listed else folder
                for row in listed:
                    self.checkouts[namespace, Path(row["worktree"])] = main, held
                self.checkouts[namespace, folder] = main, held
            except UNREADABLE:
                self.checkouts[namespace, folder] = folder, None
        self.checkouts[namespace, own] = self.checkouts[namespace, folder]
        return self.checkouts[namespace, own]


def closures(state: State):
    """Entry numbers where the objective became closed, even with close_out off."""
    replay, closed = State(), False
    for entry in state.entries:
        apply(replay, entry)
        if not replay.criteria and not replay.dropped and not replay.merges():
            continue  # The opening entry precedes its initial criteria, even with no delivery.
        if entry["kind"] in ("objective", "criterion") or entry.get("effect") == "merge":
            now = replay.closed
            if now and not closed:
                yield entry["n"]
            closed = now


def _history(state: State) -> dict:
    """Only steps from the most recent closure count. Issue evidence spans closures."""
    endings = [effect for effect in state.effects.values() if effect["intent"]["effect"] == "ending"]
    if not endings:
        return {}
    closed_at = max(closures(state), default=0)
    history = {}
    for effect in endings:
        intent = effect["intent"]
        if intent["n"] >= closed_at:
            key = (intent["step"], intent.get("folder"))
            history.setdefault(key, []).append(effect["outcome"] or intent)
    return history


def _row(target, state, step, folder=None):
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


def _lock_only(history):
    # Before the preference was recorded, a lock with no preceding issue or branch
    # attempt could only have been written with close_out off.
    return bool(history) and all(step == "lock" and not attempts[0].get("close_out")
                                 for (step, _), attempts in history.items())


def closes_issue(state: State) -> bool:
    return state.closed and routefile.load().close_out and not _lock_only(_history(state))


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


def pending(target: Path, root: Path, state: State, *, named=False, scan=None, behind_target=False) -> list[dict]:
    """Derive unfinished steps locally. Both retry modes require history or a free Pod lock."""
    info = state.objective
    if not state.entries or not state.closed or info.get("workspace_kind") == "folder":
        return []
    history, folders = _history(state), info.get("folders") or []
    locks = [("lock", i) for i in range(len(folders)) if not _complete(state, history.get(("lock", i)), named)]
    if locks:
        scan = scan or _Scan(target.parent.name)
        _, held = scan.listing(target, state, root)
        locks = [key for key in locks if not scan.unreadable and scan.used.get(folders[key[1]], set()) <= {target}
                 and (key in history or (held and folders[key[1]] in held))]
    if not locks and not history:
        return []
    on = scan.on if scan else routefile.load().close_out
    remote = on and not _lock_only(history)
    steps = []
    if remote:
        if ("target", None) in history:
            steps.append(("target", None))
        if info["source"]["kind"] == "issue":
            steps.append(("issue", None))
        steps.append(("branch", None))
    rows = []
    for key in steps + locks:
        attempts = history.get(key, [])
        if _complete(state, attempts, named):
            continue
        if on and not behind_target and rows and rows[0]["step"] == "target" and not attempts:
            continue
        last = attempts[-1] if attempts else {}
        row = {**_row(target, state, *key), "error_class": last.get("error_class")}
        if last.get("exit_code") is not None:
            row["exit_code"] = last["exit_code"]
        row.update(_schedule(state, attempts))
        rows.append(row)
    return rows


def summary(rows, done=()):
    return {"schema": "pod-endings/v1", "done": list(done), "due": [r for r in rows if "reason" not in r],
            "held": [r for r in rows if "reason" in r]}


def _free_lock(target, root, folder):
    """A sibling may already have returned the lock or stopped using it."""
    try:
        with log.checkout_lock(folder):
            listed = gitio.worktrees(root)
            ours = any(row["worktree"] == folder and row.get("locked") == LOCK for row in listed[1:])
            return ours and not _using(target, _inside(folder))
    except UNREADABLE:
        return False


def retry(cwd: Path, objective: str | None) -> dict:
    """Only this checkout's repository. No Run, gate, worker cleanup or handoff."""
    deadline, root = time.monotonic() + 60, gitio.root(cwd)
    repository, slug = gitio.repository(root)
    named = objective is not None
    scan = _Scan(repository)
    targets = [log.path(repository, objective)] if named else scan.states
    note = {}

    def plan(target, state, *, writing=False):
        if not state.entries or not _same_repo(state.objective, slug) or state.id != target.stem:
            if named:
                raise PodError("objective_unknown", f"There is no objective {objective} in this repository.")
            return [], set()
        if named and not state.closed:
            raise PodError("objective_open", f"Objective {objective} is still open.")
        missing = pending(target, root, state, named=named, scan=scan, behind_target=writing)
        if named and not missing and not _history(state):
            folders = state.objective.get("folders") or []
            held = scan.listing(target, state, root)[1] if folders else set()
            note["note"] = ("Pod could not read the folder locks" if held is None else
                            "another job may still use the folder" if held.intersection(folders)
                            else "already finished before ending records; no Pod lock remains")
        due = {(r["step"], r.get("folder")) for r in missing if named or _due(r)}
        if any(r["step"] == "target" for r in missing) and ("target", None) not in due:
            due.clear()
        if writing and due and not _history(state):
            folder_root = home(state, root, target.parent.name)
            if not any(("lock", i) in due and _free_lock(target, folder_root, folder)
                       for i, folder in enumerate(state.objective.get("folders") or [])):
                if named:
                    note["note"] = "no free Pod lock could be confirmed"
                return [], set()
        return missing, due

    rows, done, remaining = [], [], 5
    for target in targets:
        try:
            if target in scan.unreadable:
                raise scan.unreadable[target]
            missing, due = plan(target, scan.states.get(target, State()))
        except UNREADABLE:
            if named:
                raise
            continue
        if due and remaining:
            with log.writer(target) as writer:
                state = fold(writer.entries)
                planned, due = plan(target, state, writing=True)
                if due and (named or time.monotonic() < deadline):
                    remaining -= 1
                    before = len(writer.entries)
                    finish(writer, target, root, only=due, named=named, scan=scan)
                    for entry in writer.entries[before:]:
                        if entry.get("effect") != "ending" or entry["phase"] != "outcome":
                            continue
                        step, index = entry["step"], entry.get("folder")
                        if step == "lock":
                            folder = state.objective["folders"][index]
                            if entry["status"] != "skipped":
                                scan.used.pop(folder, None)  # A sibling may have ended during the fetch.
                            if entry["status"] == "done" and (held := scan.listing(target, state, root)[1]):
                                held.discard(folder)
                        elif (step, index) not in due:
                            continue
                        if entry["status"] in ("done", "skipped"):
                            done.append(_row(target, state, step, index))
                    state = scan.states[target] = fold(writer.entries)
                    scan.update_holders(target, state)
                    missing = pending(target, root, state, scan=scan)
                elif due:
                    remaining = 0
                else:
                    missing = planned
        rows.extend(missing)
    return {**summary(rows, done), **note}


def finish(writer, target: Path, root: Path, *, only=None, named=False, scan=None) -> dict:
    """The target gates all work. An issue, branch or individual unlock failure gates nothing else."""
    state, on = fold(writer.entries), routefile.load().close_out
    info, history = state.objective, _history(state)
    folders = info.get("folders") or []
    on = on and not _lock_only(history)
    if not on and not folders:
        return {}
    root = home(state, root, target.parent.name)
    reply = {"ended": {"lock": []}}
    said = reply["ended"]

    def wanted(step, folder=None):
        key = (step, folder)
        return key in only if only is not None else not _complete(state, history.get(key))

    @contextmanager
    def attempt(step, folder=None):
        prior = history.get((step, folder), [])
        latest = fold(writer.entries)
        effect = {"kind": "effect", "effect": "ending", "step": step, "id": latest.next_id("e", latest.effects)}
        if folder is not None:
            effect["folder"] = folder
            effect["close_out"] = on
        if step == "target" and prior and prior[-1]["phase"] == "intent":
            effect["id"] = prior[-1]["id"]
        else:
            writer.append({**effect, "phase": "intent"})
        outcome = {"status": "done"}
        try:
            yield outcome
        except UNREADABLE as exc:
            failure = {"step": step, **github.classify(exc).detail()}
            if sum(a.get("status") == "failed" for a in prior) >= len(PAUSES):
                failure.setdefault("reason", "five failures")
            outcome.update(status="failed", **failure)
            said.setdefault("failed", []).append(failure)
            reply["next"] = f"run `pod record --finish --objective {state.id}` to finish"
        writer.append({**effect, "phase": "outcome", **outcome})

    do_issue = info["source"]["kind"] == "issue" and wanted("issue")
    do_branch = wanted("branch")
    if on and only is None:
        if not do_issue and history.get(("issue", None), [{}])[-1].get("status") == "done":
            said["issue"] = "already closed"
        if history.get(("branch", None), [{}])[-1].get("status") == "done":
            said["branch"] = f"{info.get('branch')} is not on GitHub"

    def available_locks(*, fetched=False):
        locks, shared = [], []
        for index, folder in sorted(enumerate(folders), key=lambda item: Path(item[1]).resolve()):
            if wanted("lock", index):
                if users := _using(target, _inside(folder)):
                    shared.append(f"{folder} is still used by {', '.join(users)}")
                else:
                    locks.append((index, folder))
            elif fetched:
                attempts = history.get(("lock", index), [])
                # A skipped unlock left the lock with a sibling that may have deferred to this fetch.
                status = attempts[-1].get("status") if attempts else None
                if status == "done" or not _free_lock(target, root, folder):
                    continue
                if scan is None or named or not attempts or status == "skipped" or _due(_schedule(state, attempts)):
                    locks.append((index, folder))
                else:
                    scan.used.pop(folder, None)  # Show the pause or hold even without a new outcome.
        return locks, shared

    locks, said["lock"] = available_locks()
    remote = do_issue or do_branch or (("target", None) in history and wanted("target"))
    if on and not remote:
        locks = [(i, folder) for i, folder in locks if ("lock", i) in history or _free_lock(target, root, folder)]
    if on and (remote or locks):
        commit = None
        if info.get("workspace_kind") != "folder" and recorded(state):
            with attempt("target"):
                commit = landed(root, state)
            if "failed" in said:
                said["unfinished"] = f"The target branch {info['target']} could not be read."
                return reply
            if only is not None or len(locks) < len(folders):  # A sibling may have ended during the fetch.
                locks, said["lock"] = available_locks(fetched=True)
        if commit and not any(state.merged(effect) for effect in state.merges()):
            both = {"kind": "effect", "effect": "merge", "id": state.next_id("m", state.effects)}
            writer.append({**both, "phase": "intent", "head": commit, "pr": None, "target": info["target"], "performed_by": "another party"},
                          {**both, "phase": "outcome", "merged": True, "observed": f"its work is on {info['target']}"})
        if do_issue:
            with attempt("issue") as outcome:
                if commit:
                    said["issue"] = _close_issue(writer, target, reply, outcome)
                else:
                    outcome["status"] = "skipped"
                    said["issue"] = "not touched: nothing shows its work on the target"
        if do_branch:
            with attempt("branch") as outcome:
                if commit:
                    said["branch"] = _branch(root, target, info, commit, said, outcome)
                else:
                    outcome["status"] = "skipped"
                    if info.get("workspace_kind") != "folder":
                        said["not_landed"] = f"Nothing was deleted: branch {info.get('branch')} in {info.get('worktree')}."
        if commit and str(root) == info["worktree"]:
            try:
                if ignored := gitio.ignored(root):
                    said["ignored"] = f"Git ignores in {root}: {', '.join(ignored)}. Delete only what you made yourself."
            except UNREADABLE:
                said["ignored"] = "Ignored files could not be listed."
    for index, folder in locks:
        with attempt("lock", index) as outcome, log.checkout_lock(folder):
            if users := _using(target, _inside(folder)):
                outcome["status"] = "skipped"
                said["lock"].append(f"{folder} is still used by {', '.join(users)}")
            else:
                said["lock"] += _lock(root, [folder], take=False)
    return reply


def _close_issue(writer, target: Path, reply: dict, outcome: dict) -> str:
    """Tick, comment and close the source issue of landed work, or the reasons it stays open."""
    from .gate import _issue_updates, _update_issue, issue_owed
    state = fold(writer.entries)
    source = state.objective["source"]
    pr = next(effect["intent"].get("pr") for effect in reversed(state.merges()) if state.merged(effect))
    reply.update(_update_issue(writer, state, pr and {"number": pr}, closing=True))
    state, document = fold(writer.entries), github.issue(source["repository"], source["number"])
    if any(issue_owed(state)):
        raise PodError("issue_owed", "GitHub did not take the issue's tick or comment.")
    if document["state"] != "OPEN":
        return "already closed"
    known, boxes = [source["digest"], *(row.get("digest") for row in _issue_updates(state))], issue.boxes(document["body"])
    unmet = [row["id"] for row in state.criteria.values() if row["state"] != "met"]
    labels = [row["name"] for row in document.get("labels") or [] if row["name"].lower().startswith(("wait:", "on-hold:"))]
    users = _using(target, lambda other: not other.closed and _names(other.objective, source))
    why = [text for wrong, text in (
        (unmet, f"{', '.join(unmet)} not met"),
        (not issue.unchanged(document["body"], known), "its text changed after the objective opened"),
        (" " in boxes, "it has a box that is not ticked"),
        (not boxes and all(row["text"] == source["title"] for row in state.criteria.values()), "it names no criteria, only a title"),
        (labels, f"it is labelled {', '.join(labels)}"),
        (users, f"{', '.join(users)} still uses it"),
        (any(effect["intent"].get("close") and (effect["outcome"] or {"closed": True})["closed"] for effect in state.effects.values()),
         "Pod closed it before, or may have, and it is open")) if wrong]
    if why:
        outcome["status"] = "skipped"
        return "stays open: " + "; ".join(why)
    both = {"kind": "effect", "effect": "issue_update", "id": state.next_id("u", state.effects)}
    writer.append({**both, "phase": "intent", "close": True})
    closed = github.close_issue(source["repository"], source["number"])
    if closed.exit_code is not None:   # a timeout may have closed it before somebody reopened it
        writer.append({**both, "phase": "outcome", "closed": bool(closed)})
    if not closed:
        raise closed.failure("issue_not_closed")
    return "closed"


def _branch(root: Path, target: Path, info: dict, commit: str, said: dict, outcome: dict) -> str:
    """Set local tracking before any remote read, only when nobody else needs this branch."""
    name, into, slug = info.get("branch"), info["target"], info.get("repository")

    def uses(state):
        other = state.objective
        return _inside(info["worktree"])(state) or (
            not state.closed and slug and _same_repo(other, slug) and name in (other.get("branch"), other.get("target")))

    outcome["status"] = "skipped"
    users = _using(target, uses)
    if not name or not slug or users:
        return f"{name} stays: " + (f"{', '.join(users)} still uses it or its folder" if users else "not a branch on GitHub")
    if name != into and gitio.known(root, f"refs/heads/{name}"):
        base = f"refs/remotes/origin/{into}"
        gitio.git(root, "config", f"branch.{name}.base", base)
        try:
            up = gitio.git(root, "rev-parse", "--symbolic-full-name", f"{name}@{{upstream}}", check=False)
            if up.returncode == 0 and up.stdout.decode(errors="replace").strip() == base:
                gitio.git(root, "branch", "--unset-upstream", name)
        except UNREADABLE:
            said["upstream"] = f"{name} upstream not unset (Git cannot unset upstream for this branch)"
    default, there = gitio.remote_branch(root, name)
    if not default or name in (into, default):
        return f"{name} stays: it is the target or the default branch, or GitHub names no default"
    if not there:
        outcome["status"] = "done"
        return f"{name} is not on GitHub"
    if there != commit:
        return f"{name} stays on GitHub: it moved to {there[:12]}"
    if requests := github.requests_on(slug, name):
        return f"{name} stays on GitHub: open pull request {', '.join(map(str, requests))} uses it"
    with branch_locks(root, info["worktree"]):
        for row in gitio.worktrees(root):
            if row.get("branch") == f"refs/heads/{name}" and row.get("worktree") != info["worktree"]:
                return f"{name} stays: checked out in another folder"
        if users := _using(target, uses):
            return f"{name} stays: {', '.join(users)} still uses it or its folder"
        done = gitio.git(root, "push", "--quiet", f"--force-with-lease=refs/heads/{name}:{commit}",
                         "origin", f":refs/heads/{name}", check=False)
    if done.returncode:
        failure = github.classify(done, git=True)
        try:
            there = gitio.remote_branch(root, name)[1]
        except UNREADABLE:
            raise failure.failure("branch_not_deleted") from None
        if there and (there != commit or failure.held_reason):
            said["branch"] = f"{name} stays: GitHub refused to delete it"
        if there == commit:
            raise failure.failure("branch_not_deleted")
        if there:
            return said["branch"]
    outcome["status"] = "done"
    return f"{name} deleted on GitHub"


def landed_open(cwd: Path, *, beside: Path | None = None) -> dict:
    """Open objectives whose recorded work is on their target, and what ends each one. Reads only. `beside` is one
    objective's log: then only the others of its repository."""
    scan = _Scan(beside=beside)
    rows, heads, missing = [], {}, []
    problems = scan.unreadable.copy()
    for path, state in scan.states.items():
        try:
            if not beside and state.closed:
                missing.extend(pending(path, cwd, state, scan=scan))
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
