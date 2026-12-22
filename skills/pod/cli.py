"""The `pod` command. Coordination commands load nothing about models, terminals or the network."""

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

from . import __version__
from .errors import PodError

COMMANDS = "open, dispatch, accept, record, status, deliver, resume, drop; config, models, doctor, update"


def _list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="pod", description="A lightweight coordinator over Orca. Commands: " + COMMANDS)
    top.add_argument("--version", action="version", version=__version__)
    sub = top.add_subparsers(dest="command", required=True)

    def command(name: str, text: str, *, objective: bool = True) -> argparse.ArgumentParser:
        one = sub.add_parser(name, help=text, description=text)
        one.add_argument("--json", action="store_true", help="print the result as JSON")
        if objective:
            one.add_argument("--objective", "-o", metavar="ID", help="default: the open objective of this worktree")
        return one

    one = command("open", "Open an objective from an issue or a sentence and return its criteria.")
    one.add_argument("--issue", metavar="N", help="issue number, owner/name#number or URL")
    one.add_argument("--text", help="the objective in a sentence, when there is no issue")
    one.add_argument("--criterion", action="append", metavar="TEXT", help="state a criterion yourself (repeatable)")
    one.add_argument("--target", default="main", help="branch the work is delivered to (default: main)")
    one.add_argument("--branch", help="existing branch to continue (default: the current branch)")
    one.add_argument("--pr", type=int, help="existing pull request to continue")
    one.add_argument("--run", help="existing Orca Run to continue")
    one.add_argument("--continues", metavar="REFERENCE", help="the earlier objective this one continues")
    one.add_argument("--no-delivery", action="store_true", help="it ends without a merge, such as an investigation")
    one.add_argument("--seat", action="store_true",
                     help="with --no-delivery: mark a standing seat objective that closes or drops only with --words")

    one = command("dispatch", "Start one supervised worker through Orca.")
    one.add_argument("--role", choices=("implement", "review", "investigate"))
    one.add_argument("--profile", metavar="NAME", help="profile from config.yaml (sets role, route order and +mcp)")
    one.add_argument("--title", help="short task title")
    one.add_argument("--spec", help="the task text")
    one.add_argument("--spec-file", metavar="PATH", help="read the task text from a file, or - for standard input")
    one.add_argument("--route", metavar="AGENT/MODEL/EFFORT", help="default: the Pin, else the profile or default profile")
    one.add_argument("--reason", metavar="TEXT", help="required when --route is outside every configured profile")
    one.add_argument("--exclude-agent", action="append", metavar="AGENT",
                     help="exclude an agent or pool (repeatable). Cannot skip an implement profile route")
    one.add_argument("--dry-run", action="store_true",
                     help="preview routing and worker cap admission without starting a worker")
    one.add_argument("--paths", action="extend", type=_list, metavar="A,B",
                     help="implement: the only paths it may change; review: limit the review (repeatable)")
    one.add_argument("--commit", help="review: the commit to review (default: HEAD)")
    one.add_argument("--context", action="extend", type=_list, metavar="A,B",
                     help="review: paths whose later change lapses this review (repeatable)")
    one.add_argument("--worktree", help="Orca worktree selector (default: this worktree)")
    one.add_argument("--name", help="display name for the worker")
    one.add_argument("--tab-role", metavar="NAME",
                     help="explicit role label for the worker tab title (1-24 characters, no '│' or newline)")
    one.add_argument("--retry", metavar="ASSIGNMENT", help="after a lost reply: read from Orca whether it started")
    one.add_argument("--follow-up", metavar="ASSIGNMENT",
                     help="send the next step of the same investigation to that investigate worker")
    one.add_argument("--words", help="review exception: the person's own words allowing this agent")
    one.add_argument("--after", metavar="ASSIGNMENT", help="review exception: an earlier failed review of this commit")
    one.add_argument("--why", help="reason for the exception with --after")

    one = command("accept", "Read a finished worker's result and record it with your decision.")
    one.add_argument("assignment")
    one.add_argument("--integrated", metavar="COMMIT", help="the commit that now holds its work")
    one.add_argument("--discarded", action="store_true",
                     help="its work is not used; settles a worker Orca already shows stopped without sending a stop, or stops and settles a live unreported worker")
    one.add_argument("--refused", action="store_true",
                     help="provider refused without a report (void for automatic refusal routing); settles a worker Orca already shows stopped without sending a stop, or stops and settles a live unreported worker")
    one.add_argument("--why", help="reason, when discarding or settling a refusal")

    one = command("record", "Record what only you know: a criterion met, a decision, a person's words, the note.")
    one.add_argument("--met", action="append", metavar="CRITERION")
    one.add_argument("--facts", action="extend", type=_list, metavar="N,N",
                     help="fact numbers that prove the criteria named with --met (repeatable)")
    one.add_argument("--why", help="what was observed, who decided, or the reason")
    one.add_argument("--drop-criterion", action="append", metavar="CRITERION")
    one.add_argument("--add-criterion", action="append", metavar="TEXT")
    one.add_argument("--after-merge", action="append", metavar="CRITERION", help="it can only be proved after the merge")
    one.add_argument("--check", metavar="COMMAND", help="run a check now and record its observed exit")
    one.add_argument("--waive", metavar="FINDING", help="the person dismisses a required finding; needs --why and --words")
    one.add_argument("--authorize", action="store_true", help="authorize merging the current commit")
    one.add_argument("--standing", action="store_true", help="with --authorize: cover every delivery of this objective")
    one.add_argument("--withdraw", action="store_true", help="withdraw the authorization")
    one.add_argument("--words",
                     help="the person's own words for a waiver, authorization, scope change, decision or seat closure")
    one.add_argument("--carried", metavar="REFERENCE", help="a review carried from an earlier record")
    one.add_argument("--commit", help="with --carried: the reviewed commit")
    one.add_argument("--paths", action="extend", type=_list, metavar="A,B",
                     help="with --carried: the reviewed paths (repeatable)")
    one.add_argument("--verdict", choices=("pass", "fail"), help="with --carried")
    one.add_argument("--scope", metavar="TEXT", help="a change of scope")
    one.add_argument("--decision", metavar="TEXT")
    one.add_argument("--recommend", metavar="TEXT", help="propose an answer to the pending review-cap decision")
    one.add_argument("--delegated", metavar="KIND",
                     help="record a host-verified answer (one-more-round, split or scope) with --card")
    one.add_argument("--card", metavar="REF", help="the host card reference for --delegated")
    one.add_argument("--auto-round", action="store_true",
                     help="use the one automatic extra review round when review_auto_round is enabled")
    one.add_argument("--note", metavar="TEXT", help="the continuation note: what a fresh conversation needs to go on")
    one.add_argument("--wait", action="append", metavar="TYPE:VALUE",
                     help="record a structured wait (repeatable; types: release, owner, designer, issue, parked)")
    one.add_argument("--clear-wait", action="append", metavar="TYPE:VALUE",
                     help="clear a recorded wait (repeatable)")
    one.add_argument("--pr", type=int, help="the pull request that delivers this objective")
    one.add_argument("--branch")
    one.add_argument("--coordinator-refused", action="store_true",
                     help="record that a provider refused the Run's coordinator (non-owner allowed)")
    one.add_argument("--run", metavar="RUN", help="with --coordinator-refused: the objective's Orca Run")
    one.add_argument("--terminal", metavar="HANDLE", help="with --coordinator-refused: the refused coordinator's terminal")

    one = command("status", "Show the objective: criteria, workers, findings and what delivery still needs.")
    which = one.add_mutually_exclusive_group()
    which.add_argument("--all", action="store_true", help="list every open objective on this host (reads no provider)")
    which.add_argument("--results", action="store_true",
                       help="first-pass rate, rounds and minutes per model, over every open and ended objective on this host")
    one.add_argument("--local", action="store_true", help="skip live worker status and GitHub reads")

    one = command("deliver", "Run the gate and merge the exact candidate, once.")
    one.add_argument("--check", action="store_true", help="print the verdict and change nothing")
    one.add_argument("--commit", help="with --check: the exact candidate to judge (default: HEAD)")

    command("resume", "Continue an objective from this conversation.")
    one = command("drop", "Stop an objective. A dropped objective holds nothing.")
    one.add_argument("--why", required=True)
    one.add_argument("--words", help="the owner's words for an orphaned Git objective, or j3w1's or the Director's "
                                    "words for a --seat objective (required for seats)")

    one = command("config", "Show the personal preference file, or open it in your editor.", objective=False)
    one.add_argument("action", nargs="?", choices=("edit",))
    sub.add_parser("models", help="model routes and public observations", add_help=False)
    command("doctor", "Read-only installation and capability diagnostics.", objective=False)
    sub.add_parser("update", help="update the installed bundle", add_help=False)
    return top


def _config(edit: bool) -> dict:
    from . import paths, routefile
    target = paths.route_file()
    if edit:
        editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
        if not target.exists():
            raise PodError("config_absent", f"There is no preference file at {target}.", fix="run `pod models` to create one")
        from .models import edit as models_edit
        models_edit.edit_in_editor(target, editor)
    found = routefile.load(target)
    return {"path": str(target), "capabilities": {"folder_no_delivery": True}, "status": found.status, **({"problem": found.problem} if found.problem else {}),
            "enabled": found.enabled(), "preferred": found.preferred, "pinned": found.pinned,
            "merge_authorization": found.merge_authorization, "review_cap": found.review_cap,
            "review_auto_round": found.review_auto_round,
            "review_agents": found.review_agents,
            "paused_agents": found.paused_agents,
            **({"paused_meta": {k: routefile.hold_as_dict(v) for k, v in found.paused_meta.items() if v.has_metadata}}
               if any(v.has_metadata for v in found.paused_meta.values()) else {}),
            "soft_drained_agents": found.soft_drained_agents,
            **({"soft_drained_meta": {k: routefile.hold_as_dict(v) for k, v in found.soft_drained_meta.items() if v.has_metadata}}
               if any(v.has_metadata for v in found.soft_drained_meta.values()) else {}),
            "role_holds": routefile.role_holds_view(found),
            **routefile.worker_caps_view(found),
            "default_profiles": routefile.effective_default_profiles(found),
            "profiles": {name: routefile.format_profile(prof) for name, prof in found.profiles.items()},
            "authorization_verifier": "configured" if found.authorization_verifier else None}


def execute(args: argparse.Namespace, cwd: Path) -> dict:
    if (overlays_mod := sys.modules.get("pod.overlays")) is not None:
        overlays_mod.reset_command_warnings()
    name = args.command
    if name == "config":
        return _config(args.action == "edit")
    if name == "doctor":
        from . import maintenance
        return maintenance.doctor()
    from . import commands, gate
    if name == "status" and args.results:
        from . import results
        return results.per_model(typed=bool(args.json))
    if name == "status" and args.all:
        return commands.listing(typed=bool(args.json))
    if name == "open":
        return commands.open_(cwd, source=args.issue, text=args.text, objective=args.objective, target=args.target,
                              branch=args.branch, pr=args.pr, run=args.run, continues=args.continues, criteria=args.criterion,
                              delivery=not args.no_delivery, seat=args.seat)
    if name == "dispatch":
        spec = args.spec
        if args.spec_file:
            spec = sys.stdin.read() if args.spec_file == "-" else Path(args.spec_file).read_text(encoding="utf-8")
        return commands.dispatch(cwd, args.objective, role=args.role, profile=args.profile, title=args.title, spec=spec,
                                 route=args.route, reason=args.reason, exclude_agents=args.exclude_agent, dry_run=args.dry_run,
                                 paths_=args.paths, commit=args.commit, context=args.context, worktree=args.worktree,
                                 retry=args.retry, name=args.name, tab_role=args.tab_role, words=args.words,
                                 after=args.after, why=args.why, follow_up=args.follow_up)
    if name == "accept":
        return commands.accept(cwd, args.objective, args.assignment, integrated=args.integrated,
                               discarded=args.discarded, refused=args.refused, why=args.why)
    if name == "record":
        given = {key: value for key, value in vars(args).items() if key not in ("command", "json", "objective")}
        return commands.record(cwd, args.objective, **given)
    if name == "status":
        return commands.status(cwd, args.objective, remote=not args.local, typed=bool(args.json))
    if name == "deliver":
        return gate.deliver(cwd, args.objective, check=args.check, commit=args.commit)
    if name == "resume":
        return commands.resume(cwd, args.objective)
    return commands.drop(cwd, args.objective, why=args.why, words=args.words)


def render(value, indent: int = 0) -> str:
    """Compact text for a model or a person: one line per fact, lists as dashes."""
    pad = "  " * indent
    if isinstance(value, dict):
        lines = []
        for key, item in value.items():
            if item is None or item == [] or item == {}:
                continue
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}{key}:")
                lines.append(render(item, indent + 1))
            else:
                lines.append(f"{pad}{key}: {item}")
        return "\n".join(lines)
    if isinstance(value, list):
        return "\n".join(f"{pad}- {render(item, indent + 1).strip() if isinstance(item, (dict, list)) else item}" for item in value)
    return f"{pad}{value}"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["models"]:
        from .models import cli as models_cli
        return models_cli.main(argv[1:])
    if argv[:1] == ["update"]:
        from . import maintenance
        return maintenance.update(argv[1:])
    args = parser().parse_args(argv)
    try:
        result = execute(args, Path.cwd())
    except PodError as exc:
        if args.json:
            print(json.dumps({"refused": exc.as_dict()}, indent=2))
        else:
            print(f"pod: refused ({exc.code}): {exc}", file=sys.stderr)
            for need in (exc.detail or {}).get("needs", []):
                print(f"  needs: {need}", file=sys.stderr)
            if exc.fix:
                print(f"  fix: {exc.fix}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2) if args.json else render(result))
    return 0 if result.get("pass", True) is not False else 1
