"""The project's own rules, read from the target branch so a change cannot relax its own gate."""

import os
from pathlib import Path
import subprocess

from . import gitio, yamlsubset
from .errors import PodError

FILE = ".pod/config.yaml"
SCHEMA = "pod-project/v1"
METHODS = ("merge", "squash", "rebase")
STRICT = {"review": True, "final_tree_review": False, "merge_method": "merge", "required_checks": None,
          "ready_check": None, "review_risk": None, "gate_status": None}
COMMAND_LIMIT = 300                # as much of a command as a check fact keeps; a rule is shorter, so no cut command equals it


def rules(cwd: Path, ref: str) -> dict:
    """Review requirement, merge method, optional checks, review risk and gate status target.

    No file means the project set no rule. A file this version cannot read is not treated as
    permission: review is then required, and the problem is reported.
    """
    try:
        text = gitio.show(cwd, ref, FILE)
        if text is None:
            return {**STRICT, "review": False, "source": "none"}
        blocks = yamlsubset.parse(text)
        value = {name: yamlsubset.scalar(block.value) for name, block in blocks.items() if name != "required_checks"}
        if value.get("schema") != SCHEMA:
            raise ValueError(f"schema is {value.get('schema')!r}, expected {SCHEMA}")
        review = value.get("review", "none")
        method = value.get("merge_method", "merge")
        final = value.get("final_tree_review", False)
        if review not in ("required", "none") or method not in METHODS or not isinstance(final, bool):
            raise ValueError("review must be required or none, merge_method merge, squash or rebase, "
                             "final_tree_review true or false")
        required = yamlsubset.sequence(blocks["required_checks"]) if "required_checks" in blocks else None
        if required is not None and any(not isinstance(name, str) for name in required):
            raise ValueError("required_checks must list check names")
        for name in ("ready_check", "review_risk"):
            if name in value and not (isinstance(value[name], str) and 0 < len(value[name]) < COMMAND_LIMIT):
                raise ValueError(f"{name} must be one command under {COMMAND_LIMIT} characters")
        if "gate_status" in value:
            branch = value["gate_status"]
            if not (isinstance(branch, str) and 0 < len(branch) < 200
                    and not any(ch.isspace() or ord(ch) < 32 for ch in branch)):
                raise ValueError("gate_status must name one target branch")
        return {"review": review == "required", "final_tree_review": final, "merge_method": method,
                "required_checks": required or None, "ready_check": value.get("ready_check"),
                "review_risk": value.get("review_risk"), "gate_status": value.get("gate_status"),
                "source": f"{FILE} at {ref[:12]}"}
    except (ValueError, PodError) as exc:
        return {**STRICT, "source": f"{FILE} at {ref[:12]}", "problem": str(exc)}


def review_depth(cwd: Path, rules: dict, commit: str, base: str | None, *,
                 runner=None) -> tuple[str | None, str | None]:
    """The review profile the project's own risk command picks for this commit, and why when it did not decide.

    None leaves the role's default profile. Only a clean exit with a known answer can pick the lighter review.
    A change cannot judge itself: any repository-hosted risk list or script must be read from POD_BASE, never the working tree.
    """
    if rules.get("problem"):         # which command the file names is unknown
        return "review-deep", f"review-deep is used because {FILE} could not be read"
    command = rules.get("review_risk")
    if not command:
        return None, None
    run = subprocess.run if runner is None else runner
    try:
        done = run(command, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                   env={**os.environ, "POD_BASE": base or "", "POD_COMMIT": commit})
        answer = done.stdout.decode(errors="replace").strip()
        if done.returncode == 0 and answer in ("review-deep", "review-fast"):
            return answer, None
        ended = f"exited {done.returncode}" if done.returncode else f"answered {answer[:40]!r}"
    except subprocess.TimeoutExpired:
        ended = "did not finish within 60 seconds"
    except (OSError, ValueError) as exc:
        ended = f"could not start ({exc})"
    return "review-deep", f"review-deep is used because this project's review_risk command {ended}"
