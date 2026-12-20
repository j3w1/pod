"""The host's verifier hook for Pod authorization requests.

Pod sends one JSON request on standard input and reads one JSON verdict. Anything other than a
clear, matching "verified" is not an authorization.
"""

from datetime import datetime
import json
import re
import subprocess

SCHEMA = "pod-authorization/v1"


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous verifier verdict")
    return fields


def _invalid_number(value):
    raise ValueError("invalid JSON number")


def _request(command: list[str], request: dict) -> dict | None:
    try:
        done = subprocess.run(command, input=json.dumps(request).encode(), capture_output=True, timeout=60, cwd="/")
        if request["action"] != "merge":
            if done.returncode:
                return None
            verdict = json.loads(done.stdout, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
        else:
            verdict = json.loads(done.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        return None
    if isinstance(verdict, dict) and verdict.get("verified") is True:
        return verdict
    return None


def ask(command: list[str], *, objective: str, repository: str, target: str, pr: int, candidate: str, tree: str) -> dict | None:
    """The host's verdict for this exact candidate, or None when it did not verify it."""
    request = {"schema": SCHEMA, "action": "merge", "objective": objective, "repository": repository,
               "target": target, "pr": pr, "candidate": candidate, "tree": tree}
    verdict = _request(command, request)
    if (not verdict or verdict.get("schema") != SCHEMA
            or any(verdict.get(name) != request[name] for name in ("action", "repository", "target", "pr", "candidate"))):
        return None
    return {"reference": str(verdict.get("reference") or "")[:200]}


def delegated(command: list[str], *, objective: str, repository: str, kind: str, card: str,
              subject: dict) -> dict | None:
    """Only the host can identify and attest the active window for this answer."""
    request = {"schema": SCHEMA, "action": "delegated", "objective": objective,
               "repository": repository, "kind": kind, "card": card, **subject}
    verdict = _request(command, request)
    if not verdict or any(verdict.get(key) != value for key, value in request.items()):
        return None
    window = verdict.get("window")
    fields = ("id", "started_at", "start_words")
    if not isinstance(window, dict) or not all(isinstance(window.get(k), str) and window[k].strip() for k in fields):
        return None
    try:
        for key in fields:
            window[key].encode("utf-8")
        if (window["id"] != window["id"].strip() or len(window["id"]) > 200 or len(window["started_at"]) > 64
                or datetime.fromisoformat(window["started_at"]).tzinfo is None):
            return None
    except ValueError:
        return None
    return {"id": window["id"], "started_at": window["started_at"], "start_words": window["start_words"][:1000]}


def orphan_drop(command: list[str], *, objective: str, repository: str, run: str) -> bool:
    """Ask the host to verify the calling repository lead for this exact objective and Run."""
    request = {"schema": SCHEMA, "action": "drop-orphan", "objective": objective,
               "repository": repository, "run": run}
    verdict = _request(command, request)
    return verdict is not None and all(verdict.get(key) == value for key, value in request.items())


def dispatching_lead(command: list[str], *, objective: str, repository: str, run: str) -> str | None:
    """Read the original dispatching lead Run from the host's verified launch record."""
    request = {"schema": SCHEMA, "action": "dispatching-lead", "objective": objective,
               "repository": repository, "run": run}
    verdict = _request(command, request)
    if not verdict or any(verdict.get(key) != value for key, value in request.items()):
        return None
    lead = verdict.get("lead_run")
    if isinstance(lead, str) and lead != run and re.fullmatch(r"run_[A-Za-z0-9_-]{1,96}", lead):
        return lead
    return None
