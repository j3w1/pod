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


def _call_with_exit(*args: str, stdin: str | None = None, timeout: int = 90, all_runs: bool = False) -> tuple[dict, int]:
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


def _call_reply(*args: str, stdin: str | None = None, timeout: int = 90, all_runs: bool = False) -> dict:
    """One Orca command, returning its parsed JSON envelope (with `ok`, `result`/`error` and `_meta`)."""
    reply, _ = _call_with_exit(*args, stdin=stdin, timeout=timeout, all_runs=all_runs)
    return reply


def call(*args: str, stdin: str | None = None, timeout: int = 90, all_runs: bool = False) -> dict:
    """One Orca command. Returns its result, or raises the refusal Orca gave."""
    reply = _call_reply(*args, stdin=stdin, timeout=timeout, all_runs=all_runs)
    if not reply["ok"]:
        error = reply.get("error") or {}
        code = str(error.get("code") or "orca_refused")
        raise PodError(code, f"Orca refused: {str(error.get('message') or '')[:400]}",
                       fix=FIXES.get(code, "read Orca's message and correct the request"))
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


def task_request_id(repository: str, objective: str, assignment: str, attempt: int) -> str:
    """Stable request id for creating an assignment's Task, derived from the same inputs as `request_id`."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pod:{repository}:{objective}:{assignment}:{attempt}:task"))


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


def notify_run(run: str, recipient: str, request: str, *, subject: str, body: str,
               recover: bool = False, retry_absent: bool = True) -> bool:
    """Confirm one mail delivery to a Run (via terminal handle or run:ID), optionally checking an earlier receipt."""
    result = None
    if recover:
        answer = call("orchestration", "request-show", "--environment", "local", "--request", request, timeout=15)
        if not isinstance(answer, dict):
            return False
        if answer.get("state") == "completed":
            result = answer.get("receipt") or {}
        elif answer.get("state") != "pending" and not (retry_absent and answer.get("state") == "absent"):
            return False
    if result is None:
        result = call("orchestration", "send", "--environment", "local", "--to", recipient,
                      "--type", "handoff", "--subject", subject, "--body", body,
                      "--retry-request", request, timeout=15)
    message = result.get("message") if isinstance(result, dict) else None
    if not isinstance(message, dict) or not isinstance(message.get("id"), str) or not message["id"]:
        return False
    destination = message.get("to_handle")
    if destination and destination != f"run:{run}":
        raise PodError("wake_misdirected", "Orca routed the handoff to a different mailbox.")
    return destination == f"run:{run}"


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


def submit_withheld(dispatch: str | None) -> bool:
    """Whether Orca shows now that it typed this worker's task and did not submit it. Unreadable is no such claim."""
    if not isinstance(dispatch, str) or not dispatch:
        return False
    try:
        worker = call("orchestration", "worker-show", "--dispatch", dispatch, timeout=15).get("worker")
    except PodError:
        return False
    return isinstance(worker, dict) and worker.get("dispatchId") == dispatch and worker.get("stage") == "submit_withheld"


def fail_unused_task(run: str, task_id: str) -> None:
    """Mark a created Task with no worker as failed. Best-effort: never masks a refusal or strands a void."""
    if not run or not task_id:
        return
    try:
        call("orchestration", "task-update", "--id", task_id, "--status", "failed", "--run", run, timeout=15)
    except PodError:
        pass


def start(*, run: str, spec: str, title: str, tab_title: str, worktree: str,
          route: tuple[str, str, str | None], request: str, create_request: str,
          name: str | None = None, worktree_name: str | None = None,
          new_from: tuple[str, str] | None = None) -> dict:
    """Create the assignment's Task with its finished display name, then start one worker on it.

    Repeating either call with its request replays Orca's recorded outcome instead of duplicating it.
    `new_from` is the repository and branch a new worktree is made from. Without it Orca would
    make the worktree in the coordinator's own repository, which need not be the objective's.
    """
    created = call("orchestration", "task-create", "--spec-file", "-", "--task-title", title,
                   "--display-name", tab_title, "--run", run, "--retry-request", create_request,
                   stdin=spec, timeout=90)
    task = created.get("task") if isinstance(created, dict) else None
    task_id = task.get("id") if isinstance(task, dict) else None
    if not isinstance(task_id, str) or not task_id.strip():
        raise PodError("orca_unknown", "Orca accepted task creation and did not return a Task id.", fix=REPEAT)
    agent, model, effort = route
    args = ["orchestration", "worker-start", "--task", task_id, "--worktree", worktree,
            "--agent", agent, "--model", model]
    if effort:
        args += ["--effort", effort]
    args += ["--run", run, "--retry-request", request]
    args += (["--name", worktree_name] if (new_from and worktree_name) else []) + (
        ["--display-name", name] if name else []) + (
        ["--repo", f"path:{new_from[0]}", "--base-branch", new_from[1]] if new_from else [])
    try:
        result = call(*args, timeout=180)
    except PodError as exc:
        if exc.code != "orca_unknown":
            fail_unused_task(run, task_id)
        raise
    launch = result.get("launch") or {}
    unknown = result.get("state") == "outcome_unknown"
    withheld = unknown and submit_withheld(result.get("dispatchId"))
    if (unknown and not withheld) or not result.get("taskId"):
        raise PodError("orca_unknown", "Orca accepted the start and does not know whether the worker is running.", fix=REPEAT)
    wt_id = _worktree_id_from_start(result)
    return {"task": result.get("taskId"), "dispatch": result.get("dispatchId"), "state": result.get("state"),
            "replayed": bool((result.get("mutation") or {}).get("replayed")),
            "effective": launch.get("effective"), "requested": launch.get("requested"),
            **({"withheld": True} if withheld else {}),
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
    if result.get("state") == "outcome_unknown" and not submit_withheld(result.get("dispatchId")):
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


def _is_default_tab_title(current: str, task_id: str | None = None, task_title: str | None = None,
                          marker: str | None = None) -> bool:
    """Whether Orca or a naming daemon wrote this title for this assignment, so Pod may replace it."""
    if not current.strip() or current in (f"worker-{task_id}", task_title):
        return True
    if not marker:
        return False
    if task_title and current.endswith("..."):
        prefix = current[:-3]
        if (prefix.startswith(f"{marker} ") and len(marker) + 1 < len(prefix) < len(task_title)
                and task_title.startswith(prefix)):
            return True
    if re.match(rf"[A-Za-z][A-Za-z ()]{{0,23}} · {re.escape(marker)} ", current):       # a daemon's `<Role> · <Task title>`
        return True
    # Orca's own short title keeps the Task title's leading words, which are the marker's, without punctuation.
    words = re.findall(r"[^\W_]+", marker.casefold())
    return "[" not in current and re.findall(r"[^\W_]+", current.casefold())[:len(words)] == words


def rename(run: str, started: dict, title: str, *, task_title: str | None = None,
           marker: str | None = None, given_title: str | None = None,
           workspace: str | None = None,
           exclude_dispatch: str | None = None) -> str | None:
    """Ensure the worker tab carries `title`, renaming only when Pod gave its current title or Orca/a daemon did.

    Kept even though Orca 1.4.322+ applies `task-create --display-name` (making no `terminal rename` call when
    `current == title`), because:
    - Follow-ups that open a new terminal (`reopened` / `started_fresh`) use `orchestration send`, which takes no
      `--display-name`, so `terminal rename` is what names those tabs.
    - When Orca launches a different effective route than the requested route passed to `task-create`, the tab
      holds `given_title` and needs `terminal rename` to show the effective route.
    - When a tab still carries a default/unexpected title or cannot be read, this guarded check either renames
      it or returns a single-line reason for the start receipt's `note`.

    Returns a single-line reason when the tab does not carry `title` or cannot be read, or None; never raises.
    """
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
        if current == title:
            return None
        task_id = started.get("task") or (worker.get("task") if isinstance(worker, dict) else None)
        may_rename = ((given_title is not None and current == given_title)
                      or _is_default_tab_title(current, task_id, task_title, marker))
        if not may_rename:
            return f"tab title is {current!r}, not the standard name"
        try:
            call("terminal", "rename", "--terminal", handle, "--title", title, timeout=15)
        except PodError as exc:
            err = "outcome unknown, the title may have changed" if exc.code == "orca_unknown" else exc.code
            return f"{err}, title is {current!r}"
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
    reply = _call_reply("orchestration", "worker-show", "--dispatch", dispatch, timeout=15)
    if not reply["ok"]:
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
    term_reply = _call_reply("terminal", "show", "--terminal", handle, timeout=15)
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
    reply = _call_reply("orchestration", "worker-show", "--dispatch", dispatch, timeout=15)
    result = reply.get("result")
    if reply["ok"] is not True or not isinstance(result, dict):
        return None
    worker = _local_worker(result, dispatch)
    if worker is None or worker.get("state") == "abandoned" or worker.get("stage") != "process_exited":
        return None
    observation = result.get("observation")
    if (not isinstance(observation, dict) or observation.get("status") != "exited"
            or observation.get("exactWorker") is not True):
        return None
    handle = worker["agentTerminalHandle"]
    term_reply = _call_reply("terminal", "show", "--terminal", handle, timeout=15)
    shown = term_reply.get("result")
    if term_reply["ok"] is not True or not isinstance(shown, dict):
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


def _clean_handle(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() and "\x00" not in value else None


def _activity_from_show(result: dict) -> str | None:
    projection = result.get("projection")
    stage = projection.get("stage") if isinstance(projection, dict) else None
    raw_activity = stage.get("activity") if isinstance(stage, dict) else None
    return raw_activity.strip() if isinstance(raw_activity, str) and raw_activity.strip() else None


def _live_worker_record(result: dict, dispatch: str) -> dict | None:
    """Match a worker-show result whose Dispatch is dispatched, or typed and not submitted, and whose worker has
    positive live evidence."""
    dispatch_row = result.get("dispatch")
    worker = result.get("worker")
    if not (isinstance(dispatch_row, dict) and isinstance(worker, dict)):
        return None
    if dispatch_row.get("id") != dispatch or worker.get("dispatchId") != dispatch:
        return None
    if dispatch_row.get("status") != "dispatched" and not (
            dispatch_row.get("status") == "pending" and worker.get("stage") == "submit_withheld"):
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
    reply = _call_reply("orchestration", "worker-show", "--dispatch", dispatch, timeout=15)
    result = reply.get("result")
    if reply["ok"] is not True or not isinstance(result, dict):
        return None
    return _live_worker_record(result, dispatch)


def idle_without_report(dispatch: str) -> dict | None:
    """Status hint: fresh `worker-show` shows a live ready worker whose projection activity is done."""
    record = live_without_report(dispatch)
    if record is None or record.get("worker_state") != "ready" or record.get("activity") != "done":
        return None
    return record


def _read_stopped_worker(dispatch: str, observed: dict | None = None) -> dict | None:
    """Confirm from fresh `worker-show` (exit 0) that `dispatch` is in state stopped."""
    try:
        after_reply, after_exit = _call_with_exit("orchestration", "worker-show", "--dispatch", dispatch, timeout=15)
    except (PodError, OSError):
        return None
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


def stop_live_worker(dispatch: str, observed: dict) -> dict | None:
    """Stop a live unreported worker once and return proof only on exit 0 and stopped readback."""
    if not isinstance(dispatch, str) or not dispatch:
        return None
    try:
        stop_reply, stop_exit = _call_with_exit("orchestration", "worker-stop", "--dispatch", dispatch, timeout=60)
    except (PodError, OSError):
        return None
    if stop_exit != 0 or stop_reply["ok"] is not True:
        return None
    return _read_stopped_worker(dispatch, observed)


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
