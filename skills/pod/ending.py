"""What goes with an objective: its folder is locked while it is open, and once its work has landed
its issue is closed, its GitHub branch deleted and the folder released. All that writes is behind the person's
`close_out` preference. Whatever is in doubt stays as it is and is named.
"""

from contextlib import ExitStack, contextmanager, suppress
import os
from pathlib import Path
import re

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
    """The objective's own folder, where its Git commands run; the caller's checkout only when it is gone."""
    own = Path(state.objective.get("worktree") or root)
    return own if own.is_dir() else root


def landed(root: Path, state: State, heads: dict | None = None) -> str | None:
    """The recorded commit whose work is on the target now, or None; a branch that went on has not landed. `heads` caches fetches."""
    commits, info, heads = recorded(state), state.objective, {} if heads is None else heads
    if not commits or info.get("workspace_kind") == "folder":
        return None
    root = home(state, root)
    key = (gitio.main_checkout(root), info["target"])
    head = heads[key] = heads[key] if key in heads else gitio.fetch(root, "origin", info["target"])
    if not head:
        raise PodError("target_unreadable", f"The target branch {info['target']} could not be read.", fix="retry when it can be fetched")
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


def _lock(root: Path, folders: list[str], listed: list[dict] | None = None, *, take: bool, preview=False,
          recheck: Path | None = None) -> list[str] | None:
    """Take or give back Pod's own lock, leaving other locks alone. A preview returns None if a write is needed."""
    said = []
    rows = {row["worktree"]: row.get("locked") for row in (listed or gitio.worktrees(root))[1:]}      # Git cannot lock the main checkout
    for folder in folders:
        if take and not Path(folder).is_dir():
            said.append(f"{folder} is missing and was skipped")
        elif rows.get(folder) not in (None, LOCK):
            said.append(f"{folder} has another lock ({rows[folder] or 'no reason given'}), left as it is")
        elif folder in rows and take == (rows[folder] is None):
            if preview:
                return None
            gitio.git(root, "worktree", *(("lock", "--reason", LOCK) if take else ("unlock",)), folder)
            said.append(f"{folder} {'locked' if take else 'unlocked'}")
            if recheck and _using(recheck, _inside(folder)):  # a criterion can reopen a job during unlock
                said += _lock(root, [folder], take=True)
    return said


def hold(cwd: Path, objective: str | None, arrived: bool) -> dict:
    """Lock an open objective's worktree, and the one of this repository its coordinator's terminal sits in."""
    from .commands import _run_locks, locate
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
            listed = gitio.worktrees(root)
            ours = [row["worktree"] for row in listed if row["worktree"] == seat]
            folders = list(dict.fromkeys([*known, state.objective["worktree"], *ours]))
            # An open objective already naming these folders prevents their release.
            if folders == known and (messages := _lock(root, folders, listed, take=True, preview=True)) is not None:
                return {"lock": said + messages} if said or messages else {}
            for folder in sorted({Path(f).resolve() for f in folders}):
                locks.enter_context(log.checkout_lock(folder))
            locks.enter_context(_run_locks(state.objective.get("run")))
            if folders != known:                # recorded first, so that a lock Pod took is one it can find again
                writer.append({"kind": "objective", "folders": folders})
            said += _lock(root, folders, take=True)
    except UNREADABLE as exc:                   # a lock that failed never fails the command
        said.append(f"not locked: {exc}")
    return {"lock": said} if said else {}


@contextmanager
def _step(said, name):
    try:
        yield
    except UNREADABLE as exc:
        said["unfinished"] = (said.get("unfinished", "") + f" {name}: {exc}").strip()


def finish(writer, target: Path, root: Path) -> dict:
    """Close the issue, delete the branch and, last, release the folders of an objective that ended. Never raises."""
    state, on, said, locks = fold(writer.entries), routefile.load().close_out, {}, []
    folders, root = state.objective.get("folders") or [], home(state, root)
    reply = {}
    try:
        if on:
            _settle(writer, state, target, root, said, reply)
        elif not folders and (state.objective.get("workspace_kind") == "folder" or not any(
                row["worktree"] == state.objective["worktree"] and row.get("locked") == LOCK for row in gitio.worktrees(root))):
            return {}
        if state.objective.get("workspace_kind") != "folder":
            folders = dict.fromkeys([state.objective["worktree"], *folders])
        for folder in folders:
            with _step(said, f"lock {folder}"):
                users = _using(target, _inside(folder))
                if not users:
                    with log.checkout_lock(folder):
                        users = _using(target, _inside(folder))
                        if not users:
                            locks += _lock(root, [folder], take=False, recheck=target)
                if users:
                    locks.append(f"{folder} is still used by {', '.join(users)}")
    except UNREADABLE as exc:                   # the merge or the drop stands
        said["unfinished"] = f"target: {exc}"
    if "unfinished" in said or "upstream" in said:
        reply["next"] = f"pod record --finish --objective {state.id}"
    return {**reply, "ended": {**said, "lock": locks}}


def _settle(writer, state: State, target: Path, root: Path, said: dict, reply: dict) -> None:
    """Report proof of delivery. Close the issue and delete the branch only when the work has landed."""
    info, commit = state.objective, landed(root, state)
    if commit and not any(state.merged(effect) for effect in state.merges()):       # someone else delivered it
        both = {"kind": "effect", "effect": "merge", "id": state.next_id("m", state.effects)}
        writer.append({**both, "phase": "intent", "head": commit, "pr": None, "target": info["target"], "performed_by": "another party"},
                      {**both, "phase": "outcome", "merged": True, "observed": f"its work is on {info['target']}"})
    if commit:
        with _step(said, "branch"):
            said["branch"] = _delete_branch(root, target, info, commit, said)
            if str(root) == info["worktree"] and (ignored := gitio.ignored(root)):
                said["ignored"] = f"Git ignores in {root}: {', '.join(ignored)}. Delete only what you made yourself."
    elif info.get("workspace_kind") != "folder":
        said["not_landed"] = f"Nothing was deleted: branch {info.get('branch')} in {info.get('worktree')}."
    if info["source"]["kind"] == "issue":
        with _step(said, "issue"):
            said["issue"] = _settle_issue(writer, target, reply, close=bool(commit))


def _settle_issue(writer, target: Path, reply: dict, *, close: bool) -> str:
    """Report a recorded merge even if the branch moved on and the issue must stay open."""
    from .gate import _issue_updates, _update_issue, issue_owed
    state = fold(writer.entries)
    source = state.objective["source"]
    merge = next((effect["intent"] for effect in reversed(state.merges()) if state.merged(effect)), None)
    if not merge or (not close and (not state.closed or state.dropped)):
        return "not touched: nothing shows its work on the target"
    reply.update(_update_issue(writer, state, {"number": merge["pr"]} if merge.get("pr") else None))
    state = fold(writer.entries)
    if any(issue_owed(state)):
        raise PodError("issue_owed", "GitHub did not take the issue's tick or comment.")
    if not close:
        return "stays open: the branch has work not on the target"
    document = github.issue(source["repository"], source["number"])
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
    both = {"kind": "effect", "effect": "issue_update", "id": state.next_id("u", state.effects)}
    writer.append({**both, "phase": "intent", "close": True})
    closed = github.close_issue(source["repository"], source["number"])
    writer.append({**both, "phase": "outcome", "closed": closed})
    if not closed:
        raise PodError("issue_not_closed", "GitHub did not close the issue.")
    return "closed"


def _delete_branch(root: Path, target: Path, info: dict, commit: str, said: dict) -> str:
    """Delete the GitHub branch while it is at the landed commit and nothing else needs it, or say why it stays."""
    name, into, slug = info.get("branch"), info["target"], info.get("repository")
    users = _using(target, lambda other: _inside(info["worktree"])(other) or (
        other.get("repository") == slug and name in (other.get("branch"), other.get("target"))))
    if not name or not slug or users:
        return f"{name} stays: " + (f"{', '.join(users)} still uses it or its folder" if users else "not a branch on GitHub")
    if name != into and gitio.branch_tip(root, name):
        base = f"refs/remotes/origin/{into}"
        gitio.git(root, "config", f"branch.{name}.base", base)
        try:
            up = gitio.git(root, "rev-parse", "--symbolic-full-name", f"{name}@{{upstream}}", check=False)
            if up.returncode == 0 and up.stdout.decode(errors="replace").strip() == base:
                gitio.git(root, "branch", "--unset-upstream", name)
        except UNREADABLE as exc:
            said["upstream"] = f"{name} upstream not unset ({exc})"
    default, there = gitio.remote_branch(root, name)
    if not default or name in (into, default):
        return f"{name} stays: it is the target or the default branch, or GitHub names no default"
    if there != commit:
        return f"{name} stays on GitHub: it moved to {there[:12]}" if there else f"{name} is not on GitHub"
    if requests := github.requests_on(slug, name):
        return f"{name} stays on GitHub: open pull request {', '.join(map(str, requests))} uses it"
    done = gitio.git(root, "push", "--quiet", f"--force-with-lease=refs/heads/{name}:{commit}", "origin", f":refs/heads/{name}", check=False)
    refusal, there = done.stderr.decode(errors="replace").strip(), done.returncode and gitio.remote_branch(root, name)[1]
    if there == commit and "[remote rejected]" not in refusal:          # not GitHub's own no: it can be tried again
        raise PodError("branch_not_deleted", f"{name} was not deleted on GitHub: {refusal[:200]}")
    return f"{name} stays: GitHub refused to delete it ({refusal[-200:]})" if there else f"{name} deleted on GitHub"


def landed_open(cwd: Path, *, beside: Path | None = None) -> dict:
    """Open objectives whose recorded work is on their target, and what ends each one. Reads only. `beside` is one
    objective's log: then only the others of its repository."""
    from .commands import _history
    rows, unread, heads, on = [], [], {}, routefile.load().close_out
    try:
        locked = {r["worktree"]: () for r in gitio.worktrees(cwd) if r.get("locked") == LOCK} if not beside else {}
        namespace, slug = gitio.repository(cwd) if locked else (None, None)
    except PodError as exc:
        locked = {}
        with suppress(PodError):  # the host-wide listing also works outside Git
            namespace, _ = gitio.repository(gitio.root(cwd))
            unread.append({"objective": None, "repository": namespace, "problem": exc.code})
    for path in [path for path in log.every() if not beside or (path.parent == beside.parent and path != beside)]:
        state = None
        try:
            state = fold(log.read(path))
            for folder in locked.keys() & {state.objective.get("worktree"), *(state.objective.get("folders") or [])}:
                if not state.closed:
                    del locked[folder]
                elif path.parent.name == namespace:
                    locked[folder] = max(locked[folder], (_history(state.entries)[-1][1], path.stat().st_mtime_ns, state.id))
            if not state.entries or state.closed or state.seat or not recorded(state):
                continue
            if gitio.repository(gitio.root(home(state, cwd)))[0] != path.parent.name:
                raise PodError("checkout_missing", "Its folder is gone and this is no checkout of its repository.")
            if commit := landed(cwd, state, heads):
                rows.append({"objective": state.id, "repository": state.objective.get("repository") or path.parent.name,
                             "commit": commit, "open_criteria": len(state.open_criteria()), **_way(state, on)})
        except UNREADABLE as exc:
            if state is None:
                locked.clear()
            unread.append({"objective": path.stem, "repository": path.parent.name, "problem": getattr(exc, "code", type(exc).__name__)})
    endings = [{"objective": last[-1], "repository": slug or namespace, "folder": folder,
                "command": f"pod record --finish --objective {last[-1]}"} for folder, last in locked.items() if last]
    return {"schema": "pod-landed/v1", "objectives": rows, "unreadable": unread, "endings": endings}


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
