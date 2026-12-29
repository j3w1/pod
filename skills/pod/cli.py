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

ENDS_WITH_NOW = ("open", "dispatch", "accept", "record", "resume")
COMMANDS = "open, dispatch, accept, record, status, deliver, resume, drop; config, models, doctor, update"


def _list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


class _Files(argparse.Action):
    """Files separated by commas, spaces or both; a repeated option adds to the list."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, [*(getattr(namespace, self.dest) or []), *(item for value in values for item in value)])


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="pod", description="A lightweight coordinator over Orca. Commands: " + COMMANDS)
    top.add_argument("--version", action="version", version=__version__)
    sub = top.add_subparsers(dest="command", required=True)

    def command(name: str, text: str, *, objective: bool = True, rare: str | None = None) -> argparse.ArgumentParser:
        one = sub.add_parser(name, help=text, description=text, epilog=rare)
        one.add_argument("--json", action="store_true", help="print the result as JSON")
        if objective:
            one.add_argument("--objective", "-o", metavar="ID", help="default: the open objective of this worktree")
        return one

    one = command("open", "Open an objective from an issue or a sentence and return its criteria.",
                  rare="Failed review rounds count for a line of work: --continues carries them over, and so does reopening an "
                       "issue whose last objective ended on a failed review, or unreviewed with rounds it had taken over. "
                       "In an Orca folder workspace (no Git checkout), open with --no-delivery; a review reads the plan in "
                       "its task text and the objective closes when no criterion is open. With close_out on, Pod locks the "
                       "Git worktree while open; open a next job for the same folder before the last one ends so the folder "
                       "stays locked and its branch stays (--objective names which one).")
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

    one = command("dispatch", "Start one supervised worker through Orca.",
                  rare="Without --profile or --route Pod uses the Pin, else the role's default profile; for a review, review-deep or "
                       "review-fast when the project's review_risk command picks one. A review takes the first "
                       "usable route of its profile; Anthropic routes come last and need --words to go earlier. A follow-up keeps "
                       "its worker's route, so while that agent is on hold wait, or dispatch fresh; also dispatch fresh when "
                       "the job changed or the worker's context is spent. A message sent to a worker through Orca itself is "
                       "work Pod never reads.")
    one.add_argument("--role", choices=("implement", "review", "investigate"))
    one.add_argument("--profile", metavar="NAME", help="profile from config.yaml (sets role, route order and +mcp)")
    one.add_argument("--title", help="short task title")
    one.add_argument("--spec", help="the task text")
    one.add_argument("--spec-file", metavar="PATH", help="read the task text from a file, or - for standard input")
    one.add_argument("--route", metavar="AGENT/MODEL/EFFORT", help="default: the Pin, else the profile or default profile")
    one.add_argument("--reason", metavar="TEXT", help="one line, recorded: required when --route is outside every configured profile, for a profile "
                          "in reason_on_profiles (except an implement dispatch after a failed counting review), and for a first "
                          "review of more than 5 changed files")
    one.add_argument("--exclude-agent", action="append", metavar="AGENT",
                     help="exclude an agent or pool (repeatable). Cannot skip an implement profile route")
    one.add_argument("--dry-run", action="store_true",
                     help="preview routing and worker cap admission without starting a worker")
    one.add_argument("--paths", action=_Files, nargs="+", type=_list, metavar="A,B",
                     help="implement: the only paths it may change; review: limit the review (commas or spaces, repeatable)")
    one.add_argument("--commit", help="review: the commit to review (default: HEAD)")
    one.add_argument("--context", action=_Files, nargs="+", type=_list, metavar="A,B",
                     help="review: paths whose later change lapses this review (commas or spaces, repeatable)")
    one.add_argument("--worktree", help="Orca worktree selector (default: this worktree)")
    one.add_argument("--name", help="display name for the worker")
    one.add_argument("--tab-role", metavar="NAME",
                     help="explicit role label for the worker tab title (1-24 characters, no '│' or newline)")
    one.add_argument("--retry", metavar="ASSIGNMENT", help="after a lost reply: read from Orca whether it started; never starts a second worker")
    one.add_argument("--follow-up", metavar="ASSIGNMENT",
                     help="send the next step of the same investigation to that investigate worker")
    one.add_argument("--words", help="review exception: the person's own words allowing this agent")

    one = command("accept", "Read a finished worker's result and record it with your decision.",
                  rare="A worker that stopped without reporting: read its pane to see why, then settle it with --refused when its "
                       "provider refused the work, or --discarded, and dispatch again. Pod settles it only once Orca proves "
                       "that it stopped; for a live worker with no report Pod asks Orca to stop it first. A refused attempt does "
                       "not count as a review round. Under no_file, a required finding whose location names no single file "
                       "counts against every path of its review until a single later review covers them all or marks it "
                       "fixed; a plain path missing from the commit closes by reviewing the added file, or if mistyped by "
                       "a fixed mark or the person's waiver. Repeating accept returns the recorded decision.")
    one.add_argument("assignment")
    one.add_argument("--integrated", metavar="COMMIT", help="the commit that now holds its work")
    one.add_argument("--discarded", action="store_true",
                     help="its work is not used; settles a worker Orca already shows stopped without sending a stop, or stops and settles a live unreported worker")
    one.add_argument("--refused", action="store_true",
                     help="provider refused without a report (void for automatic refusal routing); settles a worker Orca already shows stopped without sending a stop, or stops and settles a live unreported worker")
    one.add_argument("--why", help="reason, when discarding or settling a refusal")

    one = command("record", "Record what only you know: a criterion met, a decision, a person's words, the note.",
                  rare="At the review cap: --recommend TEXT, on its own, proposes an answer that status shows. In a host-verified away "
                       "window --delegated KIND --card REF records the approved card: one-more-round clears the counted "
                       "failures, split keeps them, and scope (with --scope TEXT, the approved text) clears them. It never "
                       "authorizes a merge, waives a finding or closes a seat; a later --decision with --words replaces it. "
                       "When a provider refuses the coordinator, someone else, such as the repository lead, records that from the "
                       "objective's own worktree or folder workspace with --coordinator-refused --run RUN --terminal HANDLE "
                       "--why TEXT, on its own.")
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
    one.add_argument("--carried", metavar="REFERENCE", help="a review carried from an earlier record; it closes no required finding")
    one.add_argument("--commit", help="with --carried: the reviewed commit")
    one.add_argument("--paths", action=_Files, nargs="+", type=_list, metavar="A,B",
                     help="with --carried: the reviewed paths (commas or spaces, repeatable)")
    one.add_argument("--verdict", choices=("pass", "fail"), help="with --carried")
    one.add_argument("--scope", metavar="TEXT", help="a change of scope")
    one.add_argument("--nothing-to-cut", metavar="WHY",
                     help="on its own, at the review cap: say why nothing can honestly be cut; it gives up the re-scope, clears "
                          "no failed review and opens the review-cap decision")
    one.add_argument("--decision", metavar="TEXT")
    one.add_argument("--recommend", metavar="TEXT", help="propose an answer to the pending review-cap decision")
    one.add_argument("--delegated", metavar="KIND",
                     help="record a host-verified answer (one-more-round, split or scope) with --card")
    one.add_argument("--card", metavar="REF", help="the host card reference for --delegated")
    one.add_argument("--auto-round", action="store_true",
                     help="on its own, at the review cap, with --why naming what was corrected: use the one automatic extra "
                          "review round for this line of work when the person enabled review_auto_round")
    one.add_argument("--auto-round-not-allowed", metavar="WHY",
                     help="on its own, at the review cap: say why the project forbids the automatic extra review round; "
                          "it gives up the automatic round for this line of work, allows no review and clears no failed review")
    one.add_argument("--note", metavar="TEXT", help="the continuation note: what a fresh conversation needs to go on")
    one.add_argument("--wait", action="append", metavar="TYPE:VALUE",
                     help="record a structured wait (repeatable; types: release, owner, designer, issue, parked); --note may join it")
    one.add_argument("--clear-wait", action="append", metavar="TYPE:VALUE",
                     help="clear a recorded wait (repeatable)")
    one.add_argument("--pr", type=int, help="the pull request that delivers this objective")
    one.add_argument("--branch")
    one.add_argument("--coordinator-refused", action="store_true",
                     help="record that a provider refused the Run's coordinator (non-owner allowed)")
    one.add_argument("--run", metavar="RUN", help="with --coordinator-refused: the objective's Orca Run")
    one.add_argument("--terminal", metavar="HANDLE", help="with --coordinator-refused: the refused coordinator's terminal")

    one = command("status", "Show the objective: criteria, workers, findings and what delivery still needs.",
                  rare="--objective ID also finds a folder objective whose workspace Orca no longer lists, from any terminal.")
    which = one.add_mutually_exclusive_group()
    which.add_argument("--all", action="store_true", help="list every open objective on this host (reads no provider)")
    which.add_argument("--results", action="store_true",
                       help="first-pass rate, rounds and minutes per model, over every open and ended objective on this host")
    one.add_argument("--landed", action="store_true", help="with --all: open objectives whose work is on their target, and what ends each")
    one.add_argument("--local", action="store_true", help="skip live worker status and GitHub reads")

    one = command("deliver", "Run the gate and merge the exact candidate, once.",
                  rare="After a lost reply run deliver again; it never merges twice. Delivery runs the project's review_risk "
                       "command unless deep review already covers every changed path, and requires review-deep (or an explicit "
                       "route with --words) when it says deep, fails, gives an unknown answer or the rules cannot be read. "
                       "An objective closes once merged with no open criterion. Ending releases finished workers and removes "
                       "clean delivered worktrees Orca made; with close_out on, once on the target it closes the issue and, "
                       "when no other objective is open there, deletes the GitHub branch and unlocks the folder (`ended` says "
                       "what ran or why not; rerun if `next` names a command).")
    one.add_argument("--check", action="store_true", help="print the verdict and change nothing")
    one.add_argument("--commit", help="with --check: the exact candidate to judge (default: HEAD)")

    command("resume", "Continue an objective from this conversation.")
    one = command("drop", "Stop an objective. A dropped objective holds nothing.",
                  rare="Three kinds can be dropped from elsewhere with --objective ID. A Git objective whose issue is closed, whose "
                       "worktree is gone and whose Run has no coordinator: from another checkout of its repository, by the "
                       "lead the host verifies or with the owner's --words; its Run and workers stay as they are. With close_out on, one whose "
                       "work has landed and whose Run has no coordinator, in the same way. A folder "
                       "objective whose workspace Orca no longer lists: from any terminal.")
    one.add_argument("--why", required=True)
    one.add_argument("--words", help="the owner's words for an orphaned Git objective, or j3w1's or the Director's "
                                    "words for a --seat objective (required for seats)")

    one = command("config", "Show the personal preference file, or open it in your editor.", objective=False)
    one.add_argument("action", nargs="?", choices=("edit",))
    sub.add_parser("models", help="model routes and preferences", add_help=False)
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
            **({"close_out": True} if found.close_out else {}),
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
            **({"reason_on_profiles": found.reason_on_profiles} if found.reason_on_profiles else {}),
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
    if name == "status" and args.landed:
        from . import ending
        return ending.landed_open(cwd)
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
                                 follow_up=args.follow_up)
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
        if args.command in ENDS_WITH_NOW and not getattr(args, "dry_run", False):
            from . import commands, ending
            if not getattr(args, "coordinator_refused", False):          # someone else records that
                result.update(ending.hold(Path.cwd(), result.get("objective") or args.objective, args.command in ("open", "resume")))
            result["now"] = commands.now(Path.cwd(), args.objective, result)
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
