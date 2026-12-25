#!/usr/bin/env python3
"""A stand-in `orca` for tests. It keeps Runs, Tasks and Dispatches in one JSON file and
reproduces the two behaviours Pod relies on: a coordinator that no longer holds the Run is
refused, and a repeated request returns the first outcome instead of starting a second worker."""

import json
import os
import subprocess
import sys

def _load(state_path):
    try:
        with open(state_path) as stream:
            return json.load(stream)
    except FileNotFoundError:
        return {"runs": {}, "tasks": {}, "workers": {}, "requests": {}, "bound": {}, "starts": 0, "fail": None,
                "runtime_id": "rt-1"}


def option(args, name, default=None):
    return args[args.index(name) + 1] if name in args else default


def dispatch(argv, env, read_stdin):
    state_path = env["FAKE_ORCA_STATE"]
    me = env.get("ORCA_TERMINAL_HANDLE")
    unset = object()

    if "--full" in argv and argv[:1] != ["orchestration"]:
        return 1, json.dumps({"ok": False, "error": {"code": "invalid_argument", "message": "Unknown flag --full"}}) + "\n", ""
    args = [item for item in argv if item not in ("--json", "--full")]
    state = _load(state_path)
    default_runtime_id = state.get("runtime_id")

    def reply(ok, value, new_state=None, *, runtime_id=unset, exit_code=None):
        if new_state is not None:
            with open(state_path, "w") as stream:
                json.dump(new_state, stream)
        body = {"ok": True, "result": value} if ok else {"ok": False, "error": value}
        meta_rt = default_runtime_id if runtime_id is unset else runtime_id
        if isinstance(meta_rt, str) and meta_rt:
            body["_meta"] = {"runtimeId": meta_rt}
        code = (0 if ok else 1) if exit_code is None else exit_code
        return code, json.dumps(body) + "\n", ""
    command = args[1] if args[:1] == ["orchestration"] else None
    subcommand = f"{args[0]}-{args[1]}" if len(args) >= 2 else None
    if state.get("fail") and state.get("fail") in (command, subcommand):
        state["fail"] = None
        with open(state_path, "w") as stream:
            json.dump(state, stream)
        return 1, "not json\n", ""
    if command == "run-current":
        if "run_current_reply" in state:
            return reply(True, state["run_current_reply"])
        session = env.get("ORCA_AGENT_SESSION_ID")
        if session and "session_runs" in state:
            return reply(True, {"run": state["runs"].get(state["session_runs"].get(session))})
        panes = state.get("pane_handles", {})
        caller = me if me in panes.values() else panes.get(env.get("ORCA_PANE_KEY"), me)
        run = next((run for run in reversed(state["runs"].values()) if caller and run["coordinator_handle"] == caller), None)
        return reply(True, {"run": run})
    if command == "run-create":
        run = f"run_{len(state['runs']) + 1}"
        state["runs"][run] = {"id": run, "coordinator_handle": me, "consumer_generation": 1}
        state["bound"][me] = run
        return reply(True, {"run": state["runs"][run]}, state)
    if command in ("run-use", "run-show"):
        if command == "run-show" and state.get("run_show_error"):
            return reply(False, {"code": state["run_show_error"], "message": "cannot read Run"})
        if command == "run-show" and "run_show_reply" in state:
            return reply(True, state["run_show_reply"])
        run = state["runs"].get(option(args, "--id"))
        if not run:
            return reply(False, {"code": "run_not_found", "message": "no such Run"})
        if command == "run-use":
            if "run_use_reply" in state:
                return reply(True, state["run_use_reply"])
            for other in state["runs"].values():
                if other is not run and other["coordinator_handle"] == me:
                    other.update(coordinator_handle=None, consumer_generation=other["consumer_generation"] + 1)
            if run["coordinator_handle"] != me:
                run.update(coordinator_handle=me, consumer_generation=run["consumer_generation"] + 1)
            state["bound"][me] = run["id"]
        return reply(True, {"run": run}, state)
    if command == "task-create":
        run = state["runs"].get(option(args, "--run"))
        request = option(args, "--retry-request")
        spec = read_stdin() if option(args, "--spec-file") == "-" else option(args, "--spec", "")
        task_title = option(args, "--task-title")
        display_name = option(args, "--display-name")
        task_requests = state.setdefault("task_requests", {})
        payload = {"run": option(args, "--run"), "spec": spec, "task_title": task_title, "display_name": display_name}
        if request and request in task_requests:
            first = task_requests[request]
            if first["input"] != payload:
                return reply(False, {"code": "request_mismatch", "message": "already used with different input"})
            return reply(True, {**first["receipt"], "mutation": {"requestId": request, "replayed": True}})
        if not run or run["coordinator_handle"] != me:
            return reply(False, {"code": "consumer_fenced", "message": "task-create needs the coordinator bound to the Run"})
        if state.get("create_refuses"):
            return reply(False, {"code": state["create_refuses"], "message": "task-create refused"})
        number = len(state["tasks"]) + 1
        task = f"task_{number}"
        task_row = {"id": task, "run_id": run["id"], "task_title": task_title, "display_name": display_name,
                    "status": "ready", "result": None, "spec": spec}
        state["tasks"][task] = task_row
        receipt = {"task": dict(task_row), "mutation": {"requestId": request, "replayed": False}}
        if request:
            task_requests[request] = {"input": payload, "receipt": receipt}
        if state.get("lose_create_reply"):
            state["lose_create_reply"] = False
            with open(state_path, "w") as stream:
                json.dump(state, stream)
            return 1, "", ""
        return reply(True, receipt, state)
    if command == "task-update":
        run = state["runs"].get(option(args, "--run"))
        if not run or run["coordinator_handle"] != me:
            return reply(False, {"code": "consumer_fenced", "message": "task-update needs the coordinator bound to the Run"})
        task_id = option(args, "--id")
        task_row = state["tasks"].get(task_id)
        if not task_row or task_row["run_id"] != run["id"]:
            return reply(False, {"code": "task_not_found", "message": f"no such Task {task_id}"})
        status = option(args, "--status")
        if status is not None:
            task_row["status"] = status
        if option(args, "--result") is not None:
            task_row["result"] = option(args, "--result")
        state.setdefault("task_updates", []).append({"id": task_id, "status": status, "run": run["id"]})
        return reply(True, {"task": dict(task_row)}, state)
    if command == "worker-start":
        run = state["runs"].get(option(args, "--run"))
        request = option(args, "--retry-request")
        task_arg = option(args, "--task")
        spec = read_stdin() if option(args, "--spec-file") == "-" else option(args, "--spec", "")
        fingerprint = f"task:{task_arg}" if task_arg else spec
        if request in state["requests"]:
            first = state["requests"][request]
            if first["spec"] != fingerprint:
                return reply(False, {"code": "request_mismatch", "message": "already used with different input"})
            return reply(True, {**first["receipt"], "mutation": {"requestId": request, "replayed": True}})
        if not run or run["coordinator_handle"] != me:
            return reply(False, {"code": "consumer_fenced", "message": "worker-start needs the coordinator bound to the Run"})
        if state.get("start_refuses"):
            return reply(False, {"code": state["start_refuses"], "message": "worker-start refused"})
        if task_arg:
            task_row = state["tasks"].get(task_arg)
            if not task_row or task_row["run_id"] != run["id"]:
                return reply(False, {"code": "task_not_found", "message": f"no such Task {task_arg}"})
            task = task_arg
            suffix = task.partition("_")[2] or str(len(state["workers"]) + 1)
            number = int(suffix) if suffix.isdigit() else len(state["workers"]) + 1
            dispatch_id = f"ctx_{suffix}"
            if dispatch_id in state["workers"]:
                dispatch_id = f"ctx_{len(state['workers']) + 1}"
            task_row.update(status="dispatched", worktree=option(args, "--worktree"),
                            base_branch=option(args, "--base-branch"), repo=option(args, "--repo"),
                            name=option(args, "--name"), worktree_display_name=option(args, "--display-name"))
        else:
            number = len(state["tasks"]) + 1
            task, dispatch_id = f"task_{number}", f"ctx_{number}"
            state["tasks"][task] = {"id": task, "run_id": run["id"], "task_title": option(args, "--task-title"),
                                    "status": "dispatched", "result": None, "spec": spec,
                                    "worktree": option(args, "--worktree"),
                                    "base_branch": option(args, "--base-branch"), "repo": option(args, "--repo"),
                                    "name": option(args, "--name"), "display_name": option(args, "--display-name"),
                                    "worktree_display_name": option(args, "--display-name")}
        state["starts"] += 1
        where = option(args, "--worktree", "")
        if where.startswith("new-"):               # Orca makes a real worktree from the named repository and branch
            repo = option(args, "--repo", "")[len("path:"):]
            place = os.path.join(os.path.dirname(state_path), f"worker-{number}")
            subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "-b", f"worker/{number}", place,
                            option(args, "--base-branch")], check=True, capture_output=True, env=dict(env))
            state.setdefault("worktrees", {})[place] = repo
            wt_parents = state.setdefault("worktree_parents", {})
            if where == "new-child" and "new_child_parent" in state:
                wt_parents[place] = state["new_child_parent"]
            else:
                wt_parents.setdefault(place, None)
        else:
            folders = {row["address"]: row["path"] for row in state.get("folders", [])}
            place = folders.get(where) or where[len("path:"):]
        folders = {row["address"]: row["path"] for row in state.get("folders", [])}
        handle = f"term_{dispatch_id}"
        rt_id = state.get("runtime_id")
        state["workers"][dispatch_id] = {"dispatchId": dispatch_id, "taskId": task, "runId": run["id"], "workerState": "running",
                                         "dispatchStatus": "dispatched", "terminalState": "active",
                                         "agentTerminalHandle": handle, "ownWorktree": where.startswith("new-"),
                                         "hostScope": {"kind": "local"},
                                         "projection": {"liveness": {"verdict": "live"}},
                                         **({"runtimeEpoch": rt_id, "endpointId": rt_id,
                                             "processIncarnation": f"repo::{place}@@pty:{dispatch_id}"} if rt_id else {}),
                                         "resource": {"ownershipState": "owned", "retainedReason": None,
                                                      "worktreeId": f"repo::{place}",
                                                      **({"workspace": where} if where in folders else {})}}
        titles = state.setdefault("titles", {})
        if handle not in titles:
            if "initial_title" in state:
                titles[handle] = state["initial_title"]
            elif task_arg and state["tasks"][task].get("display_name"):
                titles[handle] = state["tasks"][task]["display_name"]
            else:
                titles[handle] = f"worker-{task}"
        route = {"agent": option(args, "--agent"), "model": option(args, "--model"), "effort": option(args, "--effort")}
        receipt = {"taskId": task, "dispatchId": dispatch_id,
                   "launch": {"requested": route, "effective": state.get("effective") or route},
                   **({} if state.get("omit_start_worktree") else {
                       "effects": [{"kind": "worktree", "action": "created" if where.startswith("new-") else "reused",
                                    "id": f"repo::{place}"}]})}
        state["requests"][request] = {"spec": fingerprint, "receipt": receipt}
        if state.get("start_fails"):
            state["workers"][dispatch_id].update(workerState="failed", dispatchStatus="failed", lastFailure=state["start_fails"])
            state["tasks"][task]["status"] = "failed"
            receipt["state"] = "failed"
        if state.get("start_task_only"):
            del state["workers"][dispatch_id], titles[handle]
            state["tasks"][task]["status"] = "pending"
            receipt.pop("dispatchId")
            receipt["state"] = "outcome_unknown"
        if state.get("start_withheld"):              # Orca typed the task and did not press Enter
            state["workers"][dispatch_id].update(state["start_withheld"])
            if state.get("start_receipt_state"):
                receipt["state"] = state["start_receipt_state"]
        if state.get("lose_reply"):
            state["lose_reply"] = False
            with open(state_path, "w") as stream:
                json.dump(state, stream)
            return 1, "", ""
        start_reply = {k: v for k, v in receipt.items() if k != "launch"} if state.get("omit_start_launch") else receipt
        return reply(True, {**start_reply, "mutation": {"requestId": request, "replayed": False}}, state)
    if command == "send" and (option(args, "--to") or "").startswith(("run:", "term_")):
        recipient = option(args, "--to")
        request = option(args, "--retry-request")
        if option(args, "--environment") != "local" or option(args, "--type") != "handoff" or not request:
            return reply(False, {"code": "invalid_argument", "message": "expected a local handoff with a request id"})
        state["wake_attempts"] = state.get("wake_attempts", 0) + 1
        state.setdefault("wake_requests", []).append(request)
        if request in state["requests"]:
            return reply(True, state["requests"][request]["receipt"], state)
        active = next((row for row in state["workers"].values()
                       if row.get("agentTerminalHandle") == me and row.get("dispatchStatus") == "dispatched"), None)
        if recipient.startswith("run:"):
            run = recipient[len("run:"):]
            if run not in state["runs"]:
                return reply(False, {"code": "run_not_found", "message": "no such Run"}, state)
            if active and active["runId"] != run:
                return reply(False, {"code": "dispatch_run_mismatch", "message": "sender works in a different Run"}, state)
        else:
            # Orca infers the sender's Dispatch Run first, then resolves the terminal's bound Run mailbox.
            run = next((row["id"] for row in state["runs"].values() if row["coordinator_handle"] == recipient), None)
            if run is None:
                return reply(False, {"code": "terminal_not_found", "message": "no such coordinator terminal"}, state)
        if state.get("wake_refuses"):
            return reply(False, {"code": "send_refused", "message": "mail unavailable"}, state)
        pending = state.setdefault("pending_wakes", {})
        inputs = {"to": recipient, "from": me}
        if request in pending:
            if inputs != pending[request]:
                return reply(False, {"code": "request_mismatch", "message": "pending request has different input"}, state)
            if state.get("wake_pending_stays"):
                return reply(False, {"code": "operation_unknown", "message": "original send has no outcome"}, state)
            del pending[request]
        if state.get("lose_pending_wake_reply"):
            state["lose_pending_wake_reply"] = False
            pending[request] = inputs
            return reply(False, {"code": "runtime_timeout", "message": "lost response before the send completed"}, state)
        sent = state.setdefault("run_mail", [])
        sent.append({"to": f"run:{run}", "subject": option(args, "--subject"), "body": option(args, "--body")})
        receipt = {"message": {"id": f"msg_{len(sent)}", "to_handle": f"run:{run}"}}
        state["requests"][request] = {"receipt": receipt}
        if state.get("lose_wake_reply"):
            state["lose_wake_reply"] = False
            with open(state_path, "w") as stream:
                json.dump(state, stream)
            return 1, "", ""
        return reply(True, receipt, state)
    if command == "send" and (option(args, "--to") or "").startswith("dispatch:"):
        # Mail to a working worker joins its turn; to a finished one Orca starts a follow-up Task with its own
        # Dispatch in the same terminal, and the receipt names both. A repeated request replays its receipt.
        request = option(args, "--retry-request")
        body = read_stdin() if option(args, "--body-file") == "-" else option(args, "--body", "")
        if request in state["requests"]:
            first = state["requests"][request]
            if first["spec"] != body:
                return reply(False, {"code": "request_mismatch", "message": "already used with different input"})
            return reply(True, {**first["receipt"], "mutation": {"requestId": request, "replayed": True}})
        run = state["runs"].get(option(args, "--run"))
        if not run or run["coordinator_handle"] != me:
            return reply(False, {"code": "consumer_fenced", "message": "send needs the coordinator bound to the Run"})
        if state.get("send_empty"):                 # an answer that says nothing about what happened
            return reply(True, {})
        if state.get("send_reply") is not None:     # a partial answer, exactly as given
            return reply(True, state["send_reply"])
        if state.get("send_refuses"):
            return reply(False, {"code": state["send_refuses"], "message": "this Dispatch takes no follow-up"})
        old = state["workers"].get(option(args, "--to")[len("dispatch:"):])
        if not old:
            return reply(False, {"code": "dispatch_not_found", "message": "no such Dispatch"})
        while True:                                 # Orca steers mail for a chain to its newest Dispatch
            newer = [row for row in state["workers"].values() if row.get("followUpOf") == old["dispatchId"]]
            if not newer:
                break
            old = newer[-1]
        state.setdefault("sends", []).append({"to": old["dispatchId"], "subject": option(args, "--subject"), "body": body})
        if state["tasks"][old["taskId"]]["status"] not in ("completed", "failed") or state.get("send_as_mail"):
            receipt = {"message": {"id": f"msg_{len(state['sends'])}"}}
            state["requests"][request] = {"spec": body, "receipt": receipt}
            if state.get("lose_reply"):
                state["lose_reply"] = False
                with open(state_path, "w") as stream:
                    json.dump(state, stream)
                return 1, "", ""
            return reply(True, receipt, state)
        number = len(state["tasks"]) + 1
        task, dispatch_id = f"task_{number}", f"ctx_{number}"
        state["tasks"][task] = {"id": task, "run_id": old["runId"], "task_title": option(args, "--subject"),
                                "status": "dispatched", "result": None, "spec": body}
        worker_row = {**json.loads(json.dumps(old)), "dispatchId": dispatch_id, "taskId": task,
                      "workerState": "running", "dispatchStatus": "dispatched", "terminalState": "active",
                      "followUpOf": old["dispatchId"]}
        if state.get("follow_new_terminal"):
            worker_row["agentTerminalHandle"] = f"term_{dispatch_id}"
        if state.get("follow_title") is not None:
            state.setdefault("titles", {})[worker_row["agentTerminalHandle"]] = state["follow_title"]
        state["workers"][dispatch_id] = worker_row
        receipt = {"taskId": task, "dispatchId": dispatch_id, "runId": old["runId"], "state": "ready",
                   "delivery": state.get("delivery", "follow_up"), "followUpOf": old["dispatchId"],
                   "launch": {"requested": {"agent": None, "model": None, "effort": None},
                              "effective": state.get("follow_launch") or {"agent": None, "model": None, "effort": None}}}
        if state.get("start_withheld"):
            worker_row.update(state["start_withheld"])
            receipt["state"] = state.get("start_receipt_state", "ready")
        if state.get("follow_effects") is not None:
            receipt["effects"] = state["follow_effects"]
        state["requests"][request] = {"spec": body, "receipt": receipt}
        if state.get("lose_reply"):
            state["lose_reply"] = False
            with open(state_path, "w") as stream:
                json.dump(state, stream)
            return 1, "", ""
        return reply(True, {**receipt, "mutation": {"requestId": request, "replayed": False}}, state)
    if command == "worker-stop":
        dispatch_id = option(args, "--dispatch")
        state.setdefault("stop_calls", []).append(dispatch_id)
        if "--retry-request" in args:
            return reply(False, {"code": "unexpected_retry_request", "message": "worker-stop must not pass --retry-request"}, state)
        if state.get("worker_stop_error"):
            return reply(False, state["worker_stop_error"], state)
        row = state["workers"].get(dispatch_id)
        if not row:
            return reply(False, {"code": "dispatch_not_found", "message": "no such Dispatch"}, state)
        stop_exit = state.get("worker_stop_exit_code", 0)
        stop_state = state.get("worker_stop_state", "stopped")
        task = state["tasks"].get(row["taskId"])
        if task is not None:
            task["status"] = "blocked"
        after_state = state.get("worker_stop_after_state", stop_state)
        row["workerState"] = after_state
        if after_state == "stopped":
            row["dispatchStatus"] = "failed"
            row["terminalState"] = "retained"
            projection = dict(row.get("projection") or {})
            projection["liveness"] = {"verdict": "exited"}
            row["projection"] = projection
            if isinstance(row.get("liveTerminal"), dict):
                row["liveTerminal"] = {**row["liveTerminal"], "connected": False}
        receipt = {"dispatchId": dispatch_id, "state": stop_state,
                   "processAction": "closed_agent_terminal" if stop_state == "stopped" else "none"}
        if state.pop("worker_stop_lose_readback", False):
            state["fail"] = "worker-show"
        return reply(True, receipt, state, exit_code=stop_exit)
    if command == "worker-release":
        row = state["workers"][option(args, "--dispatch")]
        if row["terminalState"] not in ("reclaimable", "retained"):      # an explicit release also ends a kept terminal
            return reply(False, {"code": "worker_not_releasable", "message": f"terminal is {row['terminalState']}"})
        if state.get("release_stays"):              # Orca answers ok and the terminal is still there
            return reply(True, {"dispatchId": row["dispatchId"], "state": state["release_stays"]}, state)
        row["terminalState"] = "released"
        state["releases"] = state.get("releases", 0) + 1
        return reply(True, {"dispatchId": row["dispatchId"], "state": "released"}, state)
    if args[:2] == ["worktree", "rm"]:
        place = option(args, "--worktree")[len("path:"):]
        state["removal_attempts"] = state.get("removal_attempts", 0) + 1
        done = None if state.get("removal_fails") or "--force" in args else subprocess.run(
            ["git", "-C", state["worktrees"][place], "worktree", "remove", place], capture_output=True, text=True, env=dict(env))
        if done is None or done.returncode:
            return reply(False, {"code": "worktree_remove_failed", "message": done.stderr if done else "the disk said no"}, state)
        return reply(True, {"removed": True}, state)
    if args[:2] == ["terminal", "rename"]:
        state.setdefault("rename_calls", []).append(
            {"terminal": option(args, "--terminal"), "title": option(args, "--title")})
        if state.get("rename_fails"):
            return reply(False, {"code": "terminal_not_found", "message": "no such terminal"}, state)
        state.setdefault("titles", {})[option(args, "--terminal")] = option(args, "--title")
        return reply(True, {"renamed": True}, state)
    if args[:2] == ["terminal", "list"]:
        if state.get("list_fails"):
            return reply(False, {"code": "terminal_list_failed", "message": "cannot list terminals"})
        raw = option(args, "--worktree")
        place = raw[len("path:"):] if raw and raw.startswith("path:") else None
        if place is not None and sum(row["path"] == place for row in state.get("folders", [])) > 1:
            return reply(False, {"code": "selector_ambiguous", "message": "selector_ambiguous"})    # folder workspaces share a path
        exact = raw if raw and not raw.startswith("path:") else None
        titles = state.get("titles", {})
        own = []
        for row in state["workers"].values():
            if row["terminalState"] not in ("active", "retained", "reclaimable"):
                continue
            if place is not None and not row["resource"]["worktreeId"].endswith("::" + place):
                continue
            if exact is not None and row["resource"].get("workspace") != exact:
                continue
            handle = row["agentTerminalHandle"]
            item = {"handle": handle}
            if not state.get("omit_title"):
                item["title"] = titles.get(handle, f"worker-{row['taskId']}")
            own.append(item)
        extra = (state.get("open_terminals", {}).get(place, []) if place is not None
                 else [item for items in state.get("open_terminals", {}).values() for item in items])
        return reply(True, {"terminals": own + extra})
    if command == "worker-show":
        if state.get("worker_show_error"):
            return reply(False, state["worker_show_error"])
        if "worker_show_reply" in state:
            return reply(True, state["worker_show_reply"])
        row = state["workers"].get(option(args, "--dispatch"), {})
        if not row:
            return reply(True, {"dispatch": {"id": None, "status": None, "lastFailure": None}})
        dispatch_payload = {"id": row.get("dispatchId"), "status": row.get("dispatchStatus"),
                            "lastFailure": row.get("lastFailure"),
                            **({"processIncarnation": row["processIncarnation"]} if row.get("processIncarnation") else {}),
                            **({"hostScope": row["hostScope"]} if "hostScope" in row else {})}
        worker = {"dispatchId": row.get("dispatchId"), "state": row.get("workerState"),
                  "agentTerminalHandle": row.get("agentTerminalHandle"),
                  **({"worktreeId": row["resource"]["worktreeId"]} if (row.get("resource") or {}).get("worktreeId") else {}),
                  **({"stage": row["stage"]} if row.get("stage") else {}),
                  **({"lastError": row["lastError"]} if "lastError" in row else {}),
                  **({"runtimeEpoch": row["runtimeEpoch"]} if row.get("runtimeEpoch") else {})}
        payload = {"dispatch": dispatch_payload, "worker": worker}
        if "observation" in row:
            payload["observation"] = row["observation"]
        if row.get("endpointId") is not None or row.get("terminalResourceHandle") is not None:
            payload["terminalResource"] = {
                "terminalHandle": row.get("terminalResourceHandle", row.get("agentTerminalHandle")),
                **({"endpointId": row["endpointId"]} if row.get("endpointId") else {}),
                **({"endpointIncarnation": row["endpointIncarnation"]} if "endpointIncarnation" in row else {}),
            }
        if row.get("projection") is not None:
            payload["projection"] = row["projection"]
        for field in ("evidence", "nextAction", "attention"):
            if field in row:
                payload[field] = row[field]
        if "workerShowTask" in row:
            payload["task"] = row["workerShowTask"]
        if "liveTerminal" in row:
            payload["terminal"] = row["liveTerminal"]
        return reply(True, payload)
    if command == "request-show":
        request = option(args, "--request")
        known = state["requests"].get(request) or state.get("task_requests", {}).get(request)
        if request in state.get("pending_wakes", {}) or request in state.get("pending_requests", []):
            return reply(True, {"requestId": request, "state": "pending"})
        return reply(True, {"requestId": request, "state": "completed" if known else "absent",
                            **({"receipt": known["receipt"]} if known else {})})
    if command == "worker-list":
        explicit = option(args, "--run")
        bound = state["bound"].get(me)
        run = explicit or bound
        terminal_state = option(args, "--terminal-state")
        rows = [row for row in state["workers"].values()
                if (not run or row["runId"] == run) and (not terminal_state or row["terminalState"] == terminal_state)]
        limit = int(option(args, "--limit", "100"))
        offset = int(option(args, "--cursor", "0"))
        end = offset + limit
        more = len(rows) > end
        cursor = str(end) if more else None
        if terminal_state:
            state["capacity_reads"] = state.get("capacity_reads", 0) + 1
            rows = [{"projection": {"liveness": {"verdict": "live"}}, **row} for row in rows]
            if offset and state.get("capacity_page_failure"):
                return reply(False, {"code": "invalid_cursor", "message": "could not continue the worker inventory"}, state)
            if more and offset and state.get("capacity_repeat_cursor"):
                cursor = str(offset)
        scope = state.get("capacity_scope") if terminal_state else None
        return reply(True, {"workers": rows[offset:end], "scope": {"source": scope or ("flag" if explicit else "bound" if bound else "all")},
                            "page": {"total": len(rows), "hasMore": more, "nextCursor": cursor}},
                     state if terminal_state else None,
                     exit_code=state.get("worker_list_exit_code"))
    if command == "task-list":
        hidden = ("base_branch", "repo") if "--full" in argv else ("spec", "base_branch", "repo")
        rows = [{key: value for key, value in row.items() if key not in hidden} for row in state["tasks"].values()
                if row["run_id"] == option(args, "--run")]
        if (limit := state.get("task_title_limit")) is not None:
            for row in rows:
                if len(row["task_title"]) > limit:
                    row["task_title"] = row["task_title"][:limit - 1] + "…"
        return reply(True, {"tasks": rows})
    if args[:2] == ["terminal", "show"]:            # the workspace Orca started this terminal in
        if state.get("terminal_show_unavailable"):
            return reply(False, {"code": "runtime_unavailable", "message": "terminal lookup unavailable"})
        handle = option(args, "--terminal")
        term_rt = state["terminal_show_runtime_id"] if "terminal_show_runtime_id" in state else unset
        if handle in state.get("stale_terminals", []):
            return reply(False, {"code": "terminal_handle_stale", "message": "terminal_handle_stale"}, runtime_id=term_rt)
        if handle in state.get("live_terminals", []):
            return reply(True, {"terminal": {"handle": handle, "connected": True}}, runtime_id=term_rt)
        if handle in state.get("terminal_show_replies", {}):
            return reply(True, state["terminal_show_replies"][handle], runtime_id=term_rt)
        held = state.get("terminals", {}).get(handle)
        if held is None:
            return reply(False, {"code": "terminal_not_found", "message": "no such terminal"}, runtime_id=term_rt)
        rows = [row for row in state.get("folders", []) if row["id"] == held]
        return reply(True, {"terminal": {"handle": handle, "worktreeId": held,
                                         "worktreePath": rows[0]["path"] if rows else None}}, runtime_id=term_rt)
    if args[:2] == ["worktree", "show"]:
        state["shows"] = state.get("shows", 0) + 1
        wanted = option(args, "--worktree")
        fail_cfg = state.get("worktree_show_fails")
        if fail_cfg:
            if isinstance(fail_cfg, dict):
                return reply(False, fail_cfg, state)
            if fail_cfg is True or fail_cfg == wanted:
                return reply(False, {"code": "selector_not_found", "message": f"no worktree {wanted}"}, state)
        rows = [row for row in state.get("folders", []) if wanted in (row["address"], f"id:{row['id']}")]
        if len(rows) > 1:                           # Orca refuses an exact selector shared by several workspaces
            return reply(False, {"code": "selector_ambiguous", "message": f"{wanted} matches several workspaces"}, state)
        for row in rows:
            return reply(True, {"worktree": {"id": row["id"], "repoId": row["repoId"], "path": row["path"], "branch": "",
                                             "head": "", **({"instanceId": row["instanceId"]} if row.get("instanceId") else {}),
                                             "address": {"environment": "local", "worktree": row["address"]}}}, state)
        place = (wanted[len("id:repo::"):] if wanted and wanted.startswith("id:repo::")
                 else wanted[len("path:"):] if wanted and wanted.startswith("path:") else None)
        folder_paths = {row["path"] for row in state.get("folders", [])}
        if place and place not in folder_paths and (place in state.get("worktrees", {}) or os.path.exists(os.path.join(place, ".git"))):
            wt_id = f"repo::{place}"
            parent_id = state.get("worktree_parents", {}).get(place)
            return reply(True, {"worktree": {"id": wt_id, "repoId": "repo", "path": place,
                                             "parentWorktreeId": parent_id,
                                             "address": {"environment": "local", "worktree": f"id:{wt_id}"}}}, state)
        return reply(False, {"code": "selector_not_found", "message": f"no workspace {wanted}"}, state)
    if args[:2] == ["worktree", "set"]:
        target = option(args, "--worktree")
        parent = option(args, "--parent-worktree")
        no_parent = "--no-parent" in args
        state.setdefault("worktree_set_calls", []).append(
            {"worktree": target, "parent_worktree": parent, **({"no_parent": True} if no_parent else {})}
        )
        fail_cfg = state.get("worktree_set_fails")
        if fail_cfg:
            if isinstance(fail_cfg, dict):
                return reply(False, fail_cfg, state)
            code = fail_cfg if isinstance(fail_cfg, str) else "worktree_set_failed"
            return reply(False, {"code": code, "message": f"cannot set parent on {target}"}, state)
        place = (target[len("id:repo::"):] if target and target.startswith("id:repo::")
                 else target[len("path:"):] if target and target.startswith("path:") else None)
        parent_id = (parent[len("id:"):] if parent and parent.startswith("id:")
                     else f"repo::{parent[len('path:'):]}" if parent and parent.startswith("path:") else parent)
        if place is None:
            return reply(False, {"code": "selector_not_found", "message": f"no worktree {target}"}, state)
        state.setdefault("worktree_parents", {})[place] = parent_id
        return reply(True, {"worktree": {"id": f"repo::{place}", "parentWorktreeId": parent_id}}, state)
    if args[:2] == ["repo", "show"]:
        project = option(args, "--repo")[len("id:"):]
        if project in state.get("repos", {}):
            return reply(True, {"repo": {"id": project, "kind": state["repos"][project]}})
        return reply(False, {"code": "repo_not_found", "message": "no such repo"})
    return reply(False, {"code": "unknown_command", "message": " ".join(args)})


def main():
    code, out, err = dispatch(sys.argv[1:], os.environ, sys.stdin.read)
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
