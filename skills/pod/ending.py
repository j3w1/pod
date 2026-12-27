"""What goes with an objective: its folder is locked while it is open, and once its work has landed
its issue is closed, its GitHub branch deleted and the folder released. All that writes is behind the person's
`close_out` preference. Whatever is in doubt stays as it is and is named.
"""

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
    tip = gitio.known(root, f"refs/heads/{info.get('branch') or ''}")
    if not all(gitio.holds(root, head, one) for one in {commits[-1], tip or commits[-1]}):
        return None
    return tip if tip in commits else commits[-1]


def _inside(folder: str):
    return lambda info: folder in (info.get("worktree"), *(info.get("folders") or []))


def worker_checkout_claim(repository: str, state: State, place: Path, branch: str | None) -> str | None:
    """An open objective can claim a checkout, its branch, its target or an investigation workspace."""
    for path in log.every():
        if path.parent.name == repository and path.stem == state.id:
            continue
        other = fold(log.read(path))
        if not other.entries or other.closed:
            continue
        if _inside(str(place))(other.objective):
            return f"objective {other.id} works in it"
        if branch and path.parent.name == repository and branch in (other.objective.get("branch"), other.objective.get("target")):
            return f"objective {other.id} uses its branch"
        if _investigates_in(other, place):
            return f"objective {other.id} uses it for investigation follow-up"
    return None


def _investigates_in(state: State, place: Path) -> bool:
    unresolved = set()
    for row in state.assignments.values():
        if row["role"] != "investigate" or row.get("void") or not row.get("dispatch"):
            continue
        selector = row.get("worktree", "current")
        if selector.startswith("path:"):
            if Path(selector[5:]).resolve() == place.resolve():
                return True
        elif selector != "current" and not selector.startswith("new-"):
            unresolved.add(row["dispatch"])
    return bool(unresolved and any(row["dispatch"] in unresolved and row.get("worktree") == str(place)
                                   for row in orca.workers(state.objective["run"])))


def check_worker_checkout(repository: str, state: State, place: Path, branch: str | None, worker: dict) -> None:
    if claim := worker_checkout_claim(repository, state, place, branch):
        raise PodError("worktree_claimed", claim)
    if gitio.dirty(place):
        raise PodError("worktree_dirty", "it has uncommitted or untracked files")
    terminals = orca.call("terminal", "list", "--worktree", f"path:{place}").get("terminals")
    if not isinstance(terminals, list) or any(not isinstance(item, dict) or not item.get("handle") for item in terminals):
        raise PodError("terminal_unreadable", "the terminals open in it could not be read")
    if any(item["handle"] != worker.get("handle") for item in terminals):
        raise PodError("terminal_shared", "a terminal other than its worker's is open in it")


def check_cleanup_retry(state: State, place: str, started: int) -> None:
    """Without a current worker terminal, only retry a known failed cleanup of this path."""
    tried = False
    for effect in state.effects.values():
        intent, outcome = effect["intent"], effect["outcome"]
        if intent["effect"] != "cleanup" or intent["n"] <= started or place not in intent["remove"]:
            continue
        if not outcome or place in outcome.get("removed", ()) or place in outcome.get("uncertain", ()):
            raise PodError("worktree_unverified", "the original checkout could not be verified after earlier cleanup")
        tried = True
    if not tried:
        raise PodError("worktree_unverified", "the worker was released without a recorded cleanup attempt")


def delete_worker_branch(root: Path, repository: str, state: State, place: Path, branch: str, head: str) -> str | None:
    """Keep a claimed or checked-out branch. Delete only the exact verified tip."""
    try:
        if claim := worker_checkout_claim(repository, state, place, branch):
            return claim
        ref = f"refs/heads/{branch}"
        if any(tree.get("branch") == ref for tree in gitio.worktrees(root)):
            return "it is checked out in a worktree"
        if gitio.git(root, "update-ref", "-d", ref, head, check=False).returncode:
            return "Git did not delete it at the verified tip"
    except (OSError, PodError) as exc:
        return f"its state could not be read ({getattr(exc, 'code', type(exc).__name__)})"
    return None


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
            gitio.git(root, "worktree", *(("lock", "--reason", LOCK) if take else ("unlock",)), folder)
            said.append(f"{folder} {'locked' if take else 'unlocked'}")
    return said


def hold(cwd: Path, objective: str | None, arrived: bool) -> dict:
    """Lock an open objective's worktree, and the one of this repository its coordinator's terminal sits in."""
    from .commands import _write_objective, locate
    if not routefile.load().close_out:
        return {}
    said = []
    try:
        target, root, _, _ = locate(cwd, objective)
        with _write_objective(target) as (writer, state):
            if state.closed or state.objective.get("workspace_kind") == "folder":
                return {}
            known, listed, ours = state.objective.get("folders") or [], gitio.worktrees(root), []
            if arrived or not known:
                try:
                    handle = os.environ.get("ORCA_TERMINAL_HANDLE")
                    seat = handle and (orca.call("terminal", "show", "--terminal", handle).get("terminal") or {}).get("worktreePath")
                except PodError as exc:
                    seat = said.append(f"the folder of this terminal could not be read ({exc.code})")
                ours = [row["worktree"] for row in listed if row["worktree"] == seat]      # another repository's folder is its own
            folders = list(dict.fromkeys([*known, state.objective["worktree"], *ours]))
            if folders != known:                # recorded first, so that a lock Pod took is one it can find again
                writer.append({"kind": "objective", "folders": folders})
            said += _lock(root, folders, listed, take=True)
    except UNREADABLE as exc:                   # a lock that failed never fails the command
        said.append(f"not locked: {exc}")
    return {"lock": said} if said else {}


def finish(writer, target: Path, root: Path) -> dict:
    """Close the issue, delete the branch and, last, release the folders of an objective that ended. Never raises."""
    state, on, said, locks = fold(writer.entries), routefile.load().close_out, {}, []
    folders, root = state.objective.get("folders") or [], home(state, root)
    if not on and not folders:
        return {}
    try:
        if on:
            _settle(writer, state, target, root, said)
        for folder in folders:
            users = _using(target, _inside(folder))
            locks += [f"{folder} is still used by {', '.join(users)}"] if users else _lock(root, [folder], take=False)
            if not users and _using(target, _inside(folder)):          # one opened here meanwhile
                locks += _lock(root, [folder], take=True)
    except UNREADABLE as exc:                   # the merge or the drop stands
        return {"ended": {**said, "unfinished": f"{exc} The rest is left as it is, locks included."},
                "next": f"run `pod {'drop' if state.dropped else 'record'} --objective {state.id} "
                        f"{'--why' if state.dropped else '--note'} …` to finish"}
    return {"ended": {**said, "lock": locks}}


def _settle(writer, state: State, target: Path, root: Path, said: dict) -> None:
    """The issue and the branch, each only when the work has landed and nothing else needs it."""
    info, commit = state.objective, landed(root, state)
    if commit and not any(state.merged(effect) for effect in state.merges()):       # someone else delivered it
        both = {"kind": "effect", "effect": "merge", "id": state.next_id("m", state.effects)}
        writer.append({**both, "phase": "intent", "head": commit, "pr": None, "target": info["target"], "performed_by": "another party"},
                      {**both, "phase": "outcome", "merged": True, "observed": f"its work is on {info['target']}"})
    if info["source"]["kind"] == "issue":
        said["issue"] = _close_issue(writer, target) if commit else "not touched: nothing shows its work on the target"
    if commit:
        said["branch"] = _delete_branch(root, target, info, commit, said)
        if str(root) == info["worktree"] and (ignored := gitio.ignored(root)):         # not the caller's own folder
            said["ignored"] = f"Git ignores in {root}: {', '.join(ignored)}. Delete only what you made yourself."
    elif info.get("workspace_kind") != "folder":
        said["not_landed"] = f"Nothing was deleted: branch {info.get('branch')} in {info.get('worktree')}."


def _close_issue(writer, target: Path) -> str:
    """Tick, comment and close the source issue of landed work, or the reasons it stays open."""
    from .gate import _issue_updates, _update_issue, issue_owed
    state = fold(writer.entries)
    source = state.objective["source"]
    pr = next(effect["intent"].get("pr") for effect in reversed(state.merges()) if state.merged(effect))
    _update_issue(writer, state, pr and {"number": pr})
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
    default, there = gitio.remote_branch(root, name)
    if not default or name in (into, default):
        return f"{name} stays: it is the target or the default branch, or GitHub names no default"
    if gitio.known(root, f"refs/heads/{name}"):          # lets Orca prove that the local branch is merged
        base = f"refs/remotes/origin/{into}"
        gitio.git(root, "config", f"branch.{name}.base", base)
        try:
            up = gitio.git(root, "rev-parse", "--symbolic-full-name", f"{name}@{{upstream}}", check=False)
            if up.returncode == 0 and up.stdout.decode(errors="replace").strip() == base:
                gitio.git(root, "branch", "--unset-upstream", name)
        except UNREADABLE as exc:
            said["upstream"] = f"{name} upstream not unset ({exc})"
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
    rows, unread, heads, on = [], [], {}, routefile.load().close_out
    for path in [path for path in log.every() if not beside or (path.parent == beside.parent and path != beside)]:
        try:
            state = fold(log.read(path))
            if not state.entries or state.closed or state.seat or not recorded(state):
                continue
            if gitio.repository(gitio.root(home(state, cwd)))[0] != path.parent.name:
                raise PodError("checkout_missing", "Its folder is gone and this is no checkout of its repository.")
            if commit := landed(cwd, state, heads):
                rows.append({"objective": state.id, "repository": state.objective.get("repository") or path.parent.name,
                             "commit": commit, "open_criteria": len(state.open_criteria()), **_way(state, on)})
        except UNREADABLE as exc:
            unread.append({"objective": path.stem, "repository": path.parent.name, "problem": getattr(exc, "code", type(exc).__name__)})
    return {"schema": "pod-landed/v1", "objectives": rows, "unreadable": unread}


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
