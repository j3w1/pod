"""The delivery gate. It is deterministic, makes no model call and performs at most one merge.

Five conditions, each read at the moment of use: the exact candidate, the required checks on
that head, review coverage and findings, the criteria, and an authorization. `evaluate` only
reads. `deliver` records its intent before it acts and reads the outcome back from GitHub, so
a repeated call after a lost response settles what happened instead of doing it again.
"""

from contextlib import ExitStack
from pathlib import Path
import time

from . import cleanup, ending, github, gitio, issue, log, overlays, project, proof, routefile, verifier
from .errors import PodError
from .state import State, fold


SETTLE_READS, SETTLE_SECONDS = 5, 2


def evaluate(root: Path, state: State, *, commit: str | None = None, remote: bool = True,
             open_required: tuple[str, list[dict]] | None = None, trees: dict | None = None) -> dict:
    """The verdict for one exact candidate. Unknown is never counted as satisfied.

    `open_required` is (candidate, rows) when the caller already computed that candidate's open required findings;
    `trees` is the caller's cache of tree listings for this command over this repository."""
    trees = {} if trees is None else trees
    info = state.objective
    slug, target = info.get("repository"), info["target"]
    candidate = gitio.commit(root, commit or "HEAD")
    verdict = {"candidate": candidate, "tree": gitio.tree(root, candidate), "target": target, "needs": [], "notes": []}
    needs = verdict["needs"]
    if commit is None:
        verdict["dirty"] = gitio.dirty(root)
        if verdict["dirty"]:
            needs.append(f"commit or remove {len(verdict['dirty'])} uncommitted paths; the candidate is a clean tree")
    # 1. The candidate is the open pull request's head, and the pull request targets the objective's target.
    request = None
    if not slug:
        needs.append("a GitHub origin; Pod delivers through a pull request")
    elif not remote:
        needs.append("the pull request and its checks, which were not read (run without --local)")
    else:
        request = github.pull_request(slug, str(info.get("pr") or info.get("branch") or ""))
        if not request:
            needs.append("a pull request for this branch (push, open one, then `pod record --pr N` if it is not found)")
        elif request["baseRefName"] != target:
            needs.append(f"pull request {request['number']} targets {request['baseRefName']}, the objective targets {target}")
        elif request["state"] == "MERGED" and request["headRefOid"] != candidate:
            needs.append(f"a new pull request: {request['number']} already merged at {request['headRefOid'][:12]}, "
                         f"the candidate is {candidate[:12]} (then `pod record --pr N`)")
        elif request["state"] == "CLOSED":
            needs.append(f"pull request {request['number']} is closed")
        elif request["headRefOid"] != candidate:
            needs.append(f"push: pull request {request['number']} is at {request['headRefOid'][:12]}, the candidate is {candidate[:12]}")
        elif request.get("isDraft"):
            needs.append(f"pull request {request['number']} is a draft; mark it ready")
    verdict["pr"] = request
    # The project's rules are those on the target branch now, never an older copy.
    head = gitio.fetch(root, "origin", target) if remote else gitio.known(root, f"origin/{target}")
    rules = project.rules(root, head) if head else {**project.STRICT, "source": "unknown"}
    verdict["rules"], verdict["target_head"] = rules, head
    if not head:
        needs.append(f"the target branch {target}, which could not be read; until then review is required")
    elif rules.get("problem"):       # not a reason to refuse: the strictest rule applies until the file is readable
        verdict["notes"].append(f"{project.FILE} on {target} is not readable ({rules['problem']}), so review is required")
    # 2. Required checks are green on that head.
    if request and request["state"] == "OPEN" and request["headRefOid"] == candidate:
        verdict["checks"] = found = github.checks(slug, request["number"], rules["required_checks"])
        for _ in range(SETTLE_READS):       # GitHub computes this shortly after a push; one more read is cheaper than a turn
            if found["state"] != "none" or request.get("mergeStateStatus") != "UNKNOWN":
                break
            time.sleep(SETTLE_SECONDS)
            request = verdict["pr"] = github.pull_request(slug, str(request["number"])) or request
        if found["state"] == "none" and request.get("mergeStateStatus") in ("BLOCKED", "UNKNOWN", None):
            needs.append(f"GitHub to allow the merge: it reports the pull request {request.get('mergeStateStatus') or 'state unknown'} "
                         "and no check has reported on this head yet")
        elif found["state"] not in ("green", "none"):
            waiting = ", ".join(f"{row['name']} {row['state'] or row['bucket']}" for row in found["rows"]
                                if row["bucket"] not in github.GREEN)
            needs.append(f"required checks on {candidate[:12]}: {waiting or found.get('problem') or found['state']}")
    # 3. Review coverage, and no required finding left open.
    merge_base = gitio.merge_base(root, candidate, head) if head else None
    if head and not merge_base:
        needs.append(f"a candidate that shares history with {target}")
    elif merge_base and rules["review"]:
        cover = proof.coverage(root, state, candidate, merge_base, final_tree=rules["final_tree_review"], trees=trees)
        verdict["uncovered"] = cover["uncovered"]
        if cover["uncovered"]:
            shown = ", ".join(cover["uncovered"][:8]) + (f" and {len(cover['uncovered']) - 8} more" if len(cover["uncovered"]) > 8 else "")
            needs.append(f"an independent passing review of {len(cover['uncovered'])} changed paths: {shown}")
    known = open_required[1] if open_required and open_required[0] == candidate else None
    for finding in proof.open_required(root, state, candidate, trees=trees) if known is None else known:
        needs.append(f"finding {finding['id']} resolved by a review that raises nothing required on the corrected "
                     f"{finding['path'] or 'paths it covers'} or marks it fixed by other changed files, or waived by the person")
    # 4. Every criterion that can be proved before the merge.
    for row in state.open_criteria(before_merge_only=True):
        needs.append(f"criterion {row['id']} met or dropped: {row['text'][:100]}")
    # 5. An authorization that covers this candidate.
    verdict["authorization"] = proof.authorization(state, repository=slug, target=target, candidate=candidate)
    verdict["pass"] = not needs
    verdict["authorized"] = verdict["authorization"] is not None
    return verdict


def _authorize(writer, state: State, verdict: dict) -> dict | None:
    """Find or obtain the authorization. The person's setting decides who may give it, and a withdrawal stands."""
    if verdict["authorization"]:
        return verdict["authorization"]
    info, request = state.objective, verdict["pr"]
    if proof.withdrawn(state, repository=info["repository"], target=info["target"]):
        return None
    preferences = routefile.load()
    fact = {"kind": "fact", "fact": "authorization", "action": "merge", "repository": info["repository"],
            "target": info["target"], "candidate": verdict["candidate"]}
    if preferences.merge_authorization == "coordinator":
        return writer.append({**fact, "by": "coordinator"})[0]
    if preferences.authorization_verifier and request:
        vouched = verifier.ask(preferences.authorization_verifier, objective=state.id, repository=info["repository"],
                               target=info["target"], pr=request["number"], candidate=verdict["candidate"], tree=verdict["tree"])
        if vouched:
            return writer.append({**fact, "by": "verifier", "reference": vouched["reference"]})[0]
    return None


def public(verdict: dict) -> dict:
    """The verdict as a host or a coordinator reads it."""
    request = verdict.get("pr")
    return {"candidate": verdict["candidate"], "tree": verdict["tree"], "target": verdict["target"],
            "pr": request and request["number"], "pass": verdict["pass"], "authorized": verdict["authorized"],
            "needs": verdict["needs"], **({"notes": verdict["notes"]} if verdict["notes"] else {})}


def _outcome(ident: str, merged: bool, observed: str, **more) -> dict:
    return {"kind": "effect", "effect": "merge", "phase": "outcome", "id": ident, "merged": merged, "observed": observed[:300], **more}


def _merged_at(request: dict | None, head: str, target: str) -> bool:
    """Whether GitHub shows this pull request merged into the objective's target at exactly this head."""
    return bool(request) and request["state"] == "MERGED" and request["headRefOid"] == head and request["baseRefName"] == target


def _settle(writer, state: State, request: dict | None, candidate: str) -> dict | None:
    """Read what became of a merge that was asked for and never confirmed. Returns the intent still worth trying."""
    pending = state.pending_merge()
    if not pending:
        return None
    asked = request if request and request["number"] == pending.get("pr") else (
        github.pull_request(state.objective["repository"], str(pending["pr"])) if pending.get("pr") else None)
    if _merged_at(asked, pending["head"], state.objective["target"]):
        ending.append_closing(writer, _outcome(pending["id"], True, "pull request merged",
                                               merge_commit=(asked.get("mergeCommit") or {}).get("oid")))
        return None
    if asked is None:
        raise PodError("merge_unknown", "A merge was asked for and its pull request cannot be read now.",
                       fix="run `pod deliver` again when GitHub answers; it never merges twice")
    if asked["state"] == "OPEN" and asked["headRefOid"] == pending["head"] == candidate:
        return pending                 # it did not happen and nothing moved: the same intent may be tried again
    observed = f"not merged: pull request {asked['number']} is {asked['state']} at {asked['headRefOid'][:12]}"
    ending.append_closing(writer, _outcome(pending["id"], False, observed))
    return None


def deliver(cwd: Path, objective: str | None, *, check: bool = False, commit: str | None = None) -> dict:
    from .commands import _require_owner, _run_locks, locate, place
    placed = place(cwd)                      # read once: the refusal and the lookup see the same placement
    if placed[3] is not None:                # a folder workspace has no Git: nothing here can deliver, whatever its logs hold
        raise PodError("folder_no_delivery", "An Orca folder workspace has no Git checkout, so nothing in it can deliver.",
                       fix="record criteria, decisions and notes only; a folder objective closes when no criterion is open")
    target, root, _, _ = locate(cwd, objective, placed=placed)
    if commit and not check:
        raise PodError("commit_needs_check", "`pod deliver` merges the branch head; --commit only names a candidate to judge.",
                       fix="add --check to judge that commit, or check it out and deliver without --commit")
    if check:
        entries = log.read(target)
        if not entries:
            raise PodError("objective_unknown", f"There is no objective {target.stem}.", fix="run `pod status --all`")
        return public(evaluate(root, fold(entries), commit=commit))
    closed = False
    with log.writer(target) as writer, ExitStack() as locks:
        state = fold(writer.entries)
        # A delivery of another head can publish a new branch claim at its merge intent.
        if not state.dropped and state.objective.get("delivery") != "none" and (state.closed or state.pending_merge()):
            locks.enter_context(ending.branch_locks(root, *ending._uses(state)))
        locks.enter_context(_run_locks(state.objective.get("run")))
        _require_owner(state)
        if state.dropped:
            raise PodError("objective_closed", f"Objective {state.id} was dropped.", fix="open a new objective")
        if state.closed and state.objective.get("delivery") == "none":
            from .commands import _notify_closed, _target_head
            _notify_closed(writer, state)
            result = {"objective": state.id, "state": "closed",
                      **cleanup.tidy(writer, root, state, target_head=_target_head(root, state), again="pod deliver")}
            if not ending.closes_issue(state):
                result.update(_update_issue(writer, state, None))
            closed = True
        elif state.closed and routefile.load().close_out and (candidate := gitio.commit(root)) in {
                effect["intent"]["head"] for effect in state.merges() if state.merged(effect)}:
            # This exact candidate already merged. Only cleanup and unfinished ending steps remain.
            from .commands import _target_head
            result = _report(writer, root, candidate, None, _target_head(root, state))
            closed = True
        else:
            verdict = evaluate(root, state)
            request, candidate, info = verdict["pr"], verdict["candidate"], state.objective
            # Settle before acting: a merge that already happened is recorded, never repeated.
            retry = _settle(writer, state, request, candidate)
            state = fold(writer.entries)
            delivered = any(state.merged(effect) and effect["intent"]["head"] == candidate for effect in state.merges())
            if not delivered and not retry:
                landed = _merged_at(request, candidate, info["target"])
                if landed or _on_target(root, state, candidate, verdict["target_head"]):
                    ident = state.next_id("m", state.effects)
                    ending.append_closing(
                        writer, {"kind": "effect", "effect": "merge", "phase": "intent", "id": ident, "head": candidate,
                                 "pr": request and request["number"], "target": info["target"], "performed_by": "another party"},
                        _outcome(ident, True, "pull request merged" if landed else f"candidate is on {info['target']}",
                                 merge_commit=((request or {}).get("mergeCommit") or {}).get("oid") if landed else None))
                    delivered = True
            if delivered:
                result = _report(writer, root, candidate, request, verdict["target_head"])
                closed = result.get("state") == "closed"
            else:
                if not verdict["pass"]:
                    if any(state.merged(effect) for effect in state.merges()):
                        _update_issue(writer, state, request)        # an earlier delivery's proof is still owed to the issue
                    raise PodError("gate_closed", "The candidate cannot be delivered yet.", detail={"needs": verdict["needs"]},
                                   fix="satisfy each need, then run `pod deliver` again")
                if not _authorize(writer, state, verdict):
                    raise PodError("authorization_required", f"No authorization covers merging {candidate[:12]} into {info['target']}.",
                                   fix="ask the person, then `pod record --authorize --words 'what they said'` and deliver again")
                if "checks" in verdict:
                    writer.append({"kind": "fact", "fact": "ci", "commit": candidate, "state": verdict["checks"]["state"],
                                   "checks": verdict["checks"]["rows"]})
                ident = retry["id"] if retry else state.next_id("m", state.effects)
                if not retry:
                    writer.append({"kind": "effect", "effect": "merge", "phase": "intent", "id": ident, "head": candidate,
                                   "pr": request["number"], "target": info["target"], "method": verdict["rules"]["merge_method"]})
                _, problem = github.merge(info["repository"], request["number"], candidate, verdict["rules"]["merge_method"])
                after = github.pull_request(info["repository"], str(request["number"]))
                if not _merged_at(after, candidate, info["target"]):
                    if after and after["state"] == "OPEN":
                        ending.append_closing(writer, _outcome(ident, False, f"GitHub did not merge: {problem}"))
                        raise PodError("merge_refused", f"GitHub did not merge pull request {request['number']}: {problem}",
                                       fix="resolve what GitHub reported, then run `pod deliver` again")
                    raise PodError("merge_unknown", "The merge was requested and its outcome could not be read.",
                                   fix="run `pod deliver` again; it reads GitHub first and never merges twice")
                ending.append_closing(writer, _outcome(ident, True, "pull request merged",
                                                       merge_commit=(after.get("mergeCommit") or {}).get("oid")))
                result = {"merge_commit": (after.get("mergeCommit") or {}).get("oid"),
                          **_report(writer, root, candidate, after, verdict["target_head"])}
                closed = result.get("state") == "closed"
        if closed:
            locks.close()
            result.update(ending.finish(writer, target, root))
    if closed:
        overlays.evaluate()
    if routefile.load().close_out and (rows := ending.landed_open(root, beside=target)["objectives"]):
        result["landed_open"] = rows
    return result


def _report(writer, root: Path, candidate: str, request: dict | None, target_head: str | None) -> dict:
    """What a delivery left behind it: the issue updated, and, once the objective is closed, its workers and
    worktrees released. Neither can undo the merge; what could not be done is said and tried again next time."""
    state = fold(writer.entries)
    if state.closed:
        from .commands import _notify_closed
        _notify_closed(writer, state)
    result = {"objective": state.id, "merged": candidate}
    if not ending.closes_issue(state):  # otherwise finish owns this pass's only issue attempt
        result.update(_update_issue(writer, state, request))
    result["state"] = "closed" if state.closed else "open"
    if state.closed:
        tidied = cleanup.tidy(writer, root, state, target_head=target_head, again="pod deliver")
        result.update({**tidied, **({"next": result.get("next") or tidied["next"]} if tidied.get("next") else {})})
    return result


def _on_target(root: Path, state: State, candidate: str, head: str | None) -> bool:
    """Whether someone else delivered this exact candidate without a pull request Pod can read as merged.

    The candidate must be a commit this objective recorded work or proof for, and Git must show
    it on the target. A branch that merely sits on the target proves no delivery.
    """
    known = {fact.get(key) for fact in state.facts if fact["fact"] in ("result", "review", "authorization", "ci")
             for key in ("commit", "integrated_at", "candidate")} - {None}
    return bool(head) and candidate in known and candidate != state.objective.get("base") and gitio.is_ancestor(root, candidate, head)


def issue_owed(state: State) -> tuple[list[dict], list[dict]]:
    """The proved criteria a delivery still has to tick on the source issue, and those it has to comment."""
    to_tick, to_comment, _ = _issue_work(state)
    return to_tick, to_comment


def _issue_work(state: State):
    """An added criterion only owes an edit once a matching box has been found."""
    if state.objective["source"]["kind"] != "issue" or not any(state.merged(effect) for effect in state.merges()):
        return [], [], []
    done = _issue_updates(state)
    ticked, commented = ({ident for outcome in done for ident in outcome.get(key, [])} for key in ("ticked", "commented"))
    met = [row for row in state.criteria.values() if row["state"] == "met"]
    attempted = {ident for effect in state.effects.values() for ident in effect["intent"].get("tick", [])}
    unticked = [row for row in met if row["id"] not in ticked]
    first_end = next(ending.closures(state), None)
    added = set() if first_end is None else {
        e["id"] for e in state.entries[first_end + 1:] if e["kind"] == "criterion" and "text" in e}
    return ([row for row in unticked if "line" in row or row["id"] in attempted],
            [row for row in met if row["id"] not in commented],
            [row for row in unticked if "line" not in row and row["id"] in added])


def _issue_updates(state: State) -> list[dict]:
    return [effect["outcome"] or {"digest": effect["intent"].get("digest")} for effect in state.effects.values()
            if effect["intent"]["effect"] == "issue_update"]           # one without an answer: only the text it may have written


def _added_ticks(state, body, to_tick, added):
    """After reopening, match added criteria only to unique, still-unclaimed boxes."""
    claimed = {row.get("line") for row in state.criteria.values()}
    boxes = issue.criteria(body)
    ticks = {row["id"]: row for row in to_tick}
    for row in added:
        matches = [box["line"] for box in boxes if box["text"] == row["text"] and box["line"] not in claimed]
        if len(matches) == 1:
            claimed.add(matches[0])
            ticks[row["id"]] = {**row, "line": matches[0]}
    return list(ticks.values())


def _update_issue(writer, state: State, request: dict | None, *, closing: bool = False) -> dict:
    """Tick the proved criteria on the source issue and comment the evidence. Never untick.

    The tick and the comment are owed separately: one that failed is tried again by the next
    call, and one that happened is never repeated.
    """
    source = state.objective["source"]
    to_tick, to_comment, added = _issue_work(state)
    if not to_tick and not to_comment and not added:
        return {}
    known = [source["digest"]] + [outcome["digest"] for outcome in _issue_updates(state) if outcome.get("digest")]
    ident = state.next_id("u", state.effects)
    try:
        document = github.issue(source["repository"], source["number"])
    except ending.UNREADABLE:
        if closing:
            raise
        owed = [name for name, wanted in (("the checklist edit", to_tick or added), ("the evidence comment", to_comment)) if wanted]
        return {"issue": "issue unreadable", "issue_owed": owed, "next": "run `pod deliver` again to finish the issue update"}
    # A tick intent keeps an edit owed even when the comment succeeds first.
    if added:
        to_tick = _added_ticks(state, document["body"], to_tick, added)
        if not to_tick and not to_comment:
            return {}
    changed = bool(to_tick) and not issue.unchanged(document["body"], known)
    body = issue.tick(document["body"], [row["line"] for row in to_tick if not changed and "line" in row])
    wrote = {"digest": issue.digest(body)} if to_tick and not changed else {}      # kept first, so that Pod knows its own edit again
    writer.append({"kind": "effect", "effect": "issue_update", "phase": "intent", "id": ident, **wrote,
                   "tick": [row["id"] for row in to_tick], "comment": [row["id"] for row in to_comment]})
    outcome = {"kind": "effect", "effect": "issue_update", "phase": "outcome", "id": ident, "ticked": [], "commented": [], **wrote}
    failures = []
    if to_tick and changed:
        outcome["ticked"] = [row["id"] for row in to_tick]       # settled: a text the person changed is left as it is
        outcome["left_unedited"] = True
    elif to_tick:
        if body == document["body"] or (edit := github.edit_issue(source["repository"], source["number"], body)):
            outcome["ticked"] = [row["id"] for row in to_tick]
        else:
            failures.append(edit)
    lines = {row["id"]: f"- {row['text']}" + (f" ({row['why']})" if row.get("why") else "") for row in to_comment}
    posted = "\n".join(row["body"] for row in document.get("comments") or [])          # an earlier reply may have been lost
    outcome["commented"] = [one for one, line in lines.items() if line in posted and any(
        one in effect["intent"].get("comment", []) for effect in state.effects.values())]
    if fresh := [line for ident, line in lines.items() if ident not in outcome["commented"]]:
        where = f"pull request {request['number']}" if request else "the target branch"
        text = "\n".join([f"Delivered through {where}. Criteria proved:", ""] + fresh + (
            ["", "The issue text changed after the objective opened, so its checklist was left as it is."] if changed else []))
        sent = github.comment_issue(source["repository"], source["number"], text)
        confirmed = bool(sent)
        if closing and not sent and sent.error_class == "other":
            try:
                comments = github.issue(source["repository"], source["number"]).get("comments") or []
                confirmed = any(row["body"] == text for row in comments)
            except ending.UNREADABLE as exc:
                failures.append(github.classify(exc))
        if confirmed:
            outcome["commented"] = [row["id"] for row in to_comment]
        else:
            failures.append(sent)
    writer.append(outcome)
    if closing and failures:
        raise max(failures, key=lambda result: (bool(result.held_reason), result.error_class == "write_guard")).failure("issue_owed")
    owed = [name for name, wanted, got in (("the checklist edit", to_tick, outcome["ticked"]),
                                           ("the evidence comment", to_comment, outcome["commented"])) if wanted and not got]
    said = ("checklist left unchanged" if changed else "checklist ticked" if outcome["ticked"] else
            "checklist already ticked" if not to_tick else "checklist not ticked")
    said += ", evidence commented" if outcome["commented"] else "" if not to_comment else ", comment failed"
    return {"issue": said, **({"issue_owed": owed, "next": "run `pod deliver` again to finish the issue update"} if owed else {})}


def finish_remote(writer, target, root, state, history, only, attempt, reply):
    """Each remote retry needs fresh landing proof, even after a complete earlier decision."""
    info, said = state.objective, reply["ended"]

    def wanted(step):
        return step in only if only is not None else not ending._complete(state, history.get(step))

    do_issue = info["source"]["kind"] == "issue" and wanted("issue")
    do_branch = wanted("branch")
    if only is None:
        if not do_issue and history.get("issue", [{}])[-1].get("status") == "done":
            said["issue"] = "already closed"
        if history.get("branch", [{}])[-1].get("status") == "done":
            said["branch"] = f"{info.get('branch')} is not on GitHub"
    work = info.get("workspace_kind") != "folder" and ending.recorded(state)
    if do_issue or do_branch or (work and wanted("target")):
        commit = None
        if work:
            with attempt("target"):
                commit = ending.landed(root, state)
            if "failed" in said:
                said["unfinished"] = f"The target branch {info['target']} could not be read."
                return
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
            except ending.UNREADABLE:
                said["ignored"] = "Ignored files could not be listed."


def _using(target: Path, uses) -> list[str]:
    """The other objectives a test holds for. An unreadable log counts as using everything."""
    found = []
    for path in log.every():
        try:
            state = fold(log.read(path)) if path != target else State()
            used = bool(state.entries) and uses(state)
        except ending.UNREADABLE:
            used = True
        found += [f"{path.parent.name}/{path.stem}"] if used else []
    return found


def _close_issue(writer, target: Path, reply: dict, outcome: dict) -> str:
    """Tick, comment and close the source issue of landed work, or the reasons it stays open."""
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
    users = _using(target, lambda other: not other.closed and ending._names(other.objective, source))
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
    if closed or closed.error_class in ("write_guard", "refused"):  # any other failure may have lost a successful reply
        writer.append({**both, "phase": "outcome", "closed": bool(closed)})
    if not closed:
        raise closed.failure("issue_not_closed")
    return "closed"


def _branch(root: Path, target: Path, info: dict, commit: str, said: dict, outcome: dict) -> str:
    """Set local tracking before any remote read, only when nobody else needs this branch."""
    name, into, slug = info.get("branch"), info["target"], info.get("repository")

    def uses(state):
        other = state.objective
        return info["worktree"] in ending._held_folders(state) or (
            not state.closed and slug and ending._same_repo(other, slug) and name in (other.get("branch"), other.get("target")))

    outcome["status"] = "skipped"
    users = _using(target, uses)
    if not name or not slug or users:
        return f"{name} stays: " + (f"{', '.join(users)} still uses it or its folder" if users else "not a branch on GitHub")
    if name != into and gitio.branch_tip(root, name):
        base = f"refs/remotes/origin/{into}"
        gitio.git(root, "config", f"branch.{name}.base", base)
        up = gitio.git(root, "for-each-ref", "--format=%(upstream)", f"refs/heads/{name}").stdout.decode()
        if not up.endswith("\n"):  # a branch without an upstream still gives one empty line
            raise PodError("git_unavailable", "Git returned no upstream information.")
        if up.strip() == base:
            try:
                gitio.git(root, "branch", "--unset-upstream", name)
            except ending.UNREADABLE:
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
    with ending.branch_locks(root, info["worktree"]):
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
        except ending.UNREADABLE:
            raise failure.failure("branch_not_deleted") from None
        if there and (there != commit or failure.held_reason):
            said["branch"] = f"{name} stays: GitHub refused to delete it"
        if there == commit:
            raise failure.failure("branch_not_deleted")
        if there:
            return said["branch"]
    outcome["status"] = "done"
    return f"{name} deleted on GitHub"
