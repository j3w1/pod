#!/usr/bin/env python3
"""A stand-in `gh` for tests: issues, one pull request per number, its checks, and a merge
that happens only when the head still matches, as GitHub's own does."""

import json
import os
import subprocess
import sys

def _load(state_path):
    with open(state_path) as stream:
        return json.load(stream)


def _save(state_path, state):
    with open(state_path, "w") as stream:
        json.dump(state, stream)


def option(args, name, default=None):
    return args[args.index(name) + 1] if name in args else default


def dispatch(argv, env, read_stdin):
    state_path = env["FAKE_GH_STATE"]
    args = list(argv)
    state = _load(state_path)
    state.setdefault("calls", []).append(args[:3])
    if state.get("down"):
        _save(state_path, state)
        return 1, "", "gh: network unreachable\n"
    what = args[:2]
    if " ".join(what) in state.get("fail", []):
        _save(state_path, state)
        return state.get("exit_code", 1), "", state.get("stderr", "gh: refused\n")
    if what == ["issue", "view"]:
        _save(state_path, state)
        row = state["issues"].get(args[2])
        if not row:
            return 1, "", "issue not found\n"
        return 0, json.dumps({"number": int(args[2]), "state": "OPEN", "url": "",
                              "comments": [{"body": text} for text in state.get("comments", [])], **row}) + "\n", ""
    if what == ["issue", "edit"]:
        state["issues"][args[2]]["body"] = read_stdin()
        state["edits"] = state.get("edits", 0) + 1
        _save(state_path, state)
        return int("issue edit" in state.get("lost", [])), "", ""
    if what == ["issue", "comment"]:
        state.setdefault("comments", []).append(read_stdin())
        _save(state_path, state)
        return int("issue comment" in state.get("lost", [])), "", ""        # posted, and the reply may be lost
    if what == ["issue", "close"]:
        state["issues"][args[2]]["state"] = "CLOSED"
        state["closes"] = state.get("closes", 0) + 1
        _save(state_path, state)
        return 0, "", ""
    if what == ["pr", "list"]:
        _save(state_path, state)
        side, field = ("--head", "headRefName") if "--head" in args else ("--base", "baseRefName")
        return 0, json.dumps([{"number": row["number"]} for row in state["prs"].values()
                              if row["state"] == "OPEN" and row[field] == option(args, side)]) + "\n", ""
    if what == ["pr", "view"]:
        _save(state_path, state)
        row = next((row for number, row in state["prs"].items()
                    if args[2] in (number, row["headRefName"])), None)
        if not row:
            return 1, "", "no pull requests found\n"
        return 0, json.dumps(row) + "\n", ""
    if what == ["pr", "checks"]:
        _save(state_path, state)
        rows = state.get("checks", [])
        if "--required" in args:
            rows = [row for row in rows if row.get("required", True)]
            if not rows:
                return 1, "", "no required checks reported on the 'x' branch\n"
        out = json.dumps([{key: row[key] for key in ("name", "bucket", "state")} for row in rows]) + "\n"
        return (0 if all(row["bucket"] == "pass" for row in rows) else 8), out, ""
    if what == ["pr", "merge"]:
        row = state["prs"][args[2]]
        state["merge_attempts"] = state.get("merge_attempts", 0) + 1
        if row["state"] != "OPEN" or row["headRefOid"] != option(args, "--match-head-commit"):
            _save(state_path, state)
            return 1, "", "head commit does not match or pull request is not open\n"
        row.update(state="MERGED", mergedAt="2026-01-01T00:00:00Z", mergeCommit={"oid": "m" * 40})
        state["merges"] = state.get("merges", 0) + 1
        if state.get("land"):                      # a checkout to push the merged head to the target from
            subprocess.run(["git", "push", "-q", "origin", f"{row['headRefOid']}:refs/heads/{row['baseRefName']}"],
                           cwd=state["land"], check=True, capture_output=True)
        _save(state_path, state)
        if state.get("lose_merge_reply"):
            return 1, "", ""
        return 0, "", ""
    _save(state_path, state)
    return 2, "", "unknown gh command\n"


def main():
    code, out, err = dispatch(sys.argv[1:], os.environ, sys.stdin.read)
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
