"""What recorded facts prove about a candidate. Derived from Git every time; nothing is declared.

A check fact applies to a candidate with the same tree. A review fact applies to a path while
the candidate's blob at that path equals the reviewed blob, unless one of the review's context
paths changed. A candidate is reviewed when every path it changes against its merge base is
covered by an applicable completed review, by a reviewer who changed nothing, that raised no
required finding on that path.
"""

from pathlib import Path
import posixpath
import re

from . import gitio, log
from .errors import PodError
from .state import State, fold


_NUMBER = r"[1-9][0-9]*"
_SPAN = rf"{_NUMBER}(?:[-–]{_NUMBER})?"
_BETWEEN = r"\s*,\s*|\s+"
LINES = rf"\s*{_SPAN}(?:(?:{_BETWEEN}){_SPAN})*\s*"   # 12, 12-18, 12,40 or 12-18, 40, even over several lines
LINE_COLUMN = rf"{_NUMBER}:{_NUMBER}"
_EXTENSION = r"[^/]\.[A-Za-z]\w*$"
_ANCHOR = r"#L\d[\dLC-]*$|\.[A-Za-z]\w*#(?!.*\.[A-Za-z]\w*$)"   # a.py#L3 or a.md#usage, and not C#.md


def checks(state: State, tree: str) -> list[dict]:
    return [fact for fact in state.of("check") if fact.get("tree") == tree]


def finding_paths(cwd: Path, review: dict, *, trees: dict | None = None) -> dict:
    """The file each finding's location names in the tree its review read, or None when it names no single file.

    A plain path that is no file there, such as one the change deleted or one it should add, stands for
    itself (`_resolve`). Recorded evidence stays as written.
    `trees` is the caller's cache of tree listings for one computation."""
    given = [row["path"] for row in review.get("findings", []) if row.get("path")]
    return _resolve(cwd, review["commit"], review["paths"], given, trees)


def tidied(cwd: Path, commit: str, given: str, trees: dict) -> str:
    """The location with its list of lines on one line, `P:12, 40`, when P is a file at the commit; otherwise as given."""
    match = re.fullmatch(rf"(.*):({LINES})", given, re.DOTALL)
    if not match or _resolve(cwd, commit, [], [given], trees)[given] != match[1]:
        return given
    lines = re.sub(_BETWEEN, lambda found: found[0] if found[0] in (",", ", ") else ", ", match[2].strip())
    return f"{match[1]}:{lines}"


def _resolve(cwd: Path, commit: str, reviewed: list[str], given: list[str], trees: dict | None) -> dict:
    """The file each written location names in one commit's tree, or None when it names no single file.

    A name that is no file there still stands for itself when it is one of the reviewed paths or reads as
    a plain file path (`_plain`)."""
    trees = {} if trees is None else trees
    options = {}
    for name in given:
        options[name] = {name}
        for suffix in (LINES, LINE_COLUMN):
            if match := re.fullmatch(rf"(.*):{suffix}", name, re.DOTALL):
                options[name].add(match[1])
    try:
        blobs = gitio.blobs(cwd, commit, list({p for names in options.values() for p in names}), trees=trees)
    except PodError:
        return dict.fromkeys(options)  # an unavailable original tree proves no path identity
    result = {}
    for name, names in options.items():
        matches = [p for p in names if blobs[p] is not None]
        if blobs[name] is not None or (len(names) == 1 and (name in reviewed or _plain(name, trees[commit]))):
            result[name] = name
        else:
            result[name] = matches[0] if len(matches) == 1 else None
    return result


def _plain(name: str, files: dict) -> bool:
    """Whether a name that is no file in this tree reads as the path of a file to add, and not as a file with
    something around or after it, a pattern or a directory. Folders may hold brackets, as in `app/(auth)/page.tsx`."""
    if re.search(r"""[\s*?|`"<>]|^'""", name) or re.search(rf"[:,;]|[)\]]$|{_ANCHOR}", name.rsplit("/", 1)[-1]):
        return False
    if posixpath.normpath(name) != name or name.split("/")[0] in ("", ".", ".."):
        return False
    if re.sub(r"^(?:[^:]*:|[(\[])", "", name) in files:         # HEAD:src/a.py or (src/a.py
        return False
    return not any(path.startswith(f"{name}/") or (name.startswith(path) and _trails(path, name[len(path):])) for path in files)


def _trails(path: str, rest: str) -> bool:
    """Whether the text after a tracked file's name says something about that file, as in `src/a.py#A.pay`, `src/a.py-12`,
    `src/a.py/pay` or `src/a.py.`, and is not the rest of a longer name, as in `units/app@.service` or `src/a.pyi`."""
    if rest == "." or rest[0] in ",;:":
        return True
    if re.match(r"[\w.~+]|-(?!\d{1,6}(?:[-–]\d{1,6})?$)", rest) or not re.search(_EXTENSION, path):
        return False
    return bool(re.match(r"[#@][^.]", rest)) or not re.search(_EXTENSION, rest)


def _clean(review: dict, name: str, locations: dict) -> bool:
    """Whether a review examined this path and left nothing on it that must be fixed.

    The review was completed by a worker that changed nothing, raised no required finding on the
    path and none that names no file, and either passed or explained its failure with required
    findings elsewhere. So a full review that fails over two files still covers the others, and
    only the corrected files need another look.
    """
    if not review.get("completed", True) or review.get("wrote") or review.get("same_session"):
        return False
    required = [finding for finding in review.get("findings", []) if finding.get("required")]
    if any(not finding.get("path") or locations[review["n"]][finding["path"]] in (None, name) for finding in required):
        return False
    return review["verdict"] == "pass" or bool(required)


def _lowered_on(review: dict, names: list[str], locations: dict) -> bool:
    """Whether Pod changed one of this review's required findings on these paths to advisory.

    The reviewer still saw a problem there, so the review does not speak for an earlier finding on the path.
    A location that is none of the reviewed files, such as a directory, may mean any of them."""
    for finding in review.get("findings", []):
        if finding.get("lowered"):
            at = locations[review["n"]][finding["path"]] if finding.get("path") else None
            if at in names or at not in review["paths"]:
                return True
    return False


def findings(cwd: Path, state: State, candidate: str, *, trees: dict | None = None, only: str | None = None) -> list[dict]:
    """Every finding, or `only` the one with this id, with whether it is open for this candidate.

    A finding is closed by a later completed review, from a worker that changed nothing, that
    raised nothing required on the finding's path, of content that differs from what the finding
    was raised on and that the candidate still holds. A finding that names no file is on every path of
    its review. A second opinion on the same content does not overrule a finding, a carried review never closes one, and bringing the offending content back reopens it. Neither does a review whose
    own required finding on that path was changed to advisory. Otherwise only a waiver closes it.

    A correction review may mark the finding. Still open keeps it open for that review, and raises the finding
    on the content that review read as well, and whatever closes the finding must differ from every content
    it was raised on: once a review said still open, a change to some other file is no correction, even when
    the finding's own file is gone. Fixed closes it through the files the mark names, wherever they are.
    When they did not bear it out on the commit the review read (`_unfixed`), the review counts as if it had
    no mark; when they did and no longer do, the review closes nothing.

    A required finding still open by all that is closed when its fix was delivered and the file is no longer this
    job's to answer for (`_delivered`); its row then names that review and commit under `delivered`.
    """
    reviews = state.of("review")
    trees = {} if trees is None else trees   # each commit's tree is listed once per command's cache
    locations = {review["n"]: finding_paths(cwd, review, trees=trees) for review in reviews}
    waived = {fact["finding"]: fact for fact in state.of("waiver")}
    rows = []
    for review in reviews:
        later = [other for other in reviews if other["n"] > review["n"] and not other.get("carried")]
        for finding in review.get("findings", []):
            if only is not None and finding["id"] != only:
                continue
            closed, unfixed, delivered = None, None, None
            if finding["id"] in waived:
                closed = f"waived in entry {waived[finding['id']]['n']}"
            else:
                closed, _, _, unfixed = _closing(cwd, review, finding, later, candidate, locations, trees)
                if closed is None and later and finding.get("required"):
                    closed, delivered = _delivered(cwd, state, review, finding, later, candidate, locations, trees)
            rows.append({**finding, "review": review["n"], "open": closed is None, "closed": closed,
                         **({"delivered": delivered} if delivered else {}),
                         **({"unfixed": unfixed} if unfixed and closed is None else {})})
    return rows


def _still_open(finding: dict, later: list[dict]) -> dict:
    """The commit of each later review that marked the finding still open, by that review's entry number."""
    return {other["n"]: other["commit"] for other in later for row in other.get("marks") or []
            if row["finding"] == finding["id"] and not row["fixed"]}


def _closing(cwd: Path, review: dict, finding: dict, later: list[dict], candidate: str, locations: dict,
             trees: dict) -> tuple[str | None, dict | None, list[str], str | None]:
    """What closes a finding on content this candidate holds: the words for it, the review and the files that did.

    When nothing does, all are empty but the last, which says why a fixed mark does not count."""
    at = locations[review["n"]][finding["path"]] if finding.get("path") else None
    wanted = review["paths"] if at is None else [at]
    marks = {other["n"]: row for other in later for row in other.get("marks") or [] if row["finding"] == finding["id"]}
    still = _still_open(finding, later)
    raised = [review["commit"], *still.values()]
    unfixed = None
    for other in later:
        mark = marks.get(other["n"])
        if mark and not mark["fixed"]:
            continue
        if mark:
            unfixed = _unfixed(cwd, raised, other, mark["files"], candidate, locations, trees)
            if unfixed is None:
                files = list(_resolve(cwd, other["commit"], other["paths"], mark["files"], trees).values())
                return f"fixed in entry {other['n']}", other, files, None
            known = [review["commit"], *(commit for n, commit in still.items() if n < other["n"])]
            if _unfixed(cwd, known, other, mark["files"], other["commit"], locations, trees) is None:
                continue             # it held on what the review read: the fix it named is gone since
        if (set(wanted) <= set(other["paths"]) and all(_clean(other, name, locations) for name in wanted)
                and not _lowered_on(other, wanted, locations)
                and _corrected(cwd, raised[0], other, wanted, candidate, trees)
                and all(_corrected(cwd, commit, other["commit"], wanted, candidate, trees) for commit in raised[1:])):
            return f"passed in entry {other['n']}", other, wanted, None
    return None, None, [], unfixed


def _delivered(cwd: Path, state: State, review: dict, finding: dict, later: list[dict], candidate: str, locations: dict,
               trees: dict) -> tuple[str | None, dict | None]:
    """The closing a finding had when its fix reached the target, while it still speaks for this candidate.

    Other jobs change a delivered file later, under their own reviews. The closing holds when the finding was
    closed on a commit a later counting review read, Git shows that commit in the merge base of the candidate
    and the target, the candidate changes none of the files that closed it against that merge base, and none
    of them has the faulty content again. The newest such commit decides. It must have the commit the finding was
    raised on in its history: one older than the fault or beside it never held the fault, so it fixed nothing.
    Whatever Git cannot answer, a still-open mark recorded after that review, and a commit reviewed and
    delivered after it that has the faulty content again leave the finding open."""
    still = _still_open(finding, later)
    raised = [review["commit"], *still.values()]
    try:
        base = _merge_base(cwd, state, candidate, trees)
        if not base:
            return None, None
        tried = set()
        for other in reversed(later):
            fixed = other["commit"]
            if fixed in tried or not other.get("completed", True) or other.get("wrote") or other.get("same_session"):
                continue
            tried.add(fixed)
            closed, closer, files, _ = _closing(cwd, review, finding, later, fixed, locations, trees)
            if closed is None or not _within(cwd, fixed, base, trees):      # Git's history is the slow question, so it comes last
                continue
            if not all(_within(cwd, commit, fixed, trees) for commit in raised):
                continue                 # older than the fault or beside it, so it shows no fix
            if any(n > other["n"] for n in still):
                return None, None
            before = gitio.blobs(cwd, review["commit"], closer["paths"], trees=trees)
            passed = gitio.blobs(cwd, closer["commit"], closer["paths"], trees=trees)
            if all(passed[name] == before[name] for name in files):      # a file that stayed absent: the others closed it
                files = [*files, *(name for name in closer["paths"] if passed[name] != before[name])]
            now, target, then = (gitio.blobs(cwd, commit, files, trees=trees) for commit in (candidate, base, fixed))
            if now != target:
                return None, None
            wrong = [gitio.blobs(cwd, commit, files, trees=trees) for commit in raised]
            if any(_returned(faulty[name], then[name], now[name]) for faulty in wrong for name in files):
                return None, None
            for later_read in {row["commit"] for row in later} - {fixed, *raised}:     # the job itself may have undone the fix
                seen = gitio.blobs(cwd, later_read, files, trees=trees)
                if (any(_returned(faulty[name], then[name], seen[name]) for faulty in wrong for name in files)
                        and _within(cwd, later_read, base, trees) and not _within(cwd, later_read, fixed, trees)):
                    return None, None
            return closed, {"review": closer.get("reviewer"), "commit": fixed}
    except PodError:
        pass
    return None, None


def _returned(faulty: str | None, fixed: str | None, now: str | None) -> bool:
    """Whether what a fix changed in a file, its content or its mode, is again as it was when the finding was raised."""
    if faulty is None or fixed is None or now is None:
        content = [value and value.split()[1] for value in (faulty, fixed, now)]
        return content[0] != content[1] and content[0] == content[2]
    return any(was != then and was == value for was, then, value in zip(faulty.split(), fixed.split(), now.split()))


def _merge_base(cwd: Path, state: State, candidate: str, trees: dict) -> str | None:
    """The candidate's merge base with the target as last fetched. Kept in the command's cache beside the listings."""
    key = ("merge base", state.objective.get("target"), candidate)
    if key not in trees:
        head = gitio.known(cwd, f"origin/{key[1]}") if key[1] else None
        trees[key] = gitio.merge_base(cwd, candidate, head) if head else None
    return trees[key]


def _within(cwd: Path, older: str, newer: str, trees: dict) -> bool:
    """Whether a commit is the other or in its history, asked of Git once per command. No clear answer is an error."""
    key = ("within", older, newer)
    if key not in trees:
        done = gitio.git(cwd, "merge-base", "--is-ancestor", older, newer, check=False)
        if done.returncode not in (0, 1):
            raise PodError("git_failed", f"Git did not say whether {older[:12]} is in the history of {newer[:12]}.",
                           fix="resolve the Git error and retry")
        trees[key] = done.returncode == 0
    return trees[key]


def finding_closed(cwd: Path, state: State, finding: str, candidate: str, *, trees: dict | None = None) -> str | None:
    """What closed this finding for this commit, or None while it is open. An unknown finding is not closed.

    For a host that runs its own merge gate: the one answer that also counts waivers and reviewers' marks."""
    return next((row["closed"] for row in findings(cwd, state, candidate, trees=trees, only=finding)), None)


def _unfixed(cwd: Path, raised: list[str], review: dict, files: list[str], candidate: str, locations: dict,
             trees: dict) -> str | None:
    """Why the files a reviewer named as the fix do not bear it out, or None when they do.

    `raised` is the commit the finding was raised on, then each one a reviewer marked still open. At
    least one file is named, and each changed since the first, was covered by this review with
    nothing required on it, and is still in the candidate as reviewed. Together they differ from
    each later one, where part of the fix may already have been in place.
    """
    general = ("a mark counts only in a completed independent review, when every named file changed since the finding, "
               "was in the review's paths and has nothing required on it")
    if review["verdict"] == "fail" and not any(finding.get("required") for finding in review.get("findings", [])):
        return "a failed review with no required finding left closes nothing"
    names = list(_resolve(cwd, review["commit"], review["paths"], files, trees).values())
    if not names or not set(names) <= set(review["paths"]) or not all(_clean(review, name, locations) for name in names):
        return general
    try:
        then, now, before, *again = (gitio.blobs(cwd, commit, names, trees=trees)
                                     for commit in (review["commit"], candidate, *raised))
    except PodError:
        return general
    if then != now or any(then[name] == before[name] for name in names):
        return general
    return "the named files are the same as when a review marked the finding still open" if then in again else None


def _corrected(cwd: Path, raised: str, passed: dict | str, names: list[str], candidate: str, trees: dict) -> bool:
    """The passing review saw different content than the finding did, and the candidate holds that content.

    When every finding path was already absent at the original review and stays absent, a later
    passing review with no required findings, none changed to advisory included, closes it if other paths in that review changed since
    the original review and the candidate still holds those reviewed contents.

    `passed` is the passing review, or only its commit (the shape CE Dev's merge-ready gate passes);
    a bare commit carries no verdict, so only the content-change rule applies to it.
    """
    if isinstance(passed, str):
        passed = {"commit": passed}
    try:
        then = gitio.blobs(cwd, passed["commit"], names, trees=trees)
        if then != gitio.blobs(cwd, candidate, names, trees=trees):
            return False
        if then != gitio.blobs(cwd, raised, names, trees=trees):
            return True
        if not (then and all(value is None for value in then.values())
                and passed.get("verdict") == "pass"
                and not any(item.get("required") or item.get("lowered") for item in passed.get("findings", []))):
            return False
        before = gitio.blobs(cwd, raised, passed["paths"], trees=trees)
        reviewed = gitio.blobs(cwd, passed["commit"], passed["paths"], trees=trees)
        changed = [path for path in passed["paths"] if reviewed[path] != before[path]]
        if not changed:
            return False
        now = gitio.blobs(cwd, candidate, changed, trees=trees)
        return all(now[path] == reviewed[path] for path in changed)
    except PodError:
        return False


def open_required(cwd: Path, state: State, candidate: str, *, trees: dict | None = None) -> list[dict]:
    return [row for row in findings(cwd, state, candidate, trees=trees) if row["open"] and row.get("required")]


def _review_is_deep(state: State, review: dict) -> bool:
    """Whether a recorded non-carried review ran with the deep profile or a route the person named with words."""
    assignment = state.assignments.get(review.get("reviewer") or "")
    if not assignment or assignment.get("role") != "review":
        return False
    if assignment.get("profile") == "review-deep":
        if "profile_routes" not in assignment:  # older logs recorded only the profile
            return True
        route = assignment.get("effective") or assignment.get("route")
        routes = assignment["profile_routes"]
        if isinstance(routes, list) and route in routes:
            return True
        refusal_routes = assignment.get("refusal_routes")
        if assignment.get("refusal_of") and isinstance(refusal_routes, list) and route in refusal_routes:
            return True
    exc = assignment.get("review_exception")
    if (assignment.get("explicit_route") is True and isinstance(exc, dict) and exc.get("kind") == "words"
            and isinstance(exc.get("words"), str) and bool(exc["words"].strip())):
        requested = assignment.get("route")
        effective = assignment.get("effective")
        if not isinstance(requested, str) or not requested:
            return False
        if not effective:
            return True
        if not isinstance(effective, str):
            return False
        from . import routefile
        return routefile._route_in_effective(effective, (requested,))
    return False


def _carried_objective_id(reference: object) -> str | None:
    """The source objective id named by a carried-review reference, or None when it names no objective."""
    if not isinstance(reference, str) or not reference:
        return None
    if log.NAME.fullmatch(reference):
        return reference
    for sep in ("#", ":"):
        if sep in reference:
            head = reference.partition(sep)[0]
            if log.NAME.fullmatch(head):
                return head
    return None


def _carried_deep_covers(cwd: Path, review: dict, candidate: str, current: dict, final_tree: str | None,
                         trees: dict, visited: frozenset[str]) -> dict:
    """Prove depth from the source objective under the same coverage rules, stopping at a cycle."""
    other_id = _carried_objective_id(review.get("carried"))
    if not other_id or other_id in visited:
        return {}
    try:
        repository, _ = gitio.repository(cwd)
        source = fold(log.read(log.path(repository, other_id)))
        if source.id != other_id or source.objective.get("workspace_kind") == "folder":
            return {}
        return _covered(cwd, source, candidate, current, final_tree, trees, visited | {other_id})
    except (PodError, OSError, KeyError, TypeError, ValueError, AttributeError):
        return {}                         # a missing or damaged source proves no depth


def _covered(cwd: Path, state: State, candidate: str, current: dict, final_tree: str | None,
             trees: dict, deep_sources: frozenset[str] | None) -> dict:
    """Map candidate paths to the first applicable review. Only deep coverage follows source logs."""
    covered = {}
    reviews = state.of("review")
    locations = {review["n"]: finding_paths(cwd, review, trees=trees) for review in reviews}
    for review in reviews:
        if final_tree and review.get("tree") != final_tree:
            continue
        context = review.get("context") or []
        wanted = [name for name in review["paths"] if name in current and name not in covered and _clean(review, name, locations)]
        if not wanted:
            continue
        try:
            then = gitio.blobs(cwd, review["commit"], wanted, trees=trees)
            if context and gitio.identities(cwd, review["commit"], context) != gitio.identities(cwd, candidate, context):
                continue             # something the review depended on changed: it no longer applies
        except PodError:             # the reviewed commit is not in this repository: it proves nothing here
            continue
        matched = {name: current[name] for name in wanted if then[name] == current[name]}
        if matched and deep_sources is not None:
            if review.get("carried"):
                matched = _carried_deep_covers(cwd, review, candidate, matched, final_tree, trees, deep_sources)
            elif not _review_is_deep(state, review):
                continue
        for name in matched:
            covered[name] = review["n"]
    return covered


def coverage(cwd: Path, state: State, candidate: str, base: str, *, final_tree: bool = False,
             deep: bool = False, trees: dict | None = None) -> dict:
    """Which paths changed since the merge base, and which of them no applicable review covers."""
    changed = gitio.changed(cwd, base, candidate)
    tree = gitio.tree(cwd, candidate) if final_tree else None
    trees = {} if trees is None else trees
    current = gitio.blobs(cwd, candidate, changed, trees=trees)
    covered = _covered(cwd, state, candidate, current, tree, trees, frozenset({state.id}) if deep else None)
    return {"changed": changed, "uncovered": [name for name in changed if name not in covered], "covered": covered}


def _authorizations(state: State, repository: str | None, target: str) -> list[dict]:
    return [fact for fact in reversed(state.of("authorization"))
            if fact.get("repository") == repository and fact.get("target") == target]


def withdrawn(state: State, *, repository: str | None, target: str) -> bool:
    """Whether the latest word on merging here is a withdrawal. Only a later explicit authorization lifts it."""
    latest = next(iter(_authorizations(state, repository, target)), None)
    return bool(latest and latest.get("withdrawn"))


def authorization(state: State, *, repository: str | None, target: str, candidate: str) -> dict | None:
    """The latest merge authorization that covers this candidate, unless a later one withdrew it."""
    for fact in _authorizations(state, repository, target):
        if fact.get("withdrawn"):
            return None
        if fact.get("standing") or fact.get("candidate") == candidate:
            return fact
    return None
