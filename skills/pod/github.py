"""Reads from GitHub through `gh`, the one merge and the one issue update Pod performs.

Every outcome reported here was read from GitHub. A command that fails or cannot be parsed
yields None or a refusal, never an assumed result.
"""

from dataclasses import dataclass
import json
import re
import subprocess

from .errors import PodError

GREEN = ("pass", "skipping")
UNCHECKED = "Unreadable file, object or malformed privacy input. Nothing sent."


@dataclass(frozen=True)
class WriteResult:
    ok: bool
    exit_code: int | None
    error_class: str | None = None
    held_reason: str | None = None
    rejected: bool = False

    def __bool__(self):
        return self.ok

    def detail(self) -> dict:
        detail = {"error_class": self.error_class, "exit_code": self.exit_code}
        if self.held_reason:
            detail["reason"] = self.held_reason
        return detail

    def failure(self, code: str) -> PodError:
        return PodError(code, f"Operation failed ({self.error_class}).", self.detail(), fix="check access and retry")


def classify(done: subprocess.CompletedProcess | Exception, *, git: bool = False) -> WriteResult:
    """Only the classification crosses the boundary into an ending record."""
    if isinstance(done, Exception):
        kind = getattr(done, "code", None)
        detail = getattr(done, "detail", None) or {}
        if kind == "target_unreadable":
            return WriteResult(False, detail.get("exit_code"), kind)
        if kind in ("git_unavailable", "github_unavailable", "gh_timeout") or isinstance(done, (OSError, subprocess.TimeoutExpired)):
            return WriteResult(False, None, "unavailable")
        if isinstance(done, PodError) and done.detail and "error_class" in done.detail:
            return WriteResult(False, done.detail["exit_code"], done.detail["error_class"], done.detail.get("reason"))
        git = kind == "git_failed"
        code, message = detail.get("exit_code"), str(done) if git else ""
    else:
        code, message = done.returncode, (done.stderr or b"").decode(errors="replace")
    if code == 0:
        return WriteResult(True, code)
    if not git and code == 2:
        return (WriteResult(False, code, "could_not_check", rejected=True) if UNCHECKED in message else
                WriteResult(False, code, "write_guard", "write guard", rejected=True))
    statuses = re.findall(r"\b(?:http(?:\s+status)?|status)\s*:?\s*(403|422|429|5\d\d)\b", message, re.I)
    if "429" in statuses or re.search(r"rate limit|abuse (?:detection|rate)", message, re.I):
        return WriteResult(False, code, "unavailable", rejected=True)
    if {"403", "422"}.intersection(statuses) or re.search(
            r"permission denied|forbidden|validation failed|unprocessable|resource not accessible by integration|\[remote rejected\]",
            message, re.I):
        return WriteResult(False, code, "refused", "refused", rejected=True)
    if statuses or re.search(r"network|timed? ?out|connection|resolve host|server error|unavailable", message, re.I):
        return WriteResult(False, code, "unavailable")
    return WriteResult(False, code, "other")


def gh(*args: str, stdin: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["gh", *args], capture_output=True, input=None if stdin is None else stdin.encode(),
                              timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PodError("github_unavailable", f"gh {args[0]} {args[1] if len(args) > 1 else ''} did not complete: {exc}",
                       fix="check `gh auth status` and the network, then retry") from exc


def _json(done: subprocess.CompletedProcess):
    if done.returncode != 0:
        return None, classify(done)
    try:
        value = json.loads(done.stdout)
        return value, None if value is not None else WriteResult(False, 0, "other")
    except ValueError:
        return None, WriteResult(False, done.returncode, "other")


def issue(repository: str, number: int) -> dict:
    try:
        done = gh("issue", "view", str(number), "--repo", repository, "--json", "number,title,body,state,url,labels,comments")
        value, problem = _json(done)
        reason = done.stderr.decode(errors="replace").strip()[:300] if done.returncode else "gh returned no issue JSON"
    except PodError as exc:
        value, problem, reason = None, classify(exc), str(exc)
    if value is None:
        raise PodError("issue_unreadable", f"Issue {repository}#{number} could not be read: {reason or problem.error_class}",
                       problem.detail(), fix="check the issue number and `gh auth status`")
    return value


def pull_request(repository: str, selector: str) -> dict | None:
    """The pull request by number or head branch, or None when there is none or it cannot be read."""
    value, _ = _json(gh("pr", "view", str(selector), "--repo", repository, "--json",
                        "number,state,isDraft,headRefOid,headRefName,baseRefName,mergeCommit,mergedAt,mergeStateStatus,url"))
    return value


def requests_on(repository: str, branch: str) -> list[int]:
    """The open pull requests from or into a branch. One that cannot be read is a refusal, never an empty list."""
    found = []
    for side in ("--head", "--base"):
        rows, problem = _json(gh("pr", "list", "--repo", repository, "--state", "open", side, branch, "--json", "number"))
        if rows is None:
            raise problem.failure("pull_requests_unreadable")
        found += [row["number"] for row in rows]
    return found


def checks(repository: str, number: int, required: list[str] | None = None) -> dict:
    """Check results on the pull request's current head.

    `required` names the project's own list when it keeps one; otherwise GitHub's required
    checks decide. Returns {"state": green | pending | failing | none | unknown, "rows": [...]}.
    """
    args = ["pr", "checks", str(number), "--repo", repository, "--json", "name,bucket,state"]
    if required is None:
        args.append("--required")
    done = gh(*args)
    text = done.stdout.decode(errors="replace").strip()
    if not text:
        message = done.stderr.decode(errors="replace").lower()
        if "no required checks" in message or "no checks reported" in message:
            return {"state": "none" if required is None else "pending", "rows": []}
        return {"state": "unknown", "rows": [], "problem": message.strip()[:200]}
    try:
        rows = json.loads(text)
    except ValueError:
        return {"state": "unknown", "rows": [], "problem": "gh returned text that is not JSON"}
    if required is not None:
        present = {row["name"] for row in rows}
        rows = [row for row in rows if row["name"] in required] + [
            {"name": name, "bucket": "pending", "state": "MISSING"} for name in required if name not in present]
    rows = [{"name": row["name"], "bucket": row.get("bucket"), "state": row.get("state")} for row in rows]
    if not rows:
        return {"state": "none", "rows": []}
    if all(row["bucket"] in GREEN for row in rows):
        return {"state": "green", "rows": rows}
    if any(row["bucket"] in ("fail", "cancel") for row in rows):
        return {"state": "failing", "rows": rows}
    return {"state": "pending", "rows": rows}


def merge(repository: str, number: int, head: str, method: str) -> tuple[bool, str]:
    """Ask GitHub to merge only if the head is still exactly `head`. The caller reads the outcome back."""
    done = gh("pr", "merge", str(number), "--repo", repository, f"--{method}", "--match-head-commit", head, timeout=120)
    return done.returncode == 0, done.stderr.decode(errors="replace").strip()[:300]


def _write(*args, **kwargs) -> WriteResult:
    try:
        return classify(gh("issue", *args, **kwargs))
    except PodError as exc:
        return classify(exc)


def edit_issue(repository: str, number: int, body: str) -> WriteResult:
    return _write("edit", str(number), "--repo", repository, "--body-file", "-", stdin=body)


def comment_issue(repository: str, number: int, text: str) -> WriteResult:
    return _write("comment", str(number), "--repo", repository, "--body-file", "-", stdin=text)


def close_issue(repository: str, number: int) -> WriteResult:
    return _write("close", str(number), "--repo", repository, "--reason", "completed")
