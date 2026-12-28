"""The delivery gate. It is deterministic, makes no model call and performs at most one merge.

Five conditions, each read at the moment of use: the exact candidate, the required checks on
that head, review coverage and findings, the criteria, and an authorization. `evaluate` only
reads. `deliver` records its intent before it acts and reads the outcome back from GitHub, so
a repeated call after a lost response settles what happened instead of doing it again.
"""

from pathlib import Path
import shlex
import time

from . import cleanup, ending, github, gitio, issue, log, overlays, project, proof, routefile, verifier
from .errors import PodError
from .state import State, fold


SETTLE_READS, SETTLE_SECONDS = 5, 2


def _request_need(request: dict, target: str, candidate: str, *, refreshed: bool = False) -> str | None:
    number, head = request["number"], request["headRefOid"]
    if request["baseRefName"] != target:
        return f"pull request {number} targets {request['baseRefName']}, the objective targets {target}"
    if request["state"] == "MERGED" and head != candidate:
        return (f"a new pull request: {number} already merged at {head[:12]}, "
                f"the candidate is {candidate[:12]} (then `pod record --pr N`)")
    if request["state"] == "CLOSED" or (refreshed and request["state"] != "OPEN"):
        return f"pull request {number} is {request['state'].lower()}"
    if head != candidate:
        return f"push: pull request {number} is at {head[:12]}, the candidate is {candidate[:12]}"
    if request.get("isDraft"):
        return f"pull request {number} is a draft; mark it ready"
    return None


def evaluate(root: Path, state: State, *, commit: str | None = None, remote: bool = True, run_risk: bool = True,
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
        elif need := _request_need(request, target, candidate):
            needs.append(need)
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
        number = request["number"]
        sets_status = rules.get("gate_status") == target
        verdict["checks"] = found = github.checks(slug, number, rules["required_checks"],
                                                  ignore=github.GATE_STATUS if sets_status else None)
        refresh_need = None
        for _ in range(SETTLE_READS):       # GitHub computes this shortly after a push; one more read is cheaper than a turn
            if found["state"] != "none" or request.get("mergeStateStatus") != "UNKNOWN":
                break
            time.sleep(SETTLE_SECONDS)
            refreshed = github.pull_request(slug, str(number))
            if not refreshed or refreshed.get("number") != number:
                refresh_need = f"GitHub to confirm pull request {number} after the push"
                break
            request = verdict["pr"] = refreshed
            if refresh_need := _request_need(request, target, candidate, refreshed=True):
                break
        if refresh_need:
            needs.append(refresh_need)
        elif found["state"] == "none" and request.get("mergeStateStatus") == "BLOCKED" and sets_status:
            try:
                missing = github.required_contexts(slug, target) - {github.GATE_STATUS}
            except PodError as exc:
                needs.append(f"GitHub reports the pull request BLOCKED. {exc}")
            else:
                if missing:
                    needs.append("GitHub reports the pull request BLOCKED. Missing required checks: "
                                 + ", ".join(sorted(missing)))
        elif found["state"] == "none" and request.get("mergeStateStatus") in ("BLOCKED", "UNKNOWN", None):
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
    elif merge_base and (rules["review"] or rules["review_risk"] or rules.get("problem")):
        deep_required = bool(rules.get("problem"))
        options = {"final_tree": rules["final_tree_review"], "trees": trees}
        deep_cover = None
        if deep_required or rules["review_risk"]:
            deep_cover = proof.coverage(root, state, candidate, merge_base, deep=True, **options)
            if deep_cover["uncovered"] and not deep_required:
                if remote and run_risk:
                    depth, note = project.review_depth(root, rules, candidate, merge_base)
                    deep_required = depth == "review-deep"
                    if note:
                        verdict["notes"].append(note)
                else:
                    verdict["notes"].append("Delivery runs review_risk to decide whether deep review is required.")
        uncovered = []
        if deep_required:
            uncovered = deep_cover["uncovered"]
        elif rules["review"] and (deep_cover is None or deep_cover["uncovered"]):
            uncovered = proof.coverage(root, state, candidate, merge_base, **options)["uncovered"]
        verdict["uncovered"] = uncovered
        if uncovered and deep_required:
            from .commands import SPLIT_ABOVE, first_review
            next_cmd = (f'pod dispatch --profile review-deep --objective {shlex.quote(state.id)} '
                        f'--commit {candidate} --title "deep review" '
                        f'--spec "Review the changed paths." --paths {shlex.quote(",".join(uncovered))}')
            if len(deep_cover["changed"]) > SPLIT_ABOVE and first_review(state):
                next_cmd += ' --reason "<why these files belong together>"'
            verdict["deep_next"] = next_cmd
            needs.append(f"a deep independent passing review of {len(uncovered)} changed paths: "
                         f"{', '.join(uncovered)} (next: `{next_cmd}`)")
        elif uncovered:
            shown = ", ".join(uncovered[:8]) + (f" and {len(uncovered) - 8} more" if len(uncovered) > 8 else "")
            needs.append(f"an independent passing review of {len(uncovered)} changed paths: {shown}")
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


def _read_merge(repository: str, number: int | None) -> dict:
    """A lost reply leaves both merge and status alone until GitHub answers."""
    try:
        request = github.pull_request(repository, str(number)) if number else None
    except PodError:
        request = None
    if (not isinstance(request, dict) or request.get("number") != number or not request.get("headRefOid")
            or not request.get("baseRefName") or request.get("state") not in ("OPEN", "CLOSED", "MERGED")):
        raise PodError("merge_unknown", "The merge was requested and its outcome could not be read.",
                       fix="run `pod deliver` again when GitHub answers; it never merges twice")
    return request


def _settle(writer, state: State) -> None:
    """Settle an interrupted attempt before judging a possibly different candidate or target rule."""
    for effect in state.merges():
        pending = effect["intent"]
        if effect["outcome"] or (state.dropped and not pending.get("gate_status")):
            continue
        asked = _read_merge(state.objective["repository"], pending.get("pr"))
        if _merged_at(asked, pending["head"], pending.get("target", state.objective["target"])):
            writer.append(_outcome(pending["id"], True, "pull request merged",
                                   merge_commit=(asked.get("mergeCommit") or {}).get("oid")))
        else:
            writer.append(_outcome(pending["id"], False, f"not merged: pull request {asked['number']} is {asked['state']} at "
                                                         f"{asked['headRefOid'][:12]}"))


def _owed_withdrawals(state: State) -> list[dict]:
    """A separate withdrawal intent takes over the original merge's obligation, even across a crash."""
    owed = []
    for effect in state.effects.values():
        intent, outcome = effect["intent"], effect["outcome"]
        if intent["effect"] == "gate_status" and (outcome or {}).get("withdrawn") is not True:
            owed.append(intent)
        elif (intent["effect"] == "merge" and intent.get("gate_status") is True and not state.merged(effect)
              and (outcome or {}).get("status_withdrawn") is not True):
            ident = f"withdraw-{intent['id']}"
            if ident not in state.effects:
                owed.append({"kind": "effect", "effect": "gate_status", "phase": "intent", "id": ident,
                             "merge": intent["id"], "head": intent["head"]})
    return owed


def _withdraw(repository: str, head: str, *, just_set: bool = False) -> str | None:
    """Return a problem unless GitHub confirms there is no longer a success on this head."""
    try:
        if not just_set and github.commit_status(repository, head) != "success":
            return None
        description = "Pod gate merge did not happen" if just_set else "Pod gate status withdrawn"
        ok, problem = github.set_status(repository, head, "failure", description=description)
        if ok:
            return None
    except PodError as exc:
        problem = str(exc)
    return f"Pod gate withdrawal failed on {head[:12]}: {problem or 'GitHub refused the status'}"


def _withdraw_owed(writer, state: State, notes: list[str], *, only: str | None = None) -> set[str]:
    """After merge readback, clear each obligation only on a confirmed withdrawal or non-success."""
    attempted = set()
    for intent in _owed_withdrawals(state):
        head = intent["head"]
        if only is not None and head != only:
            continue
        attempted.add(head)
        if intent["id"] not in state.effects:
            writer.append(intent)
        if problem := _withdraw(state.objective["repository"], head):
            notes.append(problem)
        else:
            writer.append({"kind": "effect", "effect": "gate_status", "id": intent["id"],
                           "head": head, "phase": "outcome", "withdrawn": True})
    return attempted


def settle_dropped(writer, state: State) -> dict | None:
    """A drop can owe a status read or withdrawal, never another merge."""
    if not _owed_withdrawals(state):
        return None
    notes = []
    try:
        _settle(writer, state)
    except PodError as exc:
        if exc.code != "merge_unknown":
            raise
        notes.append(str(exc))
    else:
        _withdraw_owed(writer, fold(writer.entries), notes)
    result = {"objective": state.id, "state": "dropped"}
    if notes:
        result["notes"] = [*notes, f'Retry `pod drop --objective {state.id} --why "…"` to settle the Pod gate status.']
    return result


def _publish(writer, repository: str, intent: dict) -> None:
    """Even a nonzero exit can follow an accepted POST. Leave the status owed until read back."""
    head = intent["head"]
    try:
        ok, problem = github.set_status(repository, head, "success", description=f"Pod gate passed for {intent['target']}")
        if ok:
            return
    except PodError as exc:
        problem = str(exc)
    writer.append(_outcome(intent["id"], False, f"status unconfirmed: {problem}"))
    raise PodError("gate_status_failed", f"GitHub did not confirm Pod gate on {head[:12]}: {problem}",
                   fix="check `gh auth status` and status permissions, then run `pod deliver` again")


def _merge(writer, state: State, verdict: dict, sets_status: bool) -> dict:
    info, candidate, number = state.objective, verdict["candidate"], verdict["pr"]["number"]
    repo, method = info["repository"], verdict["rules"]["merge_method"]
    if "checks" in verdict:
        writer.append({"kind": "fact", "fact": "ci", "commit": candidate, "state": verdict["checks"]["state"],
                       "checks": verdict["checks"]["rows"]})
    ident = state.next_id("m", state.effects)
    intent = {"kind": "effect", "effect": "merge", "phase": "intent", "id": ident, "head": candidate,
              "pr": number, "target": info["target"], "method": method, **({"gate_status": True} if sets_status else {})}
    writer.append(intent)
    if sets_status:
        _publish(writer, repo, intent)
    try:
        _, problem = github.merge(repo, number, candidate, method)
    except PodError as exc:
        problem = str(exc)
    after = _read_merge(repo, number)
    if _merged_at(after, candidate, info["target"]):
        writer.append(_outcome(ident, True, "pull request merged", merge_commit=(after.get("mergeCommit") or {}).get("oid")))
        return after
    note = _withdraw(repo, candidate, just_set=True) if sets_status else None
    fields = {"status_withdrawn": not note} if sets_status else {}
    if note:
        fields["withdrawal_error"] = note
    if after["state"] == "MERGED":
        reason = (f"pull request merged into {after['baseRefName']} at {after['headRefOid'][:12]}; "
                  f"nothing was merged into {info['target']}")
    else:
        reason = problem or f"pull request is {after['state']}"
    writer.append(_outcome(ident, False, f"GitHub did not merge: {reason}", **fields))
    raise PodError("merge_refused", f"GitHub did not merge pull request {number}: {reason}" + (f". {note}" if note else ""),
                   fix="resolve what GitHub reported, then run `pod deliver` again")


def deliver(cwd: Path, objective: str | None, *, check: bool = False, commit: str | None = None) -> dict:
    from .commands import _require_owner, _write_objective, locate, place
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
        state = fold(entries)
        if state.dropped:
            if _owed_withdrawals(state):
                raise PodError("gate_status_pending", f"Objective {state.id} was dropped with a status to settle.",
                               fix=f"run `pod deliver --objective {state.id}` without --check to settle it")
            raise PodError("objective_closed", f"Objective {state.id} was dropped.", fix="open a new objective")
        return public(evaluate(root, state, commit=commit))
    closed = False
    with _write_objective(target) as (writer, state):
        _require_owner(state)
        if state.dropped:
            if result := settle_dropped(writer, state):
                return result
            raise PodError("objective_closed", f"Objective {state.id} was dropped.", fix="open a new objective")
        if state.closed and state.objective.get("delivery") == "none":      # nothing to merge: only finish cleaning up
            from .commands import _end_cleanup, _notify_closed
            _notify_closed(writer, state)
            result = {"objective": state.id, "state": "closed",
                      **_end_cleanup(writer, target, root, state, again=f"pod deliver --objective {state.id}")}
            closed = True
        else:
            _settle(writer, state)
            state = fold(writer.entries)
            notes = []
            attempted = _withdraw_owed(writer, state, notes)
            try:
                result = _deliver(writer, state, target, root, attempted, notes)
            except PodError as exc:
                if notes:
                    raise PodError(exc.code, " ".join([str(exc), *notes]), detail=exc.detail,
                                   fix=exc.fix or "resolve the reported problem, then retry `pod deliver`") from exc
                raise
            if notes:
                result.setdefault("notes", []).extend(notes)
            closed = result.get("state") == "closed"
    if closed:
        overlays.evaluate()
    if routefile.load().close_out and (rows := ending.landed_open(root, beside=target)["objectives"]):
        result["landed_open"] = rows
    return result


def _deliver(writer, state: State, target: Path, root: Path, attempted: set[str], notes: list[str]) -> dict:
    verdict = evaluate(root, state)
    request, candidate, info = verdict["pr"], verdict["candidate"], state.objective
    delivered = any(state.merged(effect) and effect["intent"]["head"] == candidate for effect in state.merges())
    if not delivered:
        landed = _merged_at(request, candidate, info["target"])
        if landed or _on_target(root, state, candidate, verdict["target_head"]):
            ident = state.next_id("m", state.effects)
            writer.append({"kind": "effect", "effect": "merge", "phase": "intent", "id": ident, "head": candidate,
                           "pr": request and request["number"], "target": info["target"], "performed_by": "another party"},
                          _outcome(ident, True, "pull request merged" if landed else f"candidate is on {info['target']}",
                                   merge_commit=((request or {}).get("mergeCommit") or {}).get("oid") if landed else None))
            delivered = True
    if delivered:
        return _report(writer, target, root, candidate, request, verdict["target_head"])

    sets_status = verdict["rules"].get("gate_status") == info["target"]
    if not verdict["pass"] or not _authorize(writer, state, verdict):
        # A success can reappear after an earlier confirmed withdrawal. Recheck only our own heads.
        if sets_status and candidate not in attempted and any(
                effect["intent"].get("gate_status") and effect["intent"]["head"] == candidate
                for effect in state.merges()):
            writer.append({"kind": "effect", "effect": "gate_status", "phase": "intent",
                           "id": state.next_id("withdraw-", state.effects), "head": candidate})
            _withdraw_owed(writer, fold(writer.entries), notes, only=candidate)
        if not verdict["pass"]:
            if any(state.merged(effect) for effect in state.merges()):
                _update_issue(writer, state, request)        # an earlier delivery's proof is still owed to the issue
            deep_next = verdict.get("deep_next")
            if deep_next:
                fix = (f"run `{deep_next}`, accept it, then run `pod deliver` again"
                       if len(verdict["needs"]) == 1
                       else f"run `{deep_next}` and satisfy each remaining need, then run `pod deliver` again")
            else:
                fix = "satisfy each need, then run `pod deliver` again"
            raise PodError("gate_closed", "The candidate cannot be delivered yet.", detail={"needs": verdict["needs"]}, fix=fix)
        raise PodError("authorization_required", f"No authorization covers merging {candidate[:12]} into {info['target']}.",
                       fix="ask the person, then `pod record --authorize --words 'what they said'` and deliver again")
    if sets_status and notes:
        raise PodError("gate_status_failed", "A previous Pod gate status remains unconfirmed.",
                       fix="restore status access and run `pod deliver` again")
    after = _merge(writer, state, verdict, sets_status)
    return {"merge_commit": (after.get("mergeCommit") or {}).get("oid"),
            **_report(writer, target, root, candidate, after, verdict["target_head"])}


def _report(writer, target: Path, root: Path, candidate: str, request: dict | None, target_head: str | None) -> dict:
    """What a delivery left behind it: the issue updated, and, once the objective is closed, its workers and
    worktrees released. Neither can undo the merge; what could not be done is said and tried again next time."""
    state = fold(writer.entries)
    if state.closed:
        from .commands import _notify_closed
        _notify_closed(writer, state)
    try:
        updated = _update_issue(writer, state, request)
    except PodError as exc:
        to_tick, to_comment = issue_owed(fold(writer.entries))
        owed = [name for name, wanted in (("the checklist edit", to_tick), ("the evidence comment", to_comment)) if wanted]
        updated = {"issue": f"could not be read ({exc.code})" if exc.code == "issue_unreadable" else f"not updated ({exc.code})",
                   "issue_owed": owed, "next": f"run `pod deliver --objective {state.id}` again to finish the issue update"} if owed else {}
    result = {"objective": state.id, "merged": candidate, **updated}
    state = fold(writer.entries)
    result["state"] = "closed" if state.closed else "open"
    if state.closed:
        tidied = cleanup.tidy(writer, root, state, target_head=target_head, again=f"pod deliver --objective {state.id}")
        result.update({**tidied, **({"next": result.get("next") or tidied["next"]} if tidied.get("next") else {})})
        finished = ending.finish(writer, target, root)
        if result.get("issue_owed") and not any(issue_owed(fold(writer.entries))):
            result.pop("issue", None)
            result.pop("issue_owed", None)
            if tidied.get("next"):
                result["next"] = tidied["next"]
            else:
                result.pop("next", None)
        result.update({**finished, **({"next": result.get("next") or finished["next"]} if finished.get("next") else {})})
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
    if state.objective["source"]["kind"] != "issue" or not any(state.merged(effect) for effect in state.merges()):
        return [], []
    done = _issue_updates(state)
    ticked, commented = ({ident for outcome in done for ident in outcome.get(key, [])} for key in ("ticked", "commented"))
    met = [row for row in state.criteria.values() if row["state"] == "met"]
    return [row for row in met if "line" in row and row["id"] not in ticked], [row for row in met if row["id"] not in commented]


def _issue_updates(state: State) -> list[dict]:
    return [effect["outcome"] or {"digest": effect["intent"].get("digest")} for effect in state.effects.values()
            if effect["intent"]["effect"] == "issue_update"]           # one without an answer: only the text it may have written


def _update_issue(writer, state: State, request: dict | None) -> dict:
    """Tick the proved criteria on the source issue and comment the evidence. Never untick.

    The tick and the comment are owed separately: one that failed is tried again by the next
    call, and one that happened is never repeated.
    """
    source = state.objective["source"]
    to_tick, to_comment = issue_owed(state)
    if not to_tick and not to_comment:
        return {}
    known = [source["digest"]] + [outcome["digest"] for outcome in _issue_updates(state) if outcome.get("digest")]
    ident = state.next_id("u", state.effects)
    document = github.issue(source["repository"], source["number"])
    changed = bool(to_tick) and not issue.unchanged(document["body"], known)
    body = issue.tick(document["body"], [row["line"] for row in to_tick if not changed])
    wrote = {"digest": issue.digest(body)} if to_tick and not changed else {}      # kept first, so that Pod knows its own edit again
    writer.append({"kind": "effect", "effect": "issue_update", "phase": "intent", "id": ident, **wrote,
                   "tick": [row["id"] for row in to_tick], "comment": [row["id"] for row in to_comment]})
    outcome = {"kind": "effect", "effect": "issue_update", "phase": "outcome", "id": ident, "ticked": [], "commented": [], **wrote}
    if to_tick and changed:
        outcome["ticked"] = [row["id"] for row in to_tick]       # settled: a text the person changed is left as it is
        outcome["left_unedited"] = True
    elif to_tick:
        if body == document["body"] or github.edit_issue(source["repository"], source["number"], body):
            outcome["ticked"] = [row["id"] for row in to_tick]
    lines = {row["id"]: f"- {row['text']}" + (f" ({row['why']})" if row.get("why") else "") for row in to_comment}
    posted = "\n".join(row["body"] for row in document.get("comments") or [])          # an earlier reply may have been lost
    outcome["commented"] = [one for one, line in lines.items() if line in posted and any(
        one in effect["intent"].get("comment", []) for effect in state.effects.values())]
    if fresh := [line for ident, line in lines.items() if ident not in outcome["commented"]]:
        where = f"pull request {request['number']}" if request else "the target branch"
        text = "\n".join([f"Delivered through {where}. Criteria proved:", ""] + fresh + (
            ["", "The issue text changed after the objective opened, so its checklist was left as it is."] if changed else []))
        if github.comment_issue(source["repository"], source["number"], text):
            outcome["commented"] = [row["id"] for row in to_comment]
    writer.append(outcome)
    owed = [name for name, wanted, got in (("the checklist edit", to_tick, outcome["ticked"]),
                                           ("the evidence comment", to_comment, outcome["commented"])) if wanted and not got]
    said = ("checklist left unchanged" if changed else "checklist ticked" if outcome["ticked"] else
            "checklist already ticked" if not to_tick else "checklist not ticked")
    said += ", evidence commented" if outcome["commented"] else "" if not to_comment else ", comment failed"
    return {"issue": said, **({"issue_owed": owed, "next": f"run `pod deliver --objective {state.id}` again to finish the issue update"} if owed else {})}
