"""The project's own rules, read from the target branch so a change cannot relax its own gate."""

from pathlib import Path

from . import gitio, yamlsubset

FILE = ".pod/config.yaml"
SCHEMA = "pod-project/v1"
METHODS = ("merge", "squash", "rebase")
STRICT = {"review": True, "final_tree_review": False, "merge_method": "merge", "required_checks": None,
          "ready_check": None, "review_risk": None}
COMMAND_LIMIT = 300                # as much of a command as a check fact keeps; a rule is shorter, so no cut command equals it


def rules(cwd: Path, ref: str) -> dict:
    """Review requirement, merge method, and optionally the required checks, the ready check and the risk command.

    No file means the project set no rule. A file this version cannot read is not treated as
    permission: review is then required, and the problem is reported.
    """
    text = gitio.show(cwd, ref, FILE)
    if text is None:
        return {**STRICT, "review": False, "source": "none"}
    try:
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
        return {"review": review == "required", "final_tree_review": final, "merge_method": method,
                "required_checks": required or None, "ready_check": value.get("ready_check"),
                "review_risk": value.get("review_risk"), "source": f"{FILE} at {ref[:12]}"}
    except ValueError as exc:
        return {**STRICT, "source": f"{FILE} at {ref[:12]}", "problem": str(exc)}
