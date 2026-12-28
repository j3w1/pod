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
from .state import State, fold

LOCK = "Pod job open"
UNREADABLE = (PodError, OSError, KeyError, TypeError, ValueError)      # a log, or an answer, that is not what it should be


def recorded(state: State) -> list[str]:
    """The commits that hold this objective's own changes, oldest first: reviewed, checked, integrated or delivered. A
    commit it only read, authorized or was opened on may be the target's own, and proves nothing."""
    rows = [(fact["n"], fact.get("integrated_at") or fact.get("commit")) for fact in state.facts
            if fact["fact"] in ("review", "ci") or (fact.get("decision") == "integrated" and fact.get("paths"))]
    rows += [(effect["outcome"]["n"], effect["intent"]["head"]) for effect in state.merges() if state.merged(effect)]
    return [commit for _, commit in sorted(rows, key=lambda row: row[0]) if commit and commit != state.objective.get("base")]


def home(state: State, root: Path) -> Path:
    """Use the caller's checkout if the original folder is gone or has changed repositories."""
    own = Path(state.objective.get("worktree") or root)
    if own == root or not own.is_dir():
        return root
    try:
        return own if gitio.repository(own)[1] == state.objective.get("repository") else root
    except PodError:
        return root


def landed(root: Path, state: State, heads: dict | None = None) -> str | None:
    """The recorded commit whose work is on the target now, or None; a branch that went on has not landed. `heads` caches fetches."""
    commits, info, heads = recorded(state), state.objective, {} if heads is None else heads
    if not commits or info.get("workspace_kind") == "folder":
        return None
    root = home(state, root)
    key = (gitio.main_checkout(root), info["target"])
    try:
        head = heads[key] = heads[key] if key in heads else gitio.fetch(root, "origin", info["target"])
    except PodError:
        head = None
    if not head:
        raise PodError("target_unreadable", f"The target branch {info['target']} could not be read.", fix="retry when it can be fetched")
    tip = gitio.known(root, f"refs/heads/{info.get('branch') or ''}")
    if any(state.merged(effect) and effect["intent"].get("target") == info["target"]
           and effect["intent"]["head"] == commits[-1] for effect in state.merges()):
        if not tip or tip == commits[-1] or gitio.is_ancestor(root, tip, commits[-1]) or gitio.holds(root, head, tip):
            return commits[-1]
        return None
    if not all(gitio.holds(root, head, one) for one in {commits[-1], tip or commits[-1]}):
        return None
    return tip if tip in commits else commits[-1]


def _inside(folder: str):
    return lambda info: folder in (info.get("worktree"), *(info.get("folders") or []))


def _using(target: Path, uses) -> list[str]:
    """The other open objectives a test holds for. A log that cannot be read counts as open and as using everything."""
    found = []
    for path in log.every():
        try:
            state = fold(log.read(path)) if path != target else State()
            used = bool(state.entries) and not state.closed and uses(state.objective)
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


def _history(state: State) -> dict:
    """Each folder has its own step, identified by its position in the objective's folders."""
    history = {}
    for effect in state.effects.values():
        intent = effect["intent"]
        if intent["effect"] == "ending":
            key = (intent["step"], intent.get("folder"))
            history.setdefault(key, []).append(effect["outcome"] or intent)
    return history


def _row(target, state, step, folder=None):
    return {"objective": state.id, "repository": state.objective.get("repository") or target.parent.name,
            "step": step, **({"folder": folder} if folder is not None else {})}


def _complete(attempts):
    return bool(attempts) and attempts[-1].get("status") in ("done", "skipped")


def pending(target: Path, root: Path, state: State, *, named=False) -> list[dict]:
    """Derive unfinished steps locally. A lock is the only automatic way into a pre-ending log."""
    info = state.objective
    if not state.entries or not state.closed or info.get("workspace_kind") == "folder":
        return []
    history, folders = _history(state), info.get("folders") or []
    locks = [("lock", i) for i in range(len(folders)) if not _complete(history.get(("lock", i)))]
    if not named and locks:
        try:
            held = {r["worktree"] for r in gitio.worktrees(home(state, root))[1:] if r.get("locked") == LOCK}
        except UNREADABLE:
            held = set()
        locks = [key for key in locks if key in history or folders[key[1]] in held]
    free = [key for key in locks if not _using(target, _inside(folders[key[1]]))]
    if not named and not free and (locks or not history):
        return []
    steps = [("branch", None)] if routefile.load().close_out else []
    if steps and info["source"]["kind"] == "issue":
        steps.insert(0, ("issue", None))
    if steps and ("target", None) in history:
        steps.insert(0, ("target", None))
    rows = []
    for key in steps + free:
        attempts = history.get(key, [])
        if _complete(attempts):
            continue
        last = attempts[-1] if attempts else {}
        row = {**_row(target, state, *key), "error_class": last.get("error_class")}
        if last.get("exit_code") is not None:
            row["exit_code"] = last["exit_code"]
        count = sum(a.get("status") == "failed" for a in attempts)
        if last.get("reason") or count > len(PAUSES):
            row["reason"] = last.get("reason") or "five failures"
        else:
            at = datetime.fromisoformat(last.get("at", state.entries[-1]["at"]))
            if last.get("status") == "failed":
                at += timedelta(minutes=PAUSES[count - 1])
            row["next_at"] = at.isoformat().replace("+00:00", "Z")
        rows.append(row)
    return rows


def summary(rows, done=()):
    return {"schema": "pod-endings/v1", "done": list(done), "due": [r for r in rows if "reason" not in r],
            "held": [r for r in rows if "reason" in r]}


def retry(cwd: Path, objective: str | None) -> dict:
    """Only this checkout's repository. No Run, gate, worker cleanup or handoff."""
    deadline, root = time.monotonic() + 60, gitio.root(cwd)
    repository, slug = gitio.repository(root)
    named = objective is not None
    targets = [log.path(repository, objective)] if named else [p for p in log.every() if p.parent.name == repository]

    def plan(target, state):
        if not state.entries or state.objective.get("repository") != slug or state.id != target.stem:
            if named:
                raise PodError("objective_unknown", f"There is no objective {objective} in this repository.")
            return [], set()
        if named and not state.closed:
            raise PodError("objective_open", f"Objective {objective} is still open.")
        missing = pending(target, root, state, named=named)
        due = {(r["step"], r.get("folder")) for r in missing if named or ("next_at" in r and r["next_at"] <= log.now())}
        if any(r["step"] == "target" for r in missing) and ("target", None) not in due:
            due.clear()
        return missing, due

    rows, done, remaining = [], [], 5
    for target in targets:
        try:
            missing, due = plan(target, fold(log.read(target)))
        except UNREADABLE:
            if named:
                raise
            continue
        if due and remaining:
            with log.writer(target) as writer:
                state = fold(writer.entries)
                missing, due = plan(target, state)
                if due and (named or time.monotonic() < deadline):
                    remaining -= 1
                    before = len(writer.entries)
                    finish(writer, target, root, only=due)
                    done.extend(_row(target, state, e["step"], e.get("folder")) for e in writer.entries[before:]
                                if e.get("effect") == "ending" and e.get("status") == "done")
                    missing = pending(target, root, fold(writer.entries))
                elif due:
                    remaining = 0
        rows.extend(missing)
    return summary(rows, done)


def finish(writer, target: Path, root: Path, *, only=None) -> dict:
    """The target gates all work. An issue, branch or individual unlock failure gates nothing else."""
    state, on = fold(writer.entries), routefile.load().close_out
    info, history = state.objective, _history(state)
    folders = info.get("folders") or []
    if not on and not folders:
        return {}
    root = home(state, root)
    reply = {"ended": {"lock": []}}
    said = reply["ended"]

    @contextmanager
    def attempt(step, folder=None):
        prior = history.get((step, folder), [])
        complete = _complete(prior)
        # A target read has no side effect. Record only a failure or recovery.
        record = not complete and (step != "target" or bool(prior))
        latest = fold(writer.entries)
        effect = {"kind": "effect", "effect": "ending", "step": step, "id": latest.next_id("e", latest.effects)}
        if folder is not None:
            effect["folder"] = folder
        if record:
            writer.append({**effect, "phase": "intent"})
        outcome = {"status": "done"}
        try:
            yield not complete
        except UNREADABLE as exc:
            if step == "target" and not record:
                writer.append({**effect, "phase": "intent"})
                record = True
            failure = {"step": step, **github.classify(exc).detail()}
            if sum(a.get("status") == "failed" for a in prior) >= len(PAUSES):
                failure.setdefault("reason", "five failures")
            outcome.update(status="failed", **failure)
            said.setdefault("failed", []).append(failure)
            reply["next"] = f"run `pod record --finish --objective {state.id}` to finish"
        if record:
            writer.append({**effect, "phase": "outcome", **outcome})

    if on:
        with attempt("target"):
            commit = landed(root, state)
        if "failed" in said:
            said["unfinished"] = f"The target branch {info['target']} could not be read."
            return reply
        if commit and not any(state.merged(effect) for effect in state.merges()):
            both = {"kind": "effect", "effect": "merge", "id": state.next_id("m", state.effects)}
            writer.append({**both, "phase": "intent", "head": commit, "pr": None, "target": info["target"], "performed_by": "another party"},
                          {**both, "phase": "outcome", "merged": True, "observed": f"its work is on {info['target']}"})
        if info["source"]["kind"] == "issue" and (only is None or ("issue", None) in only):
            with attempt("issue") as act:
                said["issue"] = _close_issue(writer, target, reply, act) if commit else "not touched: nothing shows its work on the target"
        if only is None or ("branch", None) in only:
            with attempt("branch") as act:
                if commit:
                    said["branch"] = _branch(root, target, info, commit, said, act)
                elif info.get("workspace_kind") != "folder":
                    said["not_landed"] = f"Nothing was deleted: branch {info.get('branch')} in {info.get('worktree')}."
        if commit and str(root) == info["worktree"]:
            try:
                if ignored := gitio.ignored(root):
                    said["ignored"] = f"Git ignores in {root}: {', '.join(ignored)}. Delete only what you made yourself."
            except UNREADABLE:
                said["ignored"] = "Ignored files could not be listed."
    for index, folder in sorted(enumerate(folders), key=lambda item: Path(item[1]).resolve()):
        if only is not None and ("lock", index) not in only:
            continue
        if users := _using(target, _inside(folder)):
            said["lock"].append(f"{folder} is still used by {', '.join(users)}")
            continue
        with attempt("lock", index) as act:
            if act:
                with log.checkout_lock(folder):
                    users = _using(target, _inside(folder))
                    said["lock"] += [f"{folder} is still used by {', '.join(users)}"] if users else _lock(root, [folder], take=False)
    return reply


def _close_issue(writer, target: Path, reply: dict, act: bool) -> str:
    """Tick, comment and close the source issue of landed work, or the reasons it stays open."""
    from .gate import _issue_updates, _update_issue, issue_owed
    state = fold(writer.entries)
    source = state.objective["source"]
    pr = next(effect["intent"].get("pr") for effect in reversed(state.merges()) if state.merged(effect))
    if act:
        reply.update(_update_issue(writer, state, pr and {"number": pr}, closing=True))
    state, document = fold(writer.entries), github.issue(source["repository"], source["number"])
    if any(issue_owed(state)):
        raise PodError("issue_owed", "GitHub did not take the issue's tick or comment.")
    if document["state"] != "OPEN":
        return "already closed"
    known, boxes = [source["digest"], *(row.get("digest") for row in _issue_updates(state))], issue.boxes(document["body"])
    unmet = [row["id"] for row in state.criteria.values() if row["state"] != "met"]
    labels = [row["name"] for row in document.get("labels") or [] if row["name"].lower().startswith(("wait:", "on-hold:"))]
    users = _using(target, lambda info: _names(info, source))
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
        return "stays open: " + "; ".join(why)
    if not act:
        return "stays open: the issue step already finished"
    both = {"kind": "effect", "effect": "issue_update", "id": state.next_id("u", state.effects)}
    writer.append({**both, "phase": "intent", "close": True})
    closed = github.close_issue(source["repository"], source["number"])
    if closed.exit_code is not None:   # a timeout may have closed it before somebody reopened it
        writer.append({**both, "phase": "outcome", "closed": bool(closed)})
    if not closed:
        raise closed.failure("issue_not_closed")
    return "closed"


def _branch(root: Path, target: Path, info: dict, commit: str, said: dict, act: bool) -> str:
    """Set local tracking before any remote read, only when nobody else needs this branch."""
    name, into, slug = info.get("branch"), info["target"], info.get("repository")
    users = _using(target, lambda other: _inside(info["worktree"])(other) or (
        other.get("repository") == slug and name in (other.get("branch"), other.get("target"))))
    if not name or not slug or users:
        return f"{name} stays: " + (f"{', '.join(users)} still uses it or its folder" if users else "not a branch on GitHub")
    if act and name != into and gitio.known(root, f"refs/heads/{name}"):
        base = f"refs/remotes/origin/{into}"
        gitio.git(root, "config", f"branch.{name}.base", base)
        try:
            up = gitio.git(root, "rev-parse", "--symbolic-full-name", f"{name}@{{upstream}}", check=False)
            if up.returncode == 0 and up.stdout.decode(errors="replace").strip() == base:
                gitio.git(root, "branch", "--unset-upstream", name)
        except UNREADABLE:
            said["upstream"] = f"{name} upstream not unset (Git cannot unset upstream for this branch)"
    return _delete_branch(root, name, into, slug, commit, said, act)


def _delete_branch(root, name, into, slug, commit, said, act):
    default, there = gitio.remote_branch(root, name)
    if not default or name in (into, default):
        return f"{name} stays: it is the target or the default branch, or GitHub names no default"
    if there != commit:
        return f"{name} stays on GitHub: it moved to {there[:12]}" if there else f"{name} is not on GitHub"
    if requests := github.requests_on(slug, name):
        return f"{name} stays on GitHub: open pull request {', '.join(map(str, requests))} uses it"
    if not act:
        return f"{name} stays: the branch step already finished"
    done = gitio.git(root, "push", "--quiet", f"--force-with-lease=refs/heads/{name}:{commit}", "origin", f":refs/heads/{name}", check=False)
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
    return f"{name} deleted on GitHub"


def landed_open(cwd: Path, *, beside: Path | None = None) -> dict:
    """Open objectives whose recorded work is on their target, and what ends each one. Reads only. `beside` is one
    objective's log: then only the others of its repository."""
    rows, unread, heads, on, missing = [], [], {}, routefile.load().close_out, []
    for path in [path for path in log.every() if not beside or (path.parent == beside.parent and path != beside)]:
        try:
            state = fold(log.read(path))
            if not beside and state.closed:
                missing.extend(pending(path, cwd, state))
            if not state.entries or state.closed or state.seat or not recorded(state):
                continue
            if gitio.repository(gitio.root(home(state, cwd)))[0] != path.parent.name:
                raise PodError("checkout_missing", "Its folder is gone and this is no checkout of its repository.")
            if commit := landed(cwd, state, heads):
                rows.append({"objective": state.id, "repository": state.objective.get("repository") or path.parent.name,
                             "commit": commit, "open_criteria": len(state.open_criteria()), **_way(state, on)})
        except UNREADABLE as exc:
            unread.append({"objective": path.stem, "repository": path.parent.name, "problem": getattr(exc, "code", type(exc).__name__)})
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
