"""`pod models`: the TUI, the plain table, the explicit refresh and offline diagnostics."""

import argparse
from datetime import datetime, timedelta, timezone
import getpass
import json
import os
import shutil
import sys

from .. import overlays, routefile, yamlsubset
from ..errors import PodError
from . import adapters, edit, registry, snapshot, table, view

SCHEMA = "pod-models/v1"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pod models", description="Model routes and public observations. "
                                     "Opening this never uses the network; `refresh` does, once.")
    parser.add_argument("action", nargs="?", choices=("refresh", "status", "overlay"),
                        help="refresh: fetch the public leaderboard and adapter catalog once; status: offline diagnostics; "
                             "overlay: manage temporary route overlays (set, end, list)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--plain", action="store_true", help="print the table even on a terminal")
    parser.add_argument("--all", action="store_true", help="include all supported providers in JSON output")
    parser.add_argument("--enable", action="append", default=[], metavar="ROUTE", help="enable agent/model/effort")
    parser.add_argument("--disable", action="append", default=[], metavar="ROUTE", help="disable agent/model/effort")
    parser.add_argument("--preferred", metavar="ROUTE|none", help="set or clear the Preferred route")
    parser.add_argument("--pin", metavar="ROUTE|none", help="set or clear the Pin")
    parser.add_argument("--pause", action="append", default=[], metavar="POOL|AGENT",
                        help="pause a quota pool (e.g. agy-gemini) or agent host-wide in paused_agents (repeatable)")
    parser.add_argument("--drain", action="append", default=[], metavar="POOL|AGENT",
                        help="soft-drain a quota pool or agent in soft_drained_agents to block new dispatches (repeatable)")
    parser.add_argument("--unpause", action="append", default=[], metavar="POOL|AGENT",
                        help="clear a quota pool or agent from paused_agents and soft_drained_agents (repeatable)")
    parser.add_argument("--hold-role", action="append", default=[], metavar="ROLE",
                        help="hold new implement or review dispatches, owned by --owner (repeatable)")
    parser.add_argument("--release-role", action="append", default=[], metavar="ROLE",
                        help="release a role hold; only its --owner can (repeatable)")
    parser.add_argument("--owner", metavar="NAME", help="name the owner when setting or clearing a pool or role hold")
    parser.add_argument("--reason", metavar="TEXT",
                        help="optional reason attached to --pause, --drain or --hold-role")
    parser.add_argument("--ttl", metavar="DURATION",
                        help="optional TTL attached to --pause or --drain (seconds or s/m/h/d such as 30m, 2h)")
    parser.add_argument("--profile", action="append", default=[], metavar="NAME=SPEC",
                        help="set or update a profile: NAME='<role>[+mcp[:none|readonly|full]] <route> ... [on-refusal <route> ...]' (repeatable)")
    parser.add_argument("--delete-profile", action="append", default=[], metavar="NAME",
                        help="remove a profile from config.yaml (repeatable)")
    parser.add_argument("--default-profile", action="append", default=[], metavar="ROLE=NAME",
                        help="set default_profiles for a role: implement|review|investigate (repeatable)")
    parser.add_argument("--clear-default", action="append", default=[], metavar="ROLE",
                        help="clear default_profiles for a role: implement|review|investigate (repeatable)")
    parser.add_argument("--review-agents", metavar="A,B|none",
                        help="set review_agents priority list (comma-separated, or none)")
    parser.add_argument("--max-workers", metavar="N|none", help="set or clear the host worker cap")
    parser.add_argument("--max-workers-role", action="append", default=[], metavar="ROLE=N|none",
                        help="set or clear the worker cap for a role (repeatable)")
    return parser


def _emit(value: dict) -> None:
    print(json.dumps({"schema": SCHEMA, **value}, indent=2, sort_keys=True))


def _refresh(args) -> int:
    attempt = snapshot.refresh()
    agy = adapters.refresh_antigravity()
    if args.json:
        _emit({"refresh": attempt, "adapters": {"antigravity": agy}})
    elif attempt["ok"]:
        print(f"Refreshed: {attempt['rows']} public rows, {attempt['methodology'] or 'methodology not stated'}.")
        for line in attempt["diagnostics"]:
            print("  " + line)
        if agy["ok"]:
            extra = f" ({len(agy['ignored_unregistered'])} unregistered ignored)" if agy.get("ignored_unregistered") else ""
            print(f"Antigravity adapter: {agy['models']} models cached{extra}.")
        elif agy.get("installed"):
            print(f"Antigravity adapter refresh failed: {agy['failure']}.")
        print("No route was enabled, disabled or moved by this.")
    else:
        kept = snapshot.load()
        print(f"Refresh failed: {attempt['failure']}.", file=sys.stderr)
        print("The earlier snapshot was kept." if kept else "There is no earlier snapshot.", file=sys.stderr)
        if agy["ok"]:
            print(f"Antigravity adapter: {agy['models']} models cached.")
    return 0 if attempt["ok"] else 1


def _status(args) -> int:
    model = view.build()
    shot, attempt, preferences = model.snapshot, model.attempt, model.preferences
    catalogs = adapters.catalogs()
    counts: dict = {}
    for row in model.rows:
        counts[row.state] = counts.get(row.state, 0) + 1
    report = {
        "snapshot": None if shot is None else {
            "fetched_at": shot.get("fetched_at"), "age": snapshot.age(shot.get("fetched_at")),
            "methodology": shot.get("methodology"), "rows": len(shot["rows"]), "source": shot.get("source"),
            "unknown_columns": shot.get("unknown_columns", []), "absent_metrics": shot.get("absent_metrics", []),
            "diagnostics": shot.get("diagnostics", [])},
        "last_attempt": attempt,
        "registry": {"models": len(registry.load()), "routes": sum(1 for row in model.rows if row.routable)},
        "adapters": {agent: ("no catalog" if catalog is None else f"{len(catalog)} models listed")
                     for agent, catalog in catalogs.items()},
        "preferences": {"path": str(preferences.path), "status": preferences.status, "problem": preferences.problem,
                        "enabled": len(preferences.enabled()), "preferred": preferences.preferred,
                        "pinned": preferences.pinned,
                        "paused_agents": list(preferences.paused_agents),
                        "paused_meta": {k: routefile.hold_as_dict(v) for k, v in preferences.paused_meta.items()},
                        "soft_drained_agents": list(preferences.soft_drained_agents),
                        "soft_drained_meta": {k: routefile.hold_as_dict(v) for k, v in preferences.soft_drained_meta.items()},
                        "role_holds": routefile.role_holds_view(preferences),
                        **routefile.worker_caps_view(preferences),
                        "review_agents": list(preferences.review_agents),
                        "default_profiles": routefile.effective_default_profiles(preferences),
                        "profiles": len(preferences.profiles)},
        "rows_by_state": counts,
        "cache": str(snapshot.home())}
    if args.json:
        _emit({"status": report})
        return 0
    for line in model.header():
        print(line)
    if shot is not None:
        print(f"Snapshot rows: {report['snapshot']['rows']}; source {report['snapshot']['source']}")
        for line in report["snapshot"]["diagnostics"]:
            print("  " + line)
    print(f"Registry: {report['registry']['models']} models, {report['registry']['routes']} routes")
    for agent, state in report["adapters"].items():
        print(f"Installed {agent}: {state}")
    paused = ", ".join(routefile.hold_summary(v) for v in preferences.paused_meta.values()) or "none"
    drained = ", ".join(routefile.hold_summary(v) for v in preferences.soft_drained_meta.values()) or "none"
    print(f"Preferences: {preferences.status} at {preferences.path}; {len(preferences.enabled())} enabled; "
          f"Preferred {preferences.preferred or 'none'}; Pin {preferences.pinned or 'none'}; "
          f"Paused {paused}; Drained {drained}; "
          f"Held {', '.join(routefile.role_hold_summary(v) for v in preferences.role_holds.values()) or 'none'}; "
          f"Profiles {len(preferences.profiles)}; Overlays {len(routefile.all_active_overlays(preferences))}")
    role_caps = ", ".join(f"{role} {cap}" for role, cap in sorted(preferences.max_active_workers_by_role.items()))
    print(f"Worker caps: host {preferences.max_active_workers or 'none'}, by role {role_caps or 'none'}")
    print("Rows by state: " + ", ".join(f"{state} {count}" for state, count in sorted(counts.items())))
    return 0


def _edit(args) -> list[str]:
    changes: dict = {"routes": {**dict.fromkeys(args.enable, "enabled"), **dict.fromkeys(args.disable, "disabled")}}
    if set(args.enable) & set(args.disable):
        raise PodError("route_invalid", "A route is named by both --enable and --disable.", fix="name it once")
    for flag, name in (("preferred", "preferred"), ("pin", "pinned")):
        value = getattr(args, flag)
        if value is not None:
            changes[name] = None if value.lower() in ("none", "null") else value
    if args.hold_role or args.release_role:
        others = [flag for flag, value in (
            ("--enable", args.enable), ("--disable", args.disable), ("--preferred", args.preferred is not None),
            ("--pin", args.pin is not None), ("--pause", args.pause), ("--drain", args.drain),
            ("--unpause", args.unpause), ("--ttl", args.ttl is not None), ("--profile", args.profile),
            ("--delete-profile", args.delete_profile), ("--default-profile", args.default_profile),
            ("--clear-default", args.clear_default), ("--review-agents", args.review_agents is not None),
            ("--max-workers", args.max_workers is not None), ("--max-workers-role", args.max_workers_role)) if value]
        if others:
            raise PodError("role_hold_invalid", f"A role hold change is made on its own, not with {', '.join(others)}.",
                           fix="run --hold-role or --release-role with only --owner and an optional --reason")
        if args.reason is not None and not args.hold_role:
            raise PodError("role_hold_invalid", "--reason goes with --hold-role.", fix="drop --reason")
    elif (args.reason is not None or args.ttl is not None) and not (args.pause or args.drain):
        raise PodError("agent_invalid", "--reason and --ttl require --pause or --drain.",
                       fix="pass --pause AGENT or --drain AGENT alongside --reason or --ttl")
    if args.owner is not None:
        if not (args.hold_role or args.release_role or args.pause or args.drain or args.unpause):
            raise PodError("role_hold_invalid", "--owner requires a pool or role hold edit.",
                           fix="pass --pause, --drain, --unpause, --hold-role or --release-role with --owner")
        changes["owner"] = args.owner
    if args.hold_role or args.release_role:
        if set(args.hold_role) & set(args.release_role):
            raise PodError("role_hold_invalid", "A role is named by both --hold-role and --release-role.",
                           fix="name each role under one flag")
        if not args.owner:
            raise PodError("role_hold_invalid", "A role hold names its owner.", fix="pass --owner NAME")
        hold_reason = args.reason
        role_changes: dict = {role_key: routefile.RoleHold(role_key, args.owner, hold_reason)
                              for role_key in args.hold_role}
        role_changes.update(dict.fromkeys(args.release_role))
        changes["role_holds"] = role_changes
    if args.pause or args.drain or args.unpause:
        pause_set, drain_set, unpause_set = set(args.pause), set(args.drain), set(args.unpause)
        if pause_set & unpause_set or drain_set & unpause_set or pause_set & drain_set:
            raise PodError("agent_invalid", "An agent cannot be combined across --pause, --drain and --unpause.",
                           fix="name each agent under one action")
        ttl_seconds: int | None = None
        until: str | None = None
        if args.ttl is not None:
            try:
                ttl_seconds = routefile.parse_ttl(args.ttl)
            except ValueError as exc:
                raise PodError("agent_invalid", str(exc),
                               fix="pass a positive TTL such as 30m, 2h or 1800") from exc
            until = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat(
                timespec="seconds").replace("+00:00", "Z")
        reason = args.reason
        changes["pool_holds"] = {
            **dict.fromkeys(args.unpause),
            **{agent: (key, routefile.AgentHold(agent, reason=reason, until=until, ttl=ttl_seconds, owner=args.owner))
               for key, agents in (("paused_agents", args.pause), ("soft_drained_agents", args.drain))
               for agent in agents},
        }
    if args.profile or args.delete_profile:
        parsed_profiles: dict[str, str | None] = {}
        for item in args.profile:
            if "=" not in item:
                raise PodError("profile_invalid", f"{item!r} must use NAME=SPEC format.",
                               fix="pass --profile 'name=role[+mcp[:none|readonly|full]] agent/model/effort ... [on-refusal agent/model/effort ...]'")
            name, spec = item.split("=", 1)
            name, spec = name.strip(), spec.strip()
            if not name or not spec:
                raise PodError("profile_invalid", f"{item!r} must name both a profile and its spec.",
                               fix="pass --profile 'name=role[+mcp[:none|readonly|full]] agent/model/effort ... [on-refusal agent/model/effort ...]'")
            parsed_profiles[name] = spec
        overlap = set(parsed_profiles) & set(args.delete_profile)
        if overlap:
            raise PodError("profile_invalid", "A profile is named by both --profile and --delete-profile.",
                           fix="name it once")
        for name in args.delete_profile:
            parsed_profiles[name] = None
        changes["profiles"] = parsed_profiles
    if args.default_profile or args.clear_default:
        parsed_defaults: dict[str, str | None] = {}
        for item in args.default_profile:
            if "=" not in item:
                raise PodError("profile_invalid", f"{item!r} must use ROLE=NAME format.",
                               fix="pass --default-profile implement=build-fast, or --clear-default implement to clear")
            role_key, pname = (part.strip() for part in item.split("=", 1))
            if not role_key or not pname:
                raise PodError("profile_invalid", f"{item!r} must name both a role and a profile.",
                               fix="pass --default-profile implement=build-fast, or --clear-default implement to clear")
            parsed_defaults[role_key] = pname
        cleared_roles = [role_key.strip() for role_key in args.clear_default]
        if set(parsed_defaults) & set(cleared_roles):
            raise PodError("profile_invalid", "A role is named by both --default-profile and --clear-default.",
                           fix="name each role under one flag")
        for role_key in cleared_roles:
            parsed_defaults[role_key] = None
        changes["default_profiles"] = parsed_defaults
    if args.review_agents is not None:
        raw = args.review_agents.strip()
        changes["review_agents"] = ([] if raw.lower() in ("", "none", "null")
                                    else [item.strip() for item in raw.split(",") if item.strip()])
    if args.max_workers is not None or args.max_workers_role:
        def cap(raw: str, role: str | None = None) -> int | None:
            if raw.lower() == "none":
                return None
            return routefile.worker_cap_value(yamlsubset.scalar(raw), role)

        try:
            if args.max_workers is not None:
                changes["max_workers"] = cap(args.max_workers)
            role_caps = {}
            for item in args.max_workers_role:
                role, equals, value = item.partition("=")
                if not equals or role not in routefile.ROLES or role in role_caps:
                    raise ValueError(f"{item!r} must name a role once in ROLE=N|none format")
                role_caps[role] = cap(value, role)
            changes["role_caps"] = role_caps
        except ValueError as exc:
            raise PodError("worker_cap_invalid", str(exc),
                           fix="use --max-workers N|none or --max-workers-role ROLE=N|none") from exc
    overlays.evaluate()
    result = edit.apply(**changes)
    notes: list[str] = []
    for pname in (changes.get("profiles") or {}):
        if changes["profiles"][pname] is None:
            continue
        covering = routefile.covering_overlays(result, pname, all_scopes=True)
        if covering:
            names = ", ".join(ov.name if ov.scope == "host" else f"{ov.name} ({ov.scope})" for ov in covering)
            noun = "overlay" if len(covering) == 1 else "overlays"
            verb = "masks" if len(covering) == 1 else "mask"
            notes.append(f"Base profile {pname} updated, but active {noun} {names} still {verb} its routes.")
    if not args.json:
        paused = ", ".join(routefile.hold_summary(v) for v in result.paused_meta.values()) or "none"
        drained = ", ".join(routefile.hold_summary(v) for v in result.soft_drained_meta.values()) or "none"
        held = ", ".join(routefile.role_hold_summary(v) for v in result.role_holds.values()) or "none"
        print(f"Saved {result.path}: {len(result.enabled())} enabled; Preferred {result.preferred or 'none'}; "
              f"Pin {result.pinned or 'none'}; Paused {paused}; Drained {drained}; Held {held}; "
              f"Profiles {len(result.profiles)}")
        for note in notes:
            print(f"Note: {note}")
    return notes


def _default_actor() -> str:
    for candidate in (os.environ.get("USER"), None):
        if candidate is None:
            try:
                candidate = getpass.getuser()
            except (OSError, KeyError):
                candidate = None
        if not candidate:
            continue
        cleaned = candidate.strip()
        try:
            validated = routefile.clean_overlay_text(cleaned, "actor", required=True,
                                                     max_length=routefile.MAX_OVERLAY_ACTOR)
            if validated:
                return validated
        except ValueError:
            continue
    return "person"


def _now_utc() -> str:
    return overlays.format_utc(overlays.now_utc())


def _overlay_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pod models overlay",
        description="Manage temporary route overlays without rewriting base profiles.",
    )
    sub = parser.add_subparsers(dest="overlay_action", required=True)

    set_p = sub.add_parser("set", help="set a named temporary overlay (requires the person's --words)")
    set_p.add_argument("name", help="unique name for the active overlay (e.g. codex-first)")
    set_p.add_argument("--profile", action="append", default=[], metavar="NAME=SPEC",
                       help="profile route override (routes only; base profile controls role, MCP and browser scope): "
                            "NAME='<route1> [<route2> ...]' (repeatable)")
    set_p.add_argument("--allow-same-family", action="append", default=[], metavar="AGENT[,AGENT...]",
                       help="review-family overlay: agent(s) allowed to review their own model family's work "
                            "(comma-separated or repeatable)")
    set_p.add_argument("--kind", default=None,
                       help="overlay kind: profile or review-family (inferred from --profile or --allow-same-family)")
    set_p.add_argument("--scope", default="host", help="overlay scope: host (default) or objective:ID")
    set_p.add_argument("--until", default=None,
                       help="when the overlay ends: manual (default for host), closed:objective:ID "
                            "(default for objective:ID), time:ISO or reset:POOL")
    set_p.add_argument("--words", metavar="TEXT", help="the person's own words authorizing this overlay (required)")
    set_p.add_argument("--reason", metavar="TEXT", help="optional short reason for this overlay")
    set_p.add_argument("--source", metavar="ID", help="optional card or message id")
    set_p.add_argument("--json", action="store_true", help="print JSON instead of text")

    end_p = sub.add_parser("end", help="end one named overlay, --all active overlays (requires --words), or --when reset:POOL --at ISO --source ID")
    end_p.add_argument("name", nargs="?", help="name of the active overlay to end")
    end_p.add_argument("--all", action="store_true", help="end every active overlay")
    end_p.add_argument("--when", metavar="CONDITION", help="end active overlays matching reset:POOL set before --at (host hook; requires --at and --source)")
    end_p.add_argument("--at", metavar="ISO", help="reset observation timestamp YYYY-MM-DDTHH:MM:SS(Z|+HH:MM|-HH:MM) (required with --when)")
    end_p.add_argument("--words", metavar="TEXT", help="the person's own words authorizing ending the overlay (required for NAME and --all)")
    end_p.add_argument("--reason", metavar="TEXT", help="optional reason for ending the overlay")
    end_p.add_argument("--source", metavar="ID", help="card, message or host reading id (required with --when)")
    end_p.add_argument("--json", action="store_true", help="print JSON instead of text")

    list_p = sub.add_parser("list", help="list active overlays and every other temporary setting Pod owns")
    list_p.add_argument("--json", action="store_true", help="print JSON instead of text")
    return parser


def _overlay_set(args) -> int:
    if args.profile and args.allow_same_family:
        raise PodError("overlay_invalid",
                       "Cannot combine --profile and --allow-same-family in the same overlay.",
                       fix="set a profile overlay with --profile or a review-family overlay with --allow-same-family")
    if args.kind is None:
        kind = "review-family" if args.allow_same_family else "profile"
    else:
        if args.kind not in routefile.OVERLAY_KINDS:
            raise PodError("overlay_invalid", f"Invalid overlay kind {args.kind!r}.",
                           fix="omit --kind or pass --kind profile or --kind review-family")
        kind = args.kind
        if kind == "profile" and args.allow_same_family:
            raise PodError("overlay_invalid", "--allow-same-family goes with kind 'review-family', not 'profile'.",
                           fix="omit --kind or pass --kind review-family")
        if kind == "review-family" and args.profile:
            raise PodError("overlay_invalid", "--profile goes with kind 'profile', not 'review-family'.",
                           fix="omit --kind or pass --kind profile, or use --allow-same-family AGENT[,AGENT...]")
    try:
        scope = routefile.validate_overlay_scope(args.scope)
    except ValueError as exc:
        raise PodError("overlay_invalid", str(exc),
                       fix="omit --scope or pass --scope host or --scope objective:ID") from exc
    if args.until is None:
        until = f"closed:{scope}" if scope.startswith("objective:") else "manual"
    else:
        try:
            until = routefile.validate_overlay_until(args.until)
        except ValueError as exc:
            raise PodError(
                "overlay_invalid",
                str(exc),
                fix="omit --until or pass --until manual, --until time:ISO, --until closed:objective:ID or --until reset:POOL",
            ) from exc
        until_dt = routefile.overlay_until_time(until)
        if until_dt is not None and until_dt <= overlays.now_utc():
            raise PodError(
                "overlay_invalid",
                f"Overlay until {until!r} is already in the past.",
                fix="pass a future ISO-8601 timestamp with timezone or Z, e.g. --until time:2026-12-31T00:00:00Z",
            )
    if not isinstance(args.name, str) or not routefile.OVERLAY_NAME.fullmatch(args.name):
        raise PodError("overlay_invalid",
                       f"Invalid overlay name {args.name!r}: must start with a lowercase letter and use only lowercase letters, digits, . _ -.",
                       fix="choose a short lowercase name such as codex-first or ui-codex")
    if not args.words or not args.words.strip():
        raise PodError("overlay_words_required",
                       "Only the person changes preferences: --words is required when setting an overlay.",
                       fix="pass --words '<the person's own words>'")
    parsed_change: dict[str, tuple[str, ...]] | tuple[str, ...]
    if kind == "profile":
        if not args.profile:
            raise PodError("overlay_invalid", "A profile overlay needs at least one --profile NAME=SPEC.",
                           fix="pass --profile 'NAME=<agent/model/effort> [...]' (routes only; base controls role, MCP and browser scope)")
        parsed_profiles: dict[str, tuple[str, ...]] = {}
        for item in args.profile:
            if "=" not in item:
                raise PodError("profile_invalid", f"{item!r} must use NAME=SPEC format.",
                               fix="pass --profile 'NAME=<agent/model/effort> [...]' (routes only; base controls role, MCP and browser scope)")
            pname, spec = item.split("=", 1)
            pname, spec = pname.strip(), spec.strip()
            if not pname or not spec:
                raise PodError("profile_invalid", f"{item!r} must name both a profile and its routes.",
                               fix="pass --profile 'NAME=<agent/model/effort> [...]' (routes only; base controls role, MCP and browser scope)")
            if pname in parsed_profiles:
                raise PodError("profile_invalid", f"Profile {pname!r} is named more than once in this overlay.",
                               fix="name each profile once")
            try:
                parsed_profiles[pname] = routefile.parse_overlay_routes(pname, spec)
            except ValueError as exc:
                fix = (
                    f"set {routefile.REFUSAL_MARKER} routes on a review base profile with `pod models --profile`, "
                    "and pass only normal routes in an overlay"
                    if routefile.REFUSAL_MARKER in str(exc) else
                    "pass routes only as '<agent/model/effort> [...]'; the base profile controls role, MCP, browser scope and on-refusal routes"
                )
                raise PodError("profile_invalid", str(exc), fix=fix) from exc
        parsed_change = parsed_profiles
    else:
        if not args.allow_same_family:
            raise PodError("overlay_invalid", "A review-family overlay needs --allow-same-family AGENT[,AGENT...].",
                           fix="pass --allow-same-family codex (or comma-separated lowercase agent names)")
        raw_agents: list[str] = []
        for item in args.allow_same_family:
            parts = [part.strip() for part in item.split(",")]
            if not parts or any(not part for part in parts):
                raise PodError("agent_invalid", f"{item!r} is not a valid comma-separated list of agent names.",
                               fix="pass plain lowercase agent names such as codex or codex,antigravity")
            raw_agents.extend(parts)
        try:
            parsed_change = routefile.parse_overlay_agents(args.name, raw_agents)
        except ValueError as exc:
            raise PodError("agent_invalid", str(exc),
                           fix="pass plain lowercase agent names such as codex or codex,antigravity (each named once)") from exc
    try:
        words = routefile.clean_overlay_text(args.words, "words", required=True)
        reason = routefile.clean_overlay_text(args.reason, "reason")
        source = routefile.clean_overlay_text(args.source, "source")
        actor = _default_actor()
    except ValueError as exc:
        raise PodError("overlay_invalid", str(exc),
                       fix="supply single-line printable text within 2000 characters without mixing single and double quotes") from exc
    overlays.evaluate()
    set_run, set_handle = overlays.setter_orca_identity()
    overlay = routefile.Overlay(
        name=args.name,
        kind=kind,
        change=parsed_change,
        scope=scope,
        until=until,
        words=words,
        reason=reason,
        source=source,
        set_by=actor,
        set_at=_now_utc(),
        set_run=set_run,
        set_handle=set_handle,
    )
    result = edit.apply(overlay_add=overlay)
    active = [routefile.overlay_as_dict(ov) for ov in routefile.all_active_overlays(result)]
    temporary = routefile.temporary_view(result)
    if args.json:
        _emit({"overlay": routefile.overlay_as_dict(overlay), "overlays": active, "temporary": temporary})
    elif kind == "profile" and isinstance(parsed_change, dict):
        covered = ", ".join(parsed_change)
        print(f"Set overlay {overlay.name} (scope {overlay.scope}, until {overlay.until}): {covered}")
    else:
        allowed = ", ".join(parsed_change)
        print(f"Set overlay {overlay.name} (review-family, scope {overlay.scope}, until {overlay.until}): "
              f"allow same-family {allowed}")
    return 0


def _overlay_end(args) -> int:
    if args.when is not None:
        if args.name is not None or args.all:
            raise PodError(
                "overlay_invalid",
                "--when cannot be combined with an overlay name or --all.",
                fix="run `pod models overlay end --when reset:POOL --at ISO --source '<host reading id>'` on its own",
            )
        if routefile.overlay_until_reset_pool(args.when) is None:
            raise PodError(
                "overlay_invalid",
                f"Invalid --when condition {args.when!r}: must be 'reset:POOL' with a lowercase pool name.",
                fix="pass --when reset:POOL (e.g. --when reset:codex or --when reset:claude-max)",
            )
        if args.at is None or not args.at.strip():
            raise PodError(
                "overlay_invalid",
                "--at is required when ending overlays with --when.",
                fix="pass --at YYYY-MM-DDTHH:MM:SSZ (or +HH:MM/-HH:MM) with the reset observation instant",
            )
        try:
            observed_utc = overlays.format_utc(routefile.parse_iso_utc(args.at))
        except ValueError as exc:
            raise PodError(
                "overlay_invalid",
                f"Invalid --at timestamp: {exc}.",
                fix="pass --at YYYY-MM-DDTHH:MM:SSZ (or +HH:MM/-HH:MM) with no fractional seconds",
            ) from exc
        if not args.source or not args.source.strip():
            raise PodError(
                "overlay_invalid",
                "--source is required when ending overlays with --when.",
                fix="pass --source '<host reading id>' alongside --when reset:POOL --at ISO",
            )
        max_reason = routefile.MAX_OVERLAY_TEXT - len(overlays.reset_reason_suffix(observed_utc))
        try:
            source = routefile.clean_overlay_text(args.source, "source", required=True)
            words = routefile.clean_overlay_text(args.words, "words") if args.words is not None else None
            reason = routefile.clean_overlay_text(args.reason, "reason", max_length=max_reason) if args.reason is not None else None
        except ValueError as exc:
            raise PodError(
                "overlay_invalid",
                str(exc),
                fix=f"supply single-line printable text without mixing single and double quotes "
                    f"(at most {max_reason} characters for --reason with --when, {routefile.MAX_OVERLAY_TEXT} for other fields)",
            ) from exc
        overlays.evaluate()
        result, ended = overlays.end_when(
            args.when,
            source=source,
            at=args.at,
            by="host",
            ended_at=_now_utc(),
            words=words,
            reason=reason,
        )
    else:
        if args.at is not None:
            raise PodError(
                "overlay_invalid",
                "--at is only valid with --when.",
                fix="omit --at for manual overlay ends, or pass --when reset:POOL --at ISO --source '<host reading id>'",
            )
        if (args.name is not None) == bool(args.all):
            raise PodError(
                "overlay_invalid",
                "Name one overlay to end, pass --all, or pass --when reset:POOL --at ISO --source ID.",
                fix="run `pod models overlay end NAME --words '...'`, `pod models overlay end --all --words '...'`, "
                    "or `pod models overlay end --when reset:POOL --at ISO --source '<host reading id>'`",
            )
        if args.name is not None and not args.name.strip():
            raise PodError(
                "overlay_invalid",
                "Overlay name must not be empty.",
                fix="pass a valid active overlay name, --all, or --when reset:POOL --at ISO --source '<host reading id>'",
            )
        if not args.words or not args.words.strip():
            raise PodError("overlay_words_required",
                           "Only the person changes preferences: --words is required when ending an overlay.",
                           fix="pass --words '<the person's own words>'")
        try:
            words = routefile.clean_overlay_text(args.words, "words", required=True)
            reason = routefile.clean_overlay_text(args.reason, "reason")
            source = routefile.clean_overlay_text(args.source, "source")
            actor = _default_actor()
        except ValueError as exc:
            raise PodError("overlay_invalid", str(exc),
                           fix="supply single-line printable text within 2000 characters without mixing single and double quotes") from exc
        overlays.evaluate()
        result, ended = edit.end_overlay(
            name=args.name,
            end_all=bool(args.all),
            by=actor,
            at=_now_utc(),
            words=words,
            reason=reason,
            source=source,
        )
    active = [routefile.overlay_as_dict(ov) for ov in routefile.all_active_overlays(result)]
    temporary = routefile.temporary_view(result)
    ended_dicts = [routefile.overlay_as_dict(ov, include_ended=True) for ov in ended]
    if args.json:
        _emit({"ended": ended_dicts, "overlays": active, "temporary": temporary})
    elif not ended:
        if args.when is not None:
            print(f"No active overlays matching {args.when}.")
        else:
            print("No active overlays to end.")
    else:
        names = ", ".join(ov.name for ov in ended)
        remaining = routefile.all_active_overlays(result)
        ended_scopes = {ov.scope for ov in ended}
        check_scope = next(iter(ended_scopes)) if len(ended_scopes) == 1 else "host"
        ended_profiles = list(dict.fromkeys(
            pname for ov in ended if ov.kind == "profile" and isinstance(ov.change, dict) for pname in ov.change
        ))
        ended_agents = list(dict.fromkeys(
            agent for ov in ended if ov.kind == "review-family" and isinstance(ov.change, tuple) for agent in ov.change
        ))
        if not remaining:
            if ended_profiles and ended_agents:
                print(f"Ended overlay{'s' if len(ended) != 1 else ''}: {names}. "
                      f"Base routes apply; same-family review refusal restored for {', '.join(ended_agents)}.")
            elif ended_agents:
                print(f"Ended overlay{'s' if len(ended) != 1 else ''}: {names}. "
                      f"Same-family review refusal restored for {', '.join(ended_agents)}.")
            else:
                print(f"Ended overlay{'s' if len(ended) != 1 else ''}: {names}. Base routes apply.")
        else:
            rem_names = ", ".join(ov.name for ov in remaining)
            noun = "overlay" if len(remaining) == 1 else "overlays"
            parts: list[str] = []
            if ended_profiles:
                per_profile = [
                    (pname, (cov[-1].name if (cov := routefile.covering_overlays(result, pname, scope=check_scope)) else None))
                    for pname in ended_profiles
                ]
                covering_names = [ov_name for _p, ov_name in per_profile if ov_name is not None]
                if not covering_names:
                    parts.append(f"Base routes apply for {', '.join(ended_profiles)} "
                                 f"(remaining active {noun}: {rem_names}).")
                elif len(covering_names) == len(per_profile) and len(set(covering_names)) == 1:
                    parts.append(f"Overlay {covering_names[0]} now applies.")
                else:
                    details = ", ".join(
                        f"{pname} ({f'overlay {ov_name}' if ov_name else 'base'})"
                        for pname, ov_name in per_profile
                    )
                    parts.append(f"Active now: {details}.")
            if ended_agents:
                rem_rf = routefile.review_family_overlays(result, scope=check_scope)
                per_agent = [(agent, rem_rf[agent].name if agent in rem_rf else None) for agent in ended_agents]
                agent_covers = [ov_name for _a, ov_name in per_agent if ov_name is not None]
                if not agent_covers:
                    suffix = "" if ended_profiles else f" (remaining active {noun}: {rem_names})"
                    parts.append(f"Same-family review refusal restored for {', '.join(ended_agents)}{suffix}.")
                elif len(agent_covers) == len(per_agent) and len(set(agent_covers)) == 1:
                    parts.append(f"Overlay {agent_covers[0]} still allows same-family reviews for {', '.join(ended_agents)}.")
                else:
                    details = ", ".join(
                        f"{agent} ({f'overlay {ov_name}' if ov_name else 'refused'})"
                        for agent, ov_name in per_agent
                    )
                    parts.append(f"Same-family review status: {details}.")
            print(f"Ended overlay{'s' if len(ended) != 1 else ''}: {names}. {' '.join(parts)}")
    return 0


def _overlay_list(args) -> int:
    list_notes: list[str] = []
    preferences = routefile.load(notes=list_notes)
    if preferences.status == "invalid":
        raise PodError("preferences_invalid", f"The preference file cannot be read: {preferences.problem}.",
                       fix="correct it with `pod config edit`; Pod never repairs or replaces it")
    active = [routefile.overlay_as_dict(ov) for ov in routefile.all_active_overlays(preferences)]
    temporary = routefile.temporary_view(preferences)
    if args.json:
        _emit({"overlays": active, "temporary": temporary, **({"notes": list_notes} if list_notes else {})})
        return 0
    if not temporary:
        print("No active overlays or temporary settings.")
        for note in list_notes:
            print(f"Note: {note}")
        return 0
    overlay_items = [item for item in temporary if item["kind"] == "overlay"]
    other_items = [item for item in temporary if item["kind"] != "overlay"]
    if overlay_items:
        print("Active overlays:")
        for item in overlay_items:
            print(f"  {item['what']} [scope: {item['scope']}]")
            print(f"    why: {item['why'] or '-'} | who: {item['who'] or '-'} | "
                  f"since: {item['since'] or '-'} | until: {item['until']}")
    if other_items:
        print("Other temporary settings:")
        for item in other_items:
            ttl = f" (ttl {item['ttl']}s)" if item.get("ttl") is not None else ""
            print(f"  {item['what']} [scope: {item['scope']}]")
            print(f"    why: {item['why'] or '-'} | who: {item['who'] or '-'} | "
                  f"since: {item['since'] or '-'} | until: {item['until']}{ttl}")
    for note in list_notes:
        print(f"Note: {note}")
    return 0


def _overlay_main(argv: list[str]) -> int:
    args = _overlay_parser().parse_args(argv)
    try:
        if args.overlay_action == "set":
            return _overlay_set(args)
        if args.overlay_action == "end":
            return _overlay_end(args)
        return _overlay_list(args)
    except PodError as exc:
        if args.json:
            _emit({"error": exc.as_dict()})
        else:
            print(f"pod models overlay: {exc}" + (f"\n  To proceed: {exc.fix}" if exc.fix else ""), file=sys.stderr)
        return 2


def main(argv: list[str]) -> int:
    overlays.reset_command_warnings()
    if argv[:1] == ["overlay"]:
        return _overlay_main(argv[1:])
    if argv[:2] == ["--json", "overlay"]:
        return _overlay_main([*argv[2:], "--json"])
    args = _parser().parse_args(argv)
    try:
        if args.action and (args.max_workers is not None or args.max_workers_role):
            raise PodError("worker_cap_invalid", "Worker cap edits cannot be combined with status or refresh.",
                           fix="run the cap edit without status or refresh")
        if (args.hold_role or args.release_role) and (args.action or args.plain or args.all):
            used = [item for item, given in ((args.action, args.action), ("--plain", args.plain), ("--all", args.all)) if given]
            raise PodError("role_hold_invalid", f"A role hold change is made on its own, not with {', '.join(used)}.",
                           fix="run --hold-role or --release-role with only --owner, an optional --reason and --json")
        if args.owner is not None and args.action:
            raise PodError("pool_hold_invalid", "A hold edit cannot be combined with status or refresh.",
                           fix="run the hold edit without the view action")
        if args.action == "refresh":
            return _refresh(args)
        if args.action == "status":
            return _status(args)
        if args.action == "overlay":
            return _overlay_main([])
        has_edit = bool(args.enable or args.disable or args.preferred is not None or args.pin is not None
                        or args.pause or args.drain or args.unpause
                        or args.hold_role or args.release_role or args.owner is not None
                        or args.reason is not None or args.ttl is not None
                        or args.profile or args.delete_profile or args.default_profile
                        or args.clear_default or args.review_agents is not None
                        or args.max_workers is not None or args.max_workers_role)
        notes: list[str] = []
        if has_edit:
            notes = _edit(args)
            if not args.json:
                return 0
        if not (args.json or args.plain) and sys.stdin.isatty() and sys.stdout.isatty():
            from . import tui
            return tui.run()
        model = view.build()
        rows = view.select(model, provider="all" if args.all else "routed")
        if args.json:
            routing = routefile.routing_policy(model.preferences)
            eff_profiles = routefile.effective_profiles(model.preferences)
            all_notes = [*notes, *model.notes]
            _emit({"header": model.header(), "rows": [view.as_json(row) for row in rows],
                   "routing": routing,
                   "default_profiles": routing["default_profiles"],
                   "review_agents": routing["review_agents"],
                   "paused_agents": list(model.preferences.paused_agents),
                   "paused_meta": {k: routefile.hold_as_dict(v) for k, v in model.preferences.paused_meta.items()},
                   "soft_drained_agents": list(model.preferences.soft_drained_agents),
                   "soft_drained_meta": {k: routefile.hold_as_dict(v) for k, v in model.preferences.soft_drained_meta.items()},
                   "profiles": {name: routefile.format_profile(prof) for name, prof in eff_profiles.items()},
                   "base_profiles": {name: routefile.format_profile(prof) for name, prof in model.preferences.profiles.items()},
                   "overlays": [routefile.overlay_as_dict(ov) for ov in routefile.all_active_overlays(model.preferences)],
                   "temporary": routefile.temporary_view(model.preferences),
                   **({"notes": all_notes} if all_notes else {})})
        else:
            sys.stdout.write(table.plain(model, view.visible(rows), shutil.get_terminal_size((120, 24)).columns))
        return 0
    except PodError as exc:
        if args.json:
            _emit({"error": exc.as_dict()})
        else:
            print(f"pod models: {exc}" + (f"\n  To proceed: {exc.fix}" if exc.fix else ""), file=sys.stderr)
        return 2
