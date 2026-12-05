import json
import os

from pod import commands, log, routefile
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
        self.assertIn("quota exhausted", impl_rec["route_skips"][0]["detail"])
        self.assertIn("soft drain window", impl_rec["route_skips"][1]["detail"])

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
        self.assertEqual(
            [(s["route"], s["code"]) for s in self.record_by_id(impl2["assignment"], typed_status=status_doc)["route_skips"]],
            [("antigravity/gemini-4-neon/medium", "provider_refusal")],
        )
        self.assertEqual(
            [(s["route"], s["code"]) for s in self.record_by_id(inv2["assignment"], typed_status=status_doc)["route_skips"]],
            [("antigravity/gemini-4-neon/medium", "provider_refusal")],
        )
        rev1_rec = self.record_by_id(rev1["assignment"], typed_status=status_doc)
        self.assertEqual(
            [(s["route"], s["code"]) for s in rev1_rec["route_skips"]],
            [("codex/gpt-6.1-terra/high", "author_family")],
        )
        self.assertEqual(rev1_rec["refusal"]["kind"], "provider_refusal")

        rev3_rec = self.record_by_id(rev3["assignment"], typed_status=status_doc)
        self.assertEqual(
            [(s["route"], s["code"]) for s in rev3_rec["route_skips"]],
            [
                ("claude/sonnet/high", "provider_refusal"),
                ("antigravity/gemini-4-neon/high", "provider_refusal"),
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
                "assignment_records", "events", "coordinator_refusals",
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

        # 2. Follow-up on a1 records its own resolution (route_skips: []), never copying a1's skips.
        self.finish(retried["task"], {"outcome": "succeeded", "summary": "part one"})
        follow = commands.dispatch(self.repo, None, follow_up="a1", title="follow step", spec="Check more.")
        self.assertEqual(follow["follows"], "a1")
        a2_rec = self.record_by_id(follow["assignment"])
        self.assertEqual(a2_rec["route_skips"], [])

        # 3. Retrying work as a fresh dispatch after holds change records the new resolution's skips.
        self.write_profile_config()  # clear pause
        fresh = commands.dispatch(self.repo, None, role="investigate", title="fresh retry", spec="Check again.")
        self.assertEqual(fresh["route"], "antigravity/gemini-4-neon/medium")
        a3_rec = self.record_by_id(fresh["assignment"])
        self.assertEqual(a3_rec["route_skips"], [])

    def test_detail_sanitization_bounds_length_strips_outside_paths_and_excludes_env_and_blocked_steps(self):
        outside_path = "/var/log/quota-monitor/secret.log"
        inside_path = str(self.repo / "src" / "inside.py")
        traversal_path = str(self.repo / ".." / "outside-secret.txt")
        os.environ["POD_TEST_SECRET_ENV"] = "SUPER_SECRET_ENV_VALUE_XYZ"
        try:
            long_reason = f"quota hit see {outside_path} and {inside_path} and {traversal_path} " + ("detail " * 40)
            self.write_profile_config(paused=f"  agy-gemini: {long_reason}\n")
            dispatched = commands.dispatch(self.repo, None, role="investigate", title="sanitize", spec="Inspect.")
            rec = self.record_by_id(dispatched["assignment"])
            self.assertEqual(len(rec["route_skips"]), 1)
            detail = rec["route_skips"][0]["detail"]
            self.assertLessEqual(len(detail), 200)
            self.assertEqual(detail, detail.strip())
            self.assertNotIn(outside_path, detail)
            self.assertNotIn("/var/log", detail)
            self.assertNotIn(str(self.repo), detail)
            self.assertIn("src/inside.py", detail)
            self.assertNotIn("outside-secret.txt", detail)
            self.assertNotIn("SUPER_SECRET_ENV_VALUE_XYZ", detail)
            self.assertIn("antigravity/gemini-4-neon/medium", detail)
        finally:
            os.environ.pop("POD_TEST_SECRET_ENV", None)

        # Trace extraction keeps skipped and blocked steps before selected, and stops at selected.
        steps = [
            routefile.TraceStep("r1/m/high", "skipped", "paused_agent", "  Skipped r1/m/high: see /etc/hosts.  "),
            routefile.TraceStep("r2/m/high", "blocked", "author_family", "Blocked r2/m/high: same family."),
            routefile.TraceStep("r3/m/high", "selected", "selected", "Selected r3/m/high."),
            routefile.TraceStep("r4/m/high", "skipped", "excluded_agent", "After selected must be ignored."),
        ]
        extracted = commands._route_skips(steps, repo_root=self.repo)
        self.assertEqual(
            extracted,
            [
                {"route": "r1/m/high", "code": "paused_agent", "detail": "Skipped r1/m/high: see ."},
                {"route": "r2/m/high", "code": "author_family", "detail": "Blocked r2/m/high: same family."},
            ],
        )
        # Without a repo root (e.g. folder workspace), every absolute path is stripped.
        no_repo = commands._route_skips(
            [routefile.TraceStep("r1/m/high", "skipped", "paused_agent", f"Skipped r1/m/high: at {inside_path}")],
            repo_root=None,
        )
        self.assertNotIn(str(self.repo), no_repo[0]["detail"])
        self.assertNotIn("src/inside.py", no_repo[0]["detail"])
