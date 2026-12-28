"""Read GitHub through `gh`, publish the optional gate status, merge and update the issue.

Every outcome reported here was read from GitHub. A command that fails or cannot be parsed
yields None or a refusal, never an assumed result.
"""

import json
import re
import subprocess

from .errors import PodError

GREEN = ("pass", "skipping")
GATE_STATUS = "Pod gate"


def gh(*args: str, stdin: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["gh", *args], capture_output=True, input=None if stdin is None else stdin.encode(),
                              timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PodError("github_unavailable", f"gh {args[0]} {args[1] if len(args) > 1 else ''} did not complete: {exc}",
                       fix="check `gh auth status` and the network, then retry") from exc


def _json(*args: str):
    done = gh(*args)
    if done.returncode != 0:
        return None, done.stderr.decode(errors="replace").strip()[:300]
    try:
        return json.loads(done.stdout), None
    except ValueError:
        return None, "gh returned text that is not JSON"


def issue(repository: str, number: int) -> dict:
    value, problem = _json("issue", "view", str(number), "--repo", repository, "--json", "number,title,body,state,url,labels,comments")
    if value is None:
        raise PodError("issue_unreadable", f"Issue {repository}#{number} could not be read: {problem}",
                       fix="check the issue number and `gh auth status`")
    return value


def pull_request(repository: str, selector: str) -> dict | None:
    """The pull request by number or head branch, or None when there is none or it cannot be read."""
    value, _ = _json("pr", "view", str(selector), "--repo", repository, "--json",
                     "number,state,isDraft,headRefOid,headRefName,baseRefName,mergeCommit,mergedAt,mergeStateStatus,url")
    return value


def requests_on(repository: str, branch: str) -> list[int]:
    """The open pull requests from or into a branch. One that cannot be read is a refusal, never an empty list."""
    found = []
    for side in ("--head", "--base"):
        rows, problem = _json("pr", "list", "--repo", repository, "--state", "open", side, branch, "--json", "number")
        if rows is None:
            raise PodError("pull_requests_unreadable", f"The open pull requests on {branch} could not be read: {problem}")
        found += [row["number"] for row in rows]
    return found


def checks(repository: str, number: int, required: list[str] | None = None, *, ignore: str | None = None) -> dict:
    """Check results on the pull request's current head.

    `required` names the project's own list when it keeps one; otherwise GitHub's required
    checks decide. `ignore` excludes Pod's own status so the gate cannot wait for itself.
    Returns {"state": green | pending | failing | none | unknown, "rows": [...]}.
    """
    if required is not None and ignore is not None:
        required = [name for name in required if name != ignore] or None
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
    if ignore is not None:
        rows = [row for row in rows if row.get("name") != ignore]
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


def _contexts(value, *, rulesets: bool) -> set[str]:
    """Extract required check names from a ruleset list or the branch's classic protection."""
    if rulesets:
        if not isinstance(value, list):
            raise ValueError
        checks = [rule["parameters"]["required_status_checks"] for rule in value
                  if rule["type"] == "required_status_checks"]
        contexts = []
    else:
        protection = value.get("protection", {})
        required = protection.get("required_status_checks", {})
        checks = [required.get("checks", [])]
        contexts = required.get("contexts", [])
    if not isinstance(contexts, list) or any(not isinstance(group, list) for group in checks):
        raise ValueError
    names = contexts + [row["context"] for group in checks for row in group]
    if any(not isinstance(name, str) or not name for name in names):
        raise ValueError
    return set(names)


def required_contexts(repository: str, target: str) -> set[str]:
    """Combine both sources of required checks. An unreadable pair cannot clear a blocked merge."""
    unreserved = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    branch = "".join(chr(b) if b in unreserved else f"%{b:02X}" for b in target.encode("utf-8"))
    sources, problems = [], []
    for path in ("rules/branches", "branches"):
        rulesets = path == "rules/branches"
        try:
            query = "?per_page=100" if rulesets else ""
            value, problem = _json("api", f"repos/{repository}/{path}/{branch}{query}")
            if problem is not None:
                problems.append(problem or f"gh could not read {path}")
                continue
            sources.append(_contexts(value, rulesets=rulesets))
        except PodError as exc:
            problems.append(str(exc))
        except (AttributeError, KeyError, TypeError, ValueError):
            problems.append(f"invalid {path} response")
    if not sources:
        raise PodError("gate_status_unreadable", "Could not read branch rules or protection: " + ", ".join(problems),
                       fix="check `gh auth status` and access to branch rules, then retry `pod deliver`")
    return set().union(*sources)


def commit_status(repository: str, sha: str) -> str | None:
    """Return None only when a complete response proves that Pod's status is absent."""
    value, problem = _json("api", f"repos/{repository}/commits/{sha}/status?per_page=100")
    rows = value.get("statuses") if isinstance(value, dict) else None
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("context"), str) or not row["context"]:
                break
            if row["context"] == GATE_STATUS:
                if row.get("state") in ("success", "pending", "failure", "error"):
                    return row["state"]
                break
        else:
            count = value.get("total_count")
            if type(count) is int and count == len(rows):
                return None
    raise PodError("gate_status_unreadable", problem or "GitHub returned incomplete or invalid commit statuses",
                   fix="check `gh auth status` and access to commit statuses, then retry `pod deliver`")


def set_status(repository: str, sha: str, state: str, *, description: str) -> tuple[bool, str]:
    """Publish only Pod's fixed messages on a full commit id. Provider errors stay local."""
    if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        return False, "Pod gate requires a full 40-character commit SHA"
    if not ((state == "success" and re.fullmatch(r"Pod gate passed for \S+", description))
            or (state == "failure" and description in ("Pod gate status withdrawn", "Pod gate merge did not happen"))):
        return False, "Invalid Pod gate status or description"
    done = gh("api", f"repos/{repository}/statuses/{sha}", "-X", "POST",
              "-f", f"state={state}", "-f", f"context={GATE_STATUS}", "-f", f"description={description[:140]}")
    problem = (done.stderr or done.stdout).decode(errors="replace").strip() if done.returncode else ""
    return done.returncode == 0, problem[:300] or (f"gh exited {done.returncode}" if done.returncode else "")


def merge(repository: str, number: int, head: str, method: str) -> tuple[bool, str]:
    """Ask GitHub to merge only if the head is still exactly `head`. The caller reads the outcome back."""
    done = gh("pr", "merge", str(number), "--repo", repository, f"--{method}", "--match-head-commit", head, timeout=120)
    return done.returncode == 0, done.stderr.decode(errors="replace").strip()[:300]


def edit_issue(repository: str, number: int, body: str) -> bool:
    return gh("issue", "edit", str(number), "--repo", repository, "--body-file", "-", stdin=body).returncode == 0


def comment_issue(repository: str, number: int, text: str) -> bool:
    return gh("issue", "comment", str(number), "--repo", repository, "--body-file", "-", stdin=text).returncode == 0


def close_issue(repository: str, number: int) -> bool:
    return gh("issue", "close", str(number), "--repo", repository, "--reason", "completed").returncode == 0
