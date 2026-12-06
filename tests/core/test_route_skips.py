from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import re
from unittest import mock

from pod import cli, commands, log, routefile
from tests.core.support import CoreCase


PROFILE_CONFIG = """\
schema: pod/v2
routes:
  codex/gpt-6.1-terra/high: enabled
  antigravity/gemini-4-neon/high: enabled
  antigravity/gemini-4-neon/medium: enabled
  claude/opus/high: enabled
  claude/sonnet/high: enabled
preferred: null
pinned: null
review_agents: [codex, antigravity]
profiles:
  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.1-terra/high claude/opus/high
  scout: investigate antigravity/gemini-4-neon/medium codex/gpt-6.1-terra/high claude/opus/high
  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high on-refusal claude/sonnet/high antigravity/gemini-4-neon/high
default_profiles:
  implement: build-fast
  investigate: scout
  review: review-fast
"""


class RouteSkipsTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.write_routes(PROFILE_CONFIG)
        self.opened()

    def write_profile_config(self, *, paused: str = "", drained: str = "", pinned: str = "null") -> None:
        text = PROFILE_CONFIG.replace("pinned: null\n", f"pinned: {pinned}\n")
        if paused:
            text += f"paused_agents:\n{paused}"
        if drained:
            text += f"soft_drained_agents:\n{drained}"
        self.write_routes(text)

    def stop_worker(self, task: str) -> None:
        orca_state = self.orca()
        orca_state["tasks"][task]["status"] = "blocked"
        row = next(item for item in orca_state["workers"].values() if item["taskId"] == task)
        row.update(workerState="stopped", dispatchStatus="failed", terminalState="retained")
        self.orca_file.write_text(json.dumps(orca_state))

    def record_by_id(self, ident: str, *, typed_status: dict | None = None) -> dict:
        doc = typed_status or commands.status(self.repo, None, remote=False, typed=True)
        return next(item for item in doc["assignment_records"] if item["assignment"] == ident)

    def test_pod1_paused_and_soft_drained_skips_for_implement_investigate_and_review(self):
        # Implement: first route paused (quota hold), second soft-drained -> third selected; both skips recorded.
        self.write_profile_config(
            paused="  agy-gemini: owner=quota-monitor quota exhausted\n",
            drained="  codex: soft drain window\n",
        )
        impl = commands.dispatch(self.repo, None, role="implement", title="impl skip", spec="Implement.", paths_=["src/"])
        self.assertEqual(impl["route"], "claude/opus/high")
        commit = self.commit({"src/app.py": "print('ok')\n"})
        self.finish(impl["task"], {"outcome": "succeeded", "commit": commit, "summary": "done"})
        commands.accept(self.repo, None, impl["assignment"], integrated=commit)

        # Investigate: first route soft-drained -> second selected.
        self.write_profile_config(drained="  agy-gemini: draining pool\n")
        inv = commands.dispatch(self.repo, None, role="investigate", title="inv skip", spec="Look.")
        self.assertEqual(inv["route"], "codex/gpt-6.1-terra/high")
        self.finish(inv["task"], {"outcome": "succeeded", "summary": "checked"})
        commands.accept(self.repo, None, inv["assignment"])

        # Review: first route paused (quota hold) -> second selected.
        self.write_profile_config(paused="  codex: owner=quota-monitor quota hit\n")
        rev = commands.dispatch(self.repo, None, role="review", title="rev skip", spec="Review.")
        self.assertEqual(rev["route"], "antigravity/gemini-4-neon/high")
        self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": [], "summary": "clean"})
        commands.accept(self.repo, None, rev["assignment"])

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        impl_rec = self.record_by_id(impl["assignment"], typed_status=status_doc)
        inv_rec = self.record_by_id(inv["assignment"], typed_status=status_doc)
        rev_rec = self.record_by_id(rev["assignment"], typed_status=status_doc)

        self.assertEqual(
            [(s["route"], s["code"]) for s in impl_rec["route_skips"]],
            [
                ("antigravity/gemini-4-neon/medium", "paused_agent"),
                ("codex/gpt-6.1-terra/high", "soft_drained_agent"),
            ],
        )
        self.assertEqual(impl_rec["route_skips"][0]["detail"], "route held: paused")
        self.assertEqual(impl_rec["route_skips"][1]["detail"], "route held: soft-drained")
        self.assertNotIn("quota exhausted", impl_rec["route_skips"][0]["detail"])
        self.assertNotIn("soft drain window", impl_rec["route_skips"][1]["detail"])

        self.assertEqual(
            [(s["route"], s["code"]) for s in inv_rec["route_skips"]],
            [("antigravity/gemini-4-neon/medium", "soft_drained_agent")],
        )
        self.assertEqual(
            [(s["route"], s["code"]) for s in rev_rec["route_skips"]],
            [("codex/gpt-6.1-terra/high", "paused_agent")],
        )

        # Text status appends a concise "skipped: route (code)" summary on the assignment line.
        plain = commands.status(self.repo, None, remote=False, typed=False)
        impl_line = next(line for line in plain["assignments"] if line.startswith(f"{impl['assignment']} "))
        self.assertIn(
            "skipped: antigravity/gemini-4-neon/medium (paused_agent), codex/gpt-6.1-terra/high (soft_drained_agent)",
            impl_line,
        )

    def test_pod1_author_family_and_refusal_skips_for_implement_investigate_and_review(self):
        # Implement: first attempt refused -> second dispatch skips refused agent with provider_refusal.
        impl1 = commands.dispatch(self.repo, None, role="implement", title="impl one", spec="Build.", paths_=["src/"])
        self.assertEqual(impl1["route"], "antigravity/gemini-4-neon/medium")
        self.stop_worker(impl1["task"])
        commands.accept(self.repo, None, impl1["assignment"], refused=True, why="provider refused")

        impl2 = commands.dispatch(self.repo, None, role="implement", title="impl two", spec="Build.", paths_=["src/"])
        self.assertEqual(impl2["route"], "codex/gpt-6.1-terra/high")
        commit = self.commit({"src/x.py": "x = 1\n"})
        self.finish(impl2["task"], {"outcome": "succeeded", "commit": commit, "summary": "built"})
        commands.accept(self.repo, None, impl2["assignment"], integrated=commit)

        # Investigate: first attempt refused -> second dispatch skips refused agent with provider_refusal.
        inv1 = commands.dispatch(self.repo, None, role="investigate", title="inv one", spec="Inspect.")
        self.assertEqual(inv1["route"], "antigravity/gemini-4-neon/medium")
        self.stop_worker(inv1["task"])
        commands.accept(self.repo, None, inv1["assignment"], refused=True, why="provider refused")

        inv2 = commands.dispatch(self.repo, None, role="investigate", title="inv two", spec="Inspect.")
        self.assertEqual(inv2["route"], "codex/gpt-6.1-terra/high")
        self.finish(inv2["task"], {"outcome": "succeeded", "summary": "read"})
        commands.accept(self.repo, None, inv2["assignment"])

        # Review: author is OpenAI (codex/gpt-6.1-terra/high) -> first route codex skipped with author_family.
        rev1 = commands.dispatch(self.repo, None, role="review", title="rev cross", spec="Review.")
        self.assertEqual(rev1["route"], "antigravity/gemini-4-neon/high")
        self.assertEqual(rev1["review_independence"], "cross_provider_fallback")
        # Settle rev1 as refused -> next review hops to on-refusal chain (claude/sonnet/high), then refuse that too
        # so the third review skips claude/sonnet/high with provider_refusal and picks antigravity/gemini-4-neon/high?
        # Even simpler: pause claude so refusal hop skips claude (paused) and antigravity (provider_refusal),
        # or test refusal hop skipping refused route directly:
        self.stop_worker(rev1["task"])
        commands.accept(self.repo, None, rev1["assignment"], refused=True, why="gemini refused")

        rev2 = commands.dispatch(self.repo, None, role="review", title="rev hop1", spec="Review.")
        self.assertEqual(rev2["route"], "claude/sonnet/high")
        self.stop_worker(rev2["task"])
        commands.accept(self.repo, None, rev2["assignment"], refused=True, why="claude refused")

        # Next hop skips claude/sonnet/high (provider_refusal), antigravity/gemini-4-neon/high (provider_refusal),
        # and lands on codex/gpt-6.1-terra/high (same_family_fallback) with both refusal skips recorded.
        rev3 = commands.dispatch(self.repo, None, role="review", title="rev hop2", spec="Review.")
        self.assertEqual(rev3["route"], "codex/gpt-6.1-terra/high")
        self.assertEqual(rev3["review_independence"], "same_family_fallback")

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        impl2_skips = self.record_by_id(impl2["assignment"], typed_status=status_doc)["route_skips"]
        self.assertEqual(
            impl2_skips,
            [{
                "route": "antigravity/gemini-4-neon/medium",
                "code": "provider_refusal",
                "detail": "route skipped after a provider refusal",
            }],
        )
        inv2_skips = self.record_by_id(inv2["assignment"], typed_status=status_doc)["route_skips"]
        self.assertEqual(
            inv2_skips,
            [{
                "route": "antigravity/gemini-4-neon/medium",
                "code": "provider_refusal",
                "detail": "route skipped after a provider refusal",
            }],
        )
        rev1_rec = self.record_by_id(rev1["assignment"], typed_status=status_doc)
        self.assertEqual(
            rev1_rec["route_skips"],
            [{
                "route": "codex/gpt-6.1-terra/high",
                "code": "author_family",
                "detail": "same family as the work's authors",
            }],
        )
        self.assertEqual(rev1_rec["refusal"]["kind"], "provider_refusal")

        rev3_rec = self.record_by_id(rev3["assignment"], typed_status=status_doc)
        self.assertEqual(
            rev3_rec["route_skips"],
            [
                {
                    "route": "claude/sonnet/high",
                    "code": "provider_refusal",
                    "detail": "route skipped after a provider refusal",
                },
                {
                    "route": "antigravity/gemini-4-neon/high",
                    "code": "provider_refusal",
                    "detail": "route skipped after a provider refusal",
                },
            ],
        )
        # Existing review fields and refusal records stay intact.
        self.assertEqual(rev3_rec["review_independence"], "same_family_fallback")
        self.assertEqual(rev3_rec["effective_route"]["fallback_tag"], "same_family_fallback")
        self.assertIn("same_family_fallback", rev3_rec)
        self.assertEqual(rev3_rec["refusal_of"]["assignment"], rev2["assignment"])

    def test_pod2_first_route_pick_pin_explicit_route_and_older_record_distinction(self):
        # First-route pick from profile -> route_skips: []
        first = commands.dispatch(self.repo, None, role="investigate", title="first pick", spec="Check.")
        self.assertEqual(first["route"], "antigravity/gemini-4-neon/medium")
        self.finish(first["task"], {"outcome": "succeeded", "summary": "ok"})
        commands.accept(self.repo, None, first["assignment"])

        # Explicit --route -> route_skips: []
        explicit = commands.dispatch(self.repo, None, role="investigate", title="explicit", spec="Check.",
                                     route="claude/opus/high")
        self.finish(explicit["task"], {"outcome": "succeeded", "summary": "ok"})
        commands.accept(self.repo, None, explicit["assignment"])

        # Manual Pin -> route_skips: []
        self.write_profile_config(pinned="codex/gpt-6.1-terra/high")
        pinned = commands.dispatch(self.repo, None, role="investigate", title="pinned", spec="Check.")
        self.assertEqual(pinned["route"], "codex/gpt-6.1-terra/high")

        # Older assignment entry written without route_skips key -> key stays absent in status (never synthesised).
        target = log.path("acme--widgets", "widget")
        with log.writer(target) as writer:
            writer.append({
                "kind": "assignment",
                "id": "a99",
                "role": "implement",
                "title": "older assignment",
                "route": "codex/gpt-6.1-terra/high",
                "task": "task_old",
                "dispatch": "disp_old",
                "effective_seen": True,
            })

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        for ident in (first["assignment"], explicit["assignment"], pinned["assignment"]):
            rec = self.record_by_id(ident, typed_status=status_doc)
            self.assertIn("route_skips", rec)
            self.assertEqual(rec["route_skips"], [])
            # Ledger entry itself stores route_skips: []
            raw = next(e for e in self.entries("widget") if e.get("kind") == "assignment" and e.get("id") == ident and "route_skips" in e)
            self.assertEqual(raw["route_skips"], [])

        older_rec = self.record_by_id("a99", typed_status=status_doc)
        self.assertNotIn("route_skips", older_rec)

        # Plain status lines with empty route_skips have no "; skipped:" suffix.
        plain = commands.status(self.repo, None, remote=False, typed=False)
        for line in plain["assignments"]:
            self.assertNotIn("skipped:", line)

    def test_pod3_status_surface_keys_events_and_review_fields_unchanged(self):
        # Author with OpenAI, pause Google -> same-family fallback review with skips and review fields.
        self.write_profile_config(paused="  agy-gemini: owner=quota-monitor quota exhausted\n")
        impl = commands.dispatch(self.repo, None, role="implement", title="build", spec="Build.", paths_=["src/"])
        self.assertEqual(impl["route"], "codex/gpt-6.1-terra/high")
        commit = self.commit({"src/m.py": "m = 1\n"})
        self.finish(impl["task"], {"outcome": "succeeded", "commit": commit, "summary": "done"})
        commands.accept(self.repo, None, impl["assignment"], integrated=commit)

        rev = commands.dispatch(self.repo, None, role="review", title="review", spec="Review.")
        self.assertEqual(rev["route"], "codex/gpt-6.1-terra/high")
        self.assertEqual(rev["review_independence"], "same_family_fallback")

        status_json = commands.status(self.repo, None, remote=False, typed=True)
        self.assertNotIn("route_skips", status_json)
        self.assertEqual(
            set(status_json.keys()),
            {
                "objective", "state", "source", "target", "branch", "run", "pr",
                "criteria", "review_rounds", "assignments", "candidate", "gate",
                "assignment_records", "events", "coordinator_refusals", "waits",
            },
        )

        listing_json = commands.listing(typed=True)
        self.assertEqual(listing_json["schema"], "pod-objectives/v1")
        row = listing_json["objectives"][0]
        self.assertNotIn("route_skips", row)
        self.assertEqual(
            set(row.keys()),
            {
                "objective", "repository", "worktree", "branch", "run", "pr", "target", "opened",
                "unaccepted", "assignment_records", "events",
            },
        )
        self.assertEqual(len(row["unaccepted"]), 1)
        self.assertEqual(set(row["unaccepted"][0].keys()), {"assignment", "task", "dispatch", "browser_scope"})

        # Event kinds unchanged.
        for rec in row["assignment_records"]:
            self.assertLessEqual({ev["kind"] for ev in rec["events"]}, {"dispatched", "accepted", "review_verdict"})

        # Review fields preserved alongside route_skips inside assignment_records[].
        rev_rec = next(item for item in row["assignment_records"] if item["assignment"] == rev["assignment"])
        self.assertEqual(rev_rec["review_independence"], "same_family_fallback")
        self.assertTrue(rev_rec["effective_route"]["fallback_reason"])
        self.assertEqual(rev_rec["same_family_fallback"]["unusable_routes"][0]["reason"], "quota")
        self.assertEqual(
            [(s["route"], s["code"]) for s in rev_rec["route_skips"]],
            [("antigravity/gemini-4-neon/high", "paused_agent")],
        )

    def test_retry_and_follow_up_record_their_own_resolution(self):
        # 1. Lost reply + --retry preserves the assignment's recorded route_skips.
        self.write_profile_config(paused="  agy-gemini: owner=quota-monitor quota hit\n")
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", commands.dispatch, self.repo, None,
                     role="investigate", title="lost start", spec="Check.")
        self.set_orca(lose_reply=False)
        retried = commands.dispatch(self.repo, None, retry="a1")
        self.assertEqual(retried["assignment"], "a1")
        a1_rec = self.record_by_id("a1")
        self.assertEqual(
            [(s["route"], s["code"]) for s in a1_rec["route_skips"]],
            [("antigravity/gemini-4-neon/medium", "paused_agent")],
        )

        # 2. Follow-up on a1 creates no Resolution, so it stores no route_skips key (follows is retained).
        self.finish(retried["task"], {"outcome": "succeeded", "summary": "part one"})
        follow = commands.dispatch(self.repo, None, follow_up="a1", title="follow step", spec="Check more.")
        self.assertEqual(follow["follows"], "a1")
        a2_rec = self.record_by_id(follow["assignment"])
        self.assertEqual(a2_rec["follows"], "a1")
        self.assertNotIn("route_skips", a2_rec)
        raw_follow = next(e for e in self.entries("widget")
                          if e.get("kind") == "assignment" and e.get("id") == follow["assignment"])
        self.assertEqual(raw_follow["follows"], "a1")
        self.assertNotIn("route_skips", raw_follow)

        # 3. Retrying work as a fresh dispatch after holds change records the new resolution's skips.
        self.write_profile_config()  # clear pause
        fresh = commands.dispatch(self.repo, None, role="investigate", title="fresh retry", spec="Check again.")
        self.assertEqual(fresh["route"], "antigravity/gemini-4-neon/medium")
        a3_rec = self.record_by_id(fresh["assignment"])
        self.assertEqual(a3_rec["route_skips"], [])

    def test_safe_detail_by_construction_excludes_hold_reason_free_text_and_unknown_codes_bounded(self):
        for removed in ("_ABS_PATH", "_hold_skip_detail", "_safe_until", "_safe_agent", "_safe_family"):
            self.assertFalse(hasattr(commands, removed))
        synth_env = "POD_SYNTH_ENV=demo_val_99"
        file_uri = "file:///opt/sample/note.txt"
        win_path = r"C:\Users\sample\secret.txt"
        bracket_path = "/[sample]"
        reason = f"{synth_env} {file_uri} {win_path} {bracket_path}"
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["models", "--pause", "agy-gemini", "--reason", reason, "--ttl", "30m"])
        self.assertEqual(rc, 0, err.getvalue())

        dispatched = commands.dispatch(self.repo, None, role="investigate", title="safe detail", spec="Inspect.")
        self.assertEqual(dispatched["route"], "codex/gpt-6.1-terra/high")
        rec = self.record_by_id(dispatched["assignment"])
        self.assertEqual(len(rec["route_skips"]), 1)
        detail = rec["route_skips"][0]["detail"]
        self.assertLessEqual(len(detail), 200)
        self.assertEqual(detail, "route held: paused")
        for forbidden in (synth_env, "demo_val_99", file_uri, win_path, bracket_path, "agy-gemini", "until"):
            self.assertNotIn(forbidden, detail)

        # Trace extraction keeps skipped and blocked steps before selected, never copies TraceStep.reason
        # or exception text, and bounds unknown codes to a fixed generic text <=200 chars.
        long_unknown_code = "custom_" + ("x" * 240)
        steps = [
            routefile.TraceStep("antigravity/gemini-4-neon/medium", "skipped", "paused_agent",
                                f"Skipped: {reason}"),
            routefile.TraceStep("codex/gpt-6.1-terra/high", "blocked", "author_family",
                                f"Blocked: {win_path} secret overlay reason"),
            routefile.TraceStep("claude/opus/high", "skipped", "effort_not_supported",
                                f"Exception text: {file_uri} /[sample]"),
            routefile.TraceStep("antigravity/gemini-4-neon/medium", "blocked", "pinned_agent_excluded",
                                f"Blocked Pin: {reason}"),
            routefile.TraceStep("claude/sonnet/high", "skipped", "custom_code",
                                f"Free text {synth_env}"),
            routefile.TraceStep("claude/sonnet/high", "skipped", long_unknown_code,
                                f"Free text {bracket_path}"),
            routefile.TraceStep("claude/opus/high", "selected", "selected", "Selected."),
            routefile.TraceStep("codex/gpt-6.1-terra/high", "skipped", "excluded_agent",
                                "After selected must be ignored."),
        ]
        extracted = commands._route_skips(steps)
        self.assertEqual(len(extracted), 6)
        self.assertEqual(
            extracted[:5],
            [
                {"route": "antigravity/gemini-4-neon/medium", "code": "paused_agent",
                 "detail": "route held: paused"},
                {"route": "codex/gpt-6.1-terra/high", "code": "author_family",
                 "detail": "same family as the work's authors"},
                {"route": "claude/opus/high", "code": "effort_not_supported",
                 "detail": "effort not supported"},
                {"route": "antigravity/gemini-4-neon/medium", "code": "pinned_agent_excluded",
                 "detail": "pinned route unavailable"},
                {"route": "claude/sonnet/high", "code": "custom_code",
                 "detail": "skipped (custom_code)"},
            ],
        )
        self.assertTrue(extracted[5]["detail"].startswith("skipped (custom_"))
        self.assertLessEqual(len(extracted[5]["detail"]), 200)
        for item in extracted:
            for forbidden in (synth_env, file_uri, win_path, bracket_path, "secret overlay reason"):
                self.assertNotIn(forbidden, item["detail"])

    def test_typed_status_assignments_strings_unchanged_with_and_without_skips(self):
        # Dispatch with skips, accept it.
        self.write_profile_config(paused="  agy-gemini: quota hit\n")
        with_skips = commands.dispatch(self.repo, None, role="investigate", title="same title", spec="Look.")
        self.finish(with_skips["task"], {"outcome": "succeeded", "summary": "done"})
        commands.accept(self.repo, None, with_skips["assignment"])

        # Clear pause and dispatch without skips, accept it with the exact same role/title/outcome.
        self.write_profile_config()
        without_skips = commands.dispatch(self.repo, None, role="investigate", title="same title", spec="Look.")
        self.finish(without_skips["task"], {"outcome": "succeeded", "summary": "done"})
        commands.accept(self.repo, None, without_skips["assignment"])

        typed = commands.status(self.repo, None, remote=False, typed=True)
        typed_with = next(line for line in typed["assignments"] if line.startswith(f"{with_skips['assignment']} "))
        typed_without = next(line for line in typed["assignments"] if line.startswith(f"{without_skips['assignment']} "))
        # Typed status assignments[] keeps the exact d6ff3dd0 format whether skips exist or not.
        self.assertEqual(typed_with.split(" ", 1)[1], typed_without.split(" ", 1)[1])
        self.assertEqual(typed_with, f"{with_skips['assignment']} investigate accepted (read, succeeded): same title")
        self.assertNotIn("skipped:", typed_with)
        self.assertNotIn("skipped:", typed_without)
        # Typed record still carries the full skips list.
        self.assertEqual(
            [(s["route"], s["code"]) for s in self.record_by_id(with_skips["assignment"], typed_status=typed)["route_skips"]],
            [("antigravity/gemini-4-neon/medium", "paused_agent")],
        )
        self.assertEqual(self.record_by_id(without_skips["assignment"], typed_status=typed)["route_skips"], [])

        # Text status renders "; skipped: ..." only for the assignment that skipped routes.
        plain = commands.status(self.repo, None, remote=False, typed=False)
        plain_with = next(line for line in plain["assignments"] if line.startswith(f"{with_skips['assignment']} "))
        plain_without = next(line for line in plain["assignments"] if line.startswith(f"{without_skips['assignment']} "))
        self.assertIn("; skipped: antigravity/gemini-4-neon/medium (paused_agent)", plain_with)
        self.assertEqual(plain_without, typed_without)

        # pod status --all --json (listing) keeps its schema unchanged and does not gain an assignments list.
        listing_json = commands.listing(typed=True)
        self.assertNotIn("assignments", listing_json["objectives"][0])

    def test_text_status_skip_suffix_bounded_with_25_skipped_candidates(self):
        disabled_routes = [f"codex/model-{i:02d}/high" for i in range(1, 26)]
        selected_route = "claude/opus/high"
        route_lines = "".join(f"  {r}: disabled\n" for r in disabled_routes)
        route_lines += f"  {selected_route}: enabled\n"
        profile_routes = " ".join([*disabled_routes, selected_route])
        self.write_routes(
            "schema: pod/v2\n"
            f"routes:\n{route_lines}"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            f"  scout: investigate {profile_routes}\n"
            "default_profiles:\n"
            "  investigate: scout\n"
        )
        dispatched = commands.dispatch(self.repo, None, role="investigate", title="many skips", spec="Inspect.")
        self.assertEqual(dispatched["route"], selected_route)

        # Typed record preserves all 25 skips; typed assignments[] string stays suffix-free.
        typed = commands.status(self.repo, None, remote=False, typed=True)
        rec = self.record_by_id(dispatched["assignment"], typed_status=typed)
        self.assertEqual(len(rec["route_skips"]), 25)
        self.assertEqual([s["route"] for s in rec["route_skips"]], disabled_routes)
        self.assertTrue(all(s["code"] == "route_not_enabled" for s in rec["route_skips"]))
        self.assertNotIn("skipped:", typed["assignments"][0])

        # Text status caps the suffix to <=160 chars, at most 3 routes, and "+N more".
        plain = commands.status(self.repo, None, remote=False, typed=False)
        line = plain["assignments"][0]
        self.assertIn("; skipped: ", line)
        suffix = line[line.index("; skipped: "):]
        self.assertLessEqual(len(suffix), 160)
        match = re.search(r", \+(\d+) more$", suffix)
        self.assertIsNotNone(match, suffix)
        more_count = int(match.group(1))
        shown_body = suffix[len("; skipped: "):match.start()]
        shown_items = [part.strip() for part in shown_body.split(",") if part.strip()]
        self.assertGreaterEqual(len(shown_items), 1)
        self.assertLessEqual(len(shown_items), 3)
        self.assertEqual(len(shown_items) + more_count, 25)
        for hidden_route in disabled_routes[len(shown_items):]:
            self.assertNotIn(hidden_route, suffix)

        # Direct bounds checks: 4 short skips cap at 3 + "+1 more"; an oversized single route stays <=160 chars.
        short_skips = [{"route": f"r{i}/m/high", "code": "paused_agent", "detail": "agent paused"} for i in range(1, 5)]
        self.assertEqual(
            commands._format_route_skips(short_skips),
            "; skipped: r1/m/high (paused_agent), r2/m/high (paused_agent), r3/m/high (paused_agent), +1 more",
        )
        oversized = [{"route": f"agent/{'m' * 170}/high", "code": "route_not_enabled", "detail": "route not enabled"}]
        oversized_suffix = commands._format_route_skips(oversized)
        self.assertLessEqual(len(oversized_suffix), 160)
        self.assertTrue(oversized_suffix.startswith("; skipped: "))

    def test_pool_exclude_on_antigravity_gemini_then_claude_records_fixed_route_detail(self):
        self.write_routes(
            "schema: pod/v2\n"
            "routes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/claude-sonnet-5-5/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  scout-agy: investigate antigravity/gemini-4-neon/medium antigravity/claude-sonnet-5-5/high\n"
            "default_profiles:\n"
            "  investigate: scout-agy\n"
        )
        dispatched = commands.dispatch(
            self.repo, None, profile="scout-agy", title="pool exclude", spec="Inspect.",
            exclude_agents=["agy-gemini"],
        )
        self.assertEqual(dispatched["route"], "antigravity/claude-sonnet-5-5/high")
        rec = self.record_by_id(dispatched["assignment"])
        self.assertEqual(
            rec["route_skips"],
            [{
                "route": "antigravity/gemini-4-neon/medium",
                "code": "excluded_agent",
                "detail": "route excluded for this dispatch",
            }],
        )
        self.assertNotIn("agent antigravity", rec["route_skips"][0]["detail"])

    def test_review_profile_antigravity_claude_then_gemini_on_allowed_agent_records_fixed_route_detail(self):
        self.write_routes(
            "schema: pod/v2\n"
            "routes:\n"
            "  antigravity/claude-sonnet-5-5/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  claude/sonnet/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  review-agy: review antigravity/claude-sonnet-5-5/high antigravity/gemini-4-neon/high\n"
            "  review-disallowed: review claude/sonnet/high codex/gpt-6.1-terra/high\n"
            "default_profiles:\n"
            "  review: review-agy\n"
        )
        self.commit({"src/app.py": "print('ok')\n"})
        dispatched = commands.dispatch(
            self.repo, None, profile="review-agy", title="agy review", spec="Review.",
        )
        self.assertEqual(dispatched["route"], "antigravity/gemini-4-neon/high")
        rec = self.record_by_id(dispatched["assignment"])
        self.assertEqual(
            rec["route_skips"],
            [{
                "route": "antigravity/claude-sonnet-5-5/high",
                "code": "claude_last_deferred",
                "detail": "Anthropic review route held for last fallback",
            }],
        )
        self.assertNotIn("agent antigravity", rec["route_skips"][0]["detail"])

        disallowed = commands.dispatch(
            self.repo, None, profile="review-disallowed", title="disallowed review", spec="Review.",
        )
        self.assertEqual(disallowed["route"], "codex/gpt-6.1-terra/high")
        disallowed_rec = self.record_by_id(disallowed["assignment"])
        self.assertEqual(
            disallowed_rec["route_skips"],
            [{
                "route": "claude/sonnet/high",
                "code": "reviewer_agent_not_allowed",
                "detail": "route not allowed as a reviewer",
            }],
        )

    def test_claude_last_deferred_code_and_detail_through_status(self):
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "profiles:\n"
            "  review-agy-then-codex: review antigravity/claude-opus-5-5/high codex/gpt-6.2-sol/high\n"
        )
        self.write_routes(cfg)
        self.commit({"src/app.py": "print('ok')\n"})

        # Allowed AGY Claude first, usable Codex second -> Codex chosen, claude_last_deferred in status.
        r1 = commands.dispatch(self.repo, None, profile="review-agy-then-codex", title="defer agy", spec="Review.")
        self.assertEqual(r1["route"], "codex/gpt-6.2-sol/high")
        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        self.assertEqual(
            self.record_by_id(r1["assignment"], typed_status=status_doc)["route_skips"],
            [{
                "route": "antigravity/claude-opus-5-5/high",
                "code": "claude_last_deferred",
                "detail": "Anthropic review route held for last fallback",
            }],
        )

    def test_claude_last_fallback_order_route_skips_in_status(self):
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "  claude/claude-opus-5-5/high: disabled\n"
            "  claude/claude-sonnet-5-5/high: disabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "profiles:\n"
            "  build-codex: implement codex/gpt-6.2-sol/high\n"
            "  review-claude-only: review antigravity/claude-opus-5-5/high claude/claude-opus-5-5/high\n"
            "  review-codex-then-claude: review codex/gpt-6.2-sol/high antigravity/claude-opus-5-5/high claude/claude-opus-5-5/high\n"
            "  review-mixed-order: review claude/claude-sonnet-5-5/high codex/gpt-6.2-sol/high "
            "antigravity/claude-opus-5-5/high claude/claude-opus-5-5/high\n"
            "  review-same-family-tail: review antigravity/claude-opus-5-5/high codex/gpt-6.1-terra/high "
            "antigravity/gemini-4-neon/high claude/claude-opus-5-5/high\n"
        )
        self.write_routes(cfg)
        self.commit({"src/app.py": "print('ok')\n"})

        # 1. Enabled AGY Claude first, disabled native Claude second (no non-Anthropic) -> AGY Claude chosen, route_skips: [].
        r2 = commands.dispatch(self.repo, None, profile="review-claude-only", title="claude only", spec="Review.")
        self.assertEqual((r2["route"], r2["review_independence"]),
                         ("antigravity/claude-opus-5-5/high", "claude_last_fallback"))
        self.finish(r2["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, r2["assignment"])

        # 2. Paused Codex first, enabled AGY Claude second, disabled native Claude third -> AGY Claude chosen,
        #    route_skips has only paused Codex (later disabled native Claude dropped).
        self.write_routes(cfg + "paused_agents: [codex]\n")
        r3 = commands.dispatch(self.repo, None, profile="review-codex-then-claude", title="paused codex", spec="Review.")
        self.assertEqual((r3["route"], r3["review_independence"]),
                         ("antigravity/claude-opus-5-5/high", "claude_last_fallback"))
        self.finish(r3["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, r3["assignment"])

        # 3. Disabled native Claude before paused Codex before enabled AGY Claude before disabled native Claude 2 ->
        #    effective fallback order: non-Anthropic skip first, then earlier Anthropic skip; later Anthropic dropped.
        r4 = commands.dispatch(self.repo, None, profile="review-mixed-order", title="mixed order", spec="Review.")
        self.assertEqual((r4["route"], r4["review_independence"]),
                         ("antigravity/claude-opus-5-5/high", "claude_last_fallback"))
        self.finish(r4["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, r4["assignment"])

        # 4. Same-family non-Anthropic fallback with earlier deferred AGY Claude and later disabled Anthropic candidate ->
        #    keeps earlier claude_last_deferred and paused Gemini, drops selected Codex and later Anthropic candidate.
        self.write_routes(cfg)
        impl = commands.dispatch(self.repo, None, profile="build-codex", title="author openai", spec="Build.", paths_=["src/"])
        commit = self.commit({"src/app.py": "print('v2')\n"})
        self.finish(impl["task"], {"outcome": "succeeded", "commit": commit, "summary": "done"})
        commands.accept(self.repo, None, impl["assignment"], integrated=commit)
        self.write_routes(cfg + "paused_agents: [agy-gemini]\n")
        r5 = commands.dispatch(self.repo, None, profile="review-same-family-tail", title="same family", spec="Review.")
        self.assertEqual((r5["route"], r5["review_independence"]),
                         ("codex/gpt-6.1-terra/high", "same_family_fallback"))

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        self.assertEqual(
            self.record_by_id(r2["assignment"], typed_status=status_doc)["route_skips"],
            [],
        )
        self.assertEqual(
            self.record_by_id(r3["assignment"], typed_status=status_doc)["route_skips"],
            [{
                "route": "codex/gpt-6.2-sol/high",
                "code": "paused_agent",
                "detail": "route held: paused",
            }],
        )
        self.assertEqual(
            self.record_by_id(r4["assignment"], typed_status=status_doc)["route_skips"],
            [
                {
                    "route": "codex/gpt-6.2-sol/high",
                    "code": "paused_agent",
                    "detail": "route held: paused",
                },
                {
                    "route": "claude/claude-sonnet-5-5/high",
                    "code": "route_not_enabled",
                    "detail": "route not enabled",
                },
            ],
        )
        self.assertEqual(
            self.record_by_id(r5["assignment"], typed_status=status_doc)["route_skips"],
            [
                {
                    "route": "antigravity/claude-opus-5-5/high",
                    "code": "claude_last_deferred",
                    "detail": "Anthropic review route held for last fallback",
                },
                {
                    "route": "antigravity/gemini-4-neon/high",
                    "code": "paused_agent",
                    "detail": "route held: paused",
                },
            ],
        )

    def test_pool_pause_expiring_between_resolution_and_serialization_records_fixed_route_detail(self):
        self.write_routes(
            "schema: pod/v2\n"
            "routes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/claude-sonnet-5-5/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  scout-agy: investigate antigravity/gemini-4-neon/medium antigravity/claude-sonnet-5-5/high\n"
            "default_profiles:\n"
            "  investigate: scout-agy\n"
            "paused_agents:\n"
            "  agy-gemini: until=2099-01-01T00:00:10Z quota hit\n"
        )
        before_expiry = datetime(2099, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        after_expiry = datetime(2099, 1, 1, 0, 0, 20, tzinfo=timezone.utc)
        real_active_holds = routefile.active_holds
        real_resolve = commands._resolve_review_dispatch
        after_resolution = False
        post_resolution_lookups = 0

        def fake_active_holds(holds, *, agents=(), now=None):
            nonlocal post_resolution_lookups
            if after_resolution:
                post_resolution_lookups += 1
                return real_active_holds(holds, agents=agents, now=after_expiry)
            return real_active_holds(holds, agents=agents, now=before_expiry)

        def wrapped_resolve(*args, **kwargs):
            nonlocal after_resolution
            result = real_resolve(*args, **kwargs)
            after_resolution = True
            return result

        with (
            mock.patch.object(routefile, "active_holds", side_effect=fake_active_holds),
            mock.patch.object(commands, "_resolve_review_dispatch", side_effect=wrapped_resolve),
        ):
            dispatched = commands.dispatch(
                self.repo, None, profile="scout-agy", title="expiring pool pause", spec="Inspect.",
            )

        self.assertEqual(dispatched["route"], "antigravity/claude-sonnet-5-5/high")
        rec = self.record_by_id(dispatched["assignment"])
        self.assertEqual(
            rec["route_skips"],
            [{
                "route": "antigravity/gemini-4-neon/medium",
                "code": "paused_agent",
                "detail": "route held: paused",
            }],
        )
        detail = rec["route_skips"][0]["detail"]
        self.assertNotIn("agent antigravity", detail)
        self.assertNotIn("agy-gemini", detail)
        self.assertNotIn("until", detail)
        self.assertEqual(post_resolution_lookups, 0)
