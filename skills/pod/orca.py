"""Pod's port to Orca. Orca owns Runs, Tasks, Dispatches, workers and who coordinates a Run.

Pod stores Orca's identifiers and reads the rest at use. A worker is started only here, with a
request id the caller derives, so a repeated start replays Orca's recorded outcome instead of
starting a second worker, and a coordinator that no longer holds the Run is refused by Orca.
"""

import hashlib
import json
import os
import re
import subprocess
import unicodedata
import uuid

from .errors import PodError

REPEAT = "repeat the same Pod command; a start is replayed, never duplicated"
FIXES = {"consumer_fenced": "this conversation does not coordinate the objective's Run (it holds another Run, or another "
                            "conversation took this one over); run `pod resume` for this objective",
         "request_mismatch": "this assignment was already started with a different packet; dispatch a new assignment"}
UNKNOWN = ("runtime_timeout", "runtime_unavailable", "invalid_runtime_response")   # Orca itself does not know
SETTLED = ("completed", "failed", "succeeded", "stopped", "abandoned", "cancelled", "released")
WORKER_PAGE_SIZE = 100
WORKER_PAGE_BUDGET = 20


def _call_reply(*args: str, stdin: str | None = None, timeout: int = 90, all_runs: bool = False) -> tuple[dict, int]:
    """One Orca command, returning its parsed JSON envelope (with `ok`, `result`/`error` and `_meta`) and exit code."""
    what = " ".join(args[:2])
    options = {}
    if all_runs:
        # worker-list defaults to every Run from outside a coordinator's terminal and workspace.
        caller = {"ORCA_TERMINAL_HANDLE", "ORCA_AGENT_SESSION_ID", "ORCA_WORKTREE_ID", "ORCA_WORKSPACE_ID",
                  "ORCA_PANE_KEY", "ORCA_TAB_ID", "ORCA_AGENT_LAUNCH_TOKEN"}
        options = {"cwd": "/", "start_new_session": True,
                   "env": {key: value for key, value in os.environ.items() if key not in caller}}
    try:
        flags = ["--json", "--full"] if args[0] == "orchestration" else ["--json"]     # only orchestration has a short view
        done = subprocess.run(["orca", *args, *flags], capture_output=True, timeout=timeout,
                              input=None if stdin is None else stdin.encode(), **options)
    except FileNotFoundError as exc:
        raise PodError("orca_unavailable", "The `orca` command is not on PATH.", fix="install Orca or run Pod inside it") from exc
    except subprocess.TimeoutExpired as exc:
        raise PodError("orca_unknown", f"orca {what} did not answer in {timeout} s; its outcome is unknown.", fix=REPEAT) from exc
    try:
        reply = json.loads(done.stdout.decode(errors="replace"), strict=False)
    except ValueError:
        reply = None
    if not isinstance(reply, dict) or "ok" not in reply:
        raise PodError("orca_unknown", f"orca {what} gave no readable answer; its outcome is unknown.", fix=REPEAT)
    if not reply["ok"]:
        error = reply.get("error") or {}
        code = str(error.get("code") or "orca_refused")
        if code in UNKNOWN:
            raise PodError("orca_unknown", f"orca {what} could not say what happened ({code}).", fix=REPEAT)
    return reply, done.returncode


def call(*args: str, stdin: str | None = None, timeout: int = 90, all_runs: bool = False) -> dict:
    """One Orca command. Returns its result, or raises the refusal Orca gave."""
    reply, exit_code = _call_reply(*args, stdin=stdin, timeout=timeout, all_runs=all_runs)
    if not reply["ok"]:
        error = reply.get("error") or {}
        code = str(error.get("code") or "orca_refused")
        raise PodError(code, f"Orca refused: {str(error.get('message') or '')[:400]}",
                       fix=FIXES.get(code, "read Orca's message and correct the request"))
    if exit_code != 0:
        what = " ".join(args[:2])
        raise PodError("orca_unknown", f"orca {what} exited {exit_code}; its outcome is unknown.", fix=REPEAT)
    return reply.get("result") or {}


def folder_workspace(path: str) -> dict | None:
    """The registered Orca folder workspace of the calling terminal, when it is at `path`; else None.

    Every workspace of a folder project can share one path, so the directory never says which one
    this is: the terminal Orca started the caller in does. Pod keeps the workspace's address, its
    instance and its project.
    """
    handle = os.environ.get("ORCA_TERMINAL_HANDLE")
    if not handle:
        return None
    try:
        terminal = call("terminal", "show", "--terminal", handle).get("terminal") or {}
    except PodError as exc:
        if exc.code == "orca_unknown":
            raise
        return None
    held = str(terminal.get("worktreeId") or "")
    if not held:
        return None
    found = workspace(held if held.startswith(("folder:", "id:", "identity:")) else f"id:{held}")   # `<repo>::<path>…` as is
    return found if found and found["path"] == path and terminal.get("worktreePath") in (None, path) else None


AMBIGUOUS = re.compile(r"(several|multiple|more than one) (folder )?(workspaces|worktrees)|matches several", re.I)


def _says_several(message: str, selector: str) -> bool:
    """Orca's message names several matches somewhere other than inside the selector it echoes."""
    echoes = [match.span() for match in re.finditer(re.escape(selector), message)] if selector else []
    return any(not any(start <= found.start() and found.end() <= end for start, end in echoes)
               for found in AMBIGUOUS.finditer(message))


def workspace(selector: str) -> dict | None:
    """The Orca folder workspace an exact selector names, or None when it names none or not a folder.

    A selector Orca refuses as naming several workspaces is refused here too, never guessed. A
    workspace without a native instance id cannot be bound, so it is not returned.
    """
    try:
        row = call("worktree", "show", "--worktree", selector).get("worktree") or {}
        project, path = str(row.get("repoId") or ""), str(row.get("path") or "")
        kind = (call("repo", "show", "--repo", f"id:{project}").get("repo") or {}).get("kind") if project else None
    except PodError as exc:
        if exc.code == "orca_unknown":
            raise
        if "ambiguous" in exc.code or _says_several(str(exc), selector):
            raise PodError("folder_workspace_ambiguous", f"Orca names several folder workspaces for {selector}.",
                           fix="start the coordinator in its own folder workspace, whose terminal names exactly one") from exc
        return None
    address, ident = str((row.get("address") or {}).get("worktree") or ""), str(row.get("id") or "")
    own = ident.startswith(f"{project}::{path}") and address == f"id:{ident}"     # the root, or `…::workspace:<uuid>`
    if kind != "folder" or not path or not row.get("instanceId") or not (address.startswith("folder:") or own):
        return None
    return {"path": path, "workspace_id": address, "instance_id": str(row["instanceId"]), "project": project}


def gone(selector: str, instance: str) -> str | None:
    """How Orca proves the bound workspace instance no longer exists: it names no workspace for the
    selector, or names one with another instance. None when it does not; any other refusal proves nothing."""
    try:
        row = call("worktree", "show", "--worktree", selector).get("worktree") or {}
    except PodError as exc:
        if exc.code == "selector_not_found":
            return "selector_not_found"
        if exc.code == "orca_unknown":
            raise
        return None
    now = str(row.get("instanceId") or "")
    return f"instance {now}" if now and now != instance else None


def request_id(repository: str, objective: str, assignment: str, attempt: int) -> str:
    """The same assignment and attempt always give the same request, so a retry cannot start twice."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pod:{repository}:{objective}:{assignment}:{attempt}"))


def stop_request_id(repository: str, objective: str, assignment: str, dispatch: str) -> str:
    """Deterministic request id for stopping one assignment's Dispatch so retries read Orca's receipt."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pod:stop:{repository}:{objective}:{assignment}:{dispatch}"))


def _run_binding(result: object, *, expected: str | None = None) -> dict | None:
    if isinstance(result, dict) and "run" in result:
        run = result["run"]
        if run is None and expected is None:
            return None
        if isinstance(run, dict) and "coordinator_handle" in run:
            ident, handle, generation = run.get("id"), run["coordinator_handle"], run.get("consumer_generation")
            # A structured coordinator without a pane has an explicit null handle.
            if (isinstance(ident, str) and ident and (expected is None or ident == expected)
                    and (handle is None or isinstance(handle, str) and handle)
                    and type(generation) is int and generation >= 1):
                return run
    what = f"a complete Run binding for {expected}" if expected else "this conversation's Run binding"
    raise PodError("orca_unknown", f"Orca did not report {what}.", fix=REPEAT)


def run_current(*, timeout: int | None = None) -> dict | None:
    """The full Run record Orca binds to the calling conversation, or explicit absence."""
    if timeout is None:
        return _run_binding(call("orchestration", "run-current"))
    return _run_binding(call("orchestration", "run-current", timeout=timeout))


def run_create(objective: str) -> str:
    return call("orchestration", "run-create", "--objective", objective[:200])["run"]["id"]


def run_use(run: str) -> dict:
    """Bind this conversation as the Run's coordinator. Orca fences the earlier one."""
    return _run_binding(call("orchestration", "run-use", "--id", run), expected=run)


def run_show(run: str) -> dict:
    """The full Run record Orca holds for `run`, validated as a complete binding."""
    return _run_binding(call("orchestration", "run-show", "--id", run), expected=run)


def capacity_recipient(run: str) -> str:
    """Use Orca's current coordinator handle when it exposes one."""
    result = call("orchestration", "run-show", "--environment", "local", "--id", run, timeout=15)
    binding = _run_binding(result, expected=run)
    # Orca refuses a Run-addressed send when the sender's active Dispatch belongs
    # to a different Run. A terminal-addressed send uses the coordinator's pane
    # or an earlier handle for it to resolve the destination Run's mailbox.
    return binding["coordinator_handle"] or f"run:{run}"


def notify_run(run: str | None, recipient: str, request: str, *, subject: str, body: str,
               recover: bool = False) -> bool:
    """Confirm one mail delivery to a Run (via terminal handle or run:ID), optionally checking an earlier receipt."""
    result = None
    if recover:
        answer = call("orchestration", "request-show", "--environment", "local", "--request", request, timeout=15)
        if not isinstance(answer, dict):
            return False
        if answer.get("state") == "completed":
            result = answer.get("receipt") or {}
        elif answer.get("state") not in ("absent", "pending"):
            return False
    if result is None:
        result = call("orchestration", "send", "--environment", "local", "--to", recipient,
                      "--type", "handoff", "--subject", subject, "--body", body,
                      "--retry-request", request, timeout=15)
    message = result.get("message") if isinstance(result, dict) else None
    if not isinstance(message, dict) or not isinstance(message.get("id"), str) or not message["id"]:
        return False
    destination = message.get("to_handle")
    if run is not None:
        if destination and destination != f"run:{run}":
            raise PodError("wake_misdirected", "Orca routed the handoff to a different mailbox.")
        return destination == f"run:{run}"
    return bool(destination)


def wake_for_capacity(run: str, recipient: str, request: str, *, recover: bool) -> bool:
    """Confirm one mail delivery, reading Orca's receipt if an earlier attempt might have sent it."""
    return notify_run(run, recipient, request, subject="Worker slot available",
                      body="a worker slot is free; retry your dispatch", recover=recover)


def _worktree_selector(ident: str) -> str:
    return ident if ident.startswith(("folder:", "id:", "identity:", "path:")) else f"id:{ident}"


def _worktree_id_from_effects(effects: object) -> str | None:
    if isinstance(effects, list):
        for item in effects:
            if isinstance(item, dict) and item.get("kind") == "worktree":
                ident = item.get("id")
                if isinstance(ident, str) and ident.strip():
                    return ident.strip()
    return None


def _worktree_id_from_start(result: dict) -> str | None:
    launch = result.get("launch") if isinstance(result.get("launch"), dict) else {}
    for candidate in (result.get("worktreeId"), launch.get("worktreeId")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return _worktree_id_from_effects(result.get("effects"))


def start(*, run: str, spec: str, title: str, worktree: str, route: tuple[str, str, str | None], request: str,
          name: str | None = None, worktree_name: str | None = None,
          new_from: tuple[str, str] | None = None) -> dict:
    """Start one worker. Repeating the call with the same request returns the first outcome.

    `new_from` is the repository and branch a new worktree is made from. Without it Orca would
    make the worktree in the coordinator's own repository, which need not be the objective's.
    """
    agent, model, effort = route
    args = ["orchestration", "worker-start", "--spec-file", "-", "--task-title", title, "--worktree", worktree,
            "--agent", agent, "--model", model]
    if effort:
        args += ["--effort", effort]
    args += ["--run", run, "--retry-request", request]
    args += (["--name", worktree_name] if (new_from and worktree_name) else []) + (
        ["--display-name", name] if name else []) + (
        ["--repo", f"path:{new_from[0]}", "--base-branch", new_from[1]] if new_from else [])
    result = call(*args, stdin=spec, timeout=180)
    launch = result.get("launch") or {}
    if result.get("state") == "outcome_unknown" or not result.get("taskId"):
        raise PodError("orca_unknown", "Orca accepted the start and does not know whether the worker is running.", fix=REPEAT)
    wt_id = _worktree_id_from_start(result)
    return {"task": result.get("taskId"), "dispatch": result.get("dispatchId"), "state": result.get("state"),
            "replayed": bool((result.get("mutation") or {}).get("replayed")),
            "effective": launch.get("effective"), "requested": launch.get("requested"),
            **({"worktree_id": wt_id} if wt_id else {})}


def worker_worktree(dispatch: str, *, timeout: int = 15) -> str | None:
    """Read a worker Dispatch's Orca worktreeId from `worker-show`."""
    result = call("orchestration", "worker-show", "--dispatch", dispatch, timeout=timeout)
    if not isinstance(result, dict):
        return None
    worker = result.get("worker") if isinstance(result.get("worker"), dict) else {}
    start_options = worker.get("startOptions") if isinstance(worker.get("startOptions"), dict) else {}
    terminal_res = result.get("terminalResource") if isinstance(result.get("terminalResource"), dict) else {}
    terminal = result.get("terminal") if isinstance(result.get("terminal"), dict) else {}
    for candidate in (worker.get("worktreeId"), start_options.get("resolvedWorktreeId"),
                      terminal_res.get("worktreeId"), terminal.get("worktreeId")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return _worktree_id_from_effects(worker.get("effects"))


def worktree_show(selector: str, *, timeout: int = 15) -> dict:
    """Read one Orca worktree record by selector."""
    row = call("worktree", "show", "--worktree", selector, timeout=timeout).get("worktree")
    if not isinstance(row, dict) or not row.get("id"):
        raise PodError("orca_unknown", f"Orca did not return a worktree record for {selector}.")
    return row


def worktree_set_parent(selector: str, parent_selector: str, *, timeout: int = 15) -> dict:
    """Set the Orca parent worktree for `selector`."""
    return call("worktree", "set", "--worktree", selector, "--parent-worktree", parent_selector, timeout=timeout)


def ensure_worktree_parent(started: dict, coordinator_root: str) -> str | None:
    """Ensure a new-child worker's worktree has the coordinator's worktree as its Orca parent.

    Returns a single-line warning string on any failure, or None when already right or updated.
    Never raises: a parent-link failure never voids or fails a dispatch.
    """
    label = str(started.get("worktree_id") or started.get("dispatch") or "new-child worktree")
    try:
        wt_id = started.get("worktree_id")
        if not (isinstance(wt_id, str) and wt_id.strip()):
            dispatch_id = started.get("dispatch")
            wt_id = worker_worktree(dispatch_id) if isinstance(dispatch_id, str) and dispatch_id else None
        if not wt_id:
            return f"could not set parent for new-child worktree ({label}): Orca named no worktree"
        label = wt_id.partition("::")[2] or wt_id
        new_row = worktree_show(_worktree_selector(wt_id))
        new_id = str(new_row["id"])
        label = str(new_row.get("path") or new_id)
        coord_row = worktree_show(f"path:{coordinator_root}")
        coord_id = str(coord_row["id"])
        if new_id == coord_id or new_row.get("parentWorktreeId") == coord_id:
            return None
        worktree_set_parent(_worktree_selector(new_id), _worktree_selector(coord_id))
    except PodError as exc:
        reason = "outcome unknown" if exc.code == "orca_unknown" else f"{exc.code}: {exc}"
        return f"could not set parent for new-child worktree {label} ({reason})"
    except Exception as exc:
        return f"could not set parent for new-child worktree {label} ({type(exc).__name__})"
    return None


def follow_up(*, run: str, dispatch: str, spec: str, subject: str, request: str) -> dict:
    """Send the next step to a finished worker's Dispatch. Orca starts it as a follow-up Task with its own
    Dispatch and its receipt names both; mail to a worker still working names none. Repeating the call with
    the same request replays the first outcome instead of sending twice."""
    result = call("orchestration", "send", "--to", f"dispatch:{dispatch}", "--subject", subject, "--body-file", "-",
                  "--run", run, "--retry-request", request, stdin=spec, timeout=180)
    if result.get("state") == "outcome_unknown":
        raise PodError("orca_unknown", "Orca accepted the follow-up and does not know whether the worker took it.", fix=REPEAT)
    return follow_up_receipt(result)


_NEW_TERMINAL_DELIVERIES = ("reopened", "started_fresh")


def follow_up_receipt(result: dict) -> dict:
    """What a send receipt says, from the reply or from `request-show`: a follow-up Task only with a delivery."""
    delivery = result.get("delivery")
    launch = result.get("launch") if isinstance(result.get("launch"), dict) else {}
    effects = result.get("effects")
    agent_terminals = [
        item for item in effects
        if isinstance(item, dict) and item.get("kind") == "terminal" and item.get("role") == "agent"
    ] if isinstance(effects, list) else []
    new_terminal = (
        delivery in _NEW_TERMINAL_DELIVERIES
        and len(agent_terminals) == 1
        and agent_terminals[0].get("action") == "created"
    )
    return {"task": result.get("taskId") if delivery else None, "dispatch": result.get("dispatchId") if delivery else None,
            "state": result.get("state"), "delivery": delivery, "new_terminal": new_terminal,
            "mail": isinstance(result.get("message"), dict) and bool(result["message"].get("id")),
            "follow_up_of": result.get("followUpOf"),
            "effective": launch.get("effective"), "replayed": bool((result.get("mutation") or {}).get("replayed"))}


_ORCA_TASK_TITLE_LIMIT = 80
_ORCA_HUMANIZE_MAX_INPUT = 512
_ORCA_HUMANIZE_LIMIT = 40
# ECMAScript WhiteSpace + LineTerminator (matching JS `\s`, `String.prototype.trim`, and `VAw` in orcad-server.js).
_JS_WS_CHARS = "\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_JS_WS_CLASS = r"[\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
_JS_NON_WS_CLASS = r"[^\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
_JS_WS_RUN_RE = re.compile(rf"{_JS_WS_CLASS}+")
_ORCA_URL_RE = re.compile(rf"https?://{_JS_NON_WS_CLASS}+", re.I)
_ORCA_PREFIX_RE = re.compile(rf"^(?:issue|task|bug|feature|pr){_JS_WS_CLASS}*(?:#?\d+)?{_JS_WS_CLASS}*[:-]{_JS_WS_CLASS}*", re.I)
_ORCA_POLITE_PREFIXES = (
    re.compile(rf"^(?:can|could|would){_JS_WS_CLASS}+you(?:{_JS_WS_CLASS}+please)?{_JS_WS_CLASS}+", re.I),
    re.compile(rf"^please(?:{_JS_WS_CLASS}+|$)", re.I),
    re.compile(rf"^i{_JS_WS_CLASS}+(?:want|need){_JS_WS_CLASS}+(?:you{_JS_WS_CLASS}+)?to{_JS_WS_CLASS}+", re.I),
    re.compile(rf"^help{_JS_WS_CLASS}+me(?:{_JS_WS_CLASS}+to)?{_JS_WS_CLASS}+", re.I),
    re.compile(rf"^help{_JS_WS_CLASS}+", re.I),
    re.compile(rf"^let'?s{_JS_WS_CLASS}+", re.I),
    re.compile(rf"^we{_JS_WS_CLASS}+need{_JS_WS_CLASS}+to{_JS_WS_CLASS}+", re.I),
    re.compile(rf"^need{_JS_WS_CLASS}+to{_JS_WS_CLASS}+", re.I),
)


def _utf16_len(text: str) -> int:
    """Length of `text` in UTF-16 code units, matching JavaScript `String.prototype.length`."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _utf16_slice(text: str, limit: int) -> str:
    """First `limit` UTF-16 code units of `text`, matching JS `String.prototype.slice(0, limit)` (including lone surrogates)."""
    return text.encode("utf-16-le", "surrogatepass")[: limit * 2].decode("utf-16-le", "surrogatepass")


def _orca_project_task_title(text: str, limit: int = _ORCA_TASK_TITLE_LIMIT) -> str:
    """Orca's Task title projection (`Jln` via `AKs` -> `Jco` -> `jB` in orcad-server.js)."""
    collapsed = _JS_WS_RUN_RE.sub(" ", text.strip(_JS_WS_CHARS))
    if not collapsed or _utf16_len(collapsed) <= limit:
        return collapsed
    prefix = _utf16_slice(collapsed, limit - 3)
    if prefix and 0xD800 <= ord(prefix[-1]) <= 0xDBFF:
        prefix = prefix[:-1]
    return f"{prefix.rstrip(_JS_WS_CHARS)}..."


def _orca_words(text: str) -> str:
    """Keep Unicode letters, numbers and JS whitespace; collapse runs of whitespace to single ASCII spaces."""
    chars = [" " if ch in _JS_WS_CHARS else (ch if unicodedata.category(ch)[0] in ("L", "N") else " ") for ch in text]
    return " ".join("".join(chars).split())


def _capitalize_first_letter(text: str) -> str:
    """Uppercase the first Unicode letter, matching Orca's `e.replace(/\\p{L}/u, ...)`."""
    for index, ch in enumerate(text):
        if unicodedata.category(ch)[0] == "L":
            return text[:index] + ch.upper() + text[index + 1:]
    return text


def _orca_truncate(text: str, limit: int = _ORCA_HUMANIZE_LIMIT) -> str:
    """Orca's word-boundary truncation (`qAw` in orcad-server.js) at 40 UTF-16 code units."""
    if _utf16_len(text) <= limit:
        return text
    head = _utf16_slice(text, limit)
    trimmed = head.strip(_JS_WS_CHARS)
    if len(trimmed) < len(head):
        return trimmed
    cut = trimmed.rfind(" ")
    return trimmed[:cut].strip(_JS_WS_CHARS) if cut >= 0 and _utf16_len(trimmed[:cut]) >= int(limit * 0.55) else trimmed


def _orca_humanized_full(text: str) -> str:
    """Orca's pre-truncation tab-title humanization (`AKs` -> `Jco` -> `jB` -> `XAw` -> `emm` in orcad-server.js)."""
    projected = _orca_project_task_title(text)
    if not projected:
        return ""
    raw = _utf16_slice(projected, _ORCA_HUMANIZE_MAX_INPUT).strip(_JS_WS_CHARS)
    raw = _ORCA_URL_RE.sub(" ", raw)
    raw = re.sub(r"[`*_~#>\[\]{}()]", " ", raw)
    raw = _ORCA_PREFIX_RE.sub("", raw)
    head = re.split(r"[.!?;\n\r\u2028\u2029]", raw, maxsplit=1)[0].strip(_JS_WS_CHARS)
    if not head:
        return ""
    for _ in range(3):
        before = head
        for pattern in _ORCA_POLITE_PREFIXES:
            head = pattern.sub("", head)
        head = head.strip(_JS_WS_CHARS)
        if head == before:
            break
    words = _orca_words(head)
    return _capitalize_first_letter(words) if words else ""


def _is_humanized_task_title(current: str, task_title: str, marker: str) -> bool:
    """Match only the exact output of Orca's humanize-then-truncate pipeline for this assignment's task title."""
    if not (marker.startswith("[") and marker.endswith("]")):
        return False
    obj_part, sep, ident_part = marker[1:-1].rpartition(":")
    if not sep or not obj_part or not ident_part:
        return False
    obj_words, ident_words = _orca_words(obj_part), _orca_words(ident_part)
    if not obj_words or not ident_words:
        return False
    marker_prefix = _capitalize_first_letter(f"{obj_words} {ident_words}")
    full = _orca_humanized_full(task_title)
    if not (full == marker_prefix or full.startswith(marker_prefix + " ")):
        return False
    truncated = _orca_truncate(full)
    return bool(truncated) and current == truncated and (truncated == marker_prefix or truncated.startswith(marker_prefix + " "))


def _is_default_tab_title(current: str, task_id: str | None = None, task_title: str | None = None,
                          marker: str | None = None, v0232_task_title: str | None = None) -> bool:
    """Match Orca's default, the exact or humanized Task title (including 0.23.2), or the daemon's guarded rename."""
    if not current.strip():
        return True
    if task_id and current == f"worker-{task_id}":
        return True
    if current in (task_title, v0232_task_title):
        return True
    if marker and task_title and task_title.startswith(marker + " "):
        if _is_humanized_task_title(current, task_title, marker):
            return True
        head, sep, rest = current.partition(" · ")
        if sep and re.fullmatch(r"[A-Za-z][A-Za-z ()]{0,23}", head):
            if rest in (task_title, v0232_task_title):
                return True
            rest = re.sub(r" · [A-Za-z0-9.\-]+/[a-z]+$", "", rest)       # a daemon's trailing model/effort
            if rest in (task_title, v0232_task_title):
                return True
            # Orca's readback truncation: the task title's own leading words, then an ellipsis
            return rest.endswith("…") and len(rest) > len(marker) + 2 and task_title.startswith(rest[:-1])
    return False


def rename(run: str, started: dict, title: str, *, task_title: str | None = None,
           marker: str | None = None, workspace: str | None = None,
           v0232_task_title: str | None = None, exclude_dispatch: str | None = None) -> str | None:
    """Give a default-titled worker tab a readable title. Returns why it could not, or None; never raises."""
    try:
        rows = workers(run, 15, started.get("dispatch"))
        worker = next((row for row in rows if row["dispatch"] == started.get("dispatch")), None)
        handle = worker.get("handle") if isinstance(worker, dict) else None
        if not handle:
            return "Orca named no terminal for the worker"
        if exclude_dispatch and any(row["dispatch"] == exclude_dispatch and row.get("handle") == handle for row in rows):
            return None
        worktree = worker.get("worktree")
        # Orca has no atomic conditional rename; reading the title first accepts a narrow concurrent-rename window.
        # A folder workspace shares its path with the project's other workspaces, so only its own address names it.
        selector = workspace or (f"path:{worktree}" if worktree else None)
        args = ("terminal", "list", "--worktree", selector) if selector else ("terminal", "list")
        reply = call(*args, timeout=15)
        listed = reply.get("terminals") if isinstance(reply, dict) else None
        if not isinstance(listed, list):
            return "terminal title could not be read"
        terminal = next((item for item in listed if isinstance(item, dict) and item.get("handle") == handle), None)
        current = terminal.get("title") if isinstance(terminal, dict) else None
        if not isinstance(current, str):
            return "terminal title could not be read"
        task_id = started.get("task") or (worker.get("task") if isinstance(worker, dict) else None)
        if not _is_default_tab_title(current, task_id, task_title, marker, v0232_task_title):
            return None
        try:
            call("terminal", "rename", "--terminal", handle, "--title", title, timeout=15)
        except PodError as exc:
            return "outcome unknown, the title may have changed" if exc.code == "orca_unknown" else exc.code
    except PodError as exc:
        return exc.code
    except Exception as exc:      # cosmetic: nothing here may fail a dispatch that already started a worker
        return type(exc).__name__
    return None


def failure(dispatch: str) -> str:
    """Why Orca says a Dispatch failed, in its own words; empty when it does not say."""
    try:
        return str((call("orchestration", "worker-show", "--dispatch", dispatch).get("dispatch") or {}).get("lastFailure") or "")
    except PodError:
        return ""


def _meta_runtime_id(reply: dict) -> str | None:
    meta = reply.get("_meta")
    value = meta.get("runtimeId") if isinstance(meta, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _local_worker(result: dict, dispatch: str) -> dict | None:
    """Match the Dispatch and its worker before using the local agent terminal handle."""
    dispatch_row = result.get("dispatch")
    worker = result.get("worker")
    if not isinstance(dispatch_row, dict) or not isinstance(worker, dict):
        return None
    if dispatch_row.get("id") != dispatch or worker.get("dispatchId") != dispatch:
        return None
    host_scope = dispatch_row.get("hostScope")
    if not isinstance(host_scope, dict) or host_scope.get("kind") != "local":
        return None
    handle = worker.get("agentTerminalHandle")
    if not isinstance(handle, str) or not handle.strip() or "\x00" in handle:
        return None
    return worker


def runtime_ended(dispatch: str) -> dict | None:
    """Prove from live Orca that a local worker's launching runtime ended.

    Requires two positive observations from the live Orca server:
    1. The worker was launched by a runtime id different from the live `_meta.runtimeId`
       (`terminalResource.endpointId` when present, which survives abandonment overwriting
       `worker.runtimeEpoch`; else `worker.runtimeEpoch`).
    2. The live Orca refuses the worker's agent terminal handle with `terminal_handle_stale`
       under that same live runtime id.

    Returns the proof dict when both hold, or None when proof is absent or inconclusive.
    Raises `orca_unknown` / `orca_unavailable` when Orca cannot be read.
    """
    if not isinstance(dispatch, str) or not dispatch:
        return None
    reply, exit_code = _call_reply("orchestration", "worker-show", "--dispatch", dispatch, timeout=15)
    if exit_code != 0 or reply["ok"] is not True:
        return None
    live_runtime = _meta_runtime_id(reply)
    result = reply.get("result")
    if not live_runtime or not isinstance(result, dict) or result.get("terminal") is not None:
        return None
    worker_row = _local_worker(result, dispatch)
    if worker_row is None:
        return None
    terminal_resource = result.get("terminalResource")
    projection = result.get("projection")
    if projection is not None:
        if not isinstance(projection, dict):
            return None
        host = projection.get("host")
        if host is not None and (not isinstance(host, dict) or host.get("kind") != "local"):
            return None
    if terminal_resource is not None and not isinstance(terminal_resource, dict):
        return None
    handle = worker_row["agentTerminalHandle"].strip()
    endpoint_id = None
    if terminal_resource is not None:
        res_handle = terminal_resource.get("terminalHandle")
        if res_handle is not None and (not isinstance(res_handle, str) or res_handle.strip() != handle):
            return None
        raw_endpoint = terminal_resource.get("endpointId")
        if raw_endpoint is not None:
            if not isinstance(raw_endpoint, str) or not raw_endpoint.strip():
                return None
            endpoint_id = raw_endpoint.strip()
    raw_epoch = worker_row.get("runtimeEpoch")
    if raw_epoch is not None and (not isinstance(raw_epoch, str) or not raw_epoch.strip()):
        return None
    runtime_epoch = raw_epoch.strip() if isinstance(raw_epoch, str) else None
    if endpoint_id is not None:
        launching_runtime, launching_field = endpoint_id, "terminalResource.endpointId"
    elif runtime_epoch is not None:
        launching_runtime, launching_field = runtime_epoch, "worker.runtimeEpoch"
    else:
        return None
    if launching_runtime == live_runtime:
        return None
    term_reply, _ = _call_reply("terminal", "show", "--terminal", handle, timeout=15)
    if term_reply["ok"]:
        return None
    error = term_reply.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if code != "terminal_handle_stale":
        return None
    if _meta_runtime_id(term_reply) != live_runtime:
        return None
    proof = {
        "live_runtime": live_runtime,
        "launching_runtime": launching_runtime,
        "launching_field": launching_field,
        "handle": handle,
        "terminal_error": code,
    }
    raw_incarnation = result["dispatch"].get("processIncarnation")
    if isinstance(raw_incarnation, str) and raw_incarnation.strip():
        proof["process_incarnation"] = raw_incarnation.strip()
    return proof


def _same_agent_terminal(result: dict, terminal: dict) -> bool:
    """Reject a reused handle or any disagreement with worker-show's process identity."""
    dispatch = result["dispatch"]
    observed = result.get("terminal", {})
    resource = result.get("terminalResource")
    if resource is None:
        resource = {}
    if not isinstance(observed, dict) or not isinstance(resource, dict):
        return False
    if "connected" in observed and observed["connected"] is not False:
        return False
    if "exitCause" in observed and observed["exitCause"] != terminal["exitCause"]:
        return False
    if any("verdict" in row and row["verdict"] != "exited" for row in (observed, terminal)):
        return False
    for field in ("handle", "ptyId", "incarnationId", "tabId", "leafId", "worktreeId", "executionHostId"):
        if field in observed and field in terminal and observed[field] != terminal[field]:
            return False
    handle = terminal["handle"]
    if dispatch.get("assigneeHandle", handle) != handle or resource.get("terminalHandle", handle) != handle:
        return False
    if resource.get("ownerDispatchId", dispatch["id"]) != dispatch["id"]:
        return False
    if "worktreeId" in terminal:
        for row in (result["worker"], resource):
            if "worktreeId" in row and row["worktreeId"] != terminal["worktreeId"]:
                return False
    # Orca stores the pane and process as composite IDs on the Dispatch.
    if terminal.get("tabId") and terminal.get("leafId"):
        pane = f"{terminal['tabId']}:{terminal['leafId']}"
        if dispatch.get("assigneePaneKey", pane) != pane:
            return False
    if terminal.get("ptyId") and terminal.get("incarnationId"):
        process = f"{terminal['ptyId']}:{terminal['incarnationId']}"
        if dispatch.get("processIncarnation", process) != process or resource.get("endpointIncarnation", process) != process:
            return False
    return True


def terminal_closed(dispatch: str) -> dict | None:
    """Prove that a local worker exited and Orca recorded its own agent terminal closing."""
    if not isinstance(dispatch, str) or not dispatch:
        return None
    reply, exit_code = _call_reply("orchestration", "worker-show", "--dispatch", dispatch, timeout=15)
    result = reply.get("result")
    if exit_code != 0 or reply["ok"] is not True or not isinstance(result, dict):
        return None
    worker = _local_worker(result, dispatch)
    if worker is None or worker.get("state") == "abandoned" or worker.get("stage") != "process_exited":
        return None
    observation = result.get("observation")
    if (not isinstance(observation, dict) or observation.get("status") != "exited"
            or observation.get("exactWorker") is not True):
        return None
    handle = worker["agentTerminalHandle"]
    term_reply, term_exit = _call_reply("terminal", "show", "--terminal", handle, timeout=15)
    shown = term_reply.get("result")
    if term_exit != 0 or term_reply["ok"] is not True or not isinstance(shown, dict):
        return None
    terminal = shown.get("terminal")
    if not isinstance(terminal, dict) or terminal.get("handle") != handle or terminal.get("connected") is not False:
        return None
    cause = terminal.get("exitCause")
    kind = cause.get("kind") if isinstance(cause, dict) else None
    # Orca's TerminalExitCause includes unknown exits such as stop_unverified and host_lost.
    if kind not in ("operator_close", "signaled", "exited"):
        return None
    if _meta_runtime_id(reply) != _meta_runtime_id(term_reply):
        return None
    if not _same_agent_terminal(result, terminal):
        return None
    return {"proof": "terminal_closed", "handle": handle, "exit_cause": kind, "worker_stage": worker["stage"]}


_STOP_INELIGIBLE_STATES = frozenset(SETTLED) | {"stopping", "stop_unknown"}
_NON_STOPPED_STATES = frozenset({
    "stopping", "stop_unknown", "outcome_unknown", "running", "ready", "starting", "abandoned", "failed", "succeeded",
})
_UNCONFIRMED_HELPER_STATES = _NON_STOPPED_STATES | {"unconfirmed", "error"}


def _clean_handle(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() and "\x00" not in value else None


def _activity_from_show(result: dict) -> str | None:
    projection = result.get("projection")
    stage = projection.get("stage") if isinstance(projection, dict) else None
    raw_activity = stage.get("activity") if isinstance(stage, dict) else None
    return raw_activity.strip() if isinstance(raw_activity, str) and raw_activity.strip() else None


def _live_worker_record(result: dict, dispatch: str) -> dict | None:
    """Match a worker-show result whose Dispatch is dispatched and worker has positive live evidence."""
    dispatch_row = result.get("dispatch")
    worker = result.get("worker")
    if not (isinstance(dispatch_row, dict) and isinstance(worker, dict)):
        return None
    if dispatch_row.get("id") != dispatch or worker.get("dispatchId") != dispatch:
        return None
    if dispatch_row.get("status") != "dispatched":
        return None
    worker_state = worker.get("state")
    if not isinstance(worker_state, str) or not worker_state.strip():
        return None
    if worker_state.strip().lower() in _STOP_INELIGIBLE_STATES:
        return None
    task = result.get("task")
    if isinstance(task, dict) and (task.get("result") is not None or task.get("status") in ("completed", "failed")):
        return None
    projection = result.get("projection")
    liveness = projection.get("liveness") if isinstance(projection, dict) else None
    verdict = liveness.get("verdict") if isinstance(liveness, dict) else None
    if verdict != "live":
        return None
    observation = result.get("observation")
    if isinstance(observation, dict) and observation.get("status") not in (None, "live"):
        return None
    terminal = result.get("terminal")
    if isinstance(terminal, dict):
        if terminal.get("connected") is False:
            return None
        if "verdict" in terminal and terminal.get("verdict") != "live":
            return None
    activity = _activity_from_show(result)
    handle = _clean_handle(worker.get("agentTerminalHandle"))
    return {
        "worker_state": worker_state.strip(),
        **({"activity": activity} if activity else {}),
        **({"handle": handle} if handle else {}),
    }


def live_without_report(dispatch: str) -> dict | None:
    """Prove from fresh `worker-show` that a worker is live on a dispatched Dispatch with no report."""
    if not isinstance(dispatch, str) or not dispatch:
        return None
    reply, exit_code = _call_reply("orchestration", "worker-show", "--dispatch", dispatch, timeout=15)
    result = reply.get("result")
    if exit_code != 0 or reply["ok"] is not True or not isinstance(result, dict):
        return None
    return _live_worker_record(result, dispatch)


def idle_without_report(dispatch: str) -> dict | None:
    """Status hint: fresh `worker-show` shows a live ready worker whose projection activity is done."""
    record = live_without_report(dispatch)
    if record is None or record.get("worker_state") != "ready" or record.get("activity") != "done":
        return None
    return record


def _stop_receipt_confirmed(result: object, dispatch: str) -> bool:
    """Whether a worker-stop receipt confirms a stop for `dispatch` with no unconfirmed primary or helper state."""
    if not isinstance(result, dict):
        return False
    if result.get("dispatchId") not in (None, dispatch):
        return False
    states = []
    for key in ("state", "workerState"):
        value = result.get(key)
        if value is not None:
            if value in _NON_STOPPED_STATES:
                return False
            states.append(value)
    stop_worker = result.get("worker")
    if isinstance(stop_worker, dict):
        if stop_worker.get("dispatchId") not in (None, dispatch):
            return False
        worker_state = stop_worker.get("state")
        if worker_state is not None:
            if worker_state in _NON_STOPPED_STATES:
                return False
            states.append(worker_state)
    if "stopped" not in states:
        return False
    helpers = result.get("helpers")
    if helpers is not None:
        if not isinstance(helpers, list):
            return False
        for helper in helpers:
            if not isinstance(helper, dict):
                return False
            if helper.get("error") or helper.get("ok") is False or helper.get("confirmed") is False:
                return False
            for key in ("state", "workerState", "status"):
                if helper.get(key) in _UNCONFIRMED_HELPER_STATES:
                    return False
    return True


def _read_stopped_worker(dispatch: str, observed: dict | None = None) -> dict | None:
    """Confirm from fresh `worker-show` (exit 0) that `dispatch` is in state stopped."""
    after_reply, after_exit = _call_reply("orchestration", "worker-show", "--dispatch", dispatch, timeout=15)
    after = after_reply.get("result")
    if after_exit != 0 or after_reply["ok"] is not True or not isinstance(after, dict):
        return None
    after_dispatch = after.get("dispatch")
    after_worker = after.get("worker")
    if not (isinstance(after_dispatch, dict) and isinstance(after_worker, dict)):
        return None
    if after_dispatch.get("id") != dispatch or after_worker.get("dispatchId") != dispatch:
        return None
    if after_worker.get("state") != "stopped":
        return None
    handle = _clean_handle(after_worker.get("agentTerminalHandle")) or (observed.get("handle") if observed else None)
    activity = (observed.get("activity") if observed else None) or _activity_from_show(after)
    return {
        "proof": "worker_stopped",
        "worker_state": "stopped",
        **({"handle": handle} if handle else {}),
        **({"activity": activity} if activity else {}),
    }


def stop_live_worker(dispatch: str, observed: dict, *, request: str) -> dict | None:
    """Stop a live unreported worker through Orca and return proof only on exit-0 receipt and stopped readback."""
    if not isinstance(dispatch, str) or not dispatch or not isinstance(request, str) or not request:
        return None
    stop_reply, stop_exit = _call_reply(
        "orchestration", "worker-stop", "--dispatch", dispatch, "--retry-request", request, timeout=60,
    )
    if stop_exit != 0 or stop_reply["ok"] is not True or not _stop_receipt_confirmed(stop_reply.get("result"), dispatch):
        return None
    return _read_stopped_worker(dispatch, observed)


def confirmed_pod_stop(dispatch: str, *, request: str | None) -> tuple[bool, dict | None]:
    """Read back a stop Pod already requested without sending a second stop.

    Returns `(pod_requested, proof)`: `(True, proof)` when Orca holds a completed stop receipt for
    `request` and `worker-show` confirms `stopped`; `(True, None)` when Orca holds that receipt but
    `worker-show` does not confirm `stopped`; `(False, None)` when no such Pod stop receipt exists.
    """
    if not isinstance(dispatch, str) or not dispatch or not isinstance(request, str) or not request:
        return False, None
    req_reply, req_exit = _call_reply("orchestration", "request-show", "--request", request, timeout=15)
    req_result = req_reply.get("result")
    if req_exit != 0 or req_reply["ok"] is not True or not isinstance(req_result, dict):
        return False, None
    if req_result.get("state") != "completed" or not _stop_receipt_confirmed(req_result.get("receipt"), dispatch):
        return False, None
    return True, _read_stopped_worker(dispatch)


def workers(run: str, timeout: int = 90, until: str | None = None) -> list[dict]:
    """Every worker Dispatch of the Run with its live state."""
    rows, cursor = [], None
    while True:
        args = ["orchestration", "worker-list", "--run", run, "--limit", "100"] + (["--cursor", cursor] if cursor else [])
        result = call(*args, timeout=timeout)
        listed = result.get("workers")
        if not isinstance(listed, list):
            raise PodError("orca_unknown", "Orca did not return the Run's worker list.", fix=REPEAT)
        for row in listed:
            held = row.get("resource") or {}
            rows.append({"dispatch": row.get("dispatchId"), "task": row.get("taskId"), "state": row.get("workerState"),
                         "status": row.get("dispatchStatus"), "terminal": row.get("terminalState"),
                         "handle": row.get("agentTerminalHandle"),
                         "liveness": ((row.get("projection") or {}).get("liveness") or {}).get("verdict"),
                         "owned": held.get("ownershipState") == "owned", "retained": held.get("retainedReason"),
                         "worktree": str(held.get("worktreeId") or "").partition("::")[2] or None})
        if until and any(row["dispatch"] == until for row in rows):
            return rows
        page = result.get("page") or {}
        cursor = page.get("nextCursor")
        if not page.get("hasMore"):
            return rows
        if not cursor:
            raise PodError("orca_unknown", "Orca did not return the next page of the Run's workers.", fix=REPEAT)


def active_workers() -> set[tuple[str, str]]:
    """Census of local workers Orca verifies as live."""
    fix = "retry the dispatch when Orca can report all live workers"
    unknown = PodError("orca_unknown", "Orca did not prove a complete all-Runs count of live workers.", fix=fix)
    budget = WORKER_PAGE_BUDGET
    active: dict[str, tuple[str, str]] = {}
    # Retain can leave an unsettled worker running. Reclaim and release are for settled workers.
    for terminal_state in ("active", "retained"):
        seen, cursors, cursor, listed, total = set(), set(), None, 0, None
        while budget:
            budget -= 1
            args = ["orchestration", "worker-list", "--environment", "local",
                    "--terminal-state", terminal_state, "--limit", str(WORKER_PAGE_SIZE)]
            if cursor is not None:
                args.extend(("--cursor", cursor))
            try:
                result = call(*args, timeout=15, all_runs=True)
            except PodError as exc:
                raise PodError("orca_unknown", f"Orca could not read the {terminal_state} worker list ({exc.code}).",
                               fix=fix) from exc
            if not isinstance(result, dict):
                raise unknown
            rows, scope, page = (result.get(key) for key in ("workers", "scope", "page"))
            if (not isinstance(scope, dict) or scope.get("source") != "all"
                    or not isinstance(rows, list) or not isinstance(page, dict)
                    or len(rows) > WORKER_PAGE_SIZE or result.get("partialHostErrors") or result.get("truncated")
                    or type(page.get("total")) is not int or total not in (None, page["total"])):
                raise unknown
            total, listed = page["total"], listed + len(rows)
            more, cursor = page.get("hasMore"), page.get("nextCursor")
            if (listed > total or more is not (listed < total) or "nextCursor" not in page
                    or (more and (len(rows) != WORKER_PAGE_SIZE or not isinstance(cursor, str)
                                  or not cursor or cursor in cursors))
                    or (not more and cursor is not None)):
                raise unknown
            for row in rows:
                if not isinstance(row, dict) or row.get("terminalState") != terminal_state:
                    raise unknown
                run, dispatch = row.get("runId"), row.get("dispatchId")
                if not isinstance(run, str) or not run or not isinstance(dispatch, str) or not dispatch or dispatch in seen:
                    raise unknown
                seen.add(dispatch)
                projection = row.get("projection")
                if not isinstance(projection, dict):
                    projection = {}
                host = projection.get("host")
                if isinstance(host, dict) and host.get("kind") == "remote":
                    host_id = host.get("id")
                    if isinstance(host_id, str) and host_id.strip() not in ("", "unknown", "local"):
                        continue
                liveness = projection.get("liveness")
                verdict = liveness.get("verdict") if isinstance(liveness, dict) else None
                if verdict != "live":
                    continue
                # A Dispatch can appear in both inventories as its terminal becomes retained.
                active.setdefault(dispatch, (run, dispatch))
            if not more:
                break
            cursors.add(cursor)
        else:
            raise PodError("orca_unknown", f"Orca's worker list exceeded the {WORKER_PAGE_BUDGET}-page limit.", fix=fix)
    return set(active.values())


def live(row: dict) -> bool:
    """Whether a worker may still be changing files. Anything not known to be settled counts as live."""
    return str(row.get("status") or "").lower() not in SETTLED and str(row.get("state") or "").lower() not in SETTLED


def start_attempt_settled(row: dict) -> bool:
    """Require a report, a confirmed stop, or a settled Dispatch whose process Orca saw exit."""
    return (row["state"] == "stopped"
            or (row["status"] == "completed" and row["state"] in ("succeeded", "failed"))
            or (row["liveness"] == "exited" and not live(row)))


def tasks(run: str) -> dict:
    """Tasks of the Run by id, with a digest of the full spec and the worker's reported result."""
    rows = call("orchestration", "task-list", "--run", run).get("tasks")
    if not isinstance(rows, list):
        raise PodError("orca_unknown", "Orca did not return the Run's Task list.", fix=REPEAT)
    result = {}
    for row in rows:
        report = row.get("result")
        if isinstance(report, str):
            try:
                report = json.loads(report, strict=False)
            except ValueError:
                report = None
        spec = row.get("spec")
        heading, _, rest = spec.partition("\n") if isinstance(spec, str) else (None, "", "")
        request = re.fullmatch(r"Pod request: ([0-9a-f-]{36})", rest.partition("\n")[0])
        result[row["id"]] = {"status": row.get("status"),
                             "packet": hashlib.sha256(spec.encode()).hexdigest() if isinstance(spec, str) else None,
                             "heading": heading, "request": request[1] if request else None,
                             "report": report if isinstance(report, dict) else None}
    return result
