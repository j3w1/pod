"""A repository with a target branch, and stand-ins for Orca and GitHub, for core tests."""

from collections.abc import Mapping
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import traceback
from unittest.mock import patch

from tests.core import fake_gh, fake_orca
from tests.support import PodCase

HERE = Path(__file__).resolve().parent
ROUTES = "schema: pod/v2\nroutes:\n  claude/opus/high: enabled\n  codex/sol/high: enabled\n  codex/sol/low: disabled\npreferred: claude/opus/high\npinned: null\n"
SLUG = "acme/widgets"
_COMMON_KWARGS = frozenset({"capture_output", "text", "input", "stdin", "env", "check", "timeout"})
_ORCA_KWARGS = _COMMON_KWARGS | {"cwd", "start_new_session"}
_STANDINS = {
    "orca": (fake_orca, "FAKE_ORCA_STATE", _ORCA_KWARGS),
    "gh": (fake_gh, "FAKE_GH_STATE", _COMMON_KWARGS),
}


class CoreCase(PodCase):
    def setUp(self):
        super().setUp()
        self._default_fakes: dict[str, bytes] = {}
        for name in ("orca", "gh"):
            body = f"#!/bin/sh\nexec {sys.executable} -B {HERE / ('fake_' + name + '.py')} \"$@\"\n"
            self._default_fakes[name] = body.encode("utf-8")
            self.script(name, body)
        # Run unmodified fake_orca/fake_gh calls in-process instead of spawning a fresh Python interpreter
        # thousands of times per suite (which becomes ~4-5x slower when CI downloads a fresh CPython
        # whose setup.sh resets .py mtimes and invalidates stdlib .pyc under PYTHONDONTWRITEBYTECODE=1).
        # Narrow strictly to the call shapes Pod's own orca/gh wrappers use; every other shape falls back.
        real_run = subprocess.run

        def try_standin(args, pos, kwargs):
            if (pos or not isinstance(args, (list, tuple)) or not args
                    or not all(type(item) is str and "\x00" not in item for item in args)):
                return None
            entry = _STANDINS.get(args[0])
            if entry is None:
                return None
            module, state_key, allowed_kwargs = entry
            if kwargs.keys() - allowed_kwargs:
                return None
            if kwargs.get("capture_output") is not True:
                return None
            raw_text = kwargs.get("text")
            if raw_text is not None and type(raw_text) is not bool:
                return None
            text_mode = bool(raw_text)
            check = kwargs.get("check", False)
            if type(check) is not bool:
                return None
            timeout = kwargs.get("timeout")
            if timeout is not None and not (type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0):
                return None
            start_new_session = kwargs.get("start_new_session", False)
            if type(start_new_session) is not bool:
                return None
            raw_input = kwargs.get("input")
            if raw_input is not None:
                if "stdin" in kwargs or type(raw_input) is not (str if text_mode else bytes):
                    return None
            elif "stdin" in kwargs:
                raw_stdin = kwargs["stdin"]
                if raw_stdin is not None and not (type(raw_stdin) is int and raw_stdin == subprocess.DEVNULL):
                    return None
            raw_env = kwargs.get("env")
            if raw_env is None:
                env = os.environ
            else:
                if (not isinstance(raw_env, Mapping)
                        or not all(type(k) is str and type(v) is str and "=" not in k
                                   and "\x00" not in k and "\x00" not in v
                                   for k, v in raw_env.items())):
                    return None
                env = raw_env
            path_val = env.get("PATH")
            state_path = env.get(state_key)
            if type(path_val) is not str or type(state_path) is not str:
                return None
            cwd = kwargs.get("cwd")
            if cwd is not None:
                if not isinstance(cwd, (str, os.PathLike)):
                    return None
                cwd_path = os.fspath(cwd)
                if (type(cwd_path) is not str or "\x00" in cwd_path
                        or not os.path.isabs(cwd_path) or not os.path.isdir(cwd_path)
                        or not os.path.isabs(state_path)):
                    return None
            name = args[0]
            target = self.bin / name
            if (shutil.which(name, path=path_val) != str(target)
                    or target.is_symlink() or target.read_bytes() != self._default_fakes[name]):
                return None

            def read_stdin():
                if raw_input is None:
                    return ""
                return raw_input if text_mode else raw_input.decode("utf-8")

            try:
                code, out, err = module.dispatch(list(args[1:]), env, read_stdin)
            except AssertionError:
                raise
            except Exception:
                code, out, err = 1, "", traceback.format_exc()
            stdout, stderr = (out, err) if text_mode else (out.encode("utf-8"), err.encode("utf-8"))
            if check and code:
                raise subprocess.CalledProcessError(code, args, output=stdout, stderr=stderr)
            return subprocess.CompletedProcess(args, code, stdout, stderr)

        def run_standin(args, *pos, **kwargs):
            done = try_standin(args, pos, kwargs)
            return real_run(args, *pos, **kwargs) if done is None else done

        standin = patch("subprocess.run", side_effect=run_standin)
        standin.start()
        self.addCleanup(standin.stop)
        self.orca_file, self.gh_file = self.tmp / "orca.json", self.tmp / "gh.json"
        os.environ.update(FAKE_ORCA_STATE=str(self.orca_file), FAKE_GH_STATE=str(self.gh_file), ORCA_TERMINAL_HANDLE="term_one",
                          GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
                          GIT_COMMITTER_EMAIL="t@example.invalid")
        self.gh_file.write_text(json.dumps({"issues": {}, "prs": {}, "checks": []}))
        from pod import gate
        wait = patch.object(gate, "SETTLE_SECONDS", 0)           # tests never wait for time to pass
        wait.start()
        self.addCleanup(wait.stop)
        from pod import results
        above = patch.object(results, "observed_coordinator", return_value=None)     # never the agent running the tests
        self.coordinator = above.start()
        self.addCleanup(above.stop)
        self.write_routes(ROUTES)
        self.bare, self.repo = self.tmp / "origin.git", self.tmp / "work"
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.bare))
        self.git(self.tmp, "init", "-q", "-b", "main", str(self.repo))
        url = f"https://github.com/{SLUG}.git"
        self.git(self.repo, "config", f"url.{self.bare}.insteadOf", url)
        self.git(self.repo, "remote", "add", "origin", url)
        self.commit({"README.md": "one\n"}, "start")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "-c", "work")

    def git(self, cwd, *args) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict, message: str = "change") -> str:
        for name, text in files.items():
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                target.unlink()
            else:
                target.write_text(text)
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", message)
        return self.git(self.repo, "rev-parse", "HEAD")

    # --- GitHub stand-in
    def gh(self) -> dict:
        return json.loads(self.gh_file.read_text())

    def set_gh(self, **changes) -> None:
        self.gh_file.write_text(json.dumps({**self.gh(), **changes}))

    def issue(self, number: int, title: str, body: str) -> None:
        state = self.gh()
        state["issues"][str(number)] = {"title": title, "body": body}
        self.gh_file.write_text(json.dumps(state))

    def pull_request(self, number: int = 7, *, head: str | None = None, state: str = "OPEN", base: str = "main",
                     checks: str | None = "pass") -> None:
        """Push the branch and describe its pull request, with one required check in the given state."""
        head = head or self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "push", "-q", "-f", "origin", "HEAD:refs/heads/work")
        current = self.gh()
        current["prs"][str(number)] = {"number": number, "state": state, "isDraft": False, "headRefOid": head,
                                       "headRefName": "work", "baseRefName": base, "mergeCommit": None, "mergedAt": None, "url": "",
                                       "mergeStateStatus": "CLEAN"}
        current["checks"] = [] if checks is None else [{"name": "linux", "bucket": checks, "state": checks.upper()}]
        self.gh_file.write_text(json.dumps(current))

    # --- Orca stand-in
    def orca(self) -> dict:
        return json.loads(self.orca_file.read_text())

    def set_orca(self, **changes) -> None:
        current = self.orca() if self.orca_file.exists() else {"runs": {}, "tasks": {}, "workers": {}, "requests": {},
                                                                 "bound": {}, "starts": 0, "fail": None}
        self.orca_file.write_text(json.dumps({**current, **changes}))

    def finish(self, task: str, result: dict | None, *, outcome: str = "succeeded", text: str = "Done.") -> None:
        """The worker reports through Orca: its message body ends with the result object."""
        state = self.orca()
        body = text + ("\n" + json.dumps(result) if result is not None else "")
        state["tasks"][task].update(status="completed" if outcome == "succeeded" else "failed", result=json.dumps(
            {"outcome": outcome, "subject": "report", "body": body}))
        for worker in state["workers"].values():
            if worker["taskId"] == task:
                # Orca keeps the terminal of a worker that got its own worktree, and says a person asked for that.
                kept = worker.get("ownWorktree")
                worker.update(workerState=outcome, dispatchStatus="completed", terminalState="retained" if kept else "reclaimable")
                if kept:
                    worker["resource"]["retainedReason"] = "user_requested"
        self.orca_file.write_text(json.dumps(state))

    def close_worker_tab(self, started: dict) -> str:
        """Orca retained the agent terminal after a tab close with no worker report."""
        state = self.orca()
        state["tasks"][started["task"]]["status"] = "ready"
        row = state["workers"][started["dispatch"]]
        handle = row["agentTerminalHandle"]
        runtime = state.setdefault("runtime_id", "rt-1")
        pty = row["resource"]["worktreeId"] + "@@pty"
        incarnation = started["dispatch"]
        terminal = {"handle": handle, "ptyId": pty, "incarnationId": incarnation,
                    "executionHostId": "local", "worktreeId": row["resource"]["worktreeId"],
                    "tabId": "tab", "leafId": "leaf", "connected": False, "exitCause": {"kind": "operator_close"}}
        row.update(workerState="failed", dispatchStatus="failed", terminalState="retained",
                   projection={"liveness": {"verdict": "unverifiable"}}, stage="process_exited",
                   observation={"status": "exited", "exactWorker": True},
                   processIncarnation=f"{pty}:{incarnation}", endpointIncarnation=f"{pty}:{incarnation}",
                   runtimeEpoch=runtime, endpointId=runtime, liveTerminal=terminal)
        state.setdefault("terminal_show_replies", {})[handle] = {"terminal": terminal}
        self.orca_file.write_text(json.dumps(state))
        return handle

    def idle_worker(self, started: dict, *, activity: str = "done") -> str:
        """Sanitized live-sample Orca shape for a connected worker sitting idle (or working) with no report."""
        state = self.orca()
        state["tasks"][started["task"]]["status"] = "dispatched"
        state["tasks"][started["task"]]["result"] = None
        row = state["workers"][started["dispatch"]]
        handle = row["agentTerminalHandle"]
        terminal = {"handle": handle, "connected": True}
        row.update(
            dispatchStatus="dispatched",
            workerState="ready",
            stage="input_accepted",
            lastError=None,
            terminalState="active",
            projection={
                "stage": {"activity": activity},
                "liveness": {"verdict": "live", "source": "agent_status"},
            },
            evidence={"liveStatus": "fresh"},
            nextAction={"kind": "none"},
            attention={"categories": []},
            liveTerminal=terminal,
        )
        self.orca_file.write_text(json.dumps(state))
        return handle

    def withheld(self, receipt: str | None = None, *, stage: str = "submit_withheld") -> None:
        """Sanitized live-sample Orca shape for the next starts: the task was typed and Enter was not pressed."""
        self.set_orca(start_receipt_state=receipt, start_withheld={
            "dispatchStatus": "pending", "workerState": "start_unknown", "stage": stage,
            "lastError": "Orca typed the brief but did not press Enter: the screen showed a dialog (agent-approval-prompt). "
                         "Answer it in the worker's terminal, then submit the brief.",
            "projection": {"stage": {"worker": "start_unknown", "dispatch": "pending", "detail": stage, "activity": "done"},
                           "outcome": "in_progress", "liveness": {"verdict": "live", "source": "agent_status"}},
            "observation": {"status": "live", "exactWorker": True, "agentWait": None},
            "liveTerminal": {"connected": True, "writable": True, "orphaned": False},
        })

    def enqueue_waiter(self, name: str) -> str:
        from pod import commands
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=f"term_{name}"):
            commands.open_(self.repo, objective=name, text=f"Waiter {name}")
            self.refused("worker_cap", commands.dispatch, self.repo, name, role="implement", title="w", spec="Do.")
        return next(row["run"] for row in reversed(self.entries(name)) if row.get("run"))

    def entries(self, objective: str) -> list[dict]:
        from pod import log
        return log.read(log.path("acme--widgets", objective))

    # --- short flows
    def project(self, text: str) -> None:
        """Put project rules on the target branch, before any work exists."""
        self.git(self.repo, "switch", "-q", "main")
        self.commit({".pod/config.yaml": text}, "rules")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        self.git(self.repo, "reset", "-q", "--hard", "main")

    def opened(self, *criteria: str, **options) -> str:
        from pod import commands
        commands.open_(self.repo, text="Make the widget", objective="widget", criteria=list(criteria) or ["it works"], **options)
        return "widget"

    def implement(self, files: dict, *, paths: list[str] | None = None, integrate: bool = True, **result) -> tuple[str, dict]:
        """One implement assignment from dispatch to accept. Returns its commit and the accept output."""
        from pod import commands
        started = commands.dispatch(self.repo, None, role="implement", title="write", spec="Do it.", paths_=paths)
        commit = self.commit(files)
        self.finish(started["task"], {"outcome": "succeeded", "commit": commit, "summary": "done", **result})
        return commit, commands.accept(self.repo, None, started["assignment"], integrated=commit if integrate else None,
                                       discarded=not integrate)

    def review(self, verdict: str = "pass", findings: list | None = None, *, marks: object = None, outcome: str = "succeeded",
               **options) -> dict:
        from pod import commands
        options.setdefault("reason", "test review")
        started = commands.dispatch(self.repo, None, role="review", title="review", spec="Review it.", route="codex/sol/high",
                                    **options)
        self.finish(started["task"], {"outcome": "succeeded", "verdict": verdict, "findings": findings or [], "summary": "read",
                                      **({"marks": marks} if marks is not None else {})}, outcome=outcome)
        return commands.accept(self.repo, None, started["assignment"])

    def refused(self, code: str, call, *args, **kwargs):
        from pod.errors import PodError
        with self.assertRaises(PodError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        self.assertTrue(caught.exception.fix, "a refusal states what to change")
        return caught.exception
