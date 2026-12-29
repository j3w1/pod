"""The coordinator's commands: open, dispatch, accept, record, status, resume and drop.

Writers hold the objective lock and, when bound, the Run lock while they act. Commands ask the
coordinator only for what software cannot know: the plan, a decision, a person's words.
Everything else is read from Orca, Git and GitHub at the moment it is needed.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import unicodedata

from . import capacity, cleanup, ending, github, gitio, issue, log, orca, overlays, project, proof, results, routefile, verifier
from .errors import PodError
from .state import ROLES, State, apply, fold

RESULT_FORMAT = ('{"outcome": "succeeded" or "failed", "commit": "<full id of your result commit, or null>", '
                 '"checks": [{"command": "<what you ran>", "exit": 0}], "summary": "<one or two sentences>"}')
REVIEW_FORMAT = (
    '{"outcome": "succeeded" or "failed", "verdict": "pass" or "fail", "findings": [{"path": "<file>", '
    '"required": true, "text": "<what is wrong and why>"}], "summary": "<one or two sentences>"}\n'
    'A finding may carry an optional "basis" ("a", "b" or "advisory") when the project\'s review rules ask for one.'
)
CORRECTION_FORMAT = (
    REVIEW_FORMAT.partition("\n")[0].replace('"required": true, ', '"required": true, "basis": "<finding id, a or b>", ')
    + '\nEvery required finding must carry a "basis": the id of the earlier finding above whose problem remains, '
    '"a" when the fault can really happen here, or "b" when it risks a send, money, data or security. '
    "Pod records a required finding without one of these as advisory."
)
MARKS_FORMAT = ('"marks": [{"finding": "a2.1", "fixed": true, "files": ["<file whose change fixed it>"]}, '
                '{"finding": "a2.2", "fixed": false}]')
FINDING_BASES = ("a", "b", "advisory")
PROVIDER_REFUSAL = "provider_refusal"
SPLIT_ABOVE = 5                      # changed files a first review takes without a reason
CHECK_SOURCE = "run by pod"          # a check Pod ran and observed; a worker's own is "reported by aN"


# --- finding the objective -------------------------------------------------------------------------

def place(cwd: Path) -> tuple[Path, str, str | None, dict | None]:
    """Where Pod runs: the root, the log namespace, the GitHub repository and the Orca folder workspace.

    Git comes first and behaves as always. Only a directory outside every Git worktree may be a
    registered Orca folder workspace, whose objectives have no checkout and never deliver.
    """
    try:
        root = gitio.root(cwd)
    except PodError as exc:
        if exc.code != "not_a_repository":
            raise
        workspace = orca.folder_workspace(str(Path(cwd).resolve()))
        if not workspace:
            raise PodError("not_a_repository", f"{cwd} is neither inside a Git worktree nor the Orca folder workspace "
                           "of this terminal.", fix="run Pod from the objective's worktree, or from the Orca terminal "
                           "of its folder workspace") from exc
        return Path(workspace["path"]), f"folder-{workspace['project']}", None, workspace
    repository, slug = gitio.repository(root)
    return root, repository, slug, None


def folder(state: State) -> bool:
    """An objective bound to an Orca folder workspace: no Git, no candidate, no delivery."""
    return state.objective.get("workspace_kind") == "folder"


def _refuse_in_folder(state: State, what: str) -> None:
    if folder(state):
        raise PodError("folder_no_delivery", f"Objective {state.id} lives in an Orca folder workspace with no Git checkout, "
                       f"so it cannot {what}.", fix="record criteria, decisions and notes only; it closes when no criterion is open")


def locate(cwd: Path, objective: str | None, *, placed: tuple | None = None) -> tuple[Path, Path, str | None, dict | None]:
    """The log, the worktree root, the GitHub repository and this terminal's folder workspace, if any.

    A folder objective is checked against the workspace with `guard` on the state each command
    actually folds, under its lock, never on an earlier read.
    """
    root, repository, slug, workspace = placed or place(cwd)       # a caller that already decided on it passes its placement
    if objective:
        return log.path(repository, objective), root, slug, workspace
    here, finished = [], []
    for candidate in log.every():
        if candidate.parent.name != repository:
            continue
        try:
            state = fold(log.read(candidate))
        except PodError:
            continue                    # an unreadable log is named by `pod status --all`; it does not stop other work
        if state.entries and (_same_workspace(state.objective, workspace) if workspace
                              else state.objective.get("worktree") == str(root)):
            (finished if state.closed else here).append((state.entries[-1]["at"], candidate))
    if len(here) == 1 or (not here and finished):
        found = max(here or finished)[1]                    # nothing open: the one most recently closed here
        return found, root, slug, workspace
    names = ", ".join(path.stem for _, path in here)
    raise PodError("objective_unclear", "No objective names this worktree." if not here
                   else f"Several open objectives name this worktree: {names}.",
                   fix="pass --objective ID" if here else "run `pod open`, or pass --objective ID")


def _live(state: State) -> dict:
    """Live state per assignment, read from Orca now. Unknown counts as live."""
    live, _ = _live_workers(state)
    return live


def _live_workers(state: State) -> tuple[dict, dict]:
    """Live state per pending assignment plus its Orca worker-list row when present."""
    run = state.objective.get("run")
    pending = [row for row in state.assignments.values() if not row.get("void") and not state.result(row["id"])]
    if not pending or not run:
        return {}, {}
    rows = {row["dispatch"]: row for row in orca.workers(run)}
    live = {row["id"]: (orca.live(rows[row["dispatch"]]) if row.get("dispatch") in rows else not row.get("dispatch") or None)
            for row in pending}
    workers = {row["id"]: rows[row["dispatch"]] for row in pending if row.get("dispatch") in rows}
    return live, workers


def _withheld(live: dict, workers: dict) -> set[str]:
    """The pending assignments whose task Orca shows as typed and not submitted: bound, and neither running nor finished."""
    return {ident for ident, worker in workers.items()
            if live.get(ident) and worker.get("state") == "start_unknown" and orca.submit_withheld(worker["dispatch"])}


def _same_workspace(info: dict, workspace: dict) -> bool:
    """A folder objective is bound to one native workspace and instance; its path is checked as an attribute."""
    return (info.get("workspace_kind") == "folder" and info.get("workspace_id") == workspace["workspace_id"]
            and info.get("workspace_instance_id") == workspace["instance_id"] and info.get("worktree") == workspace["path"])


def guard(state: State, workspace: dict | None) -> State:
    """The folded state, refused when this terminal's folder workspace is not the objective's own."""
    if workspace is not None and state.entries and not _same_workspace(state.objective, workspace):
        raise PodError("folder_binding_mismatch", f"Objective {state.id} is bound to workspace "
                       f"{state.objective.get('workspace_id')} ({state.objective.get('workspace_instance_id')}), not to this "
                       f"terminal's {workspace['workspace_id']} ({workspace['instance_id']}).",
                       fix="run Pod from the Orca terminal of the objective's own folder workspace")
    return state


@contextmanager
def _run_locks(run: str | None):
    """Acquire the shared rebinding lock then the per-Run lock, in Pod's global lock order
    (objective < checkout < rebind < Run).
    """
    with ExitStack() as stack:
        if run:
            stack.enter_context(log.rebind_lock(shared=True))
            stack.enter_context(log.run_lock(run))
        yield


@contextmanager
def _write_objective(target: Path, *, create: bool = False, run: str | None = None, checkout: Path | None = None):
    """Acquire the objective lock first so its Run cannot change while acquiring the Run lock.

    With `checkout`, also hold that Git checkout's lock between the objective and Run locks,
    in Pod's global lock order (objective < checkout < rebind < Run).
    """
    with log.writer(target, create=create) as writer:
        state = fold(writer.entries)
        run = state.objective.get("run") if writer.entries else run
        with log.checkout_lock(checkout), _run_locks(run):
            yield writer, state


def _require_owner(state: State, *, run: str | None = None) -> dict | None:
    """Check Orca's resolved caller binding for the state being used."""
    run = run or state.objective.get("run")
    if not run:
        return None                      # an objective doing direct work has no Orca Run to own
    try:
        current = orca.run_current()
    except PodError as exc:
        if exc.code not in ("consumer_fenced", "stable_pane_required", "no_active_sender_terminal"):
            raise
        current = None
    if state.entries:
        refusal = PodError("not_current_owner", f"This conversation does not coordinate objective {state.id}'s Run {run}.",
                           fix=f"run `pod resume --objective {state.id}` in the conversation that should coordinate it")
    else:
        refusal = PodError("not_current_owner", f"This conversation does not coordinate Run {run}.",
                           fix=f"bind it first with `pod resume` on its existing objective or "
                               f"`orca orchestration run-use --id {run}`")
    if current is None or current["id"] != run:
        raise refusal
    last_generation = next((fact["generation"] for fact in reversed(state.facts) if fact["fact"] == "takeover"
                            and fact.get("run") == run and type(fact.get("generation")) is int), None)
    if last_generation is not None and current["consumer_generation"] < last_generation:
        raise refusal
    return current


def _folder_worktree(state: State, worktree: str, commit: str | None) -> str:
    """A folder objective's workers start in its own folder workspace; Pod never makes a Git worktree for them."""
    if commit:
        raise PodError("folder_no_commit", "A folder workspace objective has no Git commit to name.", fix="omit --commit")
    if worktree.startswith("new-"):
        raise PodError("folder_no_worktree", "A folder workspace objective has no Git repository to make a worktree from.",
                       fix="omit --worktree, or name the objective's own folder workspace")
    named = orca.workspace(worktree) if worktree != "current" else None
    if worktree != "current" and not (named and _same_workspace(state.objective, named)):
        raise PodError("folder_binding_mismatch", f"Orca does not resolve {worktree} to the objective's own folder workspace "
                       f"{state.objective['workspace_id']}.", fix="omit --worktree, or name the objective's own folder workspace")
    return "current"


# --- open ------------------------------------------------------------------------------------------

def open_(cwd: Path, *, source: str | None = None, text: str | None = None, objective: str | None = None,
          target: str = "main", branch: str | None = None, pr: int | None = None, run: str | None = None,
          continues: str | None = None, criteria: list[str] | None = None, delivery: bool = True,
          seat: bool = False) -> dict:
    if seat and delivery:
        raise PodError("seat_requires_no_delivery", "--seat is only valid with --no-delivery.",
                       fix="pass --no-delivery with --seat")
    root, repository, slug, workspace = place(cwd)
    if workspace and (delivery or branch or pr or target != "main"):
        raise PodError("folder_no_delivery", "An Orca folder workspace has no Git checkout, so its objective has no branch, "
                       "pull request or delivery.", fix="open it with --no-delivery and without --target, --branch or --pr")
    if bool(source) == bool(text):
        raise PodError("source_required", "Name exactly one source.", fix="pass --issue N or --text 'the objective'")
    rows = [{"text": item} for item in criteria or []]
    if source:
        where, number = issue.reference(source, slug)
        document = github.issue(where, number)
        issue.refuse_undeliverable(document["title"])
        described = {"kind": "issue", "repository": where, "number": number, "title": document["title"],
                     "digest": issue.digest(document["body"])}
        rows = rows or issue.criteria(document["body"]) or [{"text": document["title"]}]
        objective = objective or f"issue-{number}"
    else:
        described = {"kind": "text", "text": text}
        rows = rows or [{"text": text.strip().splitlines()[0][:300]}]
        objective = objective or (re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:32].strip("-") + "-"
                                  + hashlib.sha256(text.encode()).hexdigest()[:6])
    where = log.path(repository, objective)
    # A Git checkout's lock lets a host step (such as removing the worktree) exclude a new objective on it.
    with _write_objective(where, create=True, run=run, checkout=None if workspace else root) as (writer, state):
        if writer.entries:
            guard(state, workspace)                                # a sibling workspace never reuses this objective
            if workspace is None and folder(state):
                raise PodError("folder_binding_mismatch", f"Objective {objective} belongs to an Orca folder workspace.",
                               fix="run Pod from the Orca terminal of its folder workspace")
            _require_owner(state)
            if state.objective.get("source") != described or (seat and not state.seat):
                raise PodError("objective_exists",
                               f"Objective {objective} already exists with a different source."
                               if state.objective.get("source") != described
                               else f"Objective {objective} already exists and is not marked as a seat.",
                               fix="choose another --objective id, or continue it with `pod resume`")
            return view(root, state, where, remote=False, gate=False)
        if run:
            _require_owner(state, run=run)
            busy = [row["dispatch"] for row in orca.workers(run) if orca.live(row)]
            if busy:
                raise PodError("run_busy", f"Run {run} has workers this objective did not start: {', '.join(busy)}.",
                               fix="wait for them or stop them through Orca, then open again")
        if workspace:
            bound = {"repository": repository, "target": None, "worktree": str(root), "branch": None, "pr": None,
                     "workspace_id": workspace["workspace_id"], "workspace_instance_id": workspace["instance_id"],
                     "workspace_kind": "folder", "delivery": "none", "base": None}
        else:
            head = gitio.commit(root)
            bound = {"repository": slug, "target": target, "worktree": str(root), "branch": branch or gitio.branch(root),
                     "pr": pr, **({} if delivery else {"delivery": "none"}),
                     "base": gitio.merge_base(root, head, f"origin/{target}") or head}
        writer.append(
            {"kind": "objective", "id": objective, "source": described, **bound, "run": run, "continues": continues,
             **({"seat": True} if seat else {})},
            *({"kind": "criterion", "id": f"c{index}", "text": row["text"], "state": "open",
               **({"line": row["line"]} if "line" in row else {})} for index, row in enumerate(rows, 1)))
        return view(root, fold(writer.entries), where, remote=False, gate=False)


# --- dispatch --------------------------------------------------------------------------------------

def _normalize_basis(value: object, corrects: list[str] | tuple = ()) -> str | None:
    """A stated basis; in a correction review also the id of the earlier finding whose problem remains."""
    return value if isinstance(value, str) and (value in FINDING_BASES or value in corrects) else None


def _basis_tag(finding: dict) -> str:
    basis = finding.get("basis")                     # normalised when it was recorded
    if basis:
        return f" (basis: {basis})"
    if finding.get("required"):
        return " (basis: none)"
    return ""


def _format_finding(row: dict, *, kind: bool = True) -> str:
    label = f" {'required' if row.get('required') else 'advisory'}" if kind else ""
    return f"{row['id']}{label}{_basis_tag(row)} {row['path'] or ''}: {_line(row['text'])}"


def _marks(stated: object, known: list[str]) -> list[dict]:
    """The reviewer's word on each earlier finding its brief listed. Anything else is no mark.

    A finding marked twice in one result keeps the still-open mark."""
    found: dict[str, dict] = {}
    for item in stated if isinstance(stated, list) else []:
        if not isinstance(item, dict) or item.get("finding") not in known or not isinstance(item.get("fixed"), bool):
            continue
        files = item.get("files") if isinstance(item.get("files"), list) else []
        if item["finding"] not in found or not item["fixed"]:
            found[item["finding"]] = {"finding": item["finding"], "fixed": item["fixed"],
                                      "files": [name.strip() for name in files if isinstance(name, str) and name.strip()]}
    return list(found.values())


def _mark_lines(root: Path, state: State, review: dict) -> list[str]:
    """Each mark with what it did for the reviewed commit."""
    lines, rows = [], {row["id"]: row for row in proof.findings(root, state, review["commit"])}
    for mark in review["marks"]:
        if not mark["fixed"]:
            lines.append(f"{mark['finding']} still open")
            continue
        by = f"{mark['finding']} fixed by {', '.join(mark['files']) or 'no named file'}"
        row = rows[mark["finding"]]
        lines.append(f"{by}: closed ({row['closed']})" if row["closed"] else f"{by}: stays open, because {row['unfixed']}")
    return lines


def _reviewer_note_lines(state: State, *, commit: str | None = None) -> list[str]:
    lines: list[str] = []
    for item in state.reviewer_notes():
        if commit is not None and item.get("commit") not in (None, commit):
            continue
        who = item.get("assignment") or "review"
        verdict = item.get("verdict") or "partial"
        if item.get("notes"):
            lines.append(f"- {who} ({verdict}): {_line(item['notes'], 300)}")
        for finding in item.get("partial_findings") or []:
            req = "required" if finding.get("required") else "advisory"
            where = finding.get("path") or ""
            lines.append(f"- {who} partial {req}{_basis_tag(finding)} {where}: {_line(str(finding.get('text') or ''), 200)}")
    return lines[-10:]


def _normalize_notes(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()[:2000]
    if isinstance(value, list):
        joined = "\n".join(str(item).strip() for item in value if isinstance(item, str) and item.strip())
        return joined[:2000] if joined else None
    return None


def _packet_heading(state: State, assignment: dict) -> str:
    return f"# Assignment {state.id} {assignment['id']} ({assignment['role']})"


def packet(state: State, assignment: dict, spec: str, *, open_findings: list[dict] | None = None) -> str:
    role, paths_ = assignment["role"], assignment.get("paths") or []
    in_folder = folder(state)
    lines = [_packet_heading(state, assignment)]
    if not in_folder and not assignment.get("follows"):
        lines.append(f"Pod request: {assignment['request']}")
    lines += ["", spec.strip(), "", "## Boundaries", "",
              f"- Folder: {state.objective['worktree']} (an Orca folder workspace with no Git checkout)" if in_folder
              else f"- Base commit: {assignment['base']}"]
    if assignment.get("profile"):
        lines.append(f"- Profile: {assignment['profile']} (mcp: {'on' if assignment.get('mcp') else 'off'})")
    lines.append(f"- Browser scope: {assignment.get('browser_scope') or 'none'}")
    if role == "implement":
        lines += ["- Change only: " + (", ".join(paths_) if paths_ else "what the task needs"),
                  "- Leave your work in this folder and name what you changed in your summary; there is no Git checkout, "
                  "so do not create a repository or a commit, and your result commit is null." if in_folder else
                  "- Commit your work on the branch you are given. Do not push, merge or open a pull request.",
                  "- Run tests in the foreground. Never end a turn while a background run is pending: send",
                  ("  worker_done with what you changed, or, when you cannot finish, with what blocked you." if in_folder else
                   "  worker_done with the commit and the test result, or, when you cannot finish, with what blocked you.")]
    elif role == "review":
        lines += ["- Review the plan in the task text above" + (", and these paths: " + ", ".join(paths_) if paths_ else "")
                  + ". There is no commit." if in_folder else f"- Review commit {assignment['base']}, these paths: " + ", ".join(paths_),
                  "- Report every finding in one pass. Do not change any file; the writer makes corrections.",
                  "- Mark a finding required only when the change must not merge without it.",
                  *([] if in_folder else [
                      "- A required finding is about a file of the commit. If something has to be written down, name the path of "
                      "the file that should hold it. A remark on text outside the commit, such as the pull request description, "
                      "is advisory."]),
                  "- `outcome` says whether you completed the review; `verdict` says whether the change passes.",
                  "- Include brief `notes` (checked invariants or partial progress) in your result JSON so findings persist across handoffs."]
        if assignment.get("corrects"):
            lines.append("- This is a correction review. A finding blocks here only if an earlier problem listed below remains, the "
                         "fault can really happen here, or it risks a send, money, data or security. State which as its `basis`; "
                         "report everything else as advisory.")
        if assignment.get("context"):
            lines.append("- Read as context: " + ", ".join(assignment["context"]))
    else:
        lines.append("- Read only. Change nothing.")
    if role == "implement":
        if open_findings:
            lines += ["", "## Open required findings", "",
                      *("- " + _format_finding(row, kind=False) for row in open_findings)]
        note_lines = _reviewer_note_lines(state)
        if note_lines:
            lines += ["", "## Reviewer context", "", *note_lines]
    elif role == "review":
        prior_notes = _reviewer_note_lines(state, commit=assignment["base"])
        if prior_notes:
            lines += ["", "## Prior reviewer notes", "", *prior_notes]
        if corrects := assignment.get("corrects"):
            lines += ["", "## Earlier findings still open", "",
                      *("- " + _format_finding(row, kind=False) for review in state.of("review")
                        for row in review["findings"] if row["id"] in corrects), "",
                      "Check each one against this commit and add your answers to the result object:", "", MARKS_FORMAT, "",
                      "- Fixed: name only the files that hold the fix (even when that is not the file the finding names); add a",
                      "  test file only when the finding is about that test, because otherwise a new test in that file opens the",
                      "  finding again. Name only paths you review here that changed since the finding was raised; with any other",
                      "  name the mark does not count, and the review then speaks for the finding as if you had left it out.",
                      "- Still open: also report what remains as a required finding, on the file that must change, with the",
                      "  earlier finding's id as its `basis`.",
                      "- Leave out a finding you could not check, and say so in `notes`.", ""]
    lines += ["- Report what you observed. If something could not be run or read, say so; never report it as passed.",
              "- Leave this terminal's name as it is.", "",
              "## Result", "",
              "Finish through Orca as its instructions say. The body of your final worker_done message must end with",
              "this JSON object, filled in, on its own line. It is the only part of your report that is read by software;",
              "without it your " + ("verdict is not recorded" if role == "review" else "result commit and checks are not recorded") + ".",
              "", (CORRECTION_FORMAT if assignment.get("corrects") else REVIEW_FORMAT) if role == "review" else RESULT_FORMAT]
    return "\n".join(lines) + "\n"


ROLE_WORDS = {"implement": "Builder", "review": "Reviewer", "investigate": "Scout"}
PROFILE_ROLES = {
    "build-fast": "Builder",
    "build-deep": "Builder (deep)",
    "ui-light": "Builder (UI)",
    "ui-design": "Builder (UI)",
    "review-fast": "Reviewer (fast)",
    "review-deep": "Reviewer (deep)",
    "scout": "Scout",
    "scout-fast": "Scout",
    "scout-deep": "Scout (deep)",
    "challenger": "Challenger",
}
SHORT_MODELS = {
    "claude-opus-5-6": "opus",
    "claude-sonnet-5-6": "sonnet",
    "claude-opus-5-5": "opus",
    "claude-sonnet-5-5": "sonnet",
    "claude-haiku-5-5": "haiku",
    "claude-fable-5-1": "fable",
    "claude-fable-5-2": "fable",
    "gemini-4-neon": "neon",
    "gemini-helium": "helium",
    "gemini-4-hydrogen": "hydrogen",
    "gpt-6.2-sol": "sol",
    "gpt-6.1-sol": "sol",
    "gpt-6.1-terra": "terra",
    "gpt-6.3-astra": "astra",
    "gpt-6.2-astra": "astra",
    "gpt-6-astra": "astra",
    "gpt-6-luna": "luna",
}
_VERSION_TOKEN = re.compile(r"^v?\d+(?:\.\d+)*$", re.IGNORECASE)
_TOPIC_PREFIX = re.compile(r"^[A-Za-z0-9._-]+:a\d+\s+")
_SLUG_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _clean_topic(title: str) -> str:
    return _TOPIC_PREFIX.sub("", " ".join(title.split())).strip()


def _worktree_display_name(title: str, ident: str) -> str:
    topic = _clean_topic(title)
    if not topic:
        return ident
    return topic if len(topic) <= 60 else topic[:59].rstrip() + "…"


def _worktree_slug(display: str, ident: str) -> str:
    slug = _SLUG_NON_ALNUM.sub("-", display.lower()).strip("-")[:40].rstrip("-")
    return slug or ident


_TAB_ROLE_MAX = 24


def _validate_tab_role(value: str | None) -> str | None:
    """Validate an explicit worker tab role: trimmed free text, 1-24 characters, no '│' or line break."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise PodError("tab_role_invalid", "Tab role must be a non-empty string.",
                       fix=f"pass --tab-role NAME (1-{_TAB_ROLE_MAX} characters, no '│' or newline)")
    if "│" in value or (value and value.splitlines() != [value]):
        raise PodError("tab_role_invalid", f"Tab role {value!r} must not contain '│' or a line break.",
                       fix=f"pass --tab-role NAME (1-{_TAB_ROLE_MAX} characters, no '│' or newline)")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > _TAB_ROLE_MAX:
        raise PodError("tab_role_invalid",
                       f"Tab role must be 1 to {_TAB_ROLE_MAX} characters after trimming (got {len(cleaned)}).",
                       fix=f"pass --tab-role NAME (1-{_TAB_ROLE_MAX} characters, no '│' or newline)")
    return cleaned


def _tab_role(profile: str | None, role: str, *, in_folder: bool = False, tab_role: str | None = None) -> str:
    """CE Dev role word for a worker tab, never the raw profile name or kind.

    An explicit `tab_role` comes first. Otherwise a `ui-design` worker in a folder workspace objective
    is the Analyst's Designer; elsewhere it builds UI."""
    explicit = (tab_role or "").strip()
    if explicit:
        return explicit
    name = (profile or "").strip().lower()
    if name == "ui-design" and in_folder:
        return "Designer"
    if name in PROFILE_ROLES:
        return PROFILE_ROLES[name]
    if name == "ui" or name.startswith("ui-"):
        return "Builder (UI)"
    if "analyst" in name:
        return "Analyst"
    if "challenger" in name:
        return "Challenger"
    if name == "review" or name.startswith("review-"):
        return "Reviewer"
    if name == "build" or name.startswith("build-"):
        return "Builder"
    if name == "scout" or name.startswith("scout-"):
        return "Scout"
    return ROLE_WORDS.get(role.strip().lower(), role)


_SHORT_MODEL_MAX = 16


def _short_model(model: str) -> str:
    """Bounded short model label (<= 16 chars) for a worker tab; never ellipsized."""
    key = model.strip().lower()
    if key in SHORT_MODELS:
        return SHORT_MODELS[key]
    chosen = model.strip()
    for part in reversed(chosen.split("-")):
        if part and not _VERSION_TOKEN.fullmatch(part):
            chosen = part
            break
    return chosen[:_SHORT_MODEL_MAX]


_EFFORT_SHORT = {"medium": "med"}
_MARKER_TOKEN = re.compile(r"\s*\[[^\[\]\s]+:a\d+\]\s*")
_TAB_DESCRIPTION_MAX = 34


def _tab_title(profile: str | None, role: str, route: str, title: str, requested: str | None = None, *,
               in_folder: bool = False, flagged: bool = False, tab_role: str | None = None) -> str:
    """`<Role> │ <model>/<effort> │ <description>` (U+2502 bar, one space each side); the description is cut to 34 characters.
    A review that runs under a recorded reviewer exception starts with `⚑ `, so the exception shows on its tab."""
    segments = route.split("/")
    raw_model = segments[1] if len(segments) > 1 and segments[1] != "None" else ""
    effort = segments[2] if len(segments) > 2 and segments[2] != "None" else ""
    if not effort and requested:
        asked = requested.split("/")
        effort = asked[2] if len(asked) > 2 and asked[2] != "None" else ""
    effort = _EFFORT_SHORT.get(effort, effort)
    short_model = _short_model(raw_model) if raw_model else ""
    model_part = "/".join(([short_model] if short_model else []) + ([effort] if effort else []))
    bare = _MARKER_TOKEN.sub(lambda m: "" if re.match(r"[,.;:!?)\]]", title[m.end():m.end() + 1]) else " ", title)
    short = _clean_topic(bare) or " ".join(bare.split())
    if len(short) > _TAB_DESCRIPTION_MAX:
        short = short[:_TAB_DESCRIPTION_MAX - 1].rstrip() + "…"
    role_part = ("⚑ " if flagged else "") + _tab_role(profile, role, in_folder=in_folder, tab_role=tab_role)
    return " │ ".join(part for part in (role_part, model_part, short) if part)


def _task_title(profile: str | None, role: str, route: str, objective: str, ident: str, title: str) -> str:
    _, model, effort = routefile.split(route)
    return f"[{objective}:{ident}] {profile or role} · {model}/{effort} · {title}"


def _rename_worker_tab(run: str, state: State, ident: str, started: dict, *, profile: str | None, role: str,
                       requested_route: str, effective_route: str, title: str,
                       flagged: bool = False, given: bool = True,
                       exclude_dispatch: str | None = None, tab_role: str | None = None) -> str | None:
    """Verify the started worker tab carries the standard title, renaming as backstop; returns a note if not, or None."""
    in_folder = folder(state)
    given_title = (_tab_title(profile, role, requested_route, title,
                              in_folder=in_folder, flagged=flagged, tab_role=tab_role)
                   if given else None)
    try:
        failed = orca.rename(
            run, started,
            _tab_title(profile, role, effective_route, title, requested_route,
                       in_folder=in_folder, flagged=flagged, tab_role=tab_role),
            task_title=_task_title(profile, role, requested_route, state.id, ident, title), marker=f"[{state.id}:{ident}]",
            given_title=given_title,
            workspace=state.objective.get("workspace_id") if in_folder else None,
            exclude_dispatch=exclude_dispatch,
        )
    except Exception as exc:                     # cosmetic: never fail a started worker
        failed = type(exc).__name__
    if not failed:
        return None
    if failed.startswith("tab title is "):
        return failed
    return f"the worker tab may keep Orca's title (rename: {failed})"


def _review_paths(root: Path, state: State, base: str, paths_: list[str], *, strict: bool = True,
                  trees: dict | None = None) -> list[str]:
    against = gitio.merge_base(root, base, f"origin/{state.objective['target']}") or gitio.merge_base(
        root, base, state.objective["target"])
    if not against:
        if not strict:
            return paths_
        raise PodError("target_unknown", f"The target branch {state.objective['target']} is not in this repository.",
                       fix="fetch it, then dispatch the review again")
    changed = set(gitio.changed(root, against, base))
    rows = proof.findings(root, state, base, trees=trees)
    unsettled = {row["review"] for row in rows if row["open"] and row.get("required")}
    delivered = {row["id"] for row in rows if row.get("delivered")}      # other jobs changed those files since
    for review in state.of("review"):
        if review["n"] in unsettled and gitio.known(root, review["commit"]):
            # The fix may be another file put back as the target has it, so it has no target diff either.
            if before := gitio.merge_base(root, review["commit"], against):
                changed.update(set(gitio.changed(root, before, review["commit"]))
                               & set(gitio.changed(root, review["commit"], base)))
        locations = proof.finding_paths(root, review, trees=trees)
        wanted = {locations[item["path"]] for item in review.get("findings", [])
                  if item.get("required") and item.get("path") and item["id"] not in delivered}
        if wanted - {None}:
            # A correction can have no net target diff, including an added file's removal.
            changed.update(wanted.intersection(gitio.changed(root, review["commit"], base)))
    resolved = [item for item in sorted(changed) if not paths_ or gitio.under(item, paths_)]
    if not resolved and strict:
        raise PodError("nothing_to_review", f"Commit {base[:12]} changes none of the named paths against the target.",
                       fix="name the commit and paths that hold the change")
    return resolved


def _target_rules(root: Path, state: State, *, fetch: bool = True) -> dict:
    """The project's rules on the target branch, like the gate's; without a remote, the last copy known here."""
    target = state.objective["target"]
    try:
        head = gitio.fetch(root, "origin", target) if fetch else None
    except PodError:                 # a remote that never answers is one that cannot be read
        head = None
    head = head or gitio.known(root, f"origin/{target}") or gitio.known(root, target)
    return project.rules(root, head) if head else project.STRICT


def _review_depth(root: Path, state: State, rules: dict, commit: str) -> tuple[str | None, str | None]:
    """The review profile the project's own risk command picks for this commit, and why when it did not decide.

    None leaves the role's default profile. Only a clean exit with a known answer can pick the lighter review."""
    base = None
    if rules.get("review_risk"):
        target = state.objective["target"]
        base = gitio.merge_base(root, commit, f"origin/{target}") or gitio.merge_base(root, commit, target)
    return project.review_depth(root, rules, commit, base, runner=subprocess.run)


def first_review(state: State) -> bool:
    """An attempt that ended without a recorded review leaves the next review the first."""
    recorded = {review["reviewer"] for review in state.of("review")}
    return not any(row["role"] == "review" and not row.get("void") and (row["id"] in recorded or not state.result(row["id"]))
                   for row in state.assignments.values())


def _first_review_size(root: Path, state: State, commit: str, reason: str | None, *, trees: dict | None = None) -> int | None:
    """The whole change counts for a first review, even when the review is limited to some paths."""
    if not first_review(state):
        return None
    count = len(_review_paths(root, state, commit, [], strict=False, trees=trees))
    if count > SPLIT_ABOVE and not (reason or "").strip():
        raise PodError("many_files", f"This objective changes {count} files and asks for its first review; above {SPLIT_ABOVE} "
                       "Pod suggests a split, because a smaller job passes review more easily.",
                       fix="split the job and open a smaller objective for each part, or dispatch again with "
                           '--reason "<one line: why these files belong together>"')
    return count


def _reason_fields(res: routefile.Resolution, size: int | None) -> dict:
    """What `--reason` explained: the size of a first review, the route, or both. A gate reads `reason` as a route's."""
    if not res.reason:
        return {}
    if size is None or size <= SPLIT_ABOVE:
        return {"reason": res.reason}
    return {"size_reason": res.reason, **({"reason": res.reason} if res.outside_profiles else {})}


def _require_ready(root: Path, state: State, commit: str, rules: dict) -> str | None:
    """Refuse a review until the project's ready check, run by Pod, exited 0 on the candidate's tree.

    Returns a note when the rules cannot be read: which command they name is then unknown, and a
    refusal would also stop the review of the change that repairs them."""
    if rules.get("problem"):
        return f"{project.FILE} on {state.objective['target']} is not readable ({rules['problem']}), so no ready check was applied"
    ready = rules["ready_check"]
    if not ready:
        return None
    runs = [fact for fact in proof.checks(state, gitio.tree(root, commit))
            if fact["command"] == ready and fact.get("source") == CHECK_SOURCE]
    if runs and runs[-1]["exit"] == 0:
        return None
    run = f"`pod record --objective {state.id} --check {shlex.quote(ready)}`"
    if runs:
        ended = "did not finish" if runs[-1]["exit"] is None else f"exited {runs[-1]['exit']}"
        raise PodError("ready_check", f"This project's ready check {ended} on commit {commit[:12]}.",
                       fix=f"correct the work, commit it and run {run}, then dispatch the review")
    raise PodError("ready_check", f"Pod has not run this project's ready check on commit {commit[:12]}.",
                   fix=f"run {run} with that commit checked out and nothing uncommitted, then dispatch the review")


def _plan_digest(spec: str | None) -> str | None:
    return None if spec is None else hashlib.sha256(spec.strip().encode()).hexdigest()


def _pending_refusal(
    state: State | None,
    preferences: routefile.Preferences,
    *,
    role: str | None,
    profile: str | None,
    base: str | None,
    paths_: list[str],
    plan: str | None = None,
    objective: str | None = None,
) -> tuple[dict | None, frozenset[str]]:
    """Find unhandled settled provider refusal(s) for the exact same work (role, base, paths, plan, profile).

    Returns `(latest_refusal_row, refused_routes)`. A refusal only applies to the exact profile it was
    recorded under (if that profile no longer exists or this dispatch resolves another profile, no hop),
    and stays in force until a non-void refusal hop (`refusal_of`) dispatched after that refusal was
    recorded settles with a result.
    """
    if state is None or preferences.status != "ok":
        return None, frozenset()
    profiles = routefile.effective_profiles(preferences, objective=objective)
    effective_role = role
    if profile is not None:
        prof = profiles.get(profile)
        if prof is None:
            return None, frozenset()
        if effective_role is not None and effective_role != prof.role:
            return None, frozenset()
        effective_role = prof.role
        target_profile: str | None = profile
    else:
        if effective_role not in ROLES:
            return None, frozenset()
        target_profile = routefile.effective_default_profiles(preferences).get(effective_role)
        if target_profile is not None:
            prof = profiles.get(target_profile)
            if prof is None or prof.role != effective_role:
                return None, frozenset()
    if effective_role not in ROLES:
        return None, frozenset()

    folder_review = folder(state) and effective_role == "review"
    if folder_review and plan is None:
        return None, frozenset()

    target_paths = sorted(set(paths_))
    same_work = [
        row for row in state.assignments.values()
        if row.get("role") == effective_role
        and row.get("base") == base
        and sorted(set(row.get("paths") or [])) == target_paths
        and (not folder_review or row.get("plan") == plan)
        and row.get("profile") == target_profile
    ]
    dispatched_at: dict[str, int] = {}
    refused_at: dict[str, int] = {}
    for pos, entry in enumerate(state.entries):
        kind = entry.get("kind")
        if kind == "assignment":
            ident = entry.get("id")
            if isinstance(ident, str) and ident:
                dispatched_at.setdefault(ident, pos)
                if entry.get("refusal") == PROVIDER_REFUSAL:
                    refused_at.setdefault(ident, pos)
        elif (
            kind == "fact"
            and entry.get("fact") == "result"
            and entry.get("decision") == "refused"
            and entry.get("refusal") == PROVIDER_REFUSAL
        ):
            ident = entry.get("assignment")
            if isinstance(ident, str) and ident:
                refused_at.setdefault(ident, pos)
    cleared: set[str] = set()
    for idx, row in enumerate(same_work):
        if row.get("void") or row.get("refusal") == PROVIDER_REFUSAL or state.result(row["id"]) is None:
            continue
        ref = row.get("refusal_of")
        if not (isinstance(ref, dict) and isinstance(ref.get("assignment"), str) and ref.get("assignment")):
            continue
        hop_pos = dispatched_at.get(row["id"])
        for prior in same_work[:idx]:
            if prior.get("refusal") != PROVIDER_REFUSAL:
                continue
            prior_refusal_pos = refused_at.get(prior["id"])
            if hop_pos is None or prior_refusal_pos is None or prior_refusal_pos < hop_pos:
                cleared.add(prior["id"])
    latest: dict | None = None
    refused_routes: set[str] = set()
    for row in reversed(same_work):
        if row.get("refusal") != PROVIDER_REFUSAL or row["id"] in cleared:
            continue
        if latest is None:
            latest = row
        for used in (row.get("effective"), row.get("route")):
            if isinstance(used, str) and used:
                refused_routes.add(used)
    return latest, frozenset(refused_routes)


def _resolve_review_dispatch(
    preferences: routefile.Preferences,
    *,
    role: str | None,
    profile: str | None,
    route: str | None,
    reason: str | None,
    exclude_agents: list[str],
    author_families: set[str],
    author_routes: set[str] | frozenset[str] = frozenset(),
    reviewer_notes: list[str],
    words: str | None,
    state: State | None,
    commit: str | None,
    paths_: list[str] = (),
    plan: str | None = None,
    objective: str | None = None,
    depth: tuple[str | None, str | None] = (None, None),
) -> tuple[routefile.Resolution, dict | None, dict | None, dict | None]:
    """Single review-exception and refusal-hop check point shared by `dispatch` and `--dry-run`.

    `depth` is what `_review_depth` picked, used when the caller named neither profile nor route.

    Returns `(resolution, exception_dict, refused_override, refusal_of)`. Only the person's `--words`
    open an exception. When a prior attempt for the same work was settled with `--refused`, the next
    dispatch routes automatically through the profile's refusal route (or skips the refused agent on
    profiles without one), taking precedence over Pin so Pin never relaunches a refused route.
    """
    scope_objective = objective if objective is not None else (state.id if state is not None else None)
    profile = profile or depth[0]
    refusal_of: dict | None = None
    refused_routes: frozenset[str] = frozenset()
    if route is None and words is None:
        prior_refusal, refused_routes = _pending_refusal(
            state, preferences, role=role, profile=profile, base=commit, paths_=list(paths_),
            plan=plan, objective=scope_objective,
        )
        if prior_refusal is not None:
            refusal_of = {
                "assignment": prior_refusal["id"],
                "task": prior_refusal.get("task"),
                "dispatch": prior_refusal.get("dispatch"),
            }
    res = routefile.resolve_dispatch(
        preferences, role=role, profile=profile, route=route, reason=reason, exclude_agents=exclude_agents,
        author_families=author_families, author_routes=author_routes,
        reviewer_notes=reviewer_notes,
        allow_review_exception=False,
        refusal_hop=bool(refusal_of),
        refused_routes=refused_routes,
        objective=scope_objective,
    )
    if depth[0] and res.error_code == "profile_unknown":
        return replace(res, error_message=f"This project's rules lead to {depth[0]}, a profile your preferences do not have"
                       + (f" ({depth[1]})." if depth[1] else "."),
                       error_fix="name a review profile you have with --profile, or a route with --route and --reason; "
                                 f"or define {depth[0]} in `pod models`"), None, None, None
    if words is None:
        return res, None, None, refusal_of

    def invalid(message: str, fix: str) -> tuple:
        return res, None, {"code": "review_exception_invalid", "message": message, "fix": fix}, None

    exceptional = res.review_fallback_reason or any(step.code == "claude_last_deferred" for step in res.trace)
    if res.ok and not exceptional:
        if res.role == "review" and route is not None and profile is None:
            if not words.strip():
                return invalid("The review exception is empty.", "pass the person's own --words")
            return res, {"kind": "words", "words": words}, None, None
        return invalid("This dispatch needs no reviewer exception.", "omit --words")
    if not (exceptional or any(step.code == "reviewer_agent_not_allowed" for step in res.trace)
            or res.error_code == "reviewer_agent_not_allowed"):
        return res, None, None, None
    res = routefile.resolve_dispatch(
        preferences, role=role, profile=profile, route=route, reason=reason, exclude_agents=exclude_agents,
        author_families=author_families, author_routes=author_routes,
        reviewer_notes=reviewer_notes,
        allow_review_exception=True,
        objective=scope_objective,
    )
    if res.ok and not words.strip():
        return invalid("The review exception is empty.", "pass the person's own --words")
    return res, {"kind": "words", "words": words} if res.ok else None, None, None


def _dry_run_dispatch(cwd: Path, objective: str | None, *, role: str | None = None, profile: str | None = None,
                      route: str | None = None, reason: str | None = None, exclude_agents: list[str] | None = None,
                      paths_: list[str] | None = None, commit: str | None = None, words: str | None = None,
                      worktree: str = "current",
                      spec: str | None = None) -> dict:
    """Read-only route resolution and worker-cap admission."""
    authors: set[str] = set()
    author_routes: set[str] = set()
    frozen: str | None = None
    notes: list[str] = []
    folded: State | None = None
    target: Path | None = None
    root: Path | None = None
    if objective:
        target, root, _, here = locate(cwd, objective)
        entries = log.read(target)
        if not entries:
            raise PodError("objective_unknown", f"There is no objective {target.stem}.", fix="run `pod status --all`")
        folded = guard(fold(entries), here)
    else:
        try:
            target, root, _, here = locate(cwd, None)
            entries = log.read(target)
            if entries:
                folded = guard(fold(entries), here)
        except PodError as exc:
            if exc.code.startswith("folder_") or exc.code == "orca_unknown":
                raise                    # an optional objective does not make an unknown folder workspace safe to ignore
    if folded is not None:
        _require_owner(folded)
        authors = folded.author_families()
        author_routes = folded.author_routes()
        notes = _reviewer_note_lines(folded)
    preferences = routefile.load()
    excluded = list(exclude_agents or ())
    scope_objective = folded.id if folded is not None else None
    admission = routefile.resolve_dispatch(
        preferences, role=role, profile=profile, route=route, reason=reason,
        exclude_agents=excluded, author_families=authors, author_routes=author_routes, reviewer_notes=notes,
        objective=scope_objective)
    refused_override: dict | None = None
    preview_note: str | None = None
    refusal_of: dict | None = None
    rules, depth, size = project.STRICT, (None, None), None
    if admission.error_code in ("role_held", "exclude_agent_implement"):    # the admission decision comes before Git and folder checks
        res = admission
    else:
        declared_paths = gitio.declared(paths_)
        match_paths = declared_paths
        plan_digest: str | None = None
        if folded is not None:
            if folder(folded):               # outside the swallow: a folder preview refuses like the start
                _folder_worktree(folded, worktree, commit)
                plan_digest = _plan_digest(spec)
            else:
                frozen = gitio.commit(root, commit or "HEAD")
                eff_role = role
                if eff_role is None and profile:
                    prof_obj = routefile.effective_profiles(preferences, objective=scope_objective).get(profile)
                    eff_role = prof_obj.role if prof_obj else None
                if eff_role == "review":
                    match_paths = _review_paths(root, folded, frozen, declared_paths, strict=False)
                    rules = _target_rules(root, folded, fetch=False)
                    if profile is None and route is None:
                        depth = _review_depth(root, folded, rules, frozen)
        res, _exception, refused_override, refusal_of = _resolve_review_dispatch(
            preferences, role=role, profile=profile, route=route, reason=reason, exclude_agents=excluded,
            author_families=authors, author_routes=author_routes, reviewer_notes=notes,
            words=words, state=folded, commit=frozen,
            paths_=match_paths, plan=plan_digest, objective=scope_objective, depth=depth,
        )
    if res.ok and refused_override is None:
        try:
            _check_worker_cap(preferences, res.role, target, folded)
            if res.role == "review" and folded is not None and not folder(folded):
                size = _first_review_size(root, folded, frozen, reason)
                preview_note = "; ".join(filter(None, (depth[1], _require_ready(root, folded, frozen, rules))))
        except PodError as exc:
            refused_override = exc.as_dict()
    ok = res.ok and refused_override is None
    active_paused = routefile.active_holds(preferences.paused_meta, agents=preferences.paused_agents)
    active_drained = routefile.active_holds(preferences.soft_drained_meta, agents=preferences.soft_drained_agents)
    output = {
        "dry_run": True,
        "pass": ok,
        "ok": ok,
        "role": res.role,
        "profile": res.profile,
        "mcp": res.mcp,
        "route": res.route if ok else None,
        "wire": {"agent": res.wire[0], "model": res.wire[1], "effort": res.wire[2]} if (ok and res.wire) else None,
        "author_families": list(res.author_families),
        "review_independence": res.review_independence if ok else None,
        **({"review_fallback_reason": res.review_fallback_reason} if ok and res.review_fallback_reason else {}),
        **({"claude_last_fallback": res.claude_last_fallback} if ok and res.claude_last_fallback else {}),
        **({"refusal_of": refusal_of} if ok and refusal_of else {}),
        "paused_agents": list(active_paused),
        "soft_drained_agents": list(active_drained),
        "role_holds": sorted(preferences.role_holds),
        "excluded_agents": sorted({item.strip() for item in excluded if item and item.strip()}),
        **(_reason_fields(res, size) if ok else {}),
        **({"note": preview_note} if ok and preview_note else {}),
        **({"reviewer_notes": list(res.reviewer_notes)} if res.reviewer_notes else {}),
        "trace": [{"route": step.route, "status": step.status, "code": step.code, "reason": step.reason}
                  for step in res.trace],
    }
    if refused_override is not None:
        output["refused"] = refused_override
    elif not res.ok:
        output["refused"] = {"code": res.error_code, "message": res.error_message, "fix": res.error_fix}
    return output


def _dispatch_run(writer, state: State, locks: ExitStack) -> str:
    run = state.objective.get("run")
    if not run:
        source = state.objective["source"]
        locks.enter_context(log.rebind_lock(shared=True))
        run = orca.run_create(f"{state.id}: {source.get('title') or source.get('text', '')}")
        locks.enter_context(log.run_lock(run))
        _require_owner(state, run=run)
        writer.append({"kind": "objective", "run": run})
    return run


def _ensure_new_child_parent(worktree: str | None, *, in_folder: bool, started: dict, root: Path | None) -> None:
    if worktree == "new-child" and not in_folder and root is not None:
        parent_warning = orca.ensure_worktree_parent(started, str(root))
        if parent_warning:
            print(f"pod: {parent_warning}", file=sys.stderr)


def _check_worker_cap(preferences: routefile.Preferences, role: str, target: Path | None, state: State | None,
                      *, writer=None, new_run_lock: ExitStack | None = None):
    try:
        return capacity.check(preferences, role, target, state)
    except PodError as exc:
        if exc.code == "worker_cap" and writer is not None:
            run = state.objective.get("run") or _dispatch_run(writer, state, new_run_lock)
            if not capacity.enqueue(run, role, target):
                exc.fix = "Pod could not record the wake request. Retry the dispatch when a worker finishes."
        raise


def dispatch(cwd: Path, objective: str | None, *, role: str | None = None, profile: str | None = None,
             title: str | None = None, spec: str | None = None, route: str | None = None,
             reason: str | None = None, exclude_agents: list[str] | None = None, dry_run: bool = False,
             paths_: list[str] | None = None, commit: str | None = None,
             context: list[str] | None = None, worktree: str | None = None, retry: str | None = None,
             name: str | None = None, tab_role: str | None = None, words: str | None = None,
             follow_up: str | None = None) -> dict:
    if follow_up:
        others = {"--role": role, "--profile": profile, "--route": route, "--reason": reason, "--exclude-agent": exclude_agents,
                  "--paths": paths_, "--context": context, "--retry": retry, "--name": name, "--tab-role": tab_role,
                  "--words": words, "--worktree": worktree}
        given = [flag for flag, value in others.items() if value is not None and value is not False]
        if given:
            raise PodError("follow_up_flags", f"A follow-up keeps {follow_up}'s role, profile, route, worktree and paths; "
                           f"{', '.join(given)} cannot change them.",
                           fix="drop those flags, or dispatch fresh work when the job or profile changes")
    tab_role = _validate_tab_role(tab_role)
    if worktree is not None and not worktree.strip():
        raise PodError("worktree_invalid", "--worktree was given an empty selector.",
                       fix="omit --worktree for this worktree, or name a selector such as new-child or path:<dir>")
    worktree = "current" if worktree is None else worktree
    if dry_run:
        if follow_up:
            target, root, _, here = locate(cwd, objective)
            state = guard(fold(log.read(target)), here)
            if not state.entries:
                raise PodError("objective_unknown", f"There is no objective {target.stem}.", fix="run `pod status --all`")
            _require_owner(state)
            if state.closed:
                raise PodError("objective_closed", f"Objective {state.id} is closed or dropped.", fix="open a new objective")
            try:
                return _follow_up(None, target, root, state, follow_up, title=title, spec=spec, commit=commit)
            except PodError as exc:
                return {"dry_run": True, "pass": False, "ok": False, "follows": follow_up, "refused": exc.as_dict()}
        return _dry_run_dispatch(cwd, objective, role=role, profile=profile, route=route, reason=reason,
                                 exclude_agents=exclude_agents, paths_=paths_, commit=commit, words=words,
                                 worktree=worktree, spec=spec)
    target, root, _, here = locate(cwd, objective)
    with _write_objective(target) as (writer, state), ExitStack() as new_run_lock:
        guard(state, here)
        _require_owner(state)
        if state.closed:
            raise PodError("objective_closed", f"Objective {state.id} is closed or dropped.", fix="open a new objective")
        if retry:
            settled = _settle_start(writer, state, retry, root=root, repository=target.parent.name)
            return settled if state.result(retry) else _submitted(settled)
        if follow_up:
            return _submitted(_follow_up(writer, target, root, state, follow_up, title=title, spec=spec, commit=commit))
        if (role is None and profile is None) or (role is not None and role not in ROLES) or not (title or "").strip() or not spec:
            raise PodError("dispatch_incomplete", "A dispatch needs a role (or profile), a title and the task text.",
                           fix="pass --role implement|review|investigate (or --profile NAME), --title and --spec or --spec-file")
        preferences = routefile.load()
        excluded = list(exclude_agents or ())
        admission = routefile.resolve_dispatch(preferences, role=role, profile=profile, route=route, reason=reason,
                                               exclude_agents=excluded, objective=state.id)
        if admission.error_code in ("role_held", "exclude_agent_implement"):    # the admission decision comes before anything else is checked
            raise PodError(admission.error_code, admission.error_message, fix=admission.error_fix)
        authors = state.author_families()
        author_routes = state.author_routes()
        in_folder = folder(state)
        if in_folder:
            worktree = _folder_worktree(state, worktree, commit)
        base = None if in_folder else gitio.commit(root, commit or "HEAD")
        notes = _reviewer_note_lines(state)
        paths_ = gitio.declared(paths_)
        context = gitio.declared(context, keep_root=True)
        match_paths = paths_
        plan_digest = _plan_digest(spec) if in_folder else None
        trees: dict = {}
        rules, depth, size = project.STRICT, (None, None), None
        if not in_folder:
            eff_role = role
            if eff_role is None and profile:
                prof_obj = routefile.effective_profiles(preferences, objective=state.id).get(profile)
                eff_role = prof_obj.role if prof_obj else None
            if eff_role == "review":
                rules = _target_rules(root, state)
                match_paths = _review_paths(root, state, base, paths_, strict=False, trees=trees)
                if profile is None and route is None:
                    depth = _review_depth(root, state, rules, base)
        res, exception, refused_override, refusal_of = _resolve_review_dispatch(
            preferences, role=role, profile=profile, route=route, reason=reason, exclude_agents=excluded,
            author_families=authors, author_routes=author_routes, reviewer_notes=notes,
            words=words, state=state, commit=base,
            paths_=match_paths, plan=plan_digest, depth=depth,
        )
        if refused_override is not None:
            raise PodError(refused_override["code"], refused_override["message"], fix=refused_override.get("fix"))
        if not res.ok:
            raise PodError(res.error_code or "no_eligible_route", res.error_message or "No route is eligible.",
                           fix=res.error_fix)
        role = res.role
        explicit_route = route is not None
        route = res.route
        counts = _check_worker_cap(preferences, role, target, state, writer=writer, new_run_lock=new_run_lock)
        auto_round_claim, corrects, ready_note = None, [], None
        if role == "review":
            auto_round_claim = _refuse_at_cap(state, target, preferences, root, base, trees=trees)
        if role == "review" and in_folder:
            pass                    # a plan review reads the task text; there is no commit or change to bind it to
        elif role == "review":
            paths_ = _review_paths(root, state, base, paths_, strict=True, trees=trees)
            corrects = [row["id"] for row in proof.open_required(root, state, base, trees=trees)]
            size = _first_review_size(root, state, base, reason, trees=trees)
            ready_note = _require_ready(root, state, base, rules)
        elif role == "implement":
            live = _live(state)
            target_wt = None if worktree.startswith("new-") else (str(root) if worktree in ("current", f"path:{root}") else worktree)
            for other in state.assignments.values():
                if other["role"] != "implement" or other["id"] not in live:
                    continue
                if live.get(other["id"]) is False and not other.get("follows"):
                    continue
                retry_fix = (f"run `pod dispatch --retry {other['id']}` to settle whether it started"
                             if not other.get("dispatch")
                             else f"inspect {other['id']} ({other['dispatch']}) in Orca and settle it with `pod accept {other['id']}`"
                             if live.get(other["id"]) is None
                             else f"settle {other['id']} first with `pod accept {other['id']} --integrated COMMIT` or `--discarded`"
                             if live.get(other["id"]) is False else None)
                if gitio.overlap(paths_, other.get("paths") or []):
                    raise PodError("paths_overlap", f"Assignment {other['id']} is not settled and may change the same files.",
                                   fix=retry_fix or f"wait for {other['id']}, stop it through Orca, or declare paths that do not overlap")
                other_raw = other.get("worktree") or "current"
                other_wt = None if other_raw.startswith("new-") else (str(root) if other_raw in ("current", f"path:{root}") else other_raw)
                if target_wt is not None and other_wt == target_wt:
                    raise PodError("worktree_busy", f"Assignment {other['id']} already holds this worktree.",
                                   fix=retry_fix or f"wait for {other['id']}, stop it through Orca, or pass --worktree new-child")
        run = _dispatch_run(writer, state, new_run_lock)
        ident = state.next_id("a", state.assignments)
        route_skips = _route_skips(res.trace)
        coordinator = results.observed_coordinator()
        resolved_profile = routefile.effective_profiles(preferences, objective=state.id).get(res.profile) if res.profile else None
        assignment = {"kind": "assignment", "id": ident, "role": role, "title": title, "paths": paths_, "base": base,
                      "route": route, "request": orca.request_id(target.parent.name, state.id, ident, 1), "worktree": worktree,
                      **({"explicit_route": True} if explicit_route else {}),
                      **({"profile": res.profile, "mcp": res.mcp, "profile_routes": list(res.profile_routes)} if res.profile else {}),
                      **({"refusal_routes": list(resolved_profile.refusal_routes)}
                         if refusal_of and resolved_profile and resolved_profile.refusal_routes else {}),
                      **({"pinned": res.pinned} if res.pinned else {}),
                      **({"tab_role": tab_role} if tab_role else {}),
                      **({"coordinator": coordinator} if coordinator else {}),
                      "browser_scope": routefile.browser_scope(resolved_profile),
                      "route_skips": route_skips,
                      **_reason_fields(res, size),
                      **({"context": context} if context else {}),
                      **({"corrects": corrects} if corrects else {}),
                      **({"plan": plan_digest} if role == "review" and in_folder and plan_digest else {}),
                      **({"author_families": sorted(authors)} if role == "review" else {}),
                      **({"auto_round": auto_round_claim} if auto_round_claim else {}),
                      **({"review_exception": exception} if exception else {}),
                      **({"refusal_of": refusal_of} if refusal_of else {}),
                      **({"requested_review_fallback_reason": res.review_fallback_reason}
                         if res.review_fallback_reason else {}),
                      **({"requested_claude_last_fallback": res.claude_last_fallback}
                         if res.claude_last_fallback else {})}
        text = packet(state, assignment, spec)
        assignment["packet"] = hashlib.sha256(text.encode()).hexdigest()
        writer.append(assignment)
        selector = (state.objective["workspace_id"] if in_folder else f"path:{root}") if worktree == "current" else worktree
        task_title = _task_title(res.profile, role, route, state.id, ident, title)
        tab_title = _tab_title(res.profile, role, route, title,
                               in_folder=in_folder, flagged=bool(exception), tab_role=tab_role)
        create_request = orca.task_request_id(target.parent.name, state.id, ident, 1)
        new_from = (str(gitio.main_checkout(root)), state.objective.get("branch") or gitio.branch(root) or base) if worktree.startswith("new-") else None
        display_name = ((name or "").strip() or _worktree_display_name(title, ident)) if new_from else name
        wt_name = _worktree_slug(display_name, ident) if new_from and display_name else None
        try:
            started = orca.start(run=run, spec=text,
                                 title=task_title,
                                 tab_title=tab_title,
                                 worktree=selector,
                                 route=res.wire, request=assignment["request"],
                                 create_request=create_request,
                                 name=display_name, worktree_name=wt_name,
                                 new_from=new_from)
        except PodError as exc:
            if exc.code == "orca_unknown":
                exc.fix = f"run `pod dispatch --retry {ident}`; it reads what Orca did and never starts a second worker"
            else:
                writer.append({"kind": "assignment", "id": ident, "void": True, "refused": exc.code})
            raise
        if not started.get("dispatch") or started.get("state") == "failed":
            if not started.get("dispatch"):
                orca.fail_unused_task(run, started["task"])
            reason = " ".join(orca.failure(started["dispatch"]).split())[:300] if started.get("dispatch") else ""
            writer.append({"kind": "assignment", "id": ident, "void": True, "refused": "start failed",
                           "task": started["task"], "dispatch": started.get("dispatch")})
            if started.get("dispatch"):
                capacity.wake(settled=(started["dispatch"],))
            raise PodError("start_failed", f"Orca started no worker for {ident}: {reason or 'it gave no reason'}",
                           fix="correct what Orca reported, then dispatch the work again as a new assignment")
        if role == "review" and started.get("dispatch") in state.implement_dispatches():
            writer.append({"kind": "assignment", "id": ident, "void": True, "refused": "same_session_review",
                           "task": started["task"], "dispatch": started["dispatch"]})
            raise PodError("same_session_review",
                           "A review must run in a separate fresh session from the implementer.",
                           fix="dispatch the review in a fresh worker session")
        result = _started(writer, ident, started, route, resolution=res, authors=authors,
                          primary_agent=preferences.review_agents[0] if preferences.review_agents else None,
                          refusal_of=refusal_of, size=size)
        capacity.wake(started=run, role=role, counts=counts, preferences=preferences)
        _ensure_new_child_parent(worktree, in_folder=in_folder, started=started, root=root)
        note = _rename_worker_tab(run, state, ident, started, profile=res.profile, role=role,
                                  requested_route=route,
                                  effective_route=routefile.canonical_effective(started.get("effective")) or route,
                                  title=title, flagged=bool(exception), tab_role=tab_role)
        if size is not None:
            result["changed_files"] = size
        if notes := [text for text in (note, depth[1], ready_note) if text]:
            result["note"] = "; ".join(notes)
        return _submitted(result, withheld=started.get("withheld", False))


def _log_name(target: Path) -> str:
    """An objective's identity on this host: its log's namespace and objective id; the id alone is not unique."""
    return f"{target.parent.name}/{target.stem}"


def _counts(entry: dict) -> bool:
    """A review fact that counts toward the two-round rule: a verdict from a completed review that changed nothing
    and ran apart from the implementer."""
    return (entry.get("kind") == "fact" and entry.get("fact") == "review" and entry.get("verdict") in ("pass", "fail")
            and not entry.get("wrote") and not entry.get("same_session") and entry.get("completed", True))


def _history(entries: list[dict]) -> list[tuple[str, str | None, str | None]]:
    """How an objective stood after each entry, where that changed: (at, when it ended or None while open, the
    verdict of its last counting review so far). Replayed once per log, so a later record never rewrites what an
    objective was when another opened."""
    state, rows, ended, verdict = State(entries=entries), [], None, None
    for entry in entries:
        apply(state, entry)
        if _counts(entry):
            verdict = entry["verdict"]
        now = entry.get("at") or ""
        if entry.get("kind") in ("objective", "criterion", "effect"):     # nothing else opens or ends an objective
            ended = (ended or now) if (state.dropped or state.closed) else None
        if not rows or rows[-1][1:] != (ended, verdict):
            rows.append((now, ended, verdict))
    return rows


def _as_of(rows: list[tuple[str, str | None, str | None]], at: str) -> tuple[str | None, str | None]:
    """(when it had ended, its last counting verdict) as the objective stood when another opened at time `at`.

    Entries stamped in that same second count only up to the one that ended it: the two logs cannot say which came
    first within a second, so a record made after its end never undoes a link the opening could have seen."""
    found = (None, None)
    for when, ended, verdict in rows:
        if when > at or (when == at and found[0] is not None):
            break
        found = (ended, verdict)
    return found


def _issue_key(source: dict) -> tuple[str, object] | None:
    if source.get("kind") != "issue":
        return None
    return str(source.get("repository") or "").lower(), source.get("number")     # GitHub names ignore case


def _lineage(state: State, target: Path) -> list[tuple[str, State]]:
    """The line of work this objective is on, itself first, each with its log name.

    An objective continues the one it names with `--continues` (an objective id in its own log namespace; a name
    with no log there joins nothing, and nothing is inferred for it). One that names none continues its issue's
    latest objective that had ended when it opened (the same second included), as that objective stood then: when
    its last counting review had failed, or when it had no review and continued another itself. An objective that
    ended on a pass passes nothing on, one with no review passes on only what it carried, and an objective never
    continues one that continues it. A line is every objective joined by continuing, upstream and downstream, so
    each objective of it sees the same count. Objectives open at the same time on one issue and not joined are
    separate items, a folder objective is only itself, and a log that cannot be listed or read joins nothing."""
    found = [(_log_name(target), state)]
    if folder(state):
        return found
    logs, histories = {target: state}, {}
    if _issue_key(state.objective.get("source") or {}) is not None:
        try:
            histories[target] = _history(state.entries)
        except Exception:                        # its own history cannot be replayed: it counts alone
            return found
    try:
        every = log.every()
    except OSError:
        every = []
    for path in every:
        if path == target:
            continue
        try:
            other = fold(log.read(path))
            if other.entries and not folder(other):
                other.objective["source"], other.entries[0]["at"]        # a log missing these joins nothing
                if _issue_key(other.objective["source"]) is not None:
                    histories[path] = _history(other.entries)            # and so does one that cannot be replayed
                logs[path] = other
        except Exception:                        # another objective's damaged log never breaks this count
            continue
    parent: dict[Path, Path | None] = {}
    for path, other in logs.items():
        named = other.objective.get("continues")
        if named:
            candidate = path.parent / f"{named}.jsonl" if log.NAME.fullmatch(str(named)) else None
            parent[path] = candidate if candidate in logs and candidate != path else None
    upstream: dict[Path, set[Path]] = {}         # what each objective continues by name, transitively
    for path in logs:
        seen, step = set(), parent.get(path)
        while step is not None and step not in seen:
            seen.add(step)
            step = parent.get(step)
        upstream[path] = seen
    by_issue: dict[tuple, list[Path]] = {}
    for path, other in logs.items():
        key = _issue_key(other.objective.get("source") or {})
        if key is not None:
            by_issue.setdefault(key, []).append(path)
    def latest_ended(path: Path) -> tuple[Path, str | None] | None:
        """The issue's objective that had ended last when `path` opened, and its last counting verdict then."""
        key = _issue_key(logs[path].objective.get("source") or {})
        if key is None:
            return None
        opened, best = logs[path].entries[0]["at"], None
        for other in by_issue[key]:
            if other == path or path in upstream[other]:
                continue
            ended, verdict = _as_of(histories[other], opened)
            if ended is not None and (best is None or (ended, str(other)) > best[:2]):
                best = (ended, str(other), other, verdict)
        return None if best is None else (best[2], best[3])

    for start in logs:                           # resolved without recursion: a long line is as cheap as a short one
        stack, waiting = [start], {start}
        while stack:
            path = stack[-1]
            if path in parent:
                stack.pop()
                waiting.discard(path)
                continue
            found_ = latest_ended(path)
            if found_ is None or found_[1] == "pass":
                parent[path] = None
            elif found_[1] == "fail":
                parent[path] = found_[0]
            elif found_[0] in parent:            # no review: it passes on only what it carried, never this one
                parent[path] = found_[0] if parent[found_[0]] not in (None, path) else None
            elif found_[0] in waiting:
                parent[path] = None
            else:
                stack.append(found_[0])
                waiting.add(found_[0])
    joined: dict[Path, set[Path]] = {path: set() for path in logs}
    for path, step in parent.items():
        if step is not None:
            joined[path].add(step)
            joined[step].add(path)
    line, todo = {target}, [target]
    while todo:
        for near in joined[todo.pop()] - line:
            line.add(near)
            todo.append(near)
    return found + [(_log_name(path), logs[path]) for path in sorted(line - {target})]


def _person_decision(entry: dict) -> bool:
    return entry.get("fact") == "decision" and bool(str(entry.get("words") or "").strip())


def _uncounted(state: State, target: Path, pending: list[dict] | tuple = (),
               line: list[tuple[str, State]] | None = None) -> tuple[dict[str, str], bool]:
    """Failed reviews no reset cleared, as {identity: reviewed target}, and whether the re-scope was used.

    `pending` are entries this call is about to append; they get the numbers the log will give them. `line` is the
    line of work (`_lineage`) when the caller already read it. An automatic
    round started before a re-scope belongs to the rounds before the cut, so its later failure is not counted."""
    failures: dict[str, tuple[str, str, int, str]] = {}
    cleared: set[str] = set()
    unnamed: list[tuple[str, dict]] = []
    rescoped = False
    for name, one in line or _lineage(state, target):
        entries = list(one.entries)
        if one is state:
            entries += [{**entry, "n": len(one.entries) + offset, "at": "~"} for offset, entry in enumerate(pending)]
        automatic: set[str] = set()          # this log's automatic-round reviews so far
        before_cut: set[str] = set()         # those of them started before its re-scope
        for entry in entries:
            if entry.get("kind") == "assignment" and entry.get("auto_round"):
                automatic.add(entry["id"])
            if entry.get("kind") != "fact":
                continue
            if _counts(entry) and entry["verdict"] == "fail":
                if entry.get("reviewer") in before_cut:
                    continue
                plan = (one.assignments.get(entry.get("reviewer")) or {}).get("plan")
                failures[f"{name}#{entry['n']}"] = (entry.get("commit") or plan or f"{name}:{entry.get('reviewer')}",
                                                    name, entry["n"], entry.get("at") or "")
            elif entry.get("fact") == "scope" and entry.get("review_reset"):
                rescoped = True
                before_cut |= automatic
                cleared.update(entry.get("cleared") or ())
            elif entry.get("fact") == "delegated" and entry.get("answer") in ("one-more-round", "scope"):
                cleared.update(entry["cleared"])
            elif _person_decision(entry):
                if "cleared" in entry:
                    cleared.update(entry["cleared"])
                else:
                    unnamed.append((name, entry))
    for ident, entry in unnamed:         # recorded before decisions named what they cleared: what came strictly before
        cleared.update(key for key, (_, owner, n, at) in failures.items()
                       if (n < entry["n"] if owner == ident else at < (entry.get("at") or "")))
    return {key: row[0] for key, row in failures.items() if key not in cleared}, rescoped


def _auto_round_allowance(state: State, target: Path,
                          line: list[tuple[str, State]] | None = None) -> dict | None:
    """The line of work's automatic allowance, if granted or given up (free, pending, spent or not_allowed)."""
    for name, one in line or _lineage(state, target):
        auto_rounds = one.of("auto_round")
        if not auto_rounds:
            continue
        grant = auto_rounds[-1]
        fact_key = f"{name}#{grant['n']}"
        if grant.get("not_allowed"):
            return {"status": "not_allowed", "fact": fact_key, "objective": one.id}
        if one is not state:
            # An automatic round granted on another objective of this line of work uses the line's allowance
            # without letting this objective dispatch under that grant or inherit a pending review from it.
            return {"status": "spent", "fact": fact_key, "objective": one.id}
        pending_ident: str | None = None
        for row in state.assignments.values():
            if row.get("role") != "review" or row.get("auto_round") != fact_key:
                continue
            if row.get("void"):
                continue
            done = state.result(row["id"])
            if done is None:
                if pending_ident is None:
                    pending_ident = row["id"]
                continue
            if done.get("decision") in ("discarded", "refused"):
                continue
            return {"status": "spent", "fact": fact_key, "objective": state.id}
        if pending_ident is not None:
            return {"status": "pending", "fact": fact_key, "assignment": pending_ident, "objective": state.id}
        return {"status": "free", "fact": fact_key, "objective": state.id}
    return None


def _passed_last(state: State, target: Path, root: Path, candidate: str | None = None, *, trees: dict | None = None,
                 line: list[tuple[str, State]] | None = None) -> bool:
    """Whether the newest counting review of the line of work passed after every failed one and nothing is open.

    After a failed one means dispatched after it and recorded after it; between two logs a shared second proves
    neither. Nothing may be open on the commit that review read, since a later merge may touch a corrected file, or
    else on the candidate (HEAD when none is given), since that review may have read another branch. Both are judged
    over the reviews of the whole line in time order, so one in this log can close a finding of another. A
    carried pass is the coordinator's own record and opens nothing, and a folder review read no commit."""
    rows, reviews, waivers = [], [], []
    for name, one in line or _lineage(state, target):
        begun: dict[str, dict] = {}              # each assignment as first recorded, at its dispatch
        now = ""                                 # never runs back within a log, whose own order is certain
        for entry in one.entries:
            now = max(now, entry.get("at") or "")
            if entry.get("kind") == "assignment":
                begun.setdefault(entry["id"], entry)
            elif entry.get("fact") == "waiver":
                waivers.append({**entry, "finding": f"{name}#{entry['finding']}"})
            elif entry.get("fact") == "review":  # a finding's id is unique only within its log
                reviews.append((now, name, entry["n"], {
                    **entry, "findings": [{**row, "id": f"{name}#{row['id']}"} for row in entry.get("findings", [])],
                    "marks": [{**row, "finding": f"{name}#{row['finding']}"} for row in entry.get("marks") or []]}))
            if _counts(entry) and not (entry.get("carried") and entry["verdict"] == "pass"):
                rows.append((name, begun.get(entry.get("reviewer"), entry), entry))
    if not rows:
        return False
    owner, asked, last = max(rows, key=lambda row: (row[2].get("at") or "", row[2]["n"]))
    if last["verdict"] != "pass" or not last.get("commit"):
        return False
    for name, began, review in rows:
        key = "n" if name == owner else "at"
        if review["verdict"] == "fail" and not all(one.get(key) and two.get(key) and one[key] < two[key]
                                                   for one, two in ((began, asked), (review, last))):
            return False
    ordered = [{**row[3], "n": index} for index, row in enumerate(sorted(reviews, key=lambda row: row[:3]), 1)]
    whole, trees = State(objective=state.objective, facts=[*ordered, *waivers]), {} if trees is None else trees
    return (not proof.open_required(root, whole, last["commit"], trees=trees)
            or not proof.open_required(root, whole, candidate or gitio.commit(root), trees=trees))


def _review_point(state: State, target: Path, preferences: routefile.Preferences, root: Path,
                  candidate: str | None = None, *, trees: dict | None = None) -> tuple[dict, list[str], dict | None]:
    """Review counts, failed review ids awaiting a person decision, and any automatic allowance.

    A round is a distinct reviewed target (a commit, or a folder review's plan) that a review failed; two
    reviewers failing the same commit are one round. A review that covers nothing (the reviewer wrote, ran in
    the implementer's session or did not complete) never counts, and neither does one with no verdict, which
    has no review fact at all. A reset names the failed reviews it cleared, so the count never depends on the
    order facts replay in: a `scope` recorded at the cap carries `review_reset` and clears them, once per line of
    work (`_lineage`); a statement that nothing can be cut uses it up and clears none. Independently of it, before
    or after, an `auto_round` fact (when enabled by the person, once per line of work) allows one review
    assignment at the cap (re-usable only if void, discarded or a provider refusal; spent by any other recorded
    result). A person's decision at the cap or a verified one-more-round clears the failures.
    At the cap the allowance has the status `passed` while the next review may start anyway (`_passed_last`).
    """
    trees = {} if trees is None else trees
    line = _lineage(state, target)       # every log of the line is read once for this answer
    uncounted, rescoped = _uncounted(state, target, line=line)
    allowance = _auto_round_allowance(state, target, line=line)
    ungranted = preferences.status == "ok" and preferences.review_auto_round and allowance is None
    failed = len(set(uncounted.values()))
    at_cap = not state.closed and failed >= preferences.review_cap
    rounds = {
        "failed": failed,
        "cap": preferences.review_cap,
        "rescope_left": 0 if rescoped else 1,
        "auto_round_left": 1 if at_cap and ungranted else 0,
    }
    if not at_cap:
        return rounds, [], None
    if _passed_last(state, target, root, candidate, trees=trees, line=line):
        return rounds, [], {"status": "passed"}
    if not rescoped or rounds["auto_round_left"] or (allowance and allowance["status"] in ("free", "pending")):
        return rounds, [], allowance
    failures = sorted(uncounted)
    # Split (until a later scope on this objective carries it out) and historically recorded park answer without resetting the count.
    last_scope = max((row["n"] for row in state.of("scope")), default=-1)
    if any(row.get("failed_reviews") == failures
           and not (row.get("answer") == "split" and last_scope > row["n"])
           for row in state.of("delegated")):
        return rounds, [], allowance
    return rounds, failures, allowance


def _passed_paths(root: Path, state: State, candidate: str | None, *, trees: dict | None = None) -> list[str]:
    """The candidate's changed paths a review covers and no open required finding touches."""
    against = candidate and (gitio.merge_base(root, candidate, f"origin/{state.objective['target']}")
                             or gitio.merge_base(root, candidate, state.objective["target"]))
    if not against:
        return []
    reviews = {review["n"]: review for review in state.of("review")}
    cover = proof.coverage(root, state, candidate, against, trees=trees)
    covered, blocked = set(cover["covered"]), set()
    for row in proof.open_required(root, state, candidate, trees=trees):
        review = reviews[row["review"]]
        at = proof.finding_paths(root, review, trees=trees)[row["path"]] if row.get("path") else None
        # A location that is no file of the change, such as "src/" or "a.py: pay()", may mean any of them.
        blocked.update([at] if at in review["paths"] or at in cover["changed"] else covered)
    return sorted(covered - blocked)


def _refuse_at_cap(state: State, target: Path, preferences: routefile.Preferences, root: Path,
                   candidate: str | None, *, trees: dict | None = None) -> str | None:
    trees = {} if trees is None else trees
    rounds, pending, allowance = _review_point(state, target, preferences, root, candidate, trees=trees)
    failed, cap = rounds["failed"], rounds["cap"]
    if failed < cap or (allowance and allowance["status"] == "passed"):
        return None
    rescope = 'record `pod record --scope "<what was cut>"` (the one re-scope left)'
    if allowance is not None:
        if allowance["status"] == "free":
            return allowance["fact"]
        if allowance["status"] == "pending":
            ident = allowance["assignment"]
            raise PodError(
                "review_cap",
                f"Reviews failed {failed} rounds on this work (cap {cap}); the automatic round's review "
                f"({ident}) is still running.",
                fix=f"the automatic round's review ({ident}) is still running; wait for it to finish and "
                    f"accept it (`pod accept {ident}`), or settle it as void before retrying"
                    + (f"; or cut the job, still meeting j3w1's words, and {rescope}" if rounds["rescope_left"] else ""),
            )
    passed = _passed_paths(root, state, candidate, trees=trees)
    ways = ("split the job into smaller ones, or cut it to the parts that passed ("
            + (", ".join(passed) if passed else "no path has passed in this objective yet") + ")")
    decide = ("send it to j3w1 as a decision with options, record the wait with `pod record --wait owner:<card id>` and "
              "the answer with `pod record --decision \"…\" --words \"<j3w1's words>\"`")
    automatic = ('use the one automatic extra round: '
                 '`pod record --auto-round --why "<what was corrected>"`, '
                 'or if the project forbids it here record `pod record --auto-round-not-allowed "<why>"`')
    if rounds["auto_round_left"]:
        if rounds["rescope_left"]:
            fix = f"{automatic}; or {ways}, still meeting j3w1's words, and {rescope}; or {decide}"
        else:
            fix = f"{automatic}; or {ways}: the re-scope was used, so only j3w1 decides ({decide})"
    elif rounds["rescope_left"]:
        fix = (f"{ways}, still meeting j3w1's words, and {rescope}; or {decide}"
               "; or, when nothing can honestly be cut, first record `pod record --nothing-to-cut \"<why>\"`, which gives up "
               "the re-scope and opens the decision, then ask j3w1 (a card already open does not pick it up: ask again "
               "with the next --revision)")
    elif pending and preferences.authorization_verifier:
        fix = (f"{ways}: {decide}, or during a verified away window record the approved card with "
               "`pod record --delegated one-more-round --card REF` (or `split`)")
    elif allowance and allowance["status"] == "spent":
        fix = f"{ways}: the re-scope and automatic extra round were used, so only j3w1 decides: {decide}"
    elif allowance and allowance["status"] == "not_allowed":
        fix = f"{ways}: the re-scope was used and the automatic extra round is not allowed here, so only j3w1 decides: {decide}"
    else:
        fix = f"{ways}: the re-scope was used, so only j3w1 decides: {decide}"
    raise PodError("review_cap", f"Reviews failed {failed} rounds on this work (cap {cap}).", fix=fix)


FRESH = "dispatch the next step as fresh work (`pod dispatch --role …` or `--profile …`)"


def _follow_up(writer, target: Path, root: Path, state: State, parent_id: str, *, title: str | None, spec: str | None,
               commit: str | None) -> dict:
    """Send the next step of the same investigation or builder fix to the worker that did the last one."""
    parent = state.assignments.get(parent_id)
    if not parent or parent.get("void") or not parent.get("dispatch"):
        raise PodError("assignment_unknown", f"There is no started assignment {parent_id} to follow up.",
                       fix="run `pod status` for the ids")
    if parent["role"] == "review":
        raise PodError("follow_up_review", f"{parent_id} is a review; a review never follows up.",
                       fix="for a correction, commit the fixes and dispatch a fresh review of the changed paths")
    if parent["role"] not in ("investigate", "implement"):
        raise PodError("follow_up_role", f"{parent_id} has role {parent['role']}; only investigate and implement work follow up.",
                       fix=FRESH)
    if not spec:
        raise PodError("dispatch_incomplete", "A follow-up needs the task text.", fix="pass --spec or --spec-file")
    role = parent["role"]
    if role == "implement" and commit is not None:
        raise PodError("follow_up_flags", f"An implement follow-up starts from {parent_id}'s accepted HEAD, not --commit.",
                       fix="omit --commit, or dispatch a fresh implement assignment")
    newest = parent_id
    while True:
        newer = [row["id"] for row in state.assignments.values() if row.get("follows") == newest and not row.get("void")]
        if not newer:
            break
        newest = newer[-1]
    if newest != parent_id:
        # Orca sends mail for an earlier Dispatch of a chain to its newest one, so only the newest step is followed.
        latest = state.assignments[newest]
        latest_done = state.result(newest) if role == "implement" else None
        if role == "implement" and not latest.get("dispatch"):
            fix = f"run `pod dispatch --retry {newest}` to settle whether it started"
        elif role == "implement" and latest_done is None:
            fix = f"wait for {newest} to finish and settle it with `pod accept {newest}`"
        elif role == "implement" and latest_done.get("decision") == "discarded":
            fix = f"{newest} was discarded; dispatch a fresh implement assignment"
        else:
            fix = f"follow up the newest step of this job: `pod dispatch --follow-up {newest}`"
        raise PodError("follow_up_superseded", f"{newest} is a later step of {parent_id}'s job.", fix=fix)
    head: str | None = None
    if role == "implement":
        if folder(state):
            raise PodError("follow_up_base", "A folder workspace has no Git checkout; a builder follow-up needs a Git worktree.",
                           fix=FRESH)
        done = state.result(parent_id)
        if not done:
            raise PodError("follow_up_owner", f"{parent_id} has not been accepted yet.",
                           fix=f"wait for {parent_id} to report if still running, then accept it with `pod accept {parent_id} --integrated COMMIT`")
        if done.get("decision") != "integrated" or done.get("contained") is not True or not done.get("integrated_at"):
            why = (f"was {done.get('decision')}, not integrated" if done.get("decision") != "integrated"
                   else "was not contained unchanged at its accepted commit")
            fix = ("dispatch a fresh implement assignment" if done.get("decision") == "discarded"
                   else "reconcile the worktree, then dispatch a fresh implement assignment")
            raise PodError("follow_up_owner", f"{parent_id} {why}.", fix=fix)
        unsettled = [row for row in state.assignments.values()
                     if row["id"] != parent_id and row["role"] in ("implement", "review")
                     and not row.get("void") and not state.result(row["id"])]
        if unsettled:
            unknown = [row["id"] for row in unsettled if not row.get("dispatch")]
            names = ", ".join(row["id"] for row in unsettled)
            fix = (f"run `pod dispatch --retry {unknown[0]}` to settle whether it started" if unknown
                   else f"wait for {names} to finish and settle each with `pod accept <id>`")
            raise PodError("follow_up_busy", f"Cannot follow up {parent_id} while {names} is unsettled.", fix=fix)
        impls = [row["id"] for row in state.assignments.values() if row["role"] == "implement" and not row.get("void")]
        if impls[-1] != parent_id:
            newer_done = state.result(impls[-1]) or {}
            fix = (f"{impls[-1]} was discarded; dispatch a fresh implement assignment"
                   if newer_done.get("decision") == "discarded"
                   else f"follow up {impls[-1]} if it was integrated, or dispatch a fresh implement assignment")
            raise PodError("follow_up_owner", f"{parent_id} is not the newest implement assignment ({impls[-1]} came after it).",
                           fix=fix)
        if any((state.merged(effect) and effect["outcome"]["n"] > done["n"])
               or (effect["outcome"] is None and effect["intent"]["n"] > done["n"])
               for effect in state.merges()):
            raise PodError("follow_up_owner", f"A merge was recorded after {parent_id} was accepted.",
                           fix="reconcile delivery state, or dispatch a fresh implement assignment")
        if (parent.get("worktree") or "current") != "current" or str(root) != state.objective.get("worktree"):
            raise PodError("follow_up_base", f"{parent_id} can only be followed up in the objective's own worktree (current).",
                           fix="run from the objective's own worktree, or dispatch a fresh implement assignment")
        if dirty := gitio.dirty(root, untracked=True):
            raise PodError("follow_up_base", f"The worktree is not clean ({', '.join(dirty[:5])}).",
                           fix="find out whose changes these are; nothing is sent until the tree is clean at the accepted commit")
        head = gitio.commit(root, "HEAD")
        if head != done["integrated_at"]:
            raise PodError("follow_up_base", f"HEAD is {head[:12]}, not {done['integrated_at'][:12]} where {parent_id} was accepted.",
                           fix=f"find out whose commits moved HEAD away from {done['integrated_at'][:12]}; nothing is sent until HEAD is at the accepted commit, or dispatch a fresh implement assignment")
    effective = state.effective_route(parent)
    preferences = routefile.load()
    routefile.check_follow_up(preferences, effective, profile=parent.get("profile"), objective=state.id, role=role)
    counts = _check_worker_cap(preferences, role, target, state, writer=writer)
    route = effective if routefile.ROUTE.fullmatch(effective) else parent["route"]
    run = state.objective["run"]
    task = orca.tasks(run).get(parent["task"]) or {}
    if task.get("status") not in ("completed", "failed") or not task.get("report"):
        # Mail to a worker that is still working joins its current turn and makes no Task, so nothing could be recorded.
        raise PodError("follow_up_busy", f"{parent_id} has not reported yet (Orca says {task.get('status')}"
                       f"{', with no report' if task.get('status') in ('completed', 'failed') else ''}).",
                       fix=f"wait for Orca to wake you with {parent_id}'s report, then follow up")
    base = head if role == "implement" else (None if folder(state) else gitio.commit(root, commit or "HEAD"))
    if writer is None:
        return {"dry_run": True, "pass": True, "ok": True, "follows": parent_id,
                "role": role, "profile": parent.get("profile"), "route": route}
    worktree, paths_ = parent.get("worktree") or "current", parent.get("paths") or []
    ident = state.next_id("a", state.assignments)
    title = (title or "").strip() or parent["title"]
    assignment = {"kind": "assignment", "id": ident, "role": role, "title": title, "paths": paths_, "base": base,
                  "route": route, "request": orca.request_id(target.parent.name, state.id, ident, 1), "worktree": worktree,
                  "follows": parent_id,
                  **({"explicit_route": True} if parent.get("explicit_route") is True else {}),
                  **({"profile": parent["profile"], "mcp": parent.get("mcp")} if parent.get("profile") else {}),
                  **({"profile_routes": list(parent["profile_routes"])}
                     if isinstance(parent.get("profile_routes"), list) else {}),
                  **({"pinned": parent["pinned"]} if parent.get("pinned") else {}),
                  **({"tab_role": parent["tab_role"]} if parent.get("tab_role") else {}),
                  "browser_scope": parent.get("browser_scope") or "none"}
    open_findings = proof.open_required(root, state, base) if role == "implement" else None
    text = packet(state, assignment, spec, open_findings=open_findings)
    subject = _task_title(parent.get("profile"), role, route, state.id, ident, title)
    assignment["packet"] = hashlib.sha256(text.encode()).hexdigest()
    writer.append(assignment)
    try:
        got = orca.follow_up(run=run, dispatch=parent["dispatch"], spec=text, subject=subject,
                             request=assignment["request"])
    except PodError as exc:
        if exc.code == "orca_unknown":
            exc.fix = f"run `pod dispatch --retry {ident}`; it reads what Orca did and never sends twice"
        else:
            writer.append({"kind": "assignment", "id": ident, "void": True, "refused": exc.code})
            exc.fix = f"{exc.fix}; or {FRESH}"
        raise
    return _settle_follow_up(writer, fold(writer.entries), ident, got, counts=counts, preferences=preferences)


def _settle_follow_up(writer, state: State, ident: str, got: dict, *, counts=None,
                      preferences: routefile.Preferences | None = None) -> dict:
    """Record what Orca's follow-up receipt says, the same way for the first reply and for `--retry`."""
    row = state.assignments[ident]
    parent = state.assignments[row["follows"]]
    builder = row["role"] == "implement"
    failed = got.get("state") == "failed"
    seen_tasks = {item.get("task") for item in state.assignments.values() if item.get("task")}
    seen_dispatches = {item.get("dispatch") for item in state.assignments.values() if item.get("dispatch")}
    same_ids = builder and (got.get("task") in seen_tasks or got.get("dispatch") in seen_dispatches)
    task_started = bool(got.get("delivery") and got.get("task") and got.get("dispatch")) and not same_ids
    if not failed and not task_started and not (got.get("mail") and not got.get("delivery")):
        # Orca neither reported failure nor proved a follow-up Task or mail: whether a Task started stays unknown.
        fix = (f"run `pod dispatch --retry {ident}` once Orca records it; until then {ident} holds this worktree"
               if builder else f"run `pod dispatch --retry {ident}` once Orca records it, or {FRESH}")
        raise PodError("start_unknown", f"Orca's receipt for {ident} proves neither a follow-up Task nor mail.", fix=fix)
    if failed or not task_started:
        writer.append({"kind": "assignment", "id": ident, "void": True, "refused": "follow_up_not_started",
                       **({"task": got["task"]} if got.get("task") else {})})
        if failed and got.get("dispatch"):
            capacity.wake(settled=(got["dispatch"],))
        why = ("Orca reports it failed" if failed else "Orca delivered it as mail, not as a follow-up Task")
        fix = f"inspect {parent['dispatch']} in Orca before starting another builder" if builder and not failed else FRESH
        raise PodError("follow_up_not_started", f"No follow-up Task started for {ident}: {why}.", fix=fix)
    started = {"task": got["task"], "dispatch": got["dispatch"], "state": got.get("state"),
               **({"effective": got["effective"]} if got.get("effective") else {})}
    result = _started(writer, ident, started, row["route"], role=row["role"])
    capacity.wake(started=state.objective["run"], role=row["role"], counts=counts, preferences=preferences)
    result.update(follows=row["follows"], delivery=got["delivery"])
    if builder and got.get("follow_up_of") != parent["dispatch"]:
        seen = got.get("follow_up_of") or "none"
        raise PodError(
            "follow_up_parent_mismatch",
            f"Orca started {ident} (task {got['task']}, dispatch {got['dispatch']}) with followUpOf {seen}, "
            f"not {row['follows']}'s {parent['dispatch']}; that worker may be writing.",
            fix=f"inspect dispatch {got['dispatch']} (task {got['task']}) in Orca and settle {ident} with "
                f"`pod accept {ident} --discarded` once it stops, or `--integrated COMMIT` after verifying its work",
        )
    notes = []
    if got.get("follow_up_of") and got["follow_up_of"] != parent["dispatch"]:
        notes.append(f"Orca followed up Dispatch {got['follow_up_of']}, not {row['follows']}'s {parent['dispatch']}")
    if got["delivery"] == "started_fresh":
        if builder:
            notes.append(f"Orca could not resume {row['follows']}'s session and started its agent fresh: its earlier "
                         f"conversation is gone; this packet carries the base, paths and open findings—wait for {ident} "
                         "to finish instead of starting another builder")
        else:
            notes.append(f"Orca could not resume {row['follows']}'s session and started its agent fresh: its earlier "
                         "conversation is gone; state the context this step needs, or dispatch fresh")
    if row.get("title") and got.get("new_terminal"):
        rename_note = _rename_worker_tab(
            state.objective["run"], state, ident, started, profile=row.get("profile"), role=row["role"],
            requested_route=row["route"],
            effective_route=routefile.canonical_effective(started.get("effective")) or row["route"],
            title=row["title"],
            given=False,
            exclude_dispatch=parent["dispatch"],
            tab_role=row.get("tab_role"),
        )
        if rename_note:
            notes.append(rename_note)
    if notes:
        result["note"] = "; ".join(notes)
    return result


def _dispatch_author_families(state: State, row: dict) -> set[str]:
    """Author families as of this assignment's dispatch, never later integrations."""
    recorded = row.get("author_families")
    if isinstance(recorded, list):
        return {str(item) for item in recorded if item}
    ident = row.get("id")
    if ident and state.entries:
        prior = []
        for entry in state.entries:
            if entry.get("kind") == "assignment" and entry.get("id") == ident:
                break
            prior.append(entry)
        if prior and prior[0].get("kind") == "objective":
            return fold(prior).author_families()
    return set()


def _receipt_effective(request: str | None) -> str | None:
    """Read `receipt.launch.effective` from Orca's completion receipt, or None if unavailable."""
    if not request:
        return None
    try:
        answer = orca.call("orchestration", "request-show", "--request", request)
    except PodError:
        return None
    receipt = answer.get("receipt") if isinstance(answer, dict) and answer.get("state") == "completed" else None
    launch = receipt.get("launch") if isinstance(receipt, dict) and isinstance(receipt.get("launch"), dict) else {}
    return routefile.canonical_effective(launch.get("effective"))


def _review_proof(
    row: dict,
    *,
    authors: set[str] | None = None,
    primary_agent: str | None = None,
    compute: bool = False,
    observed_route: str | None = None,
) -> tuple[str | None, str | None, dict | None]:
    """Return `(review_independence, review_fallback_reason, claude_last_fallback)`.

    If the assignment already stores a classification bound to its observed launch, return it
    verbatim with no rewriting. Only when `compute=True` and none is stored yet, derive it once
    from the observed launch against the dispatch-time `authors`; never fall back to `row["route"]`."""
    tag = row.get("review_independence")
    reason = row.get("review_fallback_reason")
    raw_clf = row.get("claude_last_fallback")
    clf = raw_clf if isinstance(raw_clf, dict) and raw_clf else None
    if isinstance(tag, str) and tag:
        return tag, reason, clf
    if not compute or row.get("role") != "review":
        return None, reason, clf
    if observed_route:
        seen = observed_route
        observed = True
    else:
        seen = row.get("effective") or (row.get("route") if row.get("effective_seen") else None)
        observed = bool(seen) and not row.get("effective_unknown")
    if not observed:
        return None, None, None
    return _effective_review_proof(
        row["route"],
        seen,
        authors or set(),
        primary_agent,
        row.get("requested_review_fallback_reason") or reason,
        row.get("requested_claude_last_fallback") or clf,
        observed_effective=True,
        refusal_hop=bool(row.get("refusal_of")),
    )


def _effective_review_proof(
    requested_route: str,
    actual_route: str | None,
    authors: set[str],
    primary_agent: str | None,
    fallback_reason: str | None,
    claude_last_fallback: dict | None = None,
    *,
    observed_effective: bool = True,
    refusal_hop: bool = False,
) -> tuple[str | None, str | None, dict | None]:
    has_claude_fb = isinstance(claude_last_fallback, dict) and bool(claude_last_fallback)
    has_fallback = bool(fallback_reason or has_claude_fb)
    if not observed_effective or not actual_route:
        if has_fallback:
            return None, None, None
        actual_route = requested_route
    normalized = {routefile.route_family(item) for item in authors if item}
    actual_family = routefile.route_family(actual_route)
    if has_claude_fb:
        req_launch = routefile._launch_identity(requested_route)
        act_launch = routefile._launch_identity(actual_route)
        same_launch = (
            actual_route == requested_route
            or (req_launch is not None and req_launch == act_launch)
        )
        if same_launch and routefile._is_claude_route(actual_route):
            reason = fallback_reason or claude_last_fallback.get("reason")
            return "claude_last_fallback", reason, claude_last_fallback
        if actual_family in normalized:
            return "same_provider", None, None
        return routefile.review_tag(actual_route, normalized, primary_agent, fallback=refusal_hop), None, None
    return routefile.review_tag(actual_route, normalized, primary_agent, fallback=refusal_hop), None, None


def _not_submitted_step(ident: str) -> str:
    return (f"read the worker's screen; no dialog: run `pod accept {ident} --discarded`, then dispatch the work again; "
            "a real dialog: its owner answers it in Orca")


def _submitted(result: dict, *, withheld: bool = False) -> dict:
    """The reply for a bound start, refused while Orca shows its task typed and not submitted."""
    if withheld or orca.submit_withheld(result.get("dispatch")):
        ident = result["assignment"]
        raise PodError("task_not_submitted", f"Orca typed {ident}'s task ({result['dispatch']}) and did not submit it: "
                       "the worker has not begun.", fix=_not_submitted_step(ident))
    return result


def _started(writer, ident: str, started: dict, route: str, *, resolution: routefile.Resolution | None = None,
             role: str | None = None, authors: set[str] | None = None, primary_agent: str | None = None,
             fallback_reason: str | None = None, claude_last_fallback: dict | None = None,
             refusal_of: dict | None = None, size: int | None = None) -> dict:
    effective = routefile.canonical_effective(started.get("effective"))
    actual_role = resolution.role if resolution else role
    req_fallback = resolution.review_fallback_reason if resolution else fallback_reason
    req_clf = resolution.claude_last_fallback if resolution else claude_last_fallback
    update = {"kind": "assignment", "id": ident, "task": started["task"], "dispatch": started["dispatch"],
              **({"effective": effective} if effective and effective != route else {}),
              **({"effective_seen": True} if effective else {})}
    result = {"assignment": ident, "task": started["task"], "dispatch": started["dispatch"], "route": route}
    if resolution and resolution.profile:
        result["profile"] = resolution.profile
        result["mcp"] = resolution.mcp
    if resolution:
        result.update(_reason_fields(resolution, size))
    if refusal_of:
        result["refusal_of"] = refusal_of
    if actual_role == "review":
        observed_effective = bool(effective)
        if not observed_effective and (req_fallback or req_clf):
            update["effective_unknown"] = True
        tag, applied_reason, applied_clf = _effective_review_proof(
            route, effective or route, authors or set(), primary_agent, req_fallback, req_clf,
            observed_effective=observed_effective,
            refusal_hop=bool(refusal_of),
        )
        if tag is not None:
            update["review_independence"] = tag
            result["review_independence"] = tag
        if applied_reason is not None:
            update["review_fallback_reason"] = applied_reason
            result["review_fallback_reason"] = applied_reason
        if applied_clf is not None:
            update["claude_last_fallback"] = applied_clf
            result["claude_last_fallback"] = applied_clf
        if authors:
            result["author_families"] = sorted(authors)
    writer.append(update)
    if resolution and any(step.status == "skipped" for step in resolution.trace):
        result["trace"] = [step.reason for step in resolution.trace]
    if effective and effective != route:
        result["route_mismatch"] = f"asked for {route}, Orca started {effective}"
    if started.get("replayed"):
        result["replayed"] = True
    if started.get("state") not in (None, "ready"):
        result["start_state"] = started["state"]
    result["next"] = f"Orca wakes you when it reports; then `pod accept {ident}`"
    return result


def _start_candidates(state: State, row: dict, tasks: dict) -> dict:
    """Tasks that could belong to this request when Orca has no receipt for it."""
    heading, digest = _packet_heading(state, row), row.get("packet")
    return {key: task for key, task in tasks.items() if (
        task["request"] == row["request"] if task["request"] else
        not task["packet"] or (task["packet"] == digest if digest else task["heading"] == heading)
    )}


def _discard_unbound_start(writer, ident: str, candidates: dict, workers: list[dict], why: str | None) -> dict:
    """Discard only after every possible Task and Dispatch is settled in Orca."""
    for key, task in candidates.items():
        attempts = [worker for worker in workers if worker["task"] == key]
        if (any(not orca.start_attempt_settled(worker) for worker in attempts)
                or (task["status"] not in ("completed", "failed")
                    and not any(worker["state"] == "stopped" for worker in attempts))):
            raise PodError("start_unknown", f"Orca has not confirmed that every possible worker for {ident} is settled.",
                           fix=f"inspect the Run in Orca, then repeat `pod accept {ident} --discarded` once "
                               "every possible worker has reported or Orca has confirmed it stopped")
    writer.append({"kind": "assignment", "id": ident, "void": True, "refused": "start_discarded",
                   **({"why": why} if why else {})})
    if candidates:
        capacity.wake(settled=[worker["dispatch"] for worker in workers
                               if worker["task"] in candidates and worker["dispatch"]])
    return {"assignment": ident, "void": True, "decision": "discarded"}


def _created_task_id(answer: dict) -> str | None:
    """Task id from a completed `task-create` request-show reply, or None."""
    if answer.get("state") != "completed":
        return None
    receipt = answer.get("receipt")
    task = receipt.get("task") if isinstance(receipt, dict) else None
    task_id = task.get("id") if isinstance(task, dict) else None
    return task_id.strip() if isinstance(task_id, str) and task_id.strip() else None


def _unused_task_confirmed(task_id: str, row: dict, tasks: dict, workers: list[dict], *,
                           from_receipt: bool = False, candidates: dict | None = None) -> bool:
    """Whether Orca proves `task_id` exists for `row` and never had a worker started on it."""
    task = tasks.get(task_id)
    if not isinstance(task, dict):
        return False
    if task.get("status") not in ("ready", "pending") or task.get("report") is not None:
        return False
    if not task.get("packet") or row.get("packet") != task.get("packet"):
        return False
    if from_receipt:
        if task.get("request") not in (None, row["request"]):
            return False
    elif task.get("request") != row["request"]:
        return False
    if any(worker["task"] == task_id for worker in workers):
        return False
    if any(worker["task"] not in tasks and not orca.start_attempt_settled(worker) for worker in workers):
        return False
    if candidates is not None and any(key != task_id for key in candidates):
        return False
    return True


def _settle_start(writer, state: State, ident: str, *, root: Path | None = None,
                  repository: str | None = None,
                  discarded: bool = False, why: str | None = None) -> dict:
    """Read back a lost start reply, under the objective lock. Never start a worker here."""
    row = state.assignments.get(ident)
    if not row:
        raise PodError("assignment_unknown", f"There is no assignment {ident}.", fix="run `pod status` for the ids")
    if row.get("void"):
        return {"assignment": ident, "void": True, "refused": row.get("refused"), "next": FRESH}
    if row.get("dispatch"):
        return {"assignment": ident, "task": row["task"], "dispatch": row["dispatch"], "already": True}
    run = state.objective["run"]
    answer = orca.call("orchestration", "request-show", "--request", row["request"])
    if answer.get("state") == "pending":
        raise PodError("start_pending", f"Orca is still starting {ident}.", fix=f"run `pod dispatch --retry {ident}` again shortly")
    if row.get("follows"):
        # Only Orca's own receipt ties a Task to this follow-up; a title proves nothing, and no receipt proves no send.
        if (answer.get("state") == "completed" and isinstance(answer.get("receipt"), dict)
                and (answer["receipt"].get("state") != "outcome_unknown"
                     or orca.submit_withheld(answer["receipt"].get("dispatchId")))):
            return _settle_follow_up(writer, state, ident, orca.follow_up_receipt(answer["receipt"]))
        fix = (f"run `pod dispatch --retry {ident}` once Orca records it; until then {ident} holds this worktree"
               if row["role"] == "implement"
               else f"run `pod dispatch --retry {ident}` once Orca records it, or {FRESH}")
        raise PodError("start_unknown", f"Orca holds no receipt for {ident}'s request {row['request']}, so whether the "
                       "follow-up was sent is unknown.", fix=fix)
    in_folder = folder(state)
    receipt = answer.get("receipt") if answer.get("state") == "completed" else None
    receipt = receipt if isinstance(receipt, dict) else {}
    found, dispatch_ = receipt.get("taskId"), receipt.get("dispatchId")
    failed = receipt.get("state") == "failed"
    candidates = {}
    no_start = False
    unused_task = None
    workers = None
    if answer.get("state") == "absent":
        created_task = None
        create_absent = True
        if repository:
            create_answer = orca.call("orchestration", "request-show", "--request",
                                      orca.task_request_id(repository, state.id, ident, 1))
            if create_answer.get("state") == "pending":
                raise PodError("start_pending", f"Orca is still starting {ident}.",
                               fix=f"run `pod dispatch --retry {ident}` again shortly")
            create_absent = create_answer.get("state") == "absent"
            created_task = _created_task_id(create_answer)
        if not in_folder:
            tasks = orca.tasks(run)
            workers = orca.workers(run)
            if any(worker["task"] not in tasks and not orca.start_attempt_settled(worker) for worker in workers):
                raise PodError("start_unknown", f"Orca lists an unsettled worker without a Task in {run}.",
                               fix=f"inspect the Run in Orca, then repeat `pod dispatch --retry {ident}` once it "
                                   "can account for the worker")
            candidates = _start_candidates(state, row, tasks)
            probe_task = created_task
            from_receipt = probe_task is not None
            if probe_task is None and len(candidates) == 1:
                probe_task = next(iter(candidates))
            if probe_task and _unused_task_confirmed(probe_task, row, tasks, workers,
                                                     from_receipt=from_receipt, candidates=candidates):
                found = probe_task
                unused_task = probe_task
                no_start = True
            else:
                if len(candidates) == 1:
                    key, task = next(iter(candidates.items()))
                    if task["request"] == row["request"] and row.get("packet") == task["packet"] and task["packet"]:
                        found = key
                no_start = not candidates and create_absent
        elif created_task:
            tasks = orca.tasks(run)
            workers = orca.workers(run)
            if _unused_task_confirmed(created_task, row, tasks, workers, from_receipt=True):
                found = created_task
                unused_task = created_task
                no_start = True
        elif discarded:
            raise PodError("start_unknown", f"Whether {ident} started is not known yet.", fix=f"run `pod dispatch --retry {ident}`")
    elif discarded:
        raise PodError("start_unknown", f"Whether {ident} started is not known yet.", fix=f"run `pod dispatch --retry {ident}`")
    if not discarded and (failed or no_start):
        if unused_task:
            orca.fail_unused_task(run, unused_task)
        elif failed and found and not dispatch_:
            orca.fail_unused_task(run, found)
        writer.append({"kind": "assignment", "id": ident, "void": True, "task": found,
                       "refused": "start failed" if failed else "start_not_recorded"})
        if failed and dispatch_:
            capacity.wake(settled=(dispatch_,))
        return {"assignment": ident, "void": True,
                "next": "Orca started no worker for it; dispatch the work again as a new assignment"}
    if found and (not dispatch_ or receipt.get("state") == "outcome_unknown"):
        if workers is None:
            workers = orca.workers(run)
        visible = {worker["dispatch"] for worker in workers if worker["task"] == found and worker["dispatch"]}
        dispatch_ = next(iter(visible)) if len(visible) == 1 and (not dispatch_ or dispatch_ in visible) else None
    if discarded:
        if unused_task or (found and dispatch_):
            raise PodError("start_unknown", f"Whether {ident} started is not known yet.",
                           fix=f"run `pod dispatch --retry {ident}`")
        return _discard_unbound_start(writer, ident, candidates, workers, why)
    if not (found and dispatch_):
        fix = f"run `pod dispatch --retry {ident}` once Orca records it"
        if row["role"] == "implement":
            fix += "; until then it holds its paths and this workspace"
        if candidates:
            fix += f". To give up the assignment after Orca confirms settlement, run `pod accept {ident} --discarded`"
        raise PodError("start_unknown", f"Orca has yet to confirm one Task and Dispatch for {ident}'s request "
                       f"{row['request']}.", fix=fix)
    launch = receipt.get("launch") if isinstance(receipt.get("launch"), dict) else {}
    prefs = routefile.load()
    primary_agent = prefs.review_agents[0] if prefs.status == "ok" and prefs.review_agents else None
    effective_raw = launch.get("effective")
    started_info = {"task": found, "dispatch": dispatch_, **({"effective": effective_raw} if effective_raw else {})}
    result = _started(
        writer, ident, started_info, row["route"],
        role=row.get("role"),
        authors=_dispatch_author_families(state, row) if row.get("role") == "review" else None,
        primary_agent=primary_agent,
        fallback_reason=row.get("requested_review_fallback_reason"),
        claude_last_fallback=row.get("requested_claude_last_fallback"),
        refusal_of=row.get("refusal_of"),
    )
    capacity.wake(started=run, preferences=prefs)
    _ensure_new_child_parent(row.get("worktree"), in_folder=in_folder, started=started_info, root=root)
    effective_canon = routefile.canonical_effective(effective_raw)
    if effective_canon and row.get("title"):
        rename_note = _rename_worker_tab(
            run, state, ident, started_info, profile=row.get("profile"), role=row["role"],
            requested_route=row["route"], effective_route=effective_canon, title=row["title"],
            flagged=bool(row.get("review_exception")),
            tab_role=row.get("tab_role"),
        )
        if rename_note:
            result["note"] = rename_note
    return result


# --- accept ----------------------------------------------------------------------------------------

def parse_result(body: str | None) -> dict:
    """The last JSON object in the worker's message that states an outcome. Anything else is not a result."""
    text = body or ""
    for start in reversed([match.start() for match in re.finditer(r"\{", text)]):
        try:
            value, _ = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(value, dict) and "outcome" in value:
            return value
    return {}


def _builder_changed(root: Path, base: str, commit: str, target: str | None) -> list[str]:
    """Paths changed from `base` to `commit`, excluding files matching a merged newer target commit."""
    direct = gitio.changed(root, base, commit) if commit != base else []
    head = target and (gitio.known(root, f"origin/{target}") or gitio.known(root, target))
    merged = direct and head and not gitio.is_ancestor(root, commit, head) and gitio.merge_base(root, commit, head)
    if not merged or gitio.is_ancestor(root, merged, base):
        return direct
    now, at_target = gitio.blobs(root, commit, direct), gitio.blobs(root, merged, direct)
    return [name for name in direct if now[name] != at_target[name]]


def accept(cwd: Path, objective: str | None, ident: str, *, integrated: str | None = None, discarded: bool = False,
           refused: bool = False, why: str | None = None) -> dict:
    if refused and integrated:
        raise PodError("accept_invalid", "A refused attempt cannot be integrated.",
                       fix="pass --refused without --integrated")
    target, root, _, here = locate(cwd, objective)
    with _write_objective(target) as (writer, state):
        guard(state, here)
        _require_owner(state)
        prefs = routefile.load()
        row = state.assignments.get(ident)
        if not row:
            raise PodError("assignment_unknown", f"There is no started assignment {ident}.", fix="run `pod status` for the ids")
        if result := state.result(ident):
            if dispatch_ := row.get("dispatch"):
                settled = result["outcome"] in ("succeeded", "failed") or bool(result.get("runtime_ended"))
                if not settled:
                    try:
                        workers = orca.workers(state.objective["run"], until=dispatch_)
                        settled = any(worker["dispatch"] == dispatch_ and orca.start_attempt_settled(worker)
                                      for worker in workers)
                    except PodError:
                        pass  # keep the recorded decision available if Orca cannot confirm settlement
                if settled:
                    capacity.wake(settled=(dispatch_,))
            return {
                "assignment": ident, "already": True, "decision": result["decision"],
                **({"void": True} if row.get("void") else {}),
                **({"refusal": row["refusal"]} if row.get("refusal") else {}),
            }
        if row.get("void"):
            raise PodError("assignment_unknown", f"There is no started assignment {ident}.", fix="run `pod status` for the ids")
        if not row.get("task"):
            if discarded and not refused and not integrated and not folder(state) and not row.get("follows"):
                return _settle_start(writer, state, ident, repository=target.parent.name, discarded=True, why=why)
            raise PodError("start_unknown", f"Whether {ident} started is not known yet.", fix=f"run `pod dispatch --retry {ident}`")
        run = state.objective["run"]
        task = orca.tasks(run).get(row["task"])
        worker_stopped = False
        runtime_ended: dict | None = None
        if not task or task["status"] not in ("completed", "failed"):
            # Discard or refuse only after a confirmed stop, runtime change with a stale handle,
            # recorded process exit and terminal closure, or stopping a live unreported worker
            # through Orca once Orca confirms stopped. Abandonment still needs the restart proof.
            asked = bool(task and (discarded or refused) and not integrated and row.get("dispatch"))
            worker = next((item for item in orca.workers(run) if item["dispatch"] == row.get("dispatch")), {}) if asked else {}
            worker_stopped = worker.get("state") == "stopped"
            stop_unconfirmed = False
            if not worker_stopped and asked and worker:
                runtime_ended = orca.runtime_ended(row["dispatch"])
                if runtime_ended is None and worker.get("state") != "abandoned":
                    runtime_ended = orca.terminal_closed(row["dispatch"])
                if runtime_ended is None and worker.get("state") != "abandoned" and not task.get("report"):
                    if (live_worker := orca.live_without_report(row["dispatch"])) is not None:
                        runtime_ended = orca.stop_live_worker(row["dispatch"], live_worker)
                        if runtime_ended is not None:
                            worker_stopped = True
                        else:
                            stop_unconfirmed = True
            if not worker_stopped and not runtime_ended:
                fix = (f"while it still works, end your turn; Orca wakes you. If it stopped without reporting, read its pane "
                       f"to see why, run `pod accept {ident} --refused` when its provider refused the work or `pod accept "
                       f"{ident} --discarded` otherwise, and dispatch again. Pod settles it once Orca shows it "
                       "stopped; if it hangs, stop it through Orca first")
                if worker.get("state") == "abandoned":
                    fix = ("abandonment does not prove process exit; Pod cannot discard this unfinished Task; "
                           f"inspect `orca orchestration worker-show --dispatch {row['dispatch']}` and follow Orca's "
                           "recovery guidance; retain resources whose exit is unproven")
                elif stop_unconfirmed:
                    fix = (f"Orca did not confirm {ident} stopped; check "
                           f"`orca orchestration worker-show --dispatch {row['dispatch']}` and accept again once Orca shows it stopped")
                elif not asked and orca.submit_withheld(row.get("dispatch")):
                    fix = _not_submitted_step(ident)
                raise PodError("not_finished", f"{ident} has not reported a result (Orca says {task and task['status']}"
                               + (f", its worker {worker.get('state') or 'not listed'}" if asked else "") + ").",
                               fix=fix)
        report = task["report"] or {}
        if refused and report:
            raise PodError(
                "refusal_has_report",
                f"{ident} sent a report, so it cannot be settled as a provider refusal.",
                fix=f"accept {ident} normally without --refused, or with --discarded if its work is not used",
            )
        stated = parse_result(report.get("body"))
        outcome = report.get("outcome") if report.get("outcome") in ("succeeded", "failed") else "unknown"
        in_folder = folder(state)
        commit = stated.get("commit") if isinstance(stated.get("commit"), str) and not in_folder else None
        try:
            commit = gitio.commit(root, commit) if commit else None
        except PodError:
            commit = None
        writes = row["role"] == "implement"
        if in_folder and integrated:
            raise PodError("folder_no_commit", "A folder workspace objective has no Git commit to integrate into.",
                           fix=f"accept {ident} without --integrated (its work stays in the folder), or with --discarded")
        if writes and not discarded and not refused and not integrated and not in_folder:
            raise PodError("decision_required", f"State what you did with {ident}'s result.",
                           fix="pass --integrated COMMIT (where its work now is) or --discarded")
        if refused:
            fact = {"kind": "fact", "fact": "result", "assignment": ident, "role": row["role"], "outcome": outcome,
                    "commit": None, "decision": "refused", "refusal": PROVIDER_REFUSAL,
                    "summary": str(stated.get("summary") or report.get("body") or report.get("subject") or "")[:600],
                    **({"paths": []} if writes else {}),
                    **({"why": why} if why else {}),
                    **({"runtime_ended": runtime_ended} if runtime_ended else {})}
            output = {"assignment": ident, "outcome": outcome, "decision": "refused", "void": True,
                      "refusal": PROVIDER_REFUSAL,
                      **({"runtime_ended": runtime_ended} if runtime_ended else {}),
                      "note": "provider refusal: void attempt; next dispatch will route around the refusal"}
            facts = [fact]
        else:
            returned = bool(writes and row.get("follows"))
            if returned and integrated and not discarded:
                if str(root) != state.objective.get("worktree"):
                    raise PodError("workspace_mismatch",
                                   f"Returned builder {ident} must be accepted from the objective's own worktree.",
                                   fix=f"run `pod accept {ident}` from {state.objective.get('worktree')}")
                at = gitio.commit(root, integrated)
                head = gitio.commit(root, "HEAD")
                discard_fix = f"reconcile the worktree or settle with `pod accept {ident} --discarded`"
                if not commit:
                    raise PodError("accept_invalid", f"{ident} named no valid result commit.", fix=discard_fix)
                if commit != head or at != head:
                    raise PodError("accept_invalid", f"{ident} must integrate its named commit at HEAD ({head[:12]}), "
                                   f"got result {commit[:12]} and --integrated {at[:12]}.", fix=discard_fix)
                if not gitio.is_ancestor(root, row["base"], commit):
                    raise PodError("accept_invalid", f"{commit[:12]} does not descend from {ident}'s base {row['base'][:12]}.",
                                   fix=discard_fix)
                if dirty := gitio.dirty(root, untracked=True):
                    raise PodError("accept_invalid", f"The worktree is not clean ({', '.join(dirty[:5])}).", fix=discard_fix)
                changed = _builder_changed(root, row["base"], commit, state.objective.get("target"))
                outside = [name for name in changed if row.get("paths") and not gitio.under(name, row["paths"])]
                if outside:
                    raise PodError("accept_invalid",
                                   f"{ident} changed paths outside its declared scope: {', '.join(outside[:5])}.",
                                   fix=discard_fix)
            else:
                changed = (_builder_changed(root, row["base"], commit, state.objective.get("target"))
                           if returned and commit and gitio.is_ancestor(root, row["base"], commit)
                           else gitio.changed(root, row["base"], commit) if commit and commit != row["base"] else [])
            fact = {"kind": "fact", "fact": "result", "assignment": ident, "role": row["role"], "outcome": outcome,
                    "commit": commit, "decision": "discarded" if discarded else "integrated" if writes else "read",
                    "summary": str(stated.get("summary") or report.get("body") or report.get("subject") or "")[:600],
                    **({"runtime_ended": runtime_ended} if runtime_ended else {})}
            if why:
                fact["why"] = why
            output = {"assignment": ident, "outcome": outcome, "decision": fact["decision"],
                      **({"runtime_ended": runtime_ended} if runtime_ended else {})}
            facts = [fact]
            if writes:
                fact["paths"] = changed
                outside = [name for name in changed if row.get("paths") and not gitio.under(name, row["paths"])]
                if outside:
                    fact["outside"] = output["outside_declared_paths"] = outside
                if in_folder:
                    output["note"] = "a folder workspace has no Git: its work stays in the folder and no content is recorded"
                elif not commit:
                    output["note"] = "the worker named no result commit; nothing about its content is recorded"
                if integrated:
                    at = gitio.commit(root, integrated)
                    fact["integrated_at"] = at
                    held = bool(commit) and (gitio.is_ancestor(root, commit, at) or gitio.blobs(root, at, changed)
                                             == gitio.blobs(root, commit, changed))
                    fact["contained"] = held
                    if commit and not held:
                        output["note"] = f"{at[:12]} does not contain the worker's result {commit[:12]} unchanged"
                if commit:
                    tree = gitio.tree(root, commit)
                    facts += [{"kind": "fact", "fact": "check", "commit": commit, "tree": tree, "command": str(item.get("command"))[:300],
                               "exit": item.get("exit"), "source": f"reported by {ident}"}
                              for item in stated.get("checks") or [] if isinstance(item, dict) and isinstance(item.get("exit"), int)]
            elif row["role"] == "review":
                verdict = stated.get("verdict") if stated.get("verdict") in ("pass", "fail") else None
                reviewer_notes = _normalize_notes(stated.get("notes"))
                corrects = row.get("corrects") or []
                found, trees = [], {}
                for index, item in enumerate(stated.get("findings") or [], 1):
                    if not isinstance(item, dict):
                        continue
                    basis = _normalize_basis(item.get("basis"), corrects)
                    required = bool(item.get("required"))
                    lowered = bool(required and corrects and basis in (None, "advisory"))
                    at = str(item.get("path") or "") or None
                    if at and not in_folder:
                        at = proof.tidied(root, row["base"], at, trees)
                    found.append({"id": f"{ident}.{index}", "path": at,
                                  "required": required and not lowered, "text": str(item.get("text") or "")[:1000],
                                  **({"basis": basis} if basis is not None else {}),
                                  **({"lowered": True} if lowered else {})})
                lowered_ids = [item["id"] for item in found if item.get("lowered")]
                if lowered_ids and not discarded:
                    output["changed_to_advisory"] = (
                        f"{', '.join(lowered_ids)}: the reviewer marked them required, but in a correction review a "
                        "required finding must say that an earlier problem remains (its id), that the fault can really happen "
                        "here (a), or that it risks a send, money, data or security (b)"
                        + ("; the review still failed, so with no required finding left it covers nothing"
                           if stated.get("verdict") == "fail" and not any(item["required"] for item in found) else ""))
                marks = _marks(stated.get("marks"), corrects)
                if discarded:
                    output["note"] = "discarded: no review is recorded"
                elif verdict:
                    impl_dispatches = state.implement_dispatches()
                    same_session = bool(row.get("dispatch") and row["dispatch"] in impl_dispatches)
                    if not same_session and row.get("dispatch") and impl_dispatches:
                        try:
                            by_dispatch = {item["dispatch"]: item.get("handle") for item in orca.workers(run) if item.get("dispatch")}
                            review_handle = by_dispatch.get(row["dispatch"])
                            impl_handles = {by_dispatch.get(d) for d in impl_dispatches} - {None, ""}
                            same_session = bool(review_handle and review_handle in impl_handles)
                        except PodError:
                            pass
                    dispatch_authors = _dispatch_author_families(state, row)
                    authors = sorted(dispatch_authors)
                    primary_agent = prefs.review_agents[0] if prefs.status == "ok" and prefs.review_agents else None
                    stored_tag = row.get("review_independence")
                    has_stored_tag = isinstance(stored_tag, str) and bool(stored_tag)
                    seen = row.get("effective") or (row.get("route") if row.get("effective_seen") else None)
                    launch_observed = bool(seen) and not row.get("effective_unknown")
                    receipt_effective = (
                        _receipt_effective(row.get("request"))
                        if not has_stored_tag and not launch_observed
                        else None
                    )
                    tag, fallback_reason, applied_clf = _review_proof(
                        row, authors=dispatch_authors, primary_agent=primary_agent, compute=True,
                        observed_route=receipt_effective,
                    )
                    if not has_stored_tag and tag is not None:
                        assignment_update = {
                            "kind": "assignment", "id": ident,
                            "review_independence": tag,
                            **({"review_fallback_reason": fallback_reason} if fallback_reason else {}),
                            **({"claude_last_fallback": applied_clf} if applied_clf else {}),
                        }
                        if receipt_effective:
                            if receipt_effective != row["route"] or row.get("effective"):
                                assignment_update["effective"] = receipt_effective
                            assignment_update["effective_seen"] = True
                            if row.get("effective_unknown"):
                                assignment_update["effective_unknown"] = False
                        facts.append(assignment_update)
                    facts.append({"kind": "fact", "fact": "review", "commit": row["base"],
                                  "tree": None if in_folder else gitio.tree(root, row["base"]),
                                  "paths": row["paths"], "context": row.get("context") or [], "verdict": verdict,
                                  "reviewer": ident, "wrote": bool(changed), "completed": outcome == "succeeded",
                                  **({"review_independence": tag} if tag is not None else {}),
                                  **({"review_fallback_reason": fallback_reason} if fallback_reason else {}),
                                  **({"claude_last_fallback": applied_clf} if applied_clf else {}),
                                  **({"author_families": authors} if authors else {}),
                                  **({"notes": reviewer_notes} if reviewer_notes else {}),
                                  **({"same_session": True} if same_session else {}),
                                  **({"marks": marks} if marks else {}),
                                  "findings": found})
                    if not in_folder:
                        named = proof.finding_paths(root, facts[-1], trees=trees)
                        there = gitio.blobs(root, row["base"], [at for at in named.values() if at], trees=trees)
                        lost = [item["id"] for item in found if item["path"] and named[item["path"]] is None]
                        absent = [f"{item['id']} ({at})" for item in found if (at := named.get(item["path"]))
                                  and there[at] is None and at not in row["paths"]]
                        if notes := [*([f"{', '.join(lost)}: the location names no single file in the reviewed commit; a required "
                                        "finding there counts against every path of this review"] if lost else []),
                                     *([f"{', '.join(absent)}: no such file in the reviewed commit; unless the fix adds it, the "
                                        "path is mistyped, and a required finding there closes only by a fixed mark"] if absent else [])]:
                            output["no_file"] = ". ".join(notes)
                    output.update(verdict=verdict,
                                  **({"review_independence": tag} if tag is not None else {}),
                                  **({"review_fallback_reason": fallback_reason} if fallback_reason else {}),
                                  **({"claude_last_fallback": applied_clf} if applied_clf else {}),
                                  **({"author_families": authors} if authors else {}),
                                  **({"notes": reviewer_notes} if reviewer_notes else {}),
                                  findings=[_format_finding(item) for item in found])
                    if same_session:
                        output["note"] = "the review ran in the same session as an implementer, so this review covers nothing"
                    elif changed:
                        output["note"] = "the reviewer changed files, so this review covers nothing"
                    elif outcome != "succeeded":
                        output["note"] = (f"Orca reports the review as {outcome}, not completed: its findings are kept, "
                                          "and it covers nothing and closes no finding")
                else:
                    if reviewer_notes:
                        fact["reviewer_notes"] = reviewer_notes
                        output["reviewer_notes"] = reviewer_notes
                    if found:
                        fact["partial_findings"] = found
                        output["partial_findings"] = [_format_finding(item) for item in found]
                    output["note"] = ("the reviewer's message has no result object with a verdict, so no review is recorded; "
                                      "dispatch the review again if it is needed")
            if fact["summary"]:
                output["summary"] = fact["summary"]
        written = writer.append(*facts)
        output["facts"] = [entry["n"] for entry in written if entry["kind"] == "fact"]
        if marked := next((entry for entry in written if entry.get("marks")), None):
            output["earlier_findings"] = _mark_lines(root, fold(writer.entries), marked)
        settled_dispatch = bool(report or worker_stopped or runtime_ended)
        if not settled_dispatch and refused and row.get("dispatch"):
            try:
                settled_dispatch = any(
                    item["dispatch"] == row["dispatch"] and orca.start_attempt_settled(item)
                    for item in orca.workers(run, until=row["dispatch"])
                )
            except PodError:
                settled_dispatch = False
        if settled_dispatch:
            capacity.wake(settled=(row["dispatch"],) if row.get("dispatch") else ())
        return output


# --- record ----------------------------------------------------------------------------------------

_COORDINATOR_REFUSED_KEYS = frozenset({"coordinator_refused", "run", "terminal", "why"})
_AUTO_ROUND_KEYS = frozenset({"auto_round", "why"})
_WAIT_KEYS = frozenset({"wait", "clear_wait"})
_AUTO_ROUND_AUTHORITY = "review_auto_round preference"
WAIT_TYPES = ("release", "owner", "designer", "issue", "parked")
_WAIT_VALUE_LIMIT = 120


def _wait_invalid(raw: object) -> PodError:
    allowed = ", ".join(WAIT_TYPES)
    return PodError(
        "wait_invalid",
        f"Invalid wait {raw!r}: expected TYPE:VALUE with TYPE in {allowed} "
        f"and a non-empty VALUE of at most {_WAIT_VALUE_LIMIT} characters with no whitespace or control characters.",
        fix=f"pass TYPE:VALUE where TYPE is one of {allowed} (for example release:0.23.45 or owner:oq-1)",
    )


def _parse_wait(raw: object) -> tuple[str, str]:
    if not isinstance(raw, str) or ":" not in raw:
        raise _wait_invalid(raw)
    wait_type, value = raw.split(":", 1)
    if (
        wait_type not in WAIT_TYPES
        or not value
        or len(value) > _WAIT_VALUE_LIMIT
        or value.splitlines() != [value]
        or any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in value)
    ):
        raise _wait_invalid(raw)
    return wait_type, value


def _record_wait(writer, state: State, root: Path, *, given: dict) -> dict:
    """Record or clear structured waits on an open objective (only a note may join them)."""
    if not folder(state) and state.objective.get("worktree") != str(root):
        expected = state.objective.get("worktree")
        raise PodError(
            "workspace_mismatch",
            f"Objective {state.id} belongs to worktree {expected}, not {root}.",
            fix=f"run Pod from {expected}" if expected else "run Pod from the objective's own worktree",
        )
    _require_owner(state)
    extra = [key for key, value in given.items()
             if key not in _WAIT_KEYS and value is not None and value is not False
             and not (key == "note" and value.strip())]
    if extra:
        raise PodError(
            "wait_exclusive",
            "--wait and --clear-wait can be combined with each other and with --note, and with no other `pod record` action.",
            fix="run `pod record --wait TYPE:VALUE --clear-wait TYPE:VALUE --note TEXT` with only the ones you need, "
                "and record anything else in its own call",
        )
    if state.closed:
        raise PodError("objective_closed", f"Objective {state.id} is closed or dropped.", fix="open a new objective")
    parsed_clear = [_parse_wait(item) for item in (given.get("clear_wait") or [])]
    parsed_add = [_parse_wait(item) for item in (given.get("wait") or [])]
    active_waits = {(fact["type"], fact["value"]) for fact in state.active_waits()}
    entries: list[dict] = []
    done: list[str] = []
    for wait_type, value in parsed_clear:
        if (wait_type, value) not in active_waits:
            raise PodError(
                "wait_not_set",
                f"Wait {wait_type}:{value} is not set on objective {state.id}.",
                fix=f"run `pod status --objective {state.id}` to see active waits",
            )
        active_waits.remove((wait_type, value))
        entries.append({"kind": "fact", "fact": "wait_cleared", "type": wait_type, "value": value})
        done.append(f"wait cleared ({wait_type}:{value})")
    for wait_type, value in parsed_add:
        if (wait_type, value) in active_waits:
            done.append(f"wait already set ({wait_type}:{value})")
            continue
        active_waits.add((wait_type, value))
        entries.append({"kind": "fact", "fact": "wait", "type": wait_type, "value": value})
        done.append(f"wait set ({wait_type}:{value})")
    if given.get("note"):
        entries.append({"kind": "objective", "note": given["note"]})
        done.append("note updated")
    if not entries:
        return {"recorded": done, "entries": []}
    written = writer.append(*entries)
    return {"recorded": done, "entries": [row["n"] for row in written]}


def _record_review_answer(writer, state: State, target: Path, root: Path, *, given: dict) -> dict:
    """Bind a proposal to the review-cap question shown by status."""
    if any(key != "recommend" and value is not None and value is not False and value != []
           for key, value in given.items()):
        raise PodError("decision_exclusive", "--recommend cannot be combined with other record actions.",
                       fix="run `pod record --recommend TEXT` on its own")
    if state.closed:
        raise PodError("objective_closed", f"Objective {state.id} is closed or dropped.", fix="open a new objective")
    _, failures, _ = _review_point(state, target, routefile.load(), root)
    if not failures:
        raise PodError("decision_not_pending", "No review-cap decision is pending.",
                       fix="check `pod status` for the review count and available options")
    text = given["recommend"].strip()
    if not text or len(text) > 600:
        raise PodError("recommendation_invalid", "A recommendation needs 1 to 600 characters.",
                       fix="pass --recommend with a short proposal")
    written = writer.append({"kind": "fact", "fact": "recommendation", "text": text, "failed_reviews": failures})[0]
    return {"recorded": ["recommendation recorded"], "entries": [written["n"]]}


def _record_delegated(writer, state: State, target: Path, root: Path, *, given: dict, owner: tuple | None) -> dict:
    """Record the host's answer once per card, under the objective and Run locks."""
    answer = given["delegated"]
    if answer not in ("one-more-round", "split", "scope"):
        raise PodError("delegated_kind", "Only one-more-round, split and scope can be delegated.",
                       fix="use the host-approved progress option or ask the person")
    allowed = {"delegated", "card", "scope"} if answer == "scope" else {"delegated", "card"}
    if any(key not in allowed and value is not None and value is not False and value != []
           for key, value in given.items()):
        raise PodError("decision_exclusive", "--delegated only takes a card reference and, for scope, the scope text.",
                       fix="record the delegated card separately from other actions")
    card = given.get("card")
    if not card or len(card) > 200 or not card.isprintable() or any(char.isspace() for char in card):
        raise PodError("delegation_card", "A delegated decision needs a host card reference.",
                       fix="pass --card with the host's card reference (1–200 visible characters without spaces)")
    scope = (given.get("scope") or "").strip() if answer == "scope" else None
    if answer == "scope" and (not scope or len(scope) > 2000):
        raise PodError("delegation_scope", "A delegated scope decision needs 1 to 2000 characters of scope text.",
                       fix="pass --scope with the approved scope text")

    if state.closed:
        raise PodError("objective_closed", f"Objective {state.id} is closed or dropped.", fix="open a new objective")
    for row in state.of("delegated"):
        if row.get("card") == card:
            if row["answer"] != answer or row.get("text") != scope:
                raise PodError("delegation_used", "This card already has a different recorded answer.",
                               fix="check the host's card reference and approved option")
            return {"recorded": ["delegated decision already recorded"], "entries": [row["n"]]}
    preferences = routefile.load()
    if answer == "scope":
        uncounted, _ = _uncounted(state, target)
        failures = sorted(uncounted)
        subject = {"scope": scope}
    else:
        _, failures, _ = _review_point(state, target, preferences, root)
        if not failures:
            raise PodError("decision_not_pending", "No review-cap decision is pending.",
                           fix="check `pod status` for the review count and available options")
        subject = {"failed_reviews": failures}
    command = preferences.authorization_verifier
    window = command and verifier.delegated(command, objective=state.id, kind=answer, card=card, subject=subject,
                                           repository=state.objective.get("repository") or target.parent.name)
    if not window:
        raise PodError("delegation_unverified", "The host did not verify this card in an away window.",
                       fix="check the host card or record the person's decision with --decision and --words")
    if _run_binding_snapshot(_require_owner(state)) != owner:
        raise PodError("run_binding_changed", "The Orca Run binding changed during verification.",
                       fix="check the current Run coordinator and retry from the owning pane")
    fact = {"kind": "fact", "fact": "delegated", "answer": answer, "card": card, "window": window}
    fact["failed_reviews" if answer == "split" else "cleared"] = failures
    if scope is not None:
        fact["text"] = scope
    written = writer.append(fact)[0]
    return {"recorded": ["delegated recorded"], "entries": [written["n"]]}


def _record_nothing_to_cut(writer, state: State, target: Path, root: Path, *, given: dict) -> dict:
    """Give up the unused re-scope because nothing can honestly be cut, so the review-cap decision is pending.

    It is a `scope` that uses the re-scope up and clears no failed review."""
    if any(key != "nothing_to_cut" and value is not None and value is not False and value != []
           for key, value in given.items()):
        raise PodError("nothing_to_cut_exclusive", "--nothing-to-cut cannot be combined with other `pod record` actions.",
                       fix='run `pod record --nothing-to-cut "<why>"` on its own')
    why = given["nothing_to_cut"].strip()[:600].rstrip()
    if not why:
        raise PodError("reason_required", "Saying that nothing can be cut needs a reason.",
                       fix='pass --nothing-to-cut "<why nothing can honestly be cut>"')
    if state.closed:
        raise PodError("objective_closed", f"Objective {state.id} is closed or dropped.", fix="open a new objective")
    rounds, _, allowance = _review_point(state, target, routefile.load(), root)
    if rounds["failed"] < rounds["cap"]:
        problem, fix = f"reviews have failed {rounds['failed']} of {rounds['cap']} rounds", "dispatch the next review normally"
    elif allowance and allowance["status"] == "passed":
        problem, fix = "the newest review passed and nothing is open on its commit or on HEAD", "dispatch the next review normally"
    elif not rounds["rescope_left"]:
        problem, fix = "the one re-scope is already used or given up", "check `pod status` for the pending decision"
    elif rounds["auto_round_left"]:
        problem = "the automatic extra round is still available"
        fix = ('use the automatic round and settle its review first, or record '
               '`pod record --auto-round-not-allowed "<why>"` if the project forbids it here; `pod status` names the next step')
    elif allowance and allowance["status"] in ("free", "pending"):
        problem = "the automatic extra round is still available or running"
        fix = "use the automatic round and settle its review first; `pod status` names the next step"
    else:
        written = writer.append({"kind": "fact", "fact": "scope", "text": why, "review_reset": True, "cleared": []})[0]
        return {"recorded": ["nothing to cut recorded (the re-scope is given up; no failed review is cleared)"],
                "entries": [written["n"]]}
    raise PodError("nothing_to_cut_unavailable", f"There is no re-scope to give up now: {problem}.", fix=fix)


def _require_auto_round_available(state: State, target: Path) -> None:
    """Refuse with `auto_round_unavailable` unless this line of work's automatic extra round is currently available."""
    preferences = routefile.load()
    if preferences.status != "ok" or not preferences.review_auto_round:
        raise PodError(
            "auto_round_unavailable",
            "The automatic extra review round is disabled (review_auto_round is not true).",
            fix='send it to j3w1 as a decision with options and record `pod record --decision "…" --words "<j3w1\'s words>"`',
        )
    line = _lineage(state, target)
    allowance = _auto_round_allowance(state, target, line=line)
    if allowance is not None:
        given_up = allowance["status"] == "not_allowed"
        owner = allowance["objective"]
        where = "this objective" if owner == state.id else f"{owner} (on the same line of work)"
        raise PodError(
            "auto_round_unavailable",
            f"The automatic extra review round was already given up on {where}." if given_up else
            f"The one automatic extra review round was already recorded on {where}.",
            fix="dispatch the next review; at the cap its refusal names each way that is still open",
        )
    failed = len(set(_uncounted(state, target, line=line)[0].values()))
    if failed < preferences.review_cap:
        raise PodError(
            "auto_round_unavailable",
            f"The objective is not at the review cap (reviews have failed {failed} of {preferences.review_cap} rounds).",
            fix="dispatch the next review normally",
        )


def _record_auto_round(writer, state: State, target: Path, *, given: dict) -> dict:
    """Record the one automatic extra review round at the cap, whether or not the re-scope was used."""
    extra = [key for key, value in given.items()
             if key not in _AUTO_ROUND_KEYS and value is not None and value is not False and value != []]
    if extra:
        raise PodError(
            "auto_round_exclusive",
            "--auto-round cannot be combined with other `pod record` actions.",
            fix='run `pod record --auto-round --why "<what was corrected>"` on its own',
        )
    why = given.get("why").strip()[:600].rstrip() if isinstance(given.get("why"), str) else ""
    if not why:
        raise PodError(
            "reason_required",
            "Using the automatic extra review round needs a non-empty --why.",
            fix='pass --auto-round --why "<what was corrected>"',
        )
    if state.closed:
        raise PodError("objective_closed", f"Objective {state.id} is closed or dropped.", fix="open a new objective")
    _require_auto_round_available(state, target)
    written = writer.append({
        "kind": "fact",
        "fact": "auto_round",
        "why": why,
        "authority": _AUTO_ROUND_AUTHORITY,
    })[0]
    return {
        "recorded": ["auto_round recorded (one extra review round allowed)"],
        "entries": [written["n"]],
    }


def _record_auto_round_not_allowed(writer, state: State, target: Path, *, given: dict) -> dict:
    """Give up this line of work's automatic extra review round because the project forbids it here."""
    if any(key != "auto_round_not_allowed" and value is not None and value is not False and value != []
           for key, value in given.items()):
        raise PodError(
            "auto_round_exclusive",
            "--auto-round-not-allowed cannot be combined with other `pod record` actions.",
            fix='run `pod record --auto-round-not-allowed "<why>"` on its own',
        )
    why = (given["auto_round_not_allowed"].strip()[:600].rstrip()
           if isinstance(given.get("auto_round_not_allowed"), str) else "")
    if not why:
        raise PodError(
            "reason_required",
            "Saying that the automatic extra review round is not allowed needs a reason.",
            fix='pass --auto-round-not-allowed "<why the project forbids the automatic round here>"',
        )
    if state.closed:
        raise PodError("objective_closed", f"Objective {state.id} is closed or dropped.", fix="open a new objective")
    _require_auto_round_available(state, target)
    written = writer.append({
        "kind": "fact",
        "fact": "auto_round",
        "why": why,
        "not_allowed": True,
    })[0]
    return {
        "recorded": ["auto_round_not_allowed recorded (automatic extra review round given up)"],
        "entries": [written["n"]],
    }


def _record_coordinator_refused(writer, state: State, *, run_id: str, terminal: str, why: str) -> dict:
    """Record a verified provider refusal of the objective's Run coordinator (exempt from `_require_owner`)."""
    obj_run = state.objective.get("run")
    not_holder = PodError(
        "coordinator_not_holder",
        f"Terminal {terminal} is not Orca's current coordinator for objective {state.id}'s Run {run_id}.",
        fix=f"verify the objective's Run and current coordinator with `orca orchestration run-show --id {obj_run or run_id}`",
    )
    if obj_run and obj_run == run_id:
        existing = next(
            (fact for fact in state.of("coordinator_refused")
             if fact.get("run") == run_id and fact.get("terminal") == terminal),
            None,
        )
        if existing is not None:
            return {
                "recorded": [f"coordinator refusal already recorded ({run_id}, {terminal})"],
                "entries": [existing["n"]],
                "fact": existing["n"],
                "run": run_id,
                "terminal": terminal,
                "already": True,
            }
    if state.closed:
        raise PodError("objective_closed", f"Objective {state.id} is closed or dropped.", fix="open a new objective")
    if not obj_run or obj_run != run_id:
        raise PodError(
            "coordinator_not_holder",
            f"Run {run_id} (terminal {terminal}) is not objective {state.id}'s Run"
            + (f" ({obj_run})." if obj_run else " (this objective has no Run)."),
            fix=f"pass --run {obj_run} for objective {state.id}" if obj_run else "this objective has no Orca Run",
        )
    try:
        bound = orca.run_show(run_id)
    except PodError as exc:
        if exc.code == "run_not_found":
            raise not_holder from exc
        if exc.code == "orca_unknown":
            raise
        raise PodError("orca_unknown", f"Orca could not verify the holder of Run {run_id} ({exc.code}).",
                       fix=orca.REPEAT) from exc
    if bound.get("coordinator_handle") != terminal:
        raise not_holder
    written = writer.append({"kind": "fact", "fact": "coordinator_refused",
                             "run": run_id, "terminal": terminal, "why": why})[0]
    return {
        "recorded": [f"coordinator refusal recorded ({run_id}, {terminal})"],
        "entries": [written["n"]],
        "fact": written["n"],
        "run": run_id,
        "terminal": terminal,
    }


def _run_binding_snapshot(binding: dict | None) -> tuple | None:
    """Orca's actual Run binding (id, generation and coordinator handle) for staleness fencing."""
    if binding is None:
        return None
    return (binding["id"], binding["consumer_generation"], binding["coordinator_handle"])


def record(cwd: Path, objective: str | None, **given) -> dict:
    """Add what only the coordinator knows: a criterion met, a decision, a person's words, the note."""
    if given.get("coordinator_refused"):
        extra = [key for key, value in given.items()
                 if key not in _COORDINATOR_REFUSED_KEYS and value is not None and value is not False]
        if extra:
            raise PodError(
                "coordinator_refused_exclusive",
                "--coordinator-refused cannot be combined with other `pod record` actions.",
                fix="run `pod record --coordinator-refused --run RUN --terminal HANDLE --why TEXT` on its own",
            )
        run_id = given.get("run").strip() if isinstance(given.get("run"), str) else ""
        terminal = given.get("terminal").strip() if isinstance(given.get("terminal"), str) else ""
        why = given.get("why").strip()[:600].rstrip() if isinstance(given.get("why"), str) else ""
        if not run_id or not terminal or not why:
            raise PodError(
                "coordinator_refused_incomplete",
                "Recording a coordinator refusal needs --run, --terminal and a non-empty --why.",
                fix="pass --coordinator-refused --run RUN --terminal HANDLE --why 'reason'",
            )
        target, root, _, here = locate(cwd, objective)
        with _write_objective(target) as (writer, state):
            guard(state, here)
            if folder(state):
                if here is None:
                    raise PodError("folder_binding_mismatch", f"Objective {state.id} belongs to an Orca folder workspace.",
                                   fix="run Pod from the Orca terminal of its folder workspace")
            elif state.objective.get("worktree") != str(root):
                expected = state.objective.get("worktree")
                raise PodError(
                    "workspace_mismatch",
                    f"Objective {state.id} belongs to worktree {expected}, not {root}.",
                    fix=f"run Pod from {expected}" if expected else "run Pod from the objective's own worktree",
                )
            return _record_coordinator_refused(writer, state, run_id=run_id, terminal=terminal, why=why)
    target, root, slug, here = locate(cwd, objective)
    with log.writer(target) as writer, ExitStack() as checkout_locks, ExitStack() as locks:
        state = fold(writer.entries)
        run = state.objective.get("run")
        locks.enter_context(_run_locks(run))
        guard(state, here)
        if given.get("card") is not None and given.get("delegated") is None:
            raise PodError("delegation_card", "--card is only valid for a delegated decision.",
                           fix="pass --delegated KIND or omit --card")
        if given.get("auto_round"):
            _require_owner(state)
            return _record_auto_round(writer, state, target, given=given)
        if given.get("auto_round_not_allowed") is not None:
            _require_owner(state)
            return _record_auto_round_not_allowed(writer, state, target, given=given)
        if given.get("nothing_to_cut") is not None:
            _require_owner(state)
            return _record_nothing_to_cut(writer, state, target, root, given=given)
        if given.get("delegated") is not None:
            owner = _run_binding_snapshot(_require_owner(state))
            return _record_delegated(writer, state, target, root, given=given, owner=owner)
        if given.get("recommend") is not None:
            _require_owner(state)
            return _record_review_answer(writer, state, target, root, given=given)
        if given.get("wait") or given.get("clear_wait"):
            return _record_wait(writer, state, root, given=given)
        before_owner = _run_binding_snapshot(_require_owner(state))
        if given.get("run") is not None or given.get("terminal") is not None:
            raise PodError(
                "coordinator_refused_required",
                "--run and --terminal are only valid with --coordinator-refused.",
                fix="pass --coordinator-refused --run RUN --terminal HANDLE --why TEXT",
            )
        entries, done = [], []
        for flag, what in (("check", "bind a check to a commit"), ("waive", "waive a finding before a delivery"),
                           ("authorize", "authorize a merge"), ("withdraw", "withdraw a merge authorization"),
                           ("carried", "carry a review of a commit"), ("commit", "name a commit"),
                           ("pr", "have a pull request"), ("branch", "have a branch"),
                           ("after_merge", "prove a criterion after a merge")):
            value = given.get(flag)
            if value is not None and value is not False and value != []:   # presence: `--pr 0` and `--branch ''` count
                _refuse_in_folder(state, what)

        def criterion(ident: str) -> dict:
            if ident not in state.criteria:
                raise PodError("criterion_unknown", f"There is no criterion {ident}.",
                               fix="use one of: " + ", ".join(state.criteria))
            return state.criteria[ident]

        observed = None
        if given.get("check"):
            # Global lock order: objective < checkout < rebind < Run.
            # Release rebind and Run before acquiring checkout so only the objective lock is held
            # when taking checkout, then re-validate ownership and Run binding before running CMD
            # (so a queued check whose Run moved while waiting refuses without executing CMD),
            # release rebind and Run again while CMD runs, and hold checkout across commit/tree
            # capture, CMD, post-CMD re-validation and append.
            locks.close()
            checkout_locks.enter_context(log.checkout_lock(root if here is None else None))
            with _run_locks(run):
                if _run_binding_snapshot(_require_owner(state)) != before_owner:
                    raise PodError(
                        "check_stale",
                        f"Run binding for objective {state.id} changed before the check ran, so nothing was recorded.",
                        fix="run `pod status` and repeat `pod record --check` on the current Run binding",
                    )
            observed = _run_check(root, given["check"])
            locks.enter_context(_run_locks(run))
            after_owner = _run_binding_snapshot(_require_owner(state))
            if after_owner != before_owner:
                raise PodError(
                    "check_stale",
                    f"Run binding for objective {state.id} changed while the check ran, so nothing was recorded.",
                    fix="run `pod status` and repeat `pod record --check` on the current Run binding",
                )
            if given.get("met") and not given.get("facts") and not given.get("why") and (
                    observed["exit"] != 0 or "tree" not in observed):
                writer.append(observed)
                if observed["exit"] != 0:
                    raise PodError("check_failed", f"The check exited {observed['exit']}, so no criterion was recorded as met.",
                                   fix="correct the work and run the check again; its failed run is recorded")
                raise PodError("check_unbound", "The check ran on uncommitted or untracked files, so it proves nothing about a commit.",
                               fix="commit or remove them (ignore build leftovers in .gitignore) and run the check again")
            entries.append(observed)
            done.append(f"check exit {observed['exit']}" + (
                "" if observed.get("tree") else " (the tree was not one clean commit throughout: binds to no commit)"))
        for text in given.get("add_criterion") or []:
            ident = state.next_id("c", list(state.criteria) + [row["id"] for row in entries if row["kind"] == "criterion"])
            entries.append({"kind": "criterion", "id": ident, "text": text, "state": "open"})
            done.append(f"{ident} added")
        for ident in given.get("met") or []:
            criterion(ident)
            named = [str(value) for value in given.get("facts") or []]
            if observed and not named and not given.get("why"):
                named = [str(len(writer.entries))]         # the check this same call ran and observed
            numbers = [int(value) for value in named if value.isdigit()]
            missing = [value for value in named if not value.isdigit()] + [
                value for value in numbers if not (observed and value == len(writer.entries))
                and (value >= len(writer.entries) or writer.entries[value]["kind"] != "fact")]
            if missing or not (numbers or given.get("why")):
                raise PodError("evidence_required", f"Criterion {ident} needs the facts that prove it.",
                               fix="pass --facts with fact numbers from `pod status`, or --why with what was observed")
            entries.append({"kind": "criterion", "id": ident, "state": "met", "facts": numbers,
                            **({"why": given["why"]} if given.get("why") else {})})
            done.append(f"{ident} met")
        for ident in given.get("drop_criterion") or []:
            criterion(ident)
            if not given.get("why"):
                raise PodError("reason_required", "Dropping a criterion needs who decided and why.", fix="pass --why")
            entries.append({"kind": "criterion", "id": ident, "state": "dropped", "why": given["why"]})
            done.append(f"{ident} dropped")
        for ident in given.get("after_merge") or []:
            criterion(ident)
            entries.append({"kind": "criterion", "id": ident, "after_merge": True})
            done.append(f"{ident} is proved after the merge")
        if given.get("waive"):
            known = {row["id"] for row in proof.findings(root, state, gitio.commit(root))}
            if given["waive"] not in known or not given.get("why"):
                raise PodError("waiver_invalid", "A waiver names one finding and says who waived it and why.",
                               fix="pass --waive FINDING --why 'who and why'; findings: " + (", ".join(sorted(known)) or "none"))
            if not str(given.get("words") or "").strip():      # whoever may authorize a merge, this is never the coordinator's
                raise PodError("person_decides", "Only the person may waive a review finding.",
                               fix="get a passing review of the corrected file, or ask the person and pass --words with what they said")
            entries.append({"kind": "fact", "fact": "waiver", "finding": given["waive"], "why": given["why"],
                            "by": "person", **_words(given)})
            done.append(f"{given['waive']} waived")
        if given.get("authorize") or given.get("withdraw"):
            if not given.get("withdraw"):
                _may_decide(given, "authorize a merge")
            head = gitio.commit(root)
            entries.append({"kind": "fact", "fact": "authorization", "action": "merge", "repository": slug,
                            "target": state.objective["target"], "by": "person" if given.get("words") else "coordinator",
                            **({"withdrawn": True} if given.get("withdraw") else
                               {"standing": True} if given.get("standing") else {"candidate": head}), **_words(given)})
            done.append("authorization withdrawn" if given.get("withdraw") else
                        "merge authorized for this objective" if given.get("standing") else f"merge authorized for {head[:12]}")
        if given.get("carried"):
            commit = gitio.commit(root, given.get("commit") or "HEAD")
            given["paths"] = gitio.declared(given.get("paths"))
            if not given["paths"] or given.get("verdict") not in ("pass", "fail"):
                raise PodError("carried_review_incomplete", "A carried review names its commit, paths, verdict and source.",
                               fix="pass --carried REFERENCE --commit SHA --paths a,b --verdict pass")
            entries.append({"kind": "fact", "fact": "review", "commit": commit, "tree": gitio.tree(root, commit),
                            "paths": given["paths"], "context": [], "verdict": given["verdict"], "reviewer": "carried",
                            "carried": given["carried"], "wrote": False, "findings": []})
            done.append(f"review carried from {given['carried']}")
        for kind in ("scope", "decision"):
            if given.get(kind):
                reset = {}
                uncounted, rescoped = _uncounted(state, target, pending=entries)
                at_cap = len(set(uncounted.values())) >= routefile.load().review_cap
                if kind == "scope":            # a re-scope at the cap is the one self-service reset of the review count
                    if at_cap and not rescoped:
                        reset = {"review_reset": True, "cleared": sorted(uncounted)}
                elif str(given.get("words") or "").strip():
                    # At the cap the person's decision clears what is counted now; below it, it is about something else.
                    # The list is written even when empty: without one, the decision reads as a record from before 0.23.17.
                    reset = {"cleared": sorted(uncounted) if at_cap else []}
                entries.append({"kind": "fact", "fact": kind, "text": given[kind][:2000], **_words(given), **reset})
                done.append(f"{kind} recorded" + (" (review rounds reset)" if reset.get("cleared") or reset.get("review_reset") else ""))
        fields = {key: given[key] for key in ("note", "pr", "branch") if given.get(key) is not None}
        if fields:
            entries.append({"kind": "objective", **fields})
            done.append(", ".join(fields) + " updated")
        if not entries:
            raise PodError("nothing_to_record", "Nothing was named to record.", fix="run `pod record --help`")
        if state.seat and (given.get("met") or given.get("drop_criterion")):
            open_ids = {cid for cid, row in state.criteria.items() if row["state"] == "open"}
            seat_words = _seat_words(given.get("words"))
            for entry in entries:
                if entry.get("kind") != "criterion":
                    continue
                if entry.get("state") == "open":
                    open_ids.add(entry["id"])
                elif entry.get("state") in ("met", "dropped"):
                    was_open = len(open_ids)
                    open_ids.discard(entry["id"])
                    if was_open == 1 and not open_ids:
                        if not seat_words:
                            raise PodError(
                                "seat_words_required",
                                f"Seat objective {state.id} cannot close its last open criterion without j3w1's or the Director's words.",
                                fix=f'ask j3w1 or the Director, then repeat `pod record --objective {state.id} … --words "<j3w1\'s or the Director\'s words>"`',
                            )
                        entry.update(seat_words)
        writer.append(*entries)
        result = {"recorded": done, "entries": [row["n"] for row in writer.entries[-len(entries):]]}
        after = fold(writer.entries)
        closed = after.closed
        if closed:           # its last criterion is met: tidy now, and again on any later record or deliver
            _notify_closed(writer, after)
            result.update(cleanup.tidy(writer, root, after, target_head=_target_head(root, after),
                                       again=f"pod record --objective {after.id} --note …" if folder(after) else "pod deliver"))
            result.update(ending.finish(writer, target, root))
    if closed:
        overlays.evaluate()
    return result


def _line(text: str, limit: int = 160) -> str:
    """One display line: whitespace collapsed, cut to a length that keeps output small."""
    return " ".join(text.split())[:limit]


def _words(given: dict) -> dict:
    return {"words": given["words"][:1000]} if given.get("words") else {}


def _seat_words(words: object) -> dict:
    if not isinstance(words, str):
        return {}
    cleaned = words.strip()
    return {"words": cleaned[:1000]} if cleaned else {}


def _may_decide(given: dict, what: str) -> None:
    """A person's own words always count; the coordinator's own decision only when the person allowed it."""
    if given.get("words") or routefile.load().merge_authorization == "coordinator":
        return
    raise PodError("person_decides", f"Only the person may {what} here.",
                   fix="ask them, then pass --words with what they said; or they set merge_authorization: coordinator")


def _run_check(root: Path, command: str) -> dict:
    """Run a check and record what was observed.

    It binds to a commit only if the tree was clean before the run and the same commit, with no
    tracked file changed, after it, so a result never attaches to content the check did not see.
    Files the check itself left behind, such as caches, do not unbind it.
    """
    before = None if gitio.dirty(root) else (gitio.commit(root), gitio.tree(root))
    try:
        done = subprocess.run(command, shell=True, cwd=root, capture_output=True, timeout=3600)
        code, tail = done.returncode, (done.stdout + done.stderr).decode(errors="replace")[-400:]
    except subprocess.TimeoutExpired:
        code, tail = None, "did not finish within one hour"
    bound = (before is not None and not gitio.dirty(root, untracked=False)
             and before == (gitio.commit(root), gitio.tree(root)))
    return {"kind": "fact", "fact": "check", "command": command[:project.COMMAND_LIMIT], "exit": code, "tail": tail, "source": CHECK_SOURCE,
            **({"commit": before[0], "tree": before[1]} if bound else {})}


# --- status, resume, drop --------------------------------------------------------------------------

def _epoch(stamp: str | None) -> int | None:
    try:
        return int(datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return None


_ROUTE_SKIP_DETAIL_LIMIT = 200
_ROUTE_SKIP_TEXT_MAX_ITEMS = 3
_ROUTE_SKIP_TEXT_MAX_CHARS = 160
_SAFE_CODE = re.compile(r"[A-Za-z0-9_.-]+")
_ROUTE_SKIP_DETAILS: dict[str, str] = {
    "paused_agent": "route held: paused",
    "soft_drained_agent": "route held: soft-drained",
    "excluded_agent": "route excluded for this dispatch",
    "provider_refusal": "route skipped after a provider refusal",
    "route_not_enabled": "route not enabled",
    "effort_not_supported": "effort not supported",
    "reviewer_agent_not_allowed": "route not allowed as a reviewer",
    "claude_last_deferred": "Anthropic review route held for last fallback",
    "route_outside_profiles": "route outside profiles",
    "route_not_pinned": "route does not match pin",
    "pinned_agent_excluded": "pinned route unavailable",
}


def _skip_detail(step: routefile.TraceStep) -> str:
    """Fixed route-level skip detail per code, with no inferred scope or post-routing lookup."""
    code = step.code
    detail = _ROUTE_SKIP_DETAILS.get(code)
    if detail is None:
        safe_code = code if isinstance(code, str) and _SAFE_CODE.fullmatch(code) else "unknown"
        detail = f"skipped ({safe_code})"
    if len(detail) > _ROUTE_SKIP_DETAIL_LIMIT:
        detail = detail[:_ROUTE_SKIP_DETAIL_LIMIT].rstrip()
    return detail


def _route_skips(
    trace: list[routefile.TraceStep] | tuple[routefile.TraceStep, ...],
) -> list[dict[str, str]]:
    """Skipped or blocked trace steps preceding the selected route, as ledger records."""
    skips: list[dict[str, str]] = []
    for step in trace:
        if step.status == "selected":
            break
        if step.status in ("skipped", "blocked"):
            skips.append({
                "route": step.route,
                "code": step.code,
                "detail": _skip_detail(step),
            })
    return skips


def _format_route_skips(skips: object) -> str:
    """Short bounded assignment-line summary for non-empty recorded route_skips."""
    if not isinstance(skips, list) or not skips:
        return ""
    parts = [f"{item['route']} ({item['code']})" for item in skips
             if isinstance(item, dict) and item.get("route") and item.get("code")]
    if not parts:
        return ""
    prefix = "; skipped: "
    for count in range(min(len(parts), _ROUTE_SKIP_TEXT_MAX_ITEMS), 0, -1):
        remaining = len(parts) - count
        tail = f", +{remaining} more" if remaining > 0 else ""
        candidate = f"{prefix}{', '.join(parts[:count])}{tail}"
        if len(candidate) <= _ROUTE_SKIP_TEXT_MAX_CHARS:
            return candidate
    remaining = len(parts) - 1
    tail = f", +{remaining} more" if remaining > 0 else ""
    budget = _ROUTE_SKIP_TEXT_MAX_CHARS - len(prefix) - len(tail)
    if budget > 1:
        first = parts[0][:budget - 1].rstrip() + "…"
        return f"{prefix}{first}{tail}"
    return f"{prefix}+{len(parts)} routes"[:_ROUTE_SKIP_TEXT_MAX_CHARS]


def _route_record(route: str | None, tag: str | None = None, reason: str | None = None) -> dict | None:
    if not route:
        return None
    parts = (route.split("/") + [None, None, None])[:3]
    return {"agent": parts[0], "model": parts[1], "effort": None if parts[2] in (None, "None") else parts[2],
            "fallback_tag": tag, **({"fallback_reason": reason} if reason else {})}


def _assignment_records(state: State) -> tuple[list[dict], list[dict]]:
    """Typed per-assignment routes and events from one pass over the log (`pod status --json` only).

    Events keep log order. `dispatched` needs a confirmed launch (a recorded Orca dispatch), and an
    effective route is reported only where Orca's launch was observed; otherwise it is null."""
    rows: dict[str, dict] = {}
    merged = []
    for entry in state.entries:
        kind = entry.get("kind")
        if kind == "assignment":
            row = rows.setdefault(entry["id"], {"events": [], "first": entry.get("at")})
            if entry.get("dispatch") and not any(item["kind"] == "dispatched" for item in row["events"]):
                row["events"].append({"kind": "dispatched", "at": _epoch(entry.get("at")),
                                      "detail": str(state.assignments[entry["id"]].get("title", ""))[:80]})
        elif kind == "fact" and entry.get("fact") == "result" and entry.get("assignment") in rows:
            if entry.get("decision") != "refused":
                rows[entry["assignment"]]["events"].append(
                    {"kind": "accepted", "at": _epoch(entry.get("at")), "detail": f"{entry.get('decision')}, {entry.get('outcome')}"})
        elif kind == "fact" and entry.get("fact") == "review" and entry.get("reviewer") in rows:
            rows[entry["reviewer"]]["events"].append(
                {"kind": "review_verdict", "at": _epoch(entry.get("at")), "detail": str(entry.get("verdict"))})
        elif kind == "effect" and entry.get("effect") == "merge" and entry.get("phase") == "outcome" and entry.get("merged") is True:
            merged.append({"kind": "merged", "at": _epoch(entry.get("at")), "detail": str(entry.get("observed") or "")[:120]})
    records = []
    for row in state.assignments.values():
        confirmed = bool(row.get("dispatch")) and (not row.get("void") or bool(row.get("refusal")))
        seen = row.get("effective") or (row.get("route") if row.get("effective_seen") else None)
        effective = None if (not confirmed or row.get("effective_unknown")) else seen
        refusal_obj = None
        if row.get("refusal"):
            done = state.result(row["id"])
            refusal_obj = {
                "kind": row["refusal"],
                "task": row.get("task"),
                "dispatch": row.get("dispatch"),
                "why": (done or {}).get("why"),
            }
        review_ind, review_fb_reason, clf = _review_proof(row)
        has_route_skips = "route_skips" in row and isinstance(row["route_skips"], list)
        has_profile_routes = "profile_routes" in row and isinstance(row["profile_routes"], list)
        records.append({"assignment": row["id"], "role": row.get("role"), "profile": row.get("profile"),
                        **({"profile_routes": list(row["profile_routes"])} if has_profile_routes else {}),
                        **({"pinned": row["pinned"]} if row.get("pinned") else {}),
                        **({"follows": row["follows"]} if row.get("follows") else {}),
                        **({"review_independence": review_ind} if review_ind else {}),
                        **({"claude_last_fallback": clf} if clf else {}),
                        **({"refusal": refusal_obj} if refusal_obj else {}),
                        **({"refusal_of": row["refusal_of"]} if row.get("refusal_of") else {}),
                        **({"route_skips": [dict(item) for item in row["route_skips"] if isinstance(item, dict)]}
                           if has_route_skips else {}),
                        "title": row.get("title"), "void": bool(row.get("void")),
                        "requested_route": _route_record(row.get("route"), None, row.get("requested_review_fallback_reason")),
                        "effective_route": _route_record(effective, review_ind, review_fb_reason),
                        "events": rows.get(row["id"], {}).get("events", [])})
    return records, merged


def _decision_status(state: State, failures: list[str], *, typed: bool) -> dict:
    pending = []
    if failures:
        point = {"kind": "review_cap", "failed_reviews": list(failures)}
        for row in reversed(state.of("recommendation")):
            if row["failed_reviews"] == failures:
                point["recommendation"] = row["text"]
                break
        pending.append(point)

    # Only decisions tied to a delegated answer are shown: each delegated answer and the person's decision
    # that superseded it. Routine person decisions stay out, so status does not grow with them, and every
    # row is bounded. Log order resolves supersession even when both answers share a timestamp.
    decisions = []
    awaiting = False                  # a delegated answer that no person decision has superseded yet
    for row in state.facts:
        if row["fact"] == "delegated":
            window = row["window"]
            decisions.append({"by": "delegated", "kind": row["answer"], "superseded": False,
                              "window": {"id": window["id"][:200], "started_at": window["started_at"][:64],
                                         "start_words": window["start_words"][:1000]}})
            awaiting = True
        elif awaiting and _person_decision(row):
            for earlier in decisions:
                if earlier["by"] == "delegated":
                    earlier["superseded"] = True
            decisions.append({"by": "person", "text": row["text"][:600], "words": row["words"][:1000]})
            awaiting = False
    if typed:
        return {"pending_decisions": pending, "decisions": decisions}
    result = {}
    if pending:
        proposal = pending[0].get("recommendation")
        result["pending_decisions"] = "review_cap" + (f" (recommendation: {_line(proposal, 600)})" if proposal else "")
    if decisions:
        result["decisions"] = [
            f"Person: {_line(row['text'])} (words: {_line(row['words'], 1000)})" if row["by"] == "person" else
            f"Delegated: {row['kind']} (window {_line(row['window']['id'])})" + (" [superseded]" if row["superseded"] else "")
            for row in decisions
        ]
    return result


def view(root: Path, state: State, target: Path, *, remote: bool = True, gate: bool = True,
         status_format: str | None = None) -> dict:
    """The derived picture of one objective. `open` shows it without the gate, which has nothing to say yet."""
    from . import gate as gates
    info = state.objective
    source = info["source"]
    result = {"objective": state.id, "state": "dropped" if state.dropped else "closed" if state.closed else "open",
              "source": (f"{source['repository']}#{source['number']} {source['title']}" if source["kind"] == "issue"
                         else source["text"][:200]),
              "target": info["target"], "branch": info.get("branch"), "run": info.get("run"), "pr": info.get("pr")}
    if folder(state):
        result.update(worktree=info["worktree"], workspace_id=info["workspace_id"],
                      workspace_instance_id=info.get("workspace_instance_id"), workspace_kind="folder", delivery="none")
        findings = [_format_finding(row) for review in state.of("review") for row in review.get("findings", [])]
        if findings:
            result["plan_review_findings"] = findings
    if info.get("note"):
        result["note"] = info["note"]
    result["criteria"] = [f"{row['id']} {row['state']}{' (after merge)' if row.get('after_merge') else ''}: {row['text'][:160]}"
                          for row in state.criteria.values()]
    preferences = routefile.load()
    trees: dict = {}                     # one command over one repository lists each commit's tree once
    result["review_rounds"], failures, _ = _review_point(state, target, preferences, root, trees=trees)
    if status_format:
        result.update(_decision_status(state, failures, typed=status_format == "json"))
    if preferences.role_holds:
        result["role_holds"] = routefile.role_holds_view(preferences)
    if state.closed:
        return result
    live, live_workers = _live_workers(state) if remote else ({}, {})
    idle_unreported: set[str] = set()
    if live_workers:
        ready_pending = [
            row for row in state.assignments.values()
            if (live.get(row["id"]) is True
                and row["id"] in live_workers
                and live_workers[row["id"]].get("status") == "dispatched"
                and live_workers[row["id"]].get("state") == "ready"
                and live_workers[row["id"]].get("liveness") in (None, "live")
                and row.get("task") and row.get("dispatch"))
        ]
        if ready_pending:
            try:
                run_tasks = orca.tasks(state.objective["run"])
            except PodError:
                run_tasks = {}
            for row in ready_pending:
                task = run_tasks.get(row["task"])
                if task and task.get("status") not in ("completed", "failed") and not task.get("report"):
                    try:
                        if orca.idle_without_report(row["dispatch"]) is not None:
                            idle_unreported.add(row["id"])
                    except PodError:
                        pass
    withheld = _withheld(live, live_workers)
    rows = []
    for row in state.assignments.values():
        done = state.result(row["id"])
        status = ("void (refused)" if row.get("refusal") else "void" if row.get("void")
                  else f"accepted ({done['decision']}, {done['outcome']})" if done
                  else "start unknown" if not row.get("dispatch")
                  else "not read" if row["id"] in withheld    # bound, and neither running nor finished
                  else f"idle, no report (next: pod accept {row['id']} --refused|--discarded)" if row["id"] in idle_unreported
                  else "running" if live.get(row["id"])
                  else "finished, not accepted" if live.get(row["id"]) is False else "not read")
        follows = f" (follows {row['follows']})" if row.get("follows") else ""
        skipped = _format_route_skips(row.get("route_skips")) if status_format == "text" else ""
        unsent = f" (task typed but not submitted; {_not_submitted_step(row['id'])})" if row["id"] in withheld else ""
        rows.append(f"{row['id']} {row['role']}{follows} {status}: {row['title'][:80]}{skipped}{unsent}")
    if rows:
        result["assignments"] = rows
    required = None
    if not folder(state):
        candidate = gitio.commit(root)
        rows = proof.findings(root, state, candidate, trees=trees)
        required = (candidate, [row for row in rows if row["open"] and row.get("required")])
        if required[1]:
            result["open_required_findings"] = [_format_finding(row, kind=False) for row in required[1]]
        earlier = [f"{_format_finding(row, kind=False)} [{row['closed']} by review {row['delivered']['review']}, "
                   f"delivered with {row['delivered']['commit'][:12]}]" for row in rows if row.get("delivered")]
        if earlier:
            result["findings_closed_earlier"] = earlier
    notes = _reviewer_note_lines(state)
    if notes:
        result["reviewer_notes"] = notes
    if not gate:
        return result
    if folder(state):
        result["gate"] = "nothing to deliver: a folder workspace objective closes when no criterion is open"
        return result
    verdict = gates.evaluate(root, state, remote=remote, run_risk=False, open_required=required, trees=trees)
    result["candidate"] = f"{verdict['candidate'][:12]} tree {verdict['tree'][:12]}" + (
        "" if not verdict.get("dirty") else f", {len(verdict['dirty'])} uncommitted paths")
    if verdict["notes"]:
        result["notes"] = verdict["notes"]
    result["gate"] = verdict["needs"] or ("ready to deliver" if verdict["authorized"] else
                                           "passes; `pod deliver` still needs a merge authorization for this commit")
    return result


def now(cwd: Path, objective: str | None, reply: dict) -> str:
    """The objective's state and next step, for the end of a command's reply. One that ended shows its state,
    and the issue update when that is still owed; what cleanup kept is in the reply's own list.

    The command has already acted, so what cannot be read here is said and never refuses. GitHub is not
    read; `pod deliver` does that."""
    try:
        target, root, _, _ = locate(cwd, reply.get("objective") or objective)
        state = fold(log.read(target))
    except PodError as exc:
        return f"state not read ({exc.code}); next: run `pod status`"
    if state.closed:
        from . import gate as gates
        owed = not state.dropped and any(gates.issue_owed(state))
        return "dropped" if state.dropped else "closed" + (
            "; next: `pod deliver`, which updates the issue with what was proved since" if owed else "")
    waits = _format_waits(_waits(state))
    try:
        steps = _next_steps(root, state, target)
    except PodError as exc:
        steps = [f"run `pod status`; a read failed ({exc.code})"]
    return f"open{f', waiting for {waits}' if waits else ''}; next: {', then '.join(steps)}"


def _next_steps(root: Path, state: State, target: Path) -> list[str]:
    """What an open objective needs, in order: first its workers, then what the gate still lacks."""
    live, workers = _live_workers(state)
    if live:
        withheld = _withheld(live, workers)
        running = [ident for ident, up in live.items() if up and state.assignments[ident].get("dispatch") and ident not in withheld]
        return [*(f"for {ident}, typed and not submitted: {_not_submitted_step(ident)}" for ident in sorted(withheld)),
                *(f"`pod dispatch --retry {ident}`" for ident in live if not state.assignments[ident].get("dispatch")),
                *(f"`pod accept {ident}`" for ident, up in live.items() if up is False),
                *(f"find {ident} with `pod status`, Orca does not list it" for ident, up in live.items() if up is None),
                *([f"end your turn; Orca wakes you when {', '.join(running)} reports"] if running else [])]
    from . import gate as gates
    merged = [effect["intent"]["head"] for effect in state.merges() if state.merged(effect)]
    todo = ", ".join(row["id"] for row in state.open_criteria(before_merge_only=not merged))
    prove = [f"prove {todo} and record each with `pod record --met`"] if todo else []
    if state.objective.get("delivery") == "none":
        return prove or ["`pod status`"]
    trees: dict = {}
    candidate = gitio.commit(root)
    found = proof.open_required(root, state, candidate, trees=trees)
    verdict = gates.evaluate(root, state, remote=False, open_required=(candidate, found), trees=trees)
    steps = [f"commit or remove {len(verdict['dirty'])} uncommitted paths"] if verdict["dirty"] else []
    if not verdict["target_head"]:
        steps.append(f"fetch {state.objective['target']}, which is not in this checkout; until then review is required")
    if found or verdict.get("uncovered"):
        review = f"dispatch a review of the changed paths ({len(verdict.get('uncovered') or [])} uncovered)"
        try:
            if any(row["verdict"] == "fail" for row in state.of("review")):     # else left to the dispatch: reading it is slow
                _refuse_at_cap(state, target, routefile.load(), root, candidate, trees=trees)
            _require_ready(root, state, candidate, verdict["rules"])
        except PodError as exc:
            review = f"no further review yet ({exc.code}): {exc.fix}" if exc.code == "review_cap" else exc.fix
        corrected = f"with {', '.join(row['id'] for row in found)} corrected and committed, " if found else ""
        steps.append(corrected + review)
    steps += prove
    if candidate in merged or (merged and verdict["target_head"] and gitio.is_ancestor(root, candidate, verdict["target_head"])):
        return [*steps, "`pod deliver`"]
    preferences, info = routefile.load(), state.objective
    asked = preferences.merge_authorization == "coordinator" or preferences.authorization_verifier
    if not verdict["authorized"] and (not asked or proof.withdrawn(state, repository=info["repository"], target=info["target"])):
        steps.append("get the person's merge authorization (`pod record --authorize --words`)")
    return [*steps, "push and `pod deliver`"]


def _coordinator_refusals(state: State) -> list[dict]:
    """Typed coordinator refusal records from the objective log, in log order."""
    return [
        {
            "objective": state.id,
            "run": fact.get("run"),
            "terminal": fact.get("terminal"),
            "fact": fact.get("n"),
            "why": fact.get("why"),
            "at": _epoch(fact.get("at")),
        }
        for fact in state.of("coordinator_refused")
    ]


def _format_coordinator_refusal(row: dict) -> str:
    """One plain-text status line for a recorded coordinator refusal."""
    return f"#{row['fact']} {row['objective']} {row['run']} {row['terminal']}: {_line(str(row.get('why') or ''), 160)}"


def _waits(state: State) -> list[dict]:
    """Derived active waits from the objective log, in log order."""
    return [
        {
            "type": fact["type"],
            "value": fact["value"],
            "at": _epoch(fact.get("at")),
        }
        for fact in state.active_waits()
    ]


def _format_waits(rows: list[dict]) -> str:
    """One plain-text status line for active waits."""
    return " ".join(f"{row['type']}:{row['value']}" for row in rows)


def _format_listing_waits(rows: list[dict]) -> list[str]:
    """Plain-text status lines for active waits across open objectives."""
    grouped: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        grouped.setdefault((row["repository"], row["objective"]), []).append(row)
    return [f"{repository} {objective}: {_format_waits(items)}" for (repository, objective), items in grouped.items()]


def status(cwd: Path, objective: str | None, *, remote: bool = True, typed: bool = False) -> dict:
    target, root, here = _objective_target(cwd, objective, command="status")
    entries = log.read(target)
    if not entries:
        raise PodError("objective_unknown", f"There is no objective {target.stem}.", fix="run `pod status --all`")
    folded = fold(entries)
    if _gone_workspace(folded, here, command="status") is None:
        guard(folded, here)
    result = view(root, folded, target, remote=remote, status_format="json" if typed else "text")
    refusals = _coordinator_refusals(folded)
    waits = _waits(folded)
    if typed:                                  # the typed projection is for `--json` readers only
        result["assignment_records"], result["events"] = _assignment_records(folded)
        result["coordinator_refusals"] = refusals
        result["waits"] = waits
    else:
        if waits:
            result["waits"] = _format_waits(waits)
        if refusals:
            result["coordinator_refusals"] = [_format_coordinator_refusal(row) for row in refusals]
        auto_rounds = folded.of("auto_round")
        if auto_rounds:
            used = auto_rounds[-1]
            if used.get("not_allowed"):
                result["auto_round"] = f"not allowed: {_line(str(used.get('why') or ''), 600)}"
            else:
                result["auto_round"] = (
                    f"used ({used.get('authority') or _AUTO_ROUND_AUTHORITY}): "
                    f"{_line(str(used.get('why') or ''), 600)}"
                )
        if folded.seat:
            result["seat"] = True
    return result


def listing(*, typed: bool = False) -> dict:
    """The one read Pod offers other tools: open objectives and what they name. No provider is asked."""
    rows = []
    refusals = []
    waits = []
    for target in log.every():
        try:
            state = fold(log.read(target))
        except PodError as exc:
            rows.append({"objective": target.stem, "repository": target.parent.name, "problem": exc.code})
            continue
        if not state.entries or state.closed:
            continue
        info = state.objective
        objective = {"objective": state.id, "repository": info.get("repository") or target.parent.name,
                     "worktree": info.get("worktree"), "branch": info.get("branch"), "run": info.get("run"),
                     "pr": info.get("pr"), "target": "none" if folder(state) else info.get("target"), "opened": info.get("opened"),
                     "unaccepted": [{"assignment": row["id"], "task": row.get("task"), "dispatch": row.get("dispatch"),
                                     "browser_scope": row.get("browser_scope") if row.get("browser_scope") in
                                     routefile.BROWSER_SCOPES else "none"}
                                    for row in state.assignments.values() if not row.get("void") and not state.result(row["id"])]}
        if typed:
            objective["assignment_records"], objective["events"] = _assignment_records(state)
        named = {"objective": state.id, "repository": objective["repository"]}
        refusals.extend({**named, **row} for row in _coordinator_refusals(state))
        waits.extend({**named, **row} for row in _waits(state))
        rows.append(objective)
    result = {"schema": "pod-objectives/v1", "objectives": rows}
    if typed:
        result["coordinator_refusals"] = refusals
        if waits:
            result["waits"] = waits
    else:
        if refusals:
            result["coordinator_refusals"] = [f"{row['repository']} {_format_coordinator_refusal(row)}" for row in refusals]
        if waits:
            result["waits"] = _format_listing_waits(waits)
    return result


def resume(cwd: Path, objective: str | None) -> dict:
    """Continue an objective from a new conversation. Orca moves the Run to it and fences the earlier one."""
    target, root, _, here = locate(cwd, objective)
    with log.writer(target) as writer:
        state = guard(fold(writer.entries), here)
        run = state.objective.get("run")
        if run:                      # a closed objective may still need delivery reporting or cleanup
            with log.rebind_lock(), ExitStack() as run_locks:
                # Orca can release retained bindings that run-current does not show.
                # The exclusive rebind lock also covers writes to those Runs.
                current = orca.run_current()
                runs = {run}
                if current:
                    runs.add(current["id"])
                for run_id in sorted(runs):
                    run_locks.enter_context(log.run_lock(run_id))
                bound = orca.run_use(run)
                writer.append({"kind": "fact", "fact": "takeover", "run": run, "generation": bound["consumer_generation"]})
                state = fold(writer.entries)
    return view(root, state, target)


def _notify_closed(writer, state: State, *, left: str | None = None) -> None:
    """Send or settle the closed objective's best-effort handoff under its lock."""
    run = state.objective.get("run")
    if not run:
        return
    repository = state.objective["repository"]
    prior = next((row for row in reversed(state.effects.values())
                  if (row["intent"] or {}).get("effect") == "closure_mail"), None)
    if prior and not re.fullmatch(r"w[1-9][0-9]*", str(prior["intent"].get("id", ""))):
        return  # An unrecognized intent cannot establish which native request may have sent.
    outcome = prior["outcome"] if prior else None
    if outcome and outcome.get("refused") != "dispatch_run_mismatch":
        return
    recovering = prior is not None and outcome is None
    try:
        if recovering:
            intent = prior["intent"]
        else:
            command = routefile.load().authorization_verifier
            if not command:
                return
            lead = verifier.dispatching_lead(command, objective=state.id, repository=repository, run=run)
            if not lead:
                return
            recipient = orca.capacity_recipient(lead)
            if prior and (lead != prior["intent"]["lead"] or recipient == prior["intent"]["recipient"]):
                return  # A refused Run address can be replaced by a newly reachable coordinator of that Run.
            intent = {"kind": "effect", "effect": "closure_mail", "phase": "intent",
                      "id": state.next_id("w", state.effects), "lead": lead, "recipient": recipient,
                      "closure": "dropped" if state.dropped else "closed", **({"left": left} if left else {})}
            if not state.dropped:
                merge = next((effect["outcome"] for effect in reversed(state.merges()) if state.merged(effect)), {})
                if merge.get("merge_commit"):
                    intent["merge_commit"] = merge["merge_commit"]
            writer.append(intent)
        subject = f"{repository} {state.id} {intent['closure']}"
        body = f"Pod objective {subject}."
        if intent.get("merge_commit"):
            body += f" Merge commit {intent['merge_commit']}."
        if intent.get("left"):
            body += f" {intent['left']}"
        request = orca.request_id(repository, state.id, intent["id"], 1)
        outcome = {}
        # On recovery, a missing receipt can be pruned or scoped to an earlier caller.
        try:
            if orca.notify_run(intent["lead"], intent["recipient"], request, subject=subject, body=body,
                               recover=recovering, retry_absent=False):
                outcome = {"sent": True}
        except PodError as exc:
            if exc.code != "dispatch_run_mismatch" or intent["recipient"] != f"run:{intent['lead']}":
                raise
            outcome = {"refused": exc.code}
        if outcome:
            writer.append({"kind": "effect", "effect": "closure_mail", "phase": "outcome", "id": intent["id"], **outcome})
    except PodError:
        pass  # A failed or uncertain wake cannot undo closure.


def _target_head(root: Path, state: State) -> str | None:
    if folder(state):
        return None
    target = state.objective["target"]
    return gitio.fetch(root, "origin", target) or gitio.known(root, f"origin/{target}") or gitio.known(root, target)


def _folder_logs(objective: str, *, besides: Path | None = None) -> list[Path]:
    """Every other log whose folded objective has this id and is bound to an Orca folder workspace."""
    found = []
    for target in log.every():
        if target.stem != objective or target == besides:
            continue
        try:
            state = fold(log.read(target))
        except PodError:
            continue
        if state.entries and folder(state):         # an empty file left by a refused open is no objective
            found.append(target)
    return found


def _objective_target(cwd: Path, objective: str | None, *, command: str) -> tuple[Path, Path, dict | None]:
    """The log `pod status` or `pod drop` uses. Its own place's log comes first, as always; a folder
    objective whose workspace may be gone is found by id from anywhere, and an id that could mean either is refused."""
    try:
        target, root, _, here = locate(cwd, objective)
    except PodError as exc:
        if not objective or exc.code != "not_a_repository":
            raise
        target, root, here = None, None, None
    state = fold(log.read(target)) if target is not None and target.exists() else None
    if objective is None or (state and state.entries and (
            _same_workspace(state.objective, here) if here and folder(state)
            else not folder(state) and state.objective.get("worktree") == str(root))):
        return target, root, here                    # the objective of this very place
    others = _folder_logs(objective, besides=target)
    local = bool(state and state.entries)
    if len(others) + local > 1:
        raise PodError("objective_unclear", f"More than one objective is called {objective}: "
                       + ", ".join(str(path.parent.name) for path in ([target] if local else []) + others) + ".",
                       fix=f"run `pod {command}` from the objective's own worktree or folder workspace")
    if local:
        return target, root, here
    if not others:
        raise PodError("objective_unknown", f"There is no objective {objective} here or in any folder project.",
                       fix="run `pod status --all`")
    return others[0], Path(fold(log.read(others[0])).objective.get("worktree") or cwd), None


def _drop_target(cwd: Path, objective: str | None) -> tuple[Path, Path, dict | None]:
    return _objective_target(cwd, objective, command="drop")


def _gone_workspace(state: State, here: dict | None, *, command: str = "drop") -> dict | None:
    """Proof, read from Orca now, that a folder objective's own workspace no longer exists.

    None when this terminal is in that workspace. A workspace that still exists is refused: the
    objective is acted on from its own terminal."""
    if not folder(state) or (here is not None and _same_workspace(state.objective, here)):
        return None
    bound, instance = state.objective.get("workspace_id"), state.objective.get("workspace_instance_id")
    proof = orca.gone(bound, instance) if bound and instance else None
    if not proof:
        raise PodError("folder_binding_mismatch", f"Objective {state.id} is bound to workspace {bound} ({instance}), "
                       "which Orca still lists or cannot rule out.",
                       fix=f"run `pod {command}` from the Orca terminal of the objective's own folder workspace")
    return {"workspace_id": bound, "instance_id": instance, "orca": proof}


def _missing_checkout(path: object) -> bool:
    if not isinstance(path, str) or not Path(path).is_absolute():
        return False
    try:
        Path(path).lstat()
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        pass
    return False


def _orphan_drop(state: State, shown: dict, words: str | None, commit: str | None = None) -> dict | None:
    """Check the authority for an unowned Git objective, and its issue and checkout unless its work landed as `commit`."""
    info = state.objective
    repository, worktree = info.get("repository"), info.get("worktree")
    source = info.get("source") or {}
    number, source_repo = source.get("number"), source.get("repository")
    if not commit and (folder(state) or not repository
            or source.get("kind") != "issue" or not source_repo or type(number) is not int or number <= 0
            or not _missing_checkout(worktree)):
        return None
    issue_row = {"number": number, "state": "CLOSED"} if commit else github.issue(source_repo, number)   # landed work needs no such proof
    if not isinstance(issue_row, dict) or issue_row.get("number") != number or issue_row.get("state") != "CLOSED":
        return None
    owner_words = _seat_words(words)
    run = shown["id"]
    if not owner_words:
        command = routefile.load().authorization_verifier
        if not command or not verifier.orphan_drop(command, objective=state.id, repository=repository, run=run):
            raise PodError("not_current_owner", f"Only the verified {repository} lead or the owner may drop this orphan.",
                           fix="run from the verified repository lead's conversation or pass the owner's own --words")
    # The external reads can take time. Recheck the Run binding and the path before recording the drop.
    latest = orca.run_show(run)
    if (latest["coordinator_handle"] is not None or latest["consumer_generation"] != shown["consumer_generation"]
            or not (commit or _missing_checkout(worktree))):
        return None
    return {"run_unowned": {"run": run, "orca": "no_coordinator"}, **({"landed": commit} if commit else {}), **owner_words}


def _drop_proof(state: State, here: dict | None, *, explicit: bool, words: str | None, root: Path) -> dict:
    """Check ownership and the narrowly scoped exceptions to it."""
    gone = _gone_workspace(state, here, command="drop")
    if gone:
        return {"workspace_gone": gone}
    try:
        _require_owner(guard(state, here))
    except PodError as refusal:
        run = state.objective.get("run")
        if refusal.code != "not_current_owner" or not run:
            raise
        try:
            shown = orca.run_show(run)
        except PodError as exc:
            if exc.code == "run_not_found":
                return {"run_gone": {"run": run, "orca": exc.code}}
        else:
            if (isinstance(shown, dict) and shown.get("id") == run
                    and "coordinator_handle" in shown and shown["coordinator_handle"] is None):
                if state.seat:
                    return {"run_unowned": {"run": run, "orca": "no_coordinator"}}
                if explicit and (orphan := _orphan_drop(state, shown, words)) is not None:
                    return orphan
                commit = ending.landed(root, state) if explicit and routefile.load().close_out else None
                if commit and (orphan := _orphan_drop(state, shown, words, commit)) is not None:
                    return orphan
            elif explicit and routefile.load().close_out and isinstance(shown, dict) and shown.get("coordinator_handle"):
                raise PodError("not_current_owner", f"Terminal {shown['coordinator_handle']} coordinates objective {state.id}'s Run "
                               f"{run}.", fix=f"let that conversation end it, or run `pod resume --objective {state.id}` to take it over")
        raise
    return {}


def drop(cwd: Path, objective: str | None, *, why: str, words: str | None = None) -> dict:
    """Stop an objective. Its settled workers are released; unfinished or unmerged work is left where it is.

    A folder objective whose workspace Orca no longer lists can be dropped by id from any terminal;
    that proof is recorded with the drop."""
    target, root, here = _drop_target(cwd, objective)
    with _write_objective(target) as (writer, state):
        proof = _drop_proof(state, here, explicit=objective is not None, words=words, root=root)
        seat_words = _seat_words(words) if state.seat else {}
        if state.seat and (not state.dropped or "run_unowned" in proof) and not seat_words:
            raise PodError(
                "seat_words_required",
                f"Seat objective {state.id} cannot be dropped without j3w1's or the Director's words.",
                fix=f'ask j3w1 or the Director, then run `pod drop --objective {state.id} --why "…" --words "<j3w1\'s or the Director\'s words>"`',
            )
        if not state.dropped:
            writer.append({"kind": "objective", "dropped": True, "why": why,
                           **proof, **seat_words})
            state = fold(writer.entries)
        from . import gate
        result = gate.settle_dropped(writer, state)
        if result:
            state = fold(writer.entries)
        else:
            result = {"objective": state.id, "state": "dropped"}
        if "run_gone" in proof:
            result["cleanup"] = {"kept": [f"everything: Run {proof['run_gone']['run']} is gone"]}
        elif "run_unowned" in proof:
            result["cleanup"] = {"kept": [f"everything: Run {proof['run_unowned']['run']} has no coordinator"]}
        else:
            result.update(cleanup.tidy(writer, root, state, target_head=_target_head(root, state),
                                       again=f"pod drop --objective {state.id} --why …"))
        result.update(ending.finish(writer, target, root))
        ended = result.get("ended", {})
        _notify_closed(writer, state, left=ended.get("not_landed") or ended.get("unfinished"))
    overlays.evaluate()
    return result
