import subprocess
import sys
from datetime import datetime, timezone

from pod import routefile
from pod.errors import PodError
from tests.support import PodCase, ROOT

FULL = """schema: pod/v2
routes:
  codex/gpt-6.1-sol/high: enabled   # the usual one
  claude/claude-opus-5-5/max: disabled
preferred: codex/gpt-6.1-sol/high
pinned: null
workers:
  max_active: 6
authorization_verifier:
- /usr/local/bin/verifier
- --strict
decision_policy:
  preset: hands_off
  categories:
    merge_publish: any_agent
tool_permissions:
- tool: x
  decision:
    actor: {kind: person}
"""


class RouteFileTests(PodCase):
    def test_worker_caps_are_positive_integers_with_known_roles(self):
        for bad in ("max_active_workers: 0", "max_active_workers: true", "max_active_workers: null",
                    'max_active_workers: "4"', "max_active_workers_by_role: review",
                    "max_active_workers_by_role:\n  build: 2", "max_active_workers_by_role:\n  review: -1",
                    "max_active_workers_by_role:\n  investigate: true"):
            with self.subTest(setting=bad):
                prefs = routefile.load(self.write_routes(FULL + bad + "\n"))
                self.assertEqual(prefs.status, "invalid")
                self.assertIn("max_active_workers", prefs.problem)
        prefs = routefile.load(self.write_routes(FULL + "max_active_workers: 2\nmax_active_workers_by_role: {}\n"))
        self.assertEqual((prefs.status, prefs.max_active_workers, prefs.max_active_workers_by_role), ("ok", 2, {}))

    def test_owned_pool_hold_expires_at_its_until_timestamp(self):
        prefs = routefile.load(self.write_routes(FULL + "paused_agents:\n"
                                                  "  codex: owner=alice quota ttl=60 until=2026-01-01T00:01:00Z\n"))
        before = datetime(2026, 1, 1, 0, 0, 59, tzinfo=timezone.utc)
        until = datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc)
        held = routefile.resolve_dispatch(prefs, role="implement", now=before)
        self.assertFalse(held.ok)
        self.assertIn("--owner NAME", held.error_fix)
        prefs.pinned = prefs.preferred
        pinned = routefile.resolve_dispatch(prefs, role="implement", now=before)
        self.assertIn("--unpause codex --owner alice", pinned.error_fix)
        self.assertTrue(routefile.resolve_dispatch(prefs, role="implement", now=until).ok)
        for now, active in ((before, True), (until, False)):
            self.assertEqual(routefile.routing_policy(prefs, now=now)["pauses"]["paused_agents"],
                             [{"agent": "codex", "owner": "alice", "reason": "quota", "ttl": 60,
                               "until": "2026-01-01T00:01:00Z", "active": active}])

    def test_pool_hold_with_malformed_owner_makes_the_file_invalid(self):
        for key in ("paused_agents", "soft_drained_agents"):
            for owner in ("", "Upper", "-name", "alice!", "x" * 65):
                with self.subTest(key=key, owner=owner):
                    prefs = routefile.load(self.write_routes(FULL + f"{key}:\n  codex: owner={owner} quota\n"))
                    self.assertEqual(prefs.status, "invalid")
                    self.assertIn("invalid owner name", prefs.problem)

    def test_it_reads_routes_preferred_pin_and_the_verifier_and_ignores_keys_it_does_not_use(self):
        found = routefile.load(self.write_routes(FULL))
        self.assertEqual((found.status, found.problem), ("ok", None))
        self.assertEqual(found.enabled(), ["codex/gpt-6.1-sol/high"])
        self.assertEqual((found.preferred, found.pinned), ("codex/gpt-6.1-sol/high", None))
        self.assertEqual(found.authorization_verifier, ["/usr/local/bin/verifier", "--strict"])

    def test_only_the_person_setting_lets_the_coordinator_authorize(self):
        self.assertEqual(routefile.load(self.write_routes(FULL)).merge_authorization, "person")
        found = routefile.load(self.write_routes(FULL + "merge_authorization: coordinator\n"))
        self.assertEqual(found.merge_authorization, "coordinator")
        self.assertEqual(routefile.load(self.write_routes(FULL + "merge_authorization: anyone\n")).status, "invalid")

    def test_review_agents_accepts_inline_lists_of_plain_agent_names(self):
        for setting, expected in (
            ("review_agents: [codex]\n", ["codex"]),
            ("review_agents: [codex, local_agent]\n", ["codex", "local_agent"]),
            ("review_agents: [ codex , local_agent ]\r\n", ["codex", "local_agent"]),
            ("review_agents: []\n", []),
            ("review_agents: [ ] # vacío\n", []),
        ):
            with self.subTest(setting=setting):
                found = routefile.load(self.write_routes(FULL + setting))
                self.assertEqual(found.status, "ok", found.problem)
                self.assertEqual(found.review_agents, expected)

    def test_invalid_review_agents_make_the_preferences_invalid(self):
        for value in ("codex", "null", "{}", "[codex/sol/high]", "[codex, false]", "[codex,,claude]", "\n- 42"):
            with self.subTest(value=value):
                found = routefile.load(self.write_routes(FULL + f"review_agents: {value}\n"))
                self.assertEqual((found.status, found.enabled()), ("invalid", []))
                self.assertIn("review_agents", found.problem)

    def test_review_agents_rejects_block_lists_and_non_ascii_whitespace(self):
        for setting in (
            "review_agents:\n  - codex\n  - claude\n",
            "review_agents:\n  - codex\n    - claude\n",
            "review_agents:\n  - codex\n  \u00a0 - claude\n",
            "review_agents:\u00a0[codex]\n",
            "review_agents: [codex,\u00a0claude]\n",
            "review_agents: [codex]\u00a0\n",
            "review_agents:\v[codex]\n",
        ):
            with self.subTest(setting=setting):
                found = routefile.load(self.write_routes(FULL + setting))
                self.assertEqual((found.status, found.enabled()), ("invalid", []))
                self.assertIn("review_agents", found.problem)

    def test_review_agents_rejects_malformed_brackets(self):
        for value in ("[", "]", "[codex,]", "[,]", "[[codex]]"):
            with self.subTest(value=value):
                found = routefile.load(self.write_routes(FULL + f"review_agents: {value}\n"))
                self.assertEqual((found.status, found.enabled()), ("invalid", []))
                self.assertIn("review_agents", found.problem)

    def test_reading_never_writes_the_file(self):
        path = self.write_routes(FULL)
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        routefile.load(path).check("codex/gpt-6.1-sol/high")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_a_route_that_is_not_enabled_is_refused_with_the_enabled_ones(self):
        found = routefile.load(self.write_routes(FULL))
        for route, code in (("claude/claude-opus-5-5/max", "route_not_enabled"), ("codex/unlisted/high", "route_not_enabled"),
                            ("nonsense", "route_invalid")):
            with self.assertRaises(PodError) as caught:
                found.check(route)
            self.assertEqual(caught.exception.code, code)
            self.assertIn("codex/gpt-6.1-sol/high", caught.exception.fix)

    def test_while_a_pin_is_set_no_other_route_is_used(self):
        text = FULL.replace("pinned: null", "pinned: codex/gpt-6.1-sol/high").replace("max: disabled", "max: enabled")
        found = routefile.load(self.write_routes(text))
        found.check("codex/gpt-6.1-sol/high")
        with self.assertRaises(PodError) as caught:
            found.check("claude/claude-opus-5-5/max")
        self.assertEqual(caught.exception.code, "route_not_pinned")

    def test_an_absent_or_unreadable_file_makes_no_route_eligible_and_is_left_alone(self):
        absent = routefile.load()
        self.assertEqual((absent.status, absent.enabled()), ("absent", []))
        for text in ("schema: pod/v1\nmodels: {}\n", "schema: pod/v2\nroutes:\n  bad key: enabled\n",
                     "schema: pod/v2\nroutes:\n  a/b/c: maybe\n", "schema: pod/v2\npreferred: a/b/c\n",
                     "schema: pod/v2\nroutes: [a, b]\n", "\tschema: pod/v2\n", "schema: pod/v2\nschema: pod/v2\n"):
            path = self.write_routes(text)
            found = routefile.load(path)
            self.assertEqual((found.status, found.enabled(), found.merge_authorization), ("invalid", [], "person"), text)
            self.assertTrue(found.problem)
            self.assertEqual(path.read_text(), text)
            with self.assertRaises(PodError) as caught:
                found.check("a/b/c")
            self.assertEqual(caught.exception.code, "routes_unavailable")

    def test_coordination_loads_no_model_terminal_or_network_code(self):
        code = ("import sys; import pod.cli, pod.commands, pod.gate, pod.routefile; "
                "bad = [m for m in sys.modules if m.split('.')[0] in ('curses', 'urllib', 'html', 'http', 'yaml') "
                "or m.startswith('pod.models')]; print(bad); raise SystemExit(bool(bad))")
        done = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                              env={"PYTHONPATH": str(ROOT / "skills"), "PATH": "/usr/bin:/bin"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_profiles_and_paused_agents_parse_under_pod_v2(self):
        extra = (
            "paused_agents: [antigravity]\n"
            "profiles:\n"
            "  scout-fast: investigate antigravity/gemini-4-neon/low codex/gpt-6.1-sol/high\n"
            "  scout: investigate+mcp antigravity/gemini-4-neon/medium codex/gpt-6.1-sol/high\n"
        )
        found = routefile.load(self.write_routes(FULL + extra))
        self.assertEqual((found.status, found.problem), ("ok", None))
        self.assertEqual(found.paused_agents, ["antigravity"])
        self.assertEqual(found.profiles["scout-fast"].role, "investigate")
        self.assertFalse(found.profiles["scout-fast"].mcp)
        self.assertTrue(found.profiles["scout"].mcp)
        for bad in (
            "paused_agents:\n  - codex\n",
            "paused_agents: codex\n",
            "profiles:\n  bad: unknownrole codex/gpt-6.1-sol/high\n",
            "profiles:\n  bad: investigate\n",
            "profiles:\n  bad: investigate not-a-route\n",
            "profiles:\n  bad: investigate codex/gpt-6.1-sol/high codex/gpt-6.1-sol/high\n",
        ):
            with self.subTest(bad=bad):
                invalid = routefile.load(self.write_routes(FULL + bad))
                self.assertEqual((invalid.status, invalid.enabled()), ("invalid", []))

    def test_wire_route_and_canonical_effective_handle_antigravity_effort_suffix(self):
        for effort in ("low", "medium", "high", "xhigh"):
            canonical = f"antigravity/gemini-4-neon/{effort}"
            self.assertEqual(routefile.wire_route(canonical), ("antigravity", f"gemini-4-neon-{effort}", None))
            self.assertEqual(routefile.canonical_effective(
                {"agent": "antigravity", "model": f"gemini-4-neon-{effort}", "effort": None}), canonical)
            self.assertEqual(routefile.canonical_effective(
                {"agent": "antigravity", "model": f"gemini-4-neon-{effort}", "effort": effort}), canonical)
        for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
            for effort in ("low", "medium", "high"):
                canonical = f"antigravity/{model}/{effort}"
                self.assertEqual(routefile.wire_route(canonical), ("antigravity", f"{model}-{effort}", None))
                self.assertEqual(routefile.canonical_effective(
                    {"agent": "antigravity", "model": f"{model}-{effort}", "effort": None}), canonical)
        self.assertEqual(routefile.wire_route("codex/gpt-6.2-sol/high"), ("codex", "gpt-6.2-sol", "high"))
        self.assertEqual(routefile.canonical_effective(
            {"agent": "codex", "model": "gpt-6.2-sol", "effort": "high"}), "codex/gpt-6.2-sol/high")
        # Unlisted efforts for registered (agent, model) pairs are refused cleanly.
        for bad in ("antigravity/claude-opus-5-5/xhigh", "antigravity/claude-sonnet-5-5/max",
                    "antigravity/gemini-4-neon/ultra", "codex/gpt-6-luna/ultra"):
            with self.subTest(bad=bad), self.assertRaises(PodError) as caught:
                routefile.wire_route(bad)
            self.assertEqual(caught.exception.code, "effort_not_supported")

    def test_resolve_dispatch_fallbacks_pin_fail_closed_and_review_author_set_sorting(self):
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  antigravity/gemini-4-neon/low: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.1-terra/low: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  claude/claude-sonnet-5-5/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, claude, antigravity]\n"
            "profiles:\n"
            "  scout-fast: investigate antigravity/gemini-4-neon/low codex/gpt-6.1-terra/low\n"
            "  scout-claude: investigate claude/claude-opus-5-5/high claude/claude-sonnet-5-5/high\n"
            "  review-fast: review codex/gpt-6.1-terra/high codex/gpt-6.2-sol/high claude/claude-sonnet-5-5/high claude/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        # Ordered fallback when excluded
        res = routefile.resolve_dispatch(prefs, profile="scout-fast", exclude_agents=["antigravity"])
        self.assertTrue(res.ok)
        self.assertEqual(res.route, "codex/gpt-6.1-terra/low")
        self.assertEqual([step.code for step in res.trace], ["excluded_agent", "selected"])
        # Clean pause when zero candidates remain
        paused = routefile.resolve_dispatch(prefs, profile="scout-claude", exclude_agents=["claude"])
        self.assertFalse(paused.ok)
        self.assertEqual(paused.error_code, "no_eligible_route")
        self.assertIn("Paused:", paused.error_message)
        self.assertEqual(len(paused.trace), 2)
        # Review ordering + honest factual tags:
        # 1. Neon built diff (Google), all up -> Codex primary (cross_provider)
        r1 = routefile.resolve_dispatch(prefs, profile="review-fast", author_families={"Google"})
        self.assertEqual((r1.route, r1.review_independence), ("codex/gpt-6.1-terra/high", "cross_provider"))
        # 2. Neon built diff (Google), Codex down -> Claude in normal chain is closed without --words (R4),
        #    so automatic choice falls back to same-family Gemini (same_family_fallback); --words opens Claude Sonnet.
        r2_fb = routefile.resolve_dispatch(prefs, profile="review-fast", author_families={"Google"},
                                           exclude_agents=["codex"])
        self.assertEqual((r2_fb.ok, r2_fb.route, r2_fb.review_independence),
                         (True, "antigravity/gemini-4-neon/high", "same_family_fallback"))
        self.assertIsNotNone(r2_fb.same_family_fallback)
        r2 = routefile.resolve_dispatch(prefs, profile="review-fast", author_families={"Google"},
                                        exclude_agents=["codex"], allow_review_exception=True)
        self.assertEqual((r2.route, r2.review_independence), ("claude/claude-sonnet-5-5/high", "cross_provider_fallback"))
        # 3. Claude built diff (Anthropic), Codex down -> AGY Neon beats Claude (cross_provider_fallback)
        r3 = routefile.resolve_dispatch(prefs, profile="review-fast", author_families={"Anthropic"},
                                        exclude_agents=["codex"])
        self.assertEqual((r3.route, r3.review_independence), ("antigravity/gemini-4-neon/high", "cross_provider_fallback"))
        # 4. Codex built diff (OpenAI), all up -> skips OpenAI author and Claude (R4) -> AGY Neon (cross_provider_fallback)
        r4 = routefile.resolve_dispatch(prefs, profile="review-fast", author_families={"OpenAI"})
        self.assertEqual((r4.route, r4.review_independence), ("antigravity/gemini-4-neon/high", "cross_provider_fallback"))
        # 5. Mixed authorship {Google, OpenAI} -> without --words Claude stays closed (R4), falls back same-family; --words opens Claude Sonnet
        r5_fb = routefile.resolve_dispatch(prefs, profile="review-fast", author_families={"Google", "OpenAI"})
        self.assertEqual((r5_fb.ok, r5_fb.route, r5_fb.review_independence),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback"))
        r5 = routefile.resolve_dispatch(prefs, profile="review-fast", author_families={"Google", "OpenAI"},
                                        allow_review_exception=True)
        self.assertEqual((r5.route, r5.review_independence), ("claude/claude-sonnet-5-5/high", "cross_provider_fallback"))
        # 6. Neon built diff (Google), Codex & Claude down -> automatic same-family fallback picks Gemini; --words still works
        r6_fb = routefile.resolve_dispatch(prefs, profile="review-fast", author_families={"Google"},
                                           exclude_agents=["codex", "claude"])
        self.assertEqual((r6_fb.ok, r6_fb.route, r6_fb.review_independence),
                         (True, "antigravity/gemini-4-neon/high", "same_family_fallback"))
        r6 = routefile.resolve_dispatch(prefs, profile="review-fast", author_families={"Google"},
                                        exclude_agents=["codex", "claude"], allow_review_exception=True)
        self.assertEqual((r6.ok, r6.route, r6.review_independence),
                         (True, "antigravity/gemini-4-neon/high", "same_provider_fallback"))
        # Pin fail-closed when pinned agent is paused or excluded
        pin_prefs = routefile.load(self.write_routes(
            cfg.replace("pinned: null", "pinned: antigravity/gemini-4-neon/low") + "paused_agents: [antigravity]\n"
        ))
        blocked = routefile.resolve_dispatch(pin_prefs, profile="scout-fast")
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.error_code, "pinned_agent_excluded")

    def test_two_key_identity_separates_model_family_from_quota_pool(self):
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "  antigravity/claude-sonnet-5-5/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "profiles:\n"
            "  build-deep: implement antigravity/gemini-4-neon/high antigravity/claude-opus-5-5/high\n"
            "  review-deep: review codex/gpt-6.2-sol/high antigravity/claude-opus-5-5/high antigravity/gemini-4-neon/high claude/claude-opus-5-5/high\n"
        )
        # Pausing pool agy-gemini skips gemini-4-neon while leaving antigravity/claude-* 100% routable!
        prefs_paused_gemini = routefile.load(self.write_routes(cfg + "paused_agents: [agy-gemini]\n"))
        built = routefile.resolve_dispatch(prefs_paused_gemini, profile="build-deep")
        self.assertTrue(built.ok)
        self.assertEqual(built.route, "antigravity/claude-opus-5-5/high")
        self.assertEqual([step.code for step in built.trace], ["paused_agent", "selected"])
        # Author antigravity/gemini-4-neon (Google), codex paused, agy-gemini paused:
        # Without --words, antigravity/claude-opus-5-5 (agy-claude pool) runs as claude_last_fallback;
        # with --words (allow_review_exception=True), it runs directly as cross_provider_fallback!
        prefs_no_codex_no_gemini = routefile.load(self.write_routes(cfg + "paused_agents: [codex, agy-gemini]\n"))
        rev_fallback = routefile.resolve_dispatch(prefs_no_codex_no_gemini, profile="review-deep",
                                                  author_families={"antigravity/gemini-4-neon/high"})
        self.assertEqual((rev_fallback.ok, rev_fallback.route, rev_fallback.review_independence),
                         (True, "antigravity/claude-opus-5-5/high", "claude_last_fallback"))
        self.assertIsNotNone(rev_fallback.claude_last_fallback)
        self.assertEqual(
            [(u["route"], u["family"], u["reason"]) for u in rev_fallback.claude_last_fallback["unusable_routes"]],
            [
                ("codex/gpt-6.2-sol/high", "OpenAI", "paused"),
                ("antigravity/gemini-4-neon/high", "Google", "paused"),
            ],
        )
        rev_cross = routefile.resolve_dispatch(prefs_no_codex_no_gemini, profile="review-deep",
                                               author_families={"antigravity/gemini-4-neon/high"},
                                               allow_review_exception=True)
        self.assertTrue(rev_cross.ok)
        self.assertEqual((rev_cross.route, rev_cross.review_independence, rev_cross.claude_last_fallback),
                         ("antigravity/claude-opus-5-5/high", "cross_provider_fallback", None))
        # Author claude/claude-opus-5-5 (Anthropic), codex paused:
        # Sort prefers antigravity/gemini-4-neon (Google, cross_provider_fallback) over antigravity/claude-opus-5-5 (Anthropic)!
        prefs_no_codex = routefile.load(self.write_routes(cfg + "paused_agents: [codex]\n"))
        rev_sorted = routefile.resolve_dispatch(prefs_no_codex, profile="review-deep",
                                                author_families={"claude/claude-opus-5-5/high"})
        self.assertEqual((rev_sorted.route, rev_sorted.review_independence),
                         ("antigravity/gemini-4-neon/high", "cross_provider_fallback"))
        # Author claude/claude-opus-5-5 (Anthropic), reviewer antigravity/claude-opus-5-5 (Anthropic):
        # SAME model family -> same_provider (when primary/no review_agents) or same_provider_fallback (when codex is primary), NEVER cross_provider!
        self.assertEqual(
            routefile.review_tag("antigravity/claude-opus-5-5/high", {"Anthropic"}, None),
            "same_provider",
        )
        self.assertEqual(
            routefile.review_tag("antigravity/claude-opus-5-5/high", {"Anthropic"}, "codex"),
            "same_provider_fallback",
        )
        self.assertEqual(
            routefile.review_tag("antigravity/claude-opus-5-5/high", {"Google"}, "codex"),
            "cross_provider_fallback",
        )
        self.assertEqual(
            routefile.review_tag("codex/gpt-6.2-sol/high", set(), "codex"),
            "unknown_author",
        )
        self.assertEqual(
            routefile.review_tag("antigravity/claude-opus-5-5/high", set(), "codex"),
            "fallback_unknown_author",
        )
        # Pin on antigravity/claude-opus-5-5/high survives paused_agents: [agy-gemini],
        # while Pin on antigravity/gemini-4-neon/high is blocked fail-closed.
        pin_claude = routefile.load(self.write_routes(
            cfg.replace("pinned: null", "pinned: antigravity/claude-opus-5-5/high") + "paused_agents: [agy-gemini]\n"
        ))
        self.assertTrue(routefile.resolve_dispatch(pin_claude, role="implement").ok)
        pin_gemini = routefile.load(self.write_routes(
            cfg.replace("pinned: null", "pinned: antigravity/gemini-4-neon/high") + "paused_agents: [agy-gemini]\n"
        ))
        blocked = routefile.resolve_dispatch(pin_gemini, role="implement")
        self.assertEqual((blocked.ok, blocked.error_code), (False, "pinned_agent_excluded"))
        self.assertIn("agy-gemini", blocked.error_message)

    def test_two_part_effective_routes_and_unregistered_antigravity_models_resolve_safely(self):
        neon_two_part = routefile.canonical_effective(
            {"agent": "antigravity", "model": "gemini-4-neon", "effort": None}
        )
        opus_two_part = routefile.canonical_effective(
            {"agent": "antigravity", "model": "claude-opus-5-5", "effort": None}
        )
        self.assertEqual(neon_two_part, "antigravity/gemini-4-neon")
        self.assertEqual(opus_two_part, "antigravity/claude-opus-5-5")
        self.assertEqual((routefile.route_family(neon_two_part), routefile.route_pool(neon_two_part)),
                         ("Google", "agy-gemini"))
        self.assertEqual((routefile.route_family(opus_two_part), routefile.route_pool(opus_two_part)),
                         ("Anthropic", "agy-claude"))
        self.assertEqual(routefile.review_tag(opus_two_part, {neon_two_part}, "codex"), "cross_provider_fallback")
        self.assertEqual(routefile.review_tag(opus_two_part, {"Anthropic"}, None), "same_provider")
        # Unregistered antigravity models never falsely guess Google when they are Claude or unknown.
        self.assertEqual(routefile.route_family("antigravity/claude-opus-6-0/high"), "Anthropic")
        self.assertEqual(routefile.route_pool("antigravity/claude-opus-6-0/high"), "agy-claude")
        self.assertNotEqual(routefile.route_family("antigravity/other-model/high"), "Google")

    def test_soft_drained_and_paused_holds_support_reason_ttl_expiry_and_skip_trace(self):
        from datetime import datetime, timezone
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  antigravity/gemini-4-neon/low: enabled\n"
            "  codex/gpt-6.1-terra/low: enabled\n"
            "  claude/claude-sonnet-5-5/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "paused_agents:\n"
            "  antigravity: rate_limit ttl=1800 until=2026-11-26T04:00:00Z\n"
            "soft_drained_agents:\n"
            "  codex: 5h_window until=2026-11-26T03:30:00Z\n"
            "profiles:\n"
            "  scout: investigate antigravity/gemini-4-neon/low codex/gpt-6.1-terra/low claude/claude-sonnet-5-5/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        self.assertEqual((prefs.status, prefs.paused_agents, prefs.soft_drained_agents),
                         ("ok", ["antigravity"], ["codex"]))
        self.assertEqual(prefs.paused_meta["antigravity"].reason, "rate_limit")
        self.assertEqual(prefs.paused_meta["antigravity"].ttl, 1800)
        self.assertEqual(prefs.soft_drained_meta["codex"].until, "2026-11-26T03:30:00Z")
        # Before either expires: skips paused antigravity and soft-drained codex, picks claude
        t_early = datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc)
        r1 = routefile.resolve_dispatch(prefs, profile="scout", now=t_early,
                                        reviewer_notes=["a2: check edge case"])
        self.assertTrue(r1.ok)
        self.assertEqual(r1.route, "claude/claude-sonnet-5-5/high")
        self.assertEqual([s.code for s in r1.trace], ["paused_agent", "soft_drained_agent", "selected"])
        self.assertIn("rate_limit", r1.trace[0].reason)
        self.assertIn("5h_window", r1.trace[1].reason)
        self.assertEqual(r1.reviewer_notes, ("a2: check edge case",))
        # After codex soft-drain expires (03:45) while antigravity pause still holds (until 04:00): picks codex
        t_mid = datetime(2026, 11, 26, 3, 45, tzinfo=timezone.utc)
        r2 = routefile.resolve_dispatch(prefs, profile="scout", now=t_mid)
        self.assertEqual((r2.ok, r2.route), (True, "codex/gpt-6.1-terra/low"))
        # After both expire (04:05): picks default antigravity
        t_late = datetime(2026, 11, 26, 4, 5, tzinfo=timezone.utc)
        r3 = routefile.resolve_dispatch(prefs, profile="scout", now=t_late)
        self.assertEqual((r3.ok, r3.route), (True, "antigravity/gemini-4-neon/low"))
        # Simple inline list on soft_drained_agents also parses and blocks Pin fail-closed
        inline = routefile.load(self.write_routes(
            "schema: pod/v2\nroutes:\n  claude/claude-sonnet-5-5/high: enabled\n"
            "preferred: null\npinned: claude/claude-sonnet-5-5/high\nsoft_drained_agents: [claude]\n"
        ))
        self.assertEqual((inline.status, inline.soft_drained_agents), ("ok", ["claude"]))
        pin_blocked = routefile.resolve_dispatch(inline, role="implement")
        self.assertEqual((pin_blocked.ok, pin_blocked.error_code), (False, "pinned_agent_excluded"))
        self.assertIn("soft_drained_agents", pin_blocked.error_message)
        # Invalid metadata is refused cleanly
        for bad in (
            "soft_drained_agents:\n  - claude\n",
            "soft_drained_agents:\n  claude: until=not-a-date\n",
            "paused_agents:\n  codex: ttl=0\n",
        ):
            with self.subTest(bad=bad):
                self.assertEqual(routefile.load(self.write_routes(FULL + bad)).status, "invalid")

    def test_default_profiles_resolution_route_outside_profiles_and_routing_policy(self):
        from datetime import datetime, timezone
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  antigravity/gemini-4-neon/low: enabled\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "  codex/gpt-6.2-sol/ultra: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: claude/claude-opus-5-5/high\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "paused_agents:\n"
            "  claude: manual until=2026-11-26T04:00:00Z\n"
            "soft_drained_agents:\n"
            "  agy-claude: keep_bonus_pool\n"
            "profiles:\n"
            "  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.2-sol/medium\n"
            "  build-deep: implement antigravity/gemini-4-neon/high codex/gpt-6.2-sol/medium\n"
            "  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high claude/claude-opus-5-5/high\n"
            "  scout: investigate+mcp antigravity/gemini-4-neon/low codex/gpt-6.2-sol/medium\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        self.assertEqual((prefs.status, prefs.default_profiles), ("ok", {}))
        self.assertEqual(routefile.effective_default_profiles(prefs),
                         {"implement": "build-fast", "review": "review-fast", "investigate": "scout"})
        # Role-only dispatch uses default profile (never preferred / highest-ranked route).
        imp = routefile.resolve_dispatch(prefs, role="implement")
        self.assertEqual((imp.ok, imp.profile, imp.route), (True, "build-fast", "antigravity/gemini-4-neon/medium"))
        inv = routefile.resolve_dispatch(prefs, role="investigate")
        self.assertEqual((inv.ok, inv.profile, inv.mcp, inv.route), (True, "scout", True, "antigravity/gemini-4-neon/low"))
        # Role-only review filters by review_agents (skips claude) and skips author's model family.
        rev_after_codex = routefile.resolve_dispatch(prefs, role="review", author_families={"OpenAI"})
        self.assertEqual((rev_after_codex.ok, rev_after_codex.profile, rev_after_codex.route, rev_after_codex.review_independence),
                         (True, "review-fast", "antigravity/gemini-4-neon/high", "cross_provider_fallback"))
        self.assertTrue(any(step.code == "author_family" for step in rev_after_codex.trace))
        rev_after_neon = routefile.resolve_dispatch(prefs, role="review", author_families={"Google"})
        self.assertEqual((rev_after_neon.ok, rev_after_neon.profile, rev_after_neon.route, rev_after_neon.review_independence),
                         (True, "review-fast", "codex/gpt-6.1-terra/high", "cross_provider"))
        # Explicit default_profiles overrides the built-in mapping.
        custom = routefile.load(self.write_routes(cfg + "default_profiles:\n  implement: build-deep\n"))
        self.assertEqual(custom.status, "ok", custom.problem)
        imp_custom = routefile.resolve_dispatch(custom, role="implement")
        self.assertEqual((imp_custom.ok, imp_custom.profile, imp_custom.route),
                         (True, "build-deep", "antigravity/gemini-4-neon/high"))
        # --route outside every profile is refused unless --reason is given (including empty/absent profiles and Pin).
        refused = routefile.resolve_dispatch(prefs, role="implement", route="codex/gpt-6.2-sol/ultra")
        self.assertEqual((refused.ok, refused.error_code), (False, "route_outside_profiles"))
        blank = routefile.resolve_dispatch(prefs, role="implement", route="codex/gpt-6.2-sol/ultra", reason="   ")
        self.assertEqual((blank.ok, blank.error_code), (False, "route_outside_profiles"))
        allowed = routefile.resolve_dispatch(prefs, role="implement", route="codex/gpt-6.2-sol/ultra", reason="full trace")
        self.assertEqual((allowed.ok, allowed.route, allowed.reason), (True, "codex/gpt-6.2-sol/ultra", "full trace"))
        # Empty/absent profiles: explicit --route still requires --reason.
        no_profiles = routefile.load(self.write_routes(
            "schema: pod/v2\nroutes:\n  codex/gpt-6.2-sol/high: enabled\npreferred: null\npinned: null\n"
        ))
        self.assertEqual(routefile.resolve_dispatch(no_profiles, role="implement",
                                                    route="codex/gpt-6.2-sol/high").error_code, "route_outside_profiles")
        self.assertTrue(routefile.resolve_dispatch(no_profiles, role="implement",
                                                   route="codex/gpt-6.2-sol/high", reason="one-off").ok)
        # Matching Pin outside configured profiles: explicit --route still requires --reason, while Pin alone does not.
        pinned_outside = routefile.load(self.write_routes(cfg.replace("pinned: null", "pinned: codex/gpt-6.2-sol/ultra")))
        self.assertEqual(routefile.resolve_dispatch(pinned_outside, role="implement",
                                                    route="codex/gpt-6.2-sol/ultra").error_code, "route_outside_profiles")
        pin_with_reason = routefile.resolve_dispatch(pinned_outside, role="implement",
                                                     route="codex/gpt-6.2-sol/ultra", reason="pinned override")
        self.assertEqual((pin_with_reason.ok, pin_with_reason.route, pin_with_reason.reason),
                         (True, "codex/gpt-6.2-sol/ultra", "pinned override"))
        self.assertTrue(routefile.resolve_dispatch(pinned_outside, role="implement").ok)
        # --route listed in any profile needs no --reason.
        in_profile = routefile.resolve_dispatch(prefs, role="implement", route="codex/gpt-6.2-sol/medium")
        self.assertEqual((in_profile.ok, in_profile.route, in_profile.reason), (True, "codex/gpt-6.2-sol/medium", None))
        # Single authoring source: older config without default_profiles picks up a modified disposable registry.json
        # via the real reader without rewriting config.yaml.
        import json as _json
        from unittest.mock import patch
        older_path = self.write_routes(cfg)
        before_bytes, before_mtime = older_path.read_bytes(), older_path.stat().st_mtime_ns
        older_prefs = routefile.load(older_path)
        disposable_reg = self.tmp / "registry.json"
        disposable_reg.write_text(_json.dumps({
            "schema": "pod-registry/v1",
            "models": [],
            "defaults": {
                "profiles": {
                    "build-deep": "implement antigravity/gemini-4-neon/high codex/gpt-6.2-sol/medium",
                    "review-fast": "review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high",
                    "scout": "investigate+mcp antigravity/gemini-4-neon/low codex/gpt-6.2-sol/medium",
                },
                "default_profiles": {
                    "implement": "build-deep",
                    "review": "review-fast",
                    "investigate": "scout",
                },
            },
        }), encoding="utf-8")
        with patch.object(routefile, "REGISTRY_PATH", disposable_reg):
            routefile._read_shipped_default_profiles.cache_clear()
            self.assertEqual(routefile.effective_default_profiles(older_prefs),
                             {"implement": "build-deep", "review": "review-fast", "investigate": "scout"})
            picked = routefile.resolve_dispatch(older_prefs, role="implement")
            self.assertEqual((picked.ok, picked.profile, picked.route),
                             (True, "build-deep", "antigravity/gemini-4-neon/high"))
            # Non-dict JSON root and dangling shipped defaults never crash and are ignored safely.
            bad_root = self.tmp / "bad-root.json"
            bad_root.write_text("[]", encoding="utf-8")
            self.assertEqual(routefile._shipped_default_profiles(bad_root), {})
            dangling = self.tmp / "dangling.json"
            dangling.write_text(_json.dumps({"defaults": {"profiles": {}, "default_profiles": {"implement": "build-deep"}}}),
                                encoding="utf-8")
            self.assertEqual(routefile._shipped_default_profiles(dangling), {})
        routefile._read_shipped_default_profiles.cache_clear()
        self.assertEqual((older_path.read_bytes(), older_path.stat().st_mtime_ns), (before_bytes, before_mtime))
        # Profiles literally named 'none' and 'null' stay valid and usable as in 0.23.1.
        literal_cfg = (
            "schema: pod/v2\nroutes:\n  codex/gpt-6.2-sol/medium: enabled\n"
            "preferred: null\npinned: null\n"
            "profiles:\n"
            "  none: implement codex/gpt-6.2-sol/medium\n"
            "  null: review codex/gpt-6.2-sol/medium\n"
        )
        literal_prefs = routefile.load(self.write_routes(literal_cfg))
        self.assertEqual(literal_prefs.status, "ok", literal_prefs.problem)
        self.assertEqual(routefile.resolve_dispatch(literal_prefs, profile="none").route, "codex/gpt-6.2-sol/medium")
        self.assertEqual(routefile.resolve_dispatch(literal_prefs, profile="null").route, "codex/gpt-6.2-sol/medium")
        # Wire validation runs before family filtering so unusable efforts report effort_not_supported, not reviewer_same_family.
        bad_effort_prefs = routefile.load(self.write_routes(
            "schema: pod/v2\nroutes:\n  antigravity/gemini-4-neon/ultra: enabled\n"
            "preferred: antigravity/gemini-4-neon/ultra\npinned: null\n"
        ))
        wire_first = routefile.resolve_dispatch(bad_effort_prefs, role="review", author_families={"Google"})
        self.assertEqual((wire_first.ok, wire_first.error_code), (False, "effort_not_supported"))
        # Remediation hints include --reason when the suggested explicit --route is outside configured profiles.
        no_prof_review = routefile.load(self.write_routes(
            "schema: pod/v2\nroutes:\n  claude/claude-opus-5-5/high: enabled\n  codex/gpt-6.2-sol/high: enabled\n"
            "preferred: claude/claude-opus-5-5/high\npinned: null\nreview_agents: [codex]\n"
        ))
        disallowed = routefile.resolve_dispatch(no_prof_review, role="review")
        self.assertEqual(disallowed.error_code, "reviewer_agent_not_allowed")
        self.assertIn("--reason", disallowed.error_fix)
        mismatched_pin = routefile.resolve_dispatch(pinned_outside, role="implement", route="codex/gpt-6.2-sol/medium")
        self.assertEqual(mismatched_pin.error_code, "route_not_pinned")
        self.assertIn("--reason", mismatched_pin.error_fix)
        self.assertIn("omit --route", mismatched_pin.error_fix)
        # routing_policy() returns one stable pod-routing/v1 block with active pause expiry.
        early = routefile.routing_policy(prefs, now=datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc))
        late = routefile.routing_policy(prefs, now=datetime(2026, 11, 26, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(early["schema"], "pod-routing/v1")
        self.assertEqual(early["default_profiles"],
                         {"implement": "build-fast", "review": "review-fast", "investigate": "scout"})
        self.assertEqual(early["review_agents"], ["codex", "antigravity"])
        self.assertEqual(early["profiles"]["scout"]["mcp"], True)
        self.assertEqual(early["pauses"]["paused_agents"][0]["active"], True)
        self.assertEqual(late["pauses"]["paused_agents"][0]["active"], False)
        self.assertEqual(early["pauses"]["soft_drained_agents"][0]["agent"], "agy-claude")
        # Invalid default_profiles entries invalidate preferences.
        for bad in (
            "default_profiles:\n  unknown: build-fast\n",
            "default_profiles:\n  implement: missing-profile\n",
            "default_profiles:\n  implement: review-fast\n",
        ):
            with self.subTest(bad=bad):
                invalid = routefile.load(self.write_routes(cfg + bad))
                self.assertEqual(invalid.status, "invalid")

    def test_same_family_fallback_prefers_different_model_then_higher_effort_and_never_refuses_auto(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.2-sol/xhigh: enabled\n"
            "  codex/gpt-6.3-astra/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\nreview_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  review-fast: review codex/gpt-6.1-terra/high codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high claude/claude-opus-5-5/high\n"
            "  review-deep: review codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high\n"
            "  review-effort: review codex/gpt-6.2-sol/medium codex/gpt-6.2-sol/xhigh antigravity/gemini-4-neon/high\n"
            "  review-model-beats-effort: review codex/gpt-6.2-sol/xhigh codex/gpt-6.1-terra/high\n"
            "  review-codex: review codex/gpt-6.2-sol/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        # PoD#1 (#585): Codex (gpt-6.2-sol) and Gemini (gemini-4-neon) both built the candidate ->
        # same-family fallback picks a different model (gpt-6.3-astra on review-deep, gpt-6.1-terra on review-fast),
        # records same_family_fallback and unusable other-family route with reason "authored".
        both_routes = {"codex/gpt-6.2-sol/medium", "antigravity/gemini-4-neon/medium"}
        res_deep = routefile.resolve_dispatch(
            prefs, role="review", profile="review-deep",
            author_families={"OpenAI", "Google"}, author_routes=both_routes,
        )
        self.assertEqual((res_deep.ok, res_deep.route, res_deep.review_independence),
                         (True, "codex/gpt-6.3-astra/high", "same_family_fallback"))
        self.assertEqual(
            [(u["route"], u["family"], u["reason"]) for u in res_deep.same_family_fallback["unusable_routes"]],
            [("antigravity/gemini-4-neon/high", "Google", "authored")],
        )
        # Normal chain stays off Claude even when both OpenAI and Google authored.
        res_fast = routefile.resolve_dispatch(
            prefs, role="review", profile="review-fast",
            author_families={"OpenAI", "Google"}, author_routes=both_routes,
        )
        self.assertEqual((res_fast.ok, res_fast.route, res_fast.review_independence),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback"))
        self.assertEqual(
            [(u["route"], u["family"], u["reason"]) for u in res_fast.same_family_fallback["unusable_routes"]],
            [
                ("antigravity/gemini-4-neon/high", "Google", "authored"),
                ("claude/claude-opus-5-5/high", "Anthropic", "not_allowed"),
            ],
        )
        # Same model only -> prefers higher effort (xhigh > high > medium).
        res_effort = routefile.resolve_dispatch(
            prefs, role="review", profile="review-effort",
            author_families={"OpenAI", "Google"}, author_routes=both_routes,
        )
        self.assertEqual((res_effort.ok, res_effort.route, res_effort.review_independence),
                         (True, "codex/gpt-6.2-sol/xhigh", "same_family_fallback"))
        # Different model takes precedence over higher effort.
        res_mbe = routefile.resolve_dispatch(
            prefs, role="review", profile="review-model-beats-effort",
            author_families={"OpenAI"}, author_routes={"codex/gpt-6.2-sol/medium"},
        )
        self.assertEqual((res_mbe.ok, res_mbe.route, res_mbe.review_independence),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback"))
        # PoD#4: usable different-family route always beats same-family.
        one = routefile.resolve_dispatch(
            prefs, role="review", profile="review-deep",
            author_families={"OpenAI"}, author_routes={"codex/gpt-6.2-sol/medium"},
        )
        self.assertEqual((one.ok, one.route, one.review_independence, one.same_family_fallback),
                         (True, "antigravity/gemini-4-neon/high", "cross_provider_fallback", None))
        # Narrow profile with only author-family routes still falls back (no reviewer_same_family).
        narrow = routefile.resolve_dispatch(
            prefs, role="review", profile="review-codex",
            author_families={"OpenAI", "Anthropic"},
        )
        self.assertEqual((narrow.ok, narrow.route, narrow.review_independence),
                         (True, "codex/gpt-6.2-sol/high", "same_family_fallback"))
        self.assertEqual(narrow.same_family_fallback["unusable_routes"], [])

    def test_review_same_family_quota_fallback_and_boundaries(self):
        from datetime import datetime, timezone
        base = (
            "schema: pod/v2\n"
            "routes:\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high claude/claude-opus-5-5/high\n"
        )
        # 1. Both families available -> cross-family, no fallback reason.
        both = routefile.load(self.write_routes(base))
        codex_cross = routefile.resolve_dispatch(both, role="review", author_families={"OpenAI"})
        self.assertEqual((codex_cross.ok, codex_cross.route, codex_cross.review_independence,
                          codex_cross.review_fallback_reason),
                         (True, "antigravity/gemini-4-neon/high", "cross_provider_fallback", None))
        neon_cross = routefile.resolve_dispatch(both, role="review", author_families={"Google"})
        self.assertEqual((neon_cross.ok, neon_cross.route, neon_cross.review_independence,
                          neon_cross.review_fallback_reason),
                         (True, "codex/gpt-6.1-terra/high", "cross_provider", None))

        # 2. Codex author with antigravity paused -> Codex reviewer tagged same_family_fallback with quota reason.
        agy_paused = routefile.load(self.write_routes(
            base + "paused_agents:\n  antigravity: quota_exhausted until=2026-11-27T08:00:00Z\n"
        ))
        t_during = datetime(2026, 11, 27, 4, 0, tzinfo=timezone.utc)
        t_after = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
        fb_codex = routefile.resolve_dispatch(agy_paused, role="review", author_families={"OpenAI"}, now=t_during)
        self.assertEqual((fb_codex.ok, fb_codex.route, fb_codex.review_independence),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback"))
        self.assertIsNotNone(fb_codex.review_fallback_reason)
        self.assertIn("antigravity", fb_codex.review_fallback_reason)
        self.assertIn("paused", fb_codex.review_fallback_reason)
        self.assertEqual(fb_codex.same_family_fallback["unusable_routes"][0]["reason"], "quota")
        # Decision trace does not show the chosen fallback route as both skipped and selected.
        self.assertFalse(any(step.route == fb_codex.route and step.status == "skipped" for step in fb_codex.trace))
        self.assertTrue(any(step.route == fb_codex.route and step.status == "selected" for step in fb_codex.trace))
        # Once the pause expires, new reviews return to cross-family.
        returned = routefile.resolve_dispatch(agy_paused, role="review", author_families={"OpenAI"}, now=t_after)
        self.assertEqual((returned.ok, returned.route, returned.review_independence, returned.review_fallback_reason),
                         (True, "antigravity/gemini-4-neon/high", "cross_provider_fallback", None))

        # 3. Pool-level soft-drain also triggers same_family_fallback with quota reason.
        pool_drained = routefile.load(self.write_routes(
            base + "soft_drained_agents:\n  agy-gemini: quota_low\n"
        ))
        fb_pool = routefile.resolve_dispatch(pool_drained, role="review", author_families={"OpenAI"})
        self.assertEqual((fb_pool.ok, fb_pool.route, fb_pool.review_independence),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback"))
        self.assertIn("agy-gemini", fb_pool.review_fallback_reason)
        self.assertIn("soft-drained", fb_pool.review_fallback_reason)
        self.assertEqual(fb_pool.same_family_fallback["unusable_routes"][0]["reason"], "quota")

        # 4. Neon (antigravity) author with codex paused -> antigravity reviewer tagged same_family_fallback.
        codex_paused = routefile.load(self.write_routes(base + "paused_agents: [codex]\n"))
        fb_neon = routefile.resolve_dispatch(codex_paused, role="review", author_families={"Google"})
        self.assertEqual((fb_neon.ok, fb_neon.route, fb_neon.review_independence),
                         (True, "antigravity/gemini-4-neon/high", "same_family_fallback"))
        self.assertIn("codex", fb_neon.review_fallback_reason)
        self.assertEqual(fb_neon.same_family_fallback["unusable_routes"][0]["reason"], "paused")

        # 5. Author-family route paused too -> no_eligible_route; Claude is never chosen on normal chain.
        both_paused = routefile.load(self.write_routes(base + "paused_agents: [codex, antigravity]\n"))
        for authors in ({"OpenAI"}, {"Google"}):
            with self.subTest(authors=authors):
                refused = routefile.resolve_dispatch(both_paused, role="review", author_families=authors)
                self.assertEqual((refused.ok, refused.error_code, refused.route),
                                 (False, "no_eligible_route", None))

        # 6. Preserved 0.23.2 review-fast config with Anthropic author and all non-Anthropic routes paused:
        #    normal-chain last fallback picks the first eligible Claude route with tag claude_last_fallback
        #    and notes same family in its reason; review_agents still gates native claude.
        preserved_0232 = (
            "schema: pod/v2\n"
            "routes:\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  antigravity/claude-sonnet-5-5/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  claude/claude-sonnet-5-5/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "paused_agents: [codex, agy-gemini]\n"
            "profiles:\n"
            "  review-fast: review codex/gpt-6.1-terra/high codex/gpt-6.2-sol/high antigravity/claude-sonnet-5-5/high antigravity/gemini-4-neon/high claude/claude-sonnet-5-5/high\n"
        )
        agy_claude_fb = routefile.resolve_dispatch(
            routefile.load(self.write_routes(preserved_0232)), role="review", author_families={"Anthropic"}
        )
        self.assertEqual((agy_claude_fb.ok, agy_claude_fb.route, agy_claude_fb.review_independence),
                         (True, "antigravity/claude-sonnet-5-5/high", "claude_last_fallback"))
        self.assertIn("same family", agy_claude_fb.review_fallback_reason)
        self.assertIsNotNone(agy_claude_fb.claude_last_fallback)
        native_only_claude = routefile.resolve_dispatch(
            routefile.load(self.write_routes(
                preserved_0232.replace("antigravity/claude-sonnet-5-5/high: enabled",
                                       "antigravity/claude-sonnet-5-5/high: disabled")
            )),
            role="review", author_families={"Anthropic"},
        )
        self.assertEqual((native_only_claude.ok, native_only_claude.route, native_only_claude.review_independence),
                         (True, "claude/claude-sonnet-5-5/high", "claude_last_fallback"))
        self.assertIn("same family", native_only_claude.review_fallback_reason)
        disallowed_native = routefile.resolve_dispatch(
            routefile.load(self.write_routes(
                preserved_0232.replace("antigravity/claude-sonnet-5-5/high: enabled",
                                       "antigravity/claude-sonnet-5-5/high: disabled")
                .replace("review_agents: [codex, antigravity, claude]", "review_agents: [codex, antigravity]")
            )),
            role="review", author_families={"Anthropic"},
        )
        self.assertEqual((disallowed_native.ok, disallowed_native.error_code, disallowed_native.route),
                         (False, "no_eligible_route", None))

        # 7. Non-quota holds (maintenance, drained, disabled, excluded) ALSO fall back to same-family with exact reasons.
        for hold_cfg, expected_reason in (
            ("paused_agents:\n  antigravity: scheduled maintenance\n", "paused"),
            ("soft_drained_agents:\n  agy-gemini: scheduled maintenance\n", "drained"),
            ("paused_agents: [antigravity]\n", "paused"),
            ("paused_agents:\n  antigravity: out of quota\n", "quota"),
            ("paused_agents:\n  antigravity: rate_limit\n", "quota"),
            ("soft_drained_agents:\n  agy-gemini: weekly_10pct\n", "quota"),
        ):
            with self.subTest(hold_cfg=hold_cfg):
                ok_fb = routefile.resolve_dispatch(
                    routefile.load(self.write_routes(base + hold_cfg)), role="review", author_families={"OpenAI"}
                )
                self.assertEqual((ok_fb.ok, ok_fb.route, ok_fb.review_independence),
                                 (True, "codex/gpt-6.1-terra/high", "same_family_fallback"))
                self.assertEqual(ok_fb.same_family_fallback["unusable_routes"][0]["reason"], expected_reason)

        # 8. When one non-Claude independent route stays usable alongside a held one, stay cross-family.
        usable_other_cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  other/model/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity, other]\n"
            "paused_agents:\n"
            "  agy-gemini: quota\n"
            "profiles:\n"
            "  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high other/model/high\n"
        )
        usable_other = routefile.resolve_dispatch(
            routefile.load(self.write_routes(usable_other_cfg)), role="review", author_families={"OpenAI"}
        )
        self.assertEqual((usable_other.ok, usable_other.route, usable_other.review_independence,
                          usable_other.review_fallback_reason),
                         (True, "other/model/high", "cross_provider_fallback", None))

        # 9. Disabled or excluded other-family routes fall back same-family (reason: not_allowed); Pin keeps reviewer_same_family.
        agy_disabled = routefile.load(self.write_routes(
            base.replace("antigravity/gemini-4-neon/high: enabled", "antigravity/gemini-4-neon/high: disabled")
        ))
        dis_fb = routefile.resolve_dispatch(agy_disabled, role="review", author_families={"OpenAI"})
        self.assertEqual((dis_fb.ok, dis_fb.route, dis_fb.review_independence),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback"))
        self.assertEqual(dis_fb.same_family_fallback["unusable_routes"][0]["reason"], "not_allowed")
        excl_fb = routefile.resolve_dispatch(both, role="review", author_families={"OpenAI"},
                                             exclude_agents=["antigravity"])
        self.assertEqual((excl_fb.ok, excl_fb.route, excl_fb.review_independence),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback"))
        self.assertEqual(excl_fb.same_family_fallback["unusable_routes"][0]["reason"], "not_allowed")
        pinned_codex = routefile.load(self.write_routes(
            base.replace("pinned: null", "pinned: codex/gpt-6.1-terra/high") + "paused_agents: [antigravity]\n"
        ))
        self.assertEqual(
            routefile.resolve_dispatch(pinned_codex, role="review", author_families={"OpenAI"}).error_code,
            "reviewer_same_family",
        )

    def test_same_family_fallback_covers_mixed_authors_and_held_families_in_one_path(self):
        base = (
            "schema: pod/v2\n"
            "routes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  review-deep: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high\n"
        )
        mixed = {"Google", "OpenAI"}
        for drain, expected_reason in (
            ("soft_drained_agents:\n  agy-gemini: quota exhausted\n", "quota"),
            ("paused_agents: [antigravity]\n", "paused"),
            ("", "authored"),
            ("soft_drained_agents:\n  agy-gemini: scheduled maintenance\n", "drained"),
        ):
            with self.subTest(drain=drain):
                prefs = routefile.load(self.write_routes(base + drain))
                res = routefile.resolve_dispatch(prefs, role="review", profile="review-deep", author_families=mixed)
                self.assertEqual((res.ok, res.route, res.review_independence),
                                 (True, "codex/gpt-6.2-sol/high", "same_family_fallback"))
                self.assertEqual(res.same_family_fallback["unusable_routes"][0]["reason"], expected_reason)
        # Reverse: drained Codex lets Gemini review as same_family_fallback.
        reverse = routefile.resolve_dispatch(routefile.load(self.write_routes(
            base + "soft_drained_agents:\n  codex: quota exhausted\n")), role="review", profile="review-deep",
            author_families=mixed)
        self.assertEqual((reverse.ok, reverse.route, reverse.review_independence),
                         (True, "antigravity/gemini-4-neon/high", "same_family_fallback"))
        self.assertEqual(reverse.same_family_fallback["unusable_routes"][0]["reason"], "quota")

    def test_reviewer_remediation_hint_only_names_eligible_routes(self):
        base = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/ultra: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
        )
        # 1. Unsupported effort: skips antigravity/gemini-4-neon/ultra, suggests codex/gpt-6.2-sol/high.
        prefs = routefile.load(self.write_routes(base))
        res = routefile.resolve_dispatch(prefs, role="review", route="claude/claude-opus-5-5/high", reason="try")
        self.assertEqual(res.error_code, "reviewer_agent_not_allowed")
        self.assertNotIn("antigravity/gemini-4-neon/ultra", res.error_fix)
        self.assertIn("codex/gpt-6.2-sol/high", res.error_fix)
        self.assertTrue(routefile.resolve_dispatch(prefs, role="review", route="codex/gpt-6.2-sol/high", reason="hint").ok)

        # 2. Paused or soft-drained pool: skips held codex, suggests antigravity/gemini-4-neon/high.
        for hold_block in ("paused_agents:\n  codex: quota\n", "soft_drained_agents:\n  codex: quota\n"):
            with self.subTest(hold=hold_block.strip()):
                held = routefile.load(self.write_routes(base + hold_block))
                res = routefile.resolve_dispatch(held, role="review", route="claude/claude-opus-5-5/high", reason="try")
                self.assertEqual(res.error_code, "reviewer_agent_not_allowed")
                self.assertNotIn("codex/gpt-6.2-sol/high", res.error_fix)
                self.assertIn("antigravity/gemini-4-neon/high", res.error_fix)
                self.assertTrue(routefile.resolve_dispatch(
                    held, role="review", route="antigravity/gemini-4-neon/high", reason="hint").ok)

        # 3. Excluded by --exclude-agent: skips excluded codex, suggests antigravity/gemini-4-neon/high.
        res = routefile.resolve_dispatch(prefs, role="review", route="claude/claude-opus-5-5/high", reason="try",
                                         exclude_agents=["codex"])
        self.assertEqual(res.error_code, "reviewer_agent_not_allowed")
        self.assertNotIn("codex/gpt-6.2-sol/high", res.error_fix)
        self.assertIn("antigravity/gemini-4-neon/high", res.error_fix)
        self.assertTrue(routefile.resolve_dispatch(
            prefs, role="review", route="antigravity/gemini-4-neon/high", reason="hint",
            exclude_agents=["codex"]).ok)

        # 4. Role hold on review: hint never names any route.
        role_held = routefile.load(self.write_routes(base + "role_holds:\n  review: owner=ce-dev-quota\n"))
        fix = routefile._review_disallowed_fix(role_held)
        self.assertNotIn("--route", fix)
        self.assertNotIn("codex/gpt-6.2-sol/high", fix)
        self.assertNotIn("antigravity/gemini-4-neon/high", fix)

        # 5. No eligible route remains (all allowed routes ineligible via effort/hold/exclusion): non-specific remedy.
        none_left = routefile.load(self.write_routes(
            base + "paused_agents:\n  codex: quota\nsoft_drained_agents:\n  agy-gemini: quota\n"))
        res = routefile.resolve_dispatch(none_left, role="review", route="claude/claude-opus-5-5/high", reason="try")
        self.assertEqual(res.error_code, "reviewer_agent_not_allowed")
        self.assertNotIn("--route", res.error_fix)
        self.assertNotIn("antigravity/gemini-4-neon/ultra", res.error_fix)
        self.assertNotIn("codex/gpt-6.2-sol/high", res.error_fix)
        self.assertNotIn("antigravity/gemini-4-neon/high", res.error_fix)
        self.assertIn("wait for a pool", res.error_fix)

        # Same with a disallowed Pin when no allowed route is eligible: mentions Pin and gives no refused route.
        pinned_none = routefile.load(self.write_routes(
            base.replace("pinned: null", "pinned: claude/claude-opus-5-5/high")
            + "paused_agents:\n  codex: quota\nsoft_drained_agents:\n  agy-gemini: quota\n"))
        res_pin = routefile.resolve_dispatch(pinned_none, role="review")
        self.assertEqual(res_pin.error_code, "reviewer_agent_not_allowed")
        self.assertNotIn("--route", res_pin.error_fix)
        self.assertIn("Pin", res_pin.error_fix)
        self.assertIn("wait for a pool", res_pin.error_fix)

    def test_legacy_yamlsubset_scalar_contract_unchanged(self):
        # Configs written before overlays, with literal backslash sequences and doubled single quotes, parse the same as before.
        from pod import yamlsubset
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "preferred: null\n"
            "pinned: null\n"
            "authorization_verifier:\n"
            "  - /usr/local/bin/verify\n"
            '  - "--fmt=a\\nb\\\\c"\n'
            "  - 'don''t'\n"
            "role_holds:\n"
            '  implement: "owner=alice see \\n literal"\n'
        )
        prefs = routefile.load(self.write_routes(cfg))
        self.assertEqual((prefs.status, prefs.problem), ("ok", None))
        self.assertEqual(prefs.authorization_verifier, ["/usr/local/bin/verify", r"--fmt=a\nb\\c", "don''t"])
        self.assertEqual(prefs.role_holds["implement"].reason, r"see \n literal")
        self.assertEqual(yamlsubset.scalar(r'"a\nb"'), r"a\nb")
        self.assertEqual(yamlsubset.scalar("'a''b'"), "a''b")
        self.assertEqual(yamlsubset._unquote(r'"k\nv"'), r"k\nv")
        # strip_comment does not treat `\"` as an escape, as before.
        self.assertEqual(yamlsubset.strip_comment('key: "foo\\" # trailing'), 'key: "foo\\"')

    def test_overlay_parsing_validation_and_not_yet_supported_refusals(self):
        base = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "preferred: null\npinned: null\n"
            "profiles:\n"
            "  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.2-sol/medium\n"
        )
        valid = base + (
            "overlays:\n"
            "  - name: codex-first\n"
            "    kind: profile\n"
            "    scope: host\n"
            "    until: manual\n"
            '    reason: "quota # switch"\n'
            '    words: "Codex  first until \'normal standards\'"\n'
            "    source: card-42\n"
            "    set_by: alice\n"
            "    set_at: 2026-12-02T22:00:00Z\n"
            "    change:\n"
            "      build-fast: codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium\n"
        )
        prefs = routefile.load(self.write_routes(valid))
        self.assertEqual((prefs.status, prefs.problem), ("ok", None))
        self.assertEqual(len(prefs.overlays), 1)
        ov = prefs.overlays[0]
        self.assertTrue(ov.active)
        # Verbatim preservation: repeated spaces and single quotes stay exact.
        self.assertEqual(ov.words, "Codex  first until 'normal standards'")
        self.assertEqual(ov.reason, "quota # switch")
        self.assertEqual(ov.source, "card-42")
        self.assertEqual(ov.change, {"build-fast": ("codex/gpt-6.2-sol/medium", "antigravity/gemini-4-neon/medium")})

        # Empty inline overlays: [] and ended_overlays: [] are valid.
        for empty in ("overlays: []\nended_overlays: []\n", "overlays: null\nended_overlays: null\n"):
            p = routefile.load(self.write_routes(base + empty))
            self.assertEqual((p.status, p.overlays, p.ended_overlays), ("ok", [], []))

        # Ended overlays live in ended_overlays (profiles need not still exist).
        with_ended = base + (
            "ended_overlays:\n"
            "  - name: old-ov\n"
            "    kind: profile\n"
            "    scope: host\n"
            "    until: manual\n"
            '    words: "old"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-02T20:00:00Z\n"
            "    ended_by: bob\n"
            "    ended_at: 2026-12-02T20:30:00Z\n"
            '    ended_words: "done"\n'
            "    change:\n"
            "      removed-profile: codex/gpt-6.2-sol/medium\n"
        )
        pe = routefile.load(self.write_routes(with_ended))
        self.assertEqual((pe.status, len(pe.overlays), len(pe.ended_overlays)), ("ok", 0, 1))
        self.assertEqual((pe.ended_overlays[0].name, pe.ended_overlays[0].ended_by), ("old-ov", "bob"))

        # Slice (d): valid strict time:ISO (normalized to UTC Z) and reset:POOL parse cleanly; malformed values fail closed.
        timed_z = routefile.load_raw(self.write_routes(valid.replace("until: manual", "until: time:2026-12-03T00:00:00Z")))
        self.assertEqual((timed_z.status, timed_z.problem), ("ok", None))
        self.assertEqual(timed_z.overlays[0].until, "time:2026-12-03T00:00:00Z")
        timed_tz = routefile.load_raw(self.write_routes(valid.replace("until: manual", "until: time:2026-12-03T08:30:45+08:00")))
        self.assertEqual((timed_tz.status, timed_tz.problem), ("ok", None))
        self.assertEqual(timed_tz.overlays[0].until, "time:2026-12-03T00:30:45Z")
        timed_neg = routefile.load_raw(self.write_routes(valid.replace("until: manual", "until: time:2026-12-03T00:00:00-23:59")))
        self.assertEqual((timed_neg.status, timed_neg.problem), ("ok", None))
        self.assertEqual(timed_neg.overlays[0].until, "time:2026-12-03T23:59:00Z")
        reset_ok = routefile.load_raw(self.write_routes(valid.replace("until: manual", "until: reset:claude-max")))
        self.assertEqual((reset_ok.status, reset_ok.problem), ("ok", None))
        self.assertEqual(reset_ok.overlays[0].until, "reset:claude-max")
        for bad_until in (
            "until: time:",
            "until: time:not-a-timestamp",
            "until: time:2026-12-03T00:00:00",
            "until: time:2026-12-03",
            "until: time:2026-12-03Q00:00:00Z",
            "until: time:2026-12-03t00:00:00Z",
            "until: time:2026-12-03T00:00:00z",
            "until: 'time:2026-12-03 00:00:00Z'",
            "until: time:2026-12-03T00:00:00.900Z",
            "until: time:2026-12-03T00:00:00.000+08:00",
            "until: time:2026-12-03T00:00:00+00:60",
            "until: time:2026-12-03T00:00:00+24:00",
            "until: time:2026-12-03T00:00:00-24:00",
            "until: time:2026-12-03T00:00:00+0800",
            "until: reset:",
            "until: reset:Codex",
            "until: reset:1pool",
            "until: reset:codex.pool",
            "until: reset:codex/sub",
        ):
            with self.subTest(bad_until=bad_until):
                entry = valid.replace("until: manual", bad_until)
                bad = routefile.load_raw(self.write_routes(entry))
                self.assertEqual(bad.status, "invalid")

        # Pool holds keep main's ISO parser so fractional-second `until=` expiries still load.
        with_frac_holds = (
            valid
            + "paused_agents:\n"
            + "  codex: quota until=2026-11-26T04:00:00.500Z\n"
            + "soft_drained_agents:\n"
            + "  agy-gemini: low until=2026-11-26T12:00:00.250+08:00\n"
        )
        frac = routefile.load_raw(self.write_routes(with_frac_holds))
        self.assertEqual((frac.status, frac.problem), ("ok", None))
        self.assertEqual(frac.paused_meta["codex"].until, "2026-11-26T04:00:00Z")
        self.assertEqual(frac.soft_drained_meta["agy-gemini"].until, "2026-11-26T04:00:00Z")

        # Slice (c): valid objective:ID scope, closed:objective:ID until, and set_run/set_handle parse cleanly;
        # malformed objective scopes and closed: conditions fail closed.
        scoped_valid = (
            valid.replace("scope: host", "scope: objective:issue-42")
            .replace("until: manual", "until: closed:objective:issue-42")
            .replace("    set_at: 2026-12-02T22:00:00Z\n",
                     "    set_at: 2026-12-02T22:00:00Z\n    set_run: run_7\n    set_handle: term_coord\n")
        )
        ps = routefile.load(self.write_routes(scoped_valid))
        self.assertEqual((ps.status, ps.problem), ("ok", None))
        self.assertEqual(
            (ps.overlays[0].scope, ps.overlays[0].until, ps.overlays[0].set_run, ps.overlays[0].set_handle),
            ("objective:issue-42", "closed:objective:issue-42", "run_7", "term_coord"),
        )
        as_dict = routefile.overlay_as_dict(ps.overlays[0])
        self.assertEqual((as_dict["set_run"], as_dict["set_handle"]), ("run_7", "term_coord"))
        for bad_line in (
            "scope: objective:",
            "scope: objective:UPPER",
            "scope: objective:repo/issue-1",
            "until: closed:",
            "until: closed:issue-42",
            "until: closed:objective:",
            "until: closed:objective:UPPER",
        ):
            with self.subTest(bad_line=bad_line):
                entry = (
                    valid.replace("scope: host", bad_line) if bad_line.startswith("scope:") else
                    valid.replace("until: manual", bad_line)
                )
                self.assertEqual(routefile.load(self.write_routes(entry)).status, "invalid")

        # Valid review-family overlay (active and ended) parses cleanly; malformed change fails closed.
        valid_rf = base + (
            "overlays:\n"
            "  - name: codex-reviews\n"
            "    kind: review-family\n"
            "    scope: host\n"
            "    until: manual\n"
            '    reason: "same family"\n'
            '    words: "builders and reviews should also be on codex"\n'
            "    source: card-99\n"
            "    set_by: alice\n"
            "    set_at: 2026-12-02T22:00:00Z\n"
            "    change:\n"
            "      - codex\n"
            "      - antigravity\n"
            "ended_overlays:\n"
            "  - name: old-rf\n"
            "    kind: review-family\n"
            "    scope: host\n"
            "    until: manual\n"
            '    words: "done"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-02T20:00:00Z\n"
            "    ended_by: bob\n"
            "    ended_at: 2026-12-02T20:30:00Z\n"
            '    ended_words: "revert"\n'
            "    change:\n"
            "      - codex\n"
        )
        prf = routefile.load(self.write_routes(valid_rf))
        self.assertEqual((prf.status, prf.problem), ("ok", None))
        self.assertEqual(len(prf.overlays), 1)
        self.assertEqual((prf.overlays[0].kind, prf.overlays[0].change), ("review-family", ("codex", "antigravity")))
        self.assertEqual((prf.ended_overlays[0].kind, prf.ended_overlays[0].change), ("review-family", ("codex",)))
        for label, bad_rf in (
            ("mapping change on review-family", valid.replace("kind: profile", "kind: review-family")),
            ("list change on profile", valid_rf.replace("kind: review-family", "kind: profile")),
            ("empty list change", valid_rf.replace("      - codex\n      - antigravity\n", "").replace("    change:\n", "    change: []\n")),
            ("invalid agent name", valid_rf.replace("      - antigravity\n", "      - Codex\n")),
            ("route instead of agent", valid_rf.replace("      - antigravity\n", "      - codex/gpt-6.2-sol/high\n")),
            ("duplicate agent", valid_rf.replace("      - antigravity\n", "      - codex\n")),
        ):
            with self.subTest(bad_rf=label):
                bad = routefile.load(self.write_routes(bad_rf))
                self.assertEqual((bad.status, bad.overlays), ("invalid", []))

        # Overlay specs take routes only; role, +mcp and browser options are refused.
        for bad_spec in (
            "implement codex/gpt-6.2-sol/medium",
            "implement+mcp codex/gpt-6.2-sol/medium",
            "implement+mcp:full codex/gpt-6.2-sol/medium",
            "+mcp:readonly codex/gpt-6.2-sol/medium",
            "full codex/gpt-6.2-sol/medium",
            "browser:full codex/gpt-6.2-sol/medium",
        ):
            with self.subTest(spec=bad_spec):
                mutated = valid.replace("build-fast: codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium",
                                        f"build-fast: {bad_spec}")
                bad = routefile.load(self.write_routes(mutated))
                self.assertEqual(bad.status, "invalid")
                self.assertIn("base profile controls", bad.problem)

        # Invalid records fail closed.
        for label, mutated in (
            ("missing words", valid.replace('    words: "Codex  first until \'normal standards\'"\n', "")),
            ("empty words", valid.replace('    words: "Codex  first until \'normal standards\'"\n', '    words: "   "\n')),
            ("too long words", valid.replace('    words: "Codex  first until \'normal standards\'"\n',
                                             f'    words: "{"x" * 2001}"\n')),
            ("unknown profile", valid.replace("build-fast: codex", "missing-prof: codex")),
            ("ended field inside active overlays", valid.replace("    set_at: 2026-12-02T22:00:00Z\n",
                                                                 "    set_at: 2026-12-02T22:00:00Z\n    ended_at: 2026-12-02T23:00:00Z\n    ended_by: alice\n")),
            ("active entry inside ended_overlays", base + (
                "ended_overlays:\n"
                "  - name: no-end\n    kind: profile\n    scope: host\n    until: manual\n"
                '    words: "x"\n    set_by: alice\n    set_at: 2026-12-02T22:00:00Z\n'
                "    change:\n      build-fast: codex/gpt-6.2-sol/medium\n"
            )),
            ("duplicate active name", valid + (
                "  - name: codex-first\n    kind: profile\n    scope: host\n    until: manual\n"
                '    words: "again"\n    set_by: alice\n    set_at: 2026-12-02T22:05:00Z\n'
                "    change:\n      build-fast: codex/gpt-6.2-sol/medium\n"
            )),
            ("unknown field", valid.replace("    source: card-42\n", "    source: card-42\n    extra: nope\n")),
        ):
            with self.subTest(label=label):
                bad = routefile.load(self.write_routes(mutated))
                self.assertEqual((bad.status, bad.overlays), ("invalid", []))

    def test_overlay_substitution_precedence_and_temporary_view(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/low: enabled\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/claude-sonnet-5-5/high: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  claude/claude-sonnet-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "max_active_workers: 4\n"
            "max_active_workers_by_role:\n"
            "  implement: 2\n"
            "paused_agents:\n"
            "  agy-gemini: owner=quota-mon quota_low ttl=600 until=2026-12-02T23:00:00Z\n"
            "  codex: owner=quota-mon manual_hold\n"
            "  expired-pool: owner=quota-mon old ttl=60 until=2026-12-02T21:00:00Z\n"
            "soft_drained_agents:\n"
            "  agy-claude: owner=quota-mon keep_bonus_pool ttl=1800 until=2026-12-02T23:30:00Z\n"
            "  other-pool: until=2026-12-02T23:45:00Z\n"
            "role_holds:\n"
            "  review: owner=alice maintenance\n"
            "profiles:\n"
            "  scout: investigate+mcp:full antigravity/gemini-4-neon/low codex/gpt-6.2-sol/medium\n"
            "  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.2-sol/medium\n"
            "overlays:\n"
            "  - name: first-ov\n"
            "    kind: profile\n"
            "    scope: host\n"
            "    until: manual\n"
            '    words: "first"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-02T22:00:00Z\n"
            "    change:\n"
            "      build-fast: codex/gpt-6.2-sol/medium\n"
            "      scout: codex/gpt-6.2-sol/medium\n"
            "  - name: second-ov\n"
            "    kind: profile\n"
            "    scope: host\n"
            "    until: manual\n"
            '    reason: "prefer high"\n'
            '    words: "second wins"\n'
            "    set_by: bob\n"
            "    set_at: 2026-12-02T22:10:00Z\n"
            "    change:\n"
            "      build-fast: codex/gpt-6.2-sol/high\n"
            "ended_overlays:\n"
            "  - name: ended-old\n"
            "    kind: profile\n"
            "    scope: host\n"
            "    until: manual\n"
            '    words: "old"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-02T20:00:00Z\n"
            "    ended_by: alice\n"
            "    ended_at: 2026-12-02T20:30:00Z\n"
            '    ended_words: "done"\n'
            "    change:\n"
            "      build-fast: claude/claude-sonnet-5-5/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        self.assertEqual(prefs.status, "ok", prefs.problem)
        now = datetime(2026, 12, 2, 22, 15, tzinfo=timezone.utc)
        # Last set wins per profile; base mcp and browser_scope stay intact on scout.
        eff = routefile.effective_profiles(prefs)
        self.assertEqual(eff["build-fast"].routes, ("codex/gpt-6.2-sol/high",))
        self.assertEqual(eff["scout"].routes, ("codex/gpt-6.2-sol/medium",))
        self.assertTrue(eff["scout"].mcp)
        self.assertEqual(eff["scout"].browser_scope, "full")
        # Base profiles are untouched.
        self.assertEqual(prefs.profiles["build-fast"].routes,
                         ("antigravity/gemini-4-neon/medium", "codex/gpt-6.2-sol/medium"))
        # resolve_dispatch picks the winning overlay route (unpause codex first for this check).
        unpaused_cfg = cfg.replace("  codex: owner=quota-mon manual_hold\n", "")
        unpaused_prefs = routefile.load(self.write_routes(unpaused_cfg))
        res = routefile.resolve_dispatch(unpaused_prefs, profile="build-fast", now=now)
        self.assertTrue(res.ok)
        self.assertEqual(res.route, "codex/gpt-6.2-sol/high")
        # Existing mechanisms still apply on top: Pin beats overlay, role hold beats overlay, implement exclusions still refuse.
        pinned_prefs = routefile.load(self.write_routes(unpaused_cfg.replace("pinned: null", "pinned: claude/claude-sonnet-5-5/high")))
        self.assertEqual(routefile.resolve_dispatch(pinned_prefs, profile="build-fast", now=now).route,
                         "claude/claude-sonnet-5-5/high")
        self.assertEqual(routefile.resolve_dispatch(unpaused_prefs, role="review", now=now).error_code, "role_held")
        self.assertEqual(routefile.resolve_dispatch(unpaused_prefs, profile="build-fast", exclude_agents=["codex"], now=now).error_code,
                         "exclude_agent_implement")
        # routing_policy keeps profiles=effective and does NOT repeat base_profiles, overlays or temporary.
        policy = routefile.routing_policy(prefs, now=now)
        self.assertEqual(policy["profiles"]["build-fast"]["routes"], ["codex/gpt-6.2-sol/high"])
        for forbidden in ("base_profiles", "overlays", "temporary"):
            self.assertNotIn(forbidden, policy)
        # temporary_view includes active overlays, pauses, drains, role holds, worker caps; derives `since` from until - ttl.
        temp = routefile.temporary_view(prefs, now=now)
        self.assertEqual([item["kind"] for item in temp],
                         ["overlay", "overlay", "pause", "pause", "drain", "drain", "role_hold", "worker_cap", "worker_cap"])
        for item in temp:
            for key in ("what", "scope", "why", "who", "since", "until"):
                self.assertIn(key, item)
        self.assertEqual(temp[1]["why"], "prefer high (second wins)")
        self.assertEqual(temp[2]["what"], "pause agy-gemini")
        self.assertEqual((temp[2]["who"], temp[2]["ttl"], temp[2]["since"]),
                         ("quota-mon", 600, "2026-12-02T22:50:00Z"))
        self.assertEqual((temp[3]["what"], temp[3]["since"]), ("pause codex", None))
        self.assertEqual(temp[4]["what"], "drain agy-claude")
        self.assertEqual((temp[4]["who"], temp[4]["ttl"], temp[4]["since"]),
                         ("quota-mon", 1800, "2026-12-02T23:00:00Z"))
        self.assertEqual((temp[5]["what"], temp[5]["since"]), ("drain other-pool", None))
        self.assertEqual((temp[6]["what"], temp[6]["who"], temp[6]["why"]), ("role hold review", "alice", "maintenance"))
        self.assertEqual((temp[7]["what"], temp[7]["scope"]), ("worker cap 4", "host"))
        self.assertEqual((temp[8]["what"], temp[8]["scope"]), ("worker cap implement=2", "role:implement"))

    def test_review_family_overlay_lifts_only_reviewer_same_family_for_named_agents(self):
        base = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  claude/claude-sonnet-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  review-codex: review codex/gpt-6.1-terra/high codex/gpt-6.2-sol/high\n"
            "  review-mixed: review codex/gpt-6.1-terra/high claude/claude-sonnet-5-5/high\n"
            "  review-both: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high\n"
            "  review-sec: review claude/claude-sonnet-5-5/high\n"
        )
        rf_codex = (
            "overlays:\n"
            "  - name: codex-ok\n"
            "    kind: review-family\n"
            "    scope: host\n"
            "    until: manual\n"
            '    reason: "codex reviews"\n'
            '    words: "codex may review codex"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-02T22:00:00Z\n"
            "    change:\n"
            "      - codex\n"
        )
        rf_claude = rf_codex.replace("codex-ok", "claude-ok").replace("- codex", "- claude")

        # Automatic choice (unpinned) falls back to same-family without needing a review-family overlay.
        prefs_base = routefile.load(self.write_routes(base))
        auto_fb = routefile.resolve_dispatch(prefs_base, profile="review-codex", author_families={"OpenAI"})
        self.assertEqual((auto_fb.ok, auto_fb.route, auto_fb.review_independence, auto_fb.review_family_overlay),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback", None))

        # Does NOT override cross-family selection when an independent reviewer is available.
        prefs_rf = routefile.load(self.write_routes(base + rf_codex))
        cross = routefile.resolve_dispatch(prefs_rf, profile="review-both", author_families={"OpenAI"})
        self.assertEqual((cross.ok, cross.route, cross.review_independence, cross.review_family_overlay),
                         (True, "antigravity/gemini-4-neon/high", "cross_provider_fallback", None))

        # Does NOT override automatic same-family fallback on unpinned profiles.
        quota = routefile.load(self.write_routes(base + "paused_agents:\n  antigravity: quota\n" + rf_codex))
        qres = routefile.resolve_dispatch(quota, profile="review-both", author_families={"OpenAI"})
        self.assertEqual((qres.ok, qres.route, qres.review_independence, qres.review_family_overlay),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback", None))
        self.assertIsNotNone(qres.review_fallback_reason)

        # NEVER lifts reviewer_agent_not_allowed (claude is outside review_agents):
        prefs_cl = routefile.load(self.write_routes(base + rf_claude))
        sec_res = routefile.resolve_dispatch(prefs_cl, profile="review-sec", author_families={"Anthropic"})
        self.assertEqual((sec_res.ok, sec_res.error_code, sec_res.trace[0].code),
                         (False, "no_eligible_route", "reviewer_agent_not_allowed"))
        self.assertEqual(routefile.resolve_dispatch(prefs_cl, role="review", route="claude/claude-sonnet-5-5/high",
                                                    author_families={"Anthropic"}).error_code,
                         "reviewer_agent_not_allowed")

        # Pin path: lifts reviewer_same_family for named agent only; never lifts review_agents or pause.
        pin_base = base.replace("pinned: null", "pinned: codex/gpt-6.1-terra/high")
        self.assertEqual(
            routefile.resolve_dispatch(routefile.load(self.write_routes(pin_base)), role="review",
                                       author_families={"OpenAI"}).error_code,
            "reviewer_same_family",
        )
        pin_codex = routefile.load(self.write_routes(pin_base + rf_codex))
        pres = routefile.resolve_dispatch(pin_codex, role="review", author_families={"OpenAI"})
        self.assertEqual((pres.ok, pres.route, pres.review_independence, pres.review_family_overlay, pres.review_family_overlay_words),
                         (True, "codex/gpt-6.1-terra/high", "same_provider", "codex-ok", "codex may review codex"))
        pin_other = routefile.load(self.write_routes(base.replace("pinned: null", "pinned: antigravity/gemini-4-neon/high") + rf_codex))
        self.assertEqual(routefile.resolve_dispatch(pin_other, role="review", author_families={"Google"}).error_code,
                         "reviewer_same_family")
        pin_disallowed = routefile.load(self.write_routes(base.replace("pinned: null", "pinned: claude/claude-sonnet-5-5/high") + rf_claude))
        self.assertEqual(routefile.resolve_dispatch(pin_disallowed, role="review", author_families={"Anthropic"}).error_code,
                         "reviewer_agent_not_allowed")

        # Role hold, pause, exclude and disable still refuse even with overlay active.
        held_role = routefile.load(self.write_routes(base + "role_holds:\n  review: owner=alice stop\n" + rf_codex))
        self.assertEqual(routefile.resolve_dispatch(held_role, profile="review-codex", author_families={"OpenAI"}).error_code,
                         "role_held")
        self.assertEqual(routefile.resolve_dispatch(prefs_rf, profile="review-codex", author_families={"OpenAI"},
                                                    exclude_agents=["codex"]).error_code,
                         "no_eligible_route")

        # Last set wins per agent across multiple active review-family overlays (on Pin).
        two_rf = pin_base + rf_codex + (
            "  - name: codex-newer\n"
            "    kind: review-family\n"
            "    scope: host\n"
            "    until: manual\n"
            '    words: "newer codex words"\n'
            "    set_by: bob\n"
            "    set_at: 2026-12-02T22:05:00Z\n"
            "    change:\n"
            "      - codex\n"
        )
        prefs_two = routefile.load(self.write_routes(two_rf))
        res_two = routefile.resolve_dispatch(prefs_two, role="review", author_families={"OpenAI"})
        self.assertEqual((res_two.ok, res_two.review_family_overlay, res_two.review_family_overlay_words),
                         (True, "codex-newer", "newer codex words"))

        # temporary_view renders review-family overlay clearly with allowed agents, why, who, since, until.
        temp = routefile.temporary_view(prefs_rf)
        self.assertEqual(len(temp), 1)
        self.assertEqual(temp[0]["kind"], "overlay")
        self.assertEqual(temp[0]["what"], "overlay codex-ok (review-family): allow same-family codex")
        self.assertEqual(temp[0]["why"], "codex reviews (codex may review codex)")
        self.assertEqual((temp[0]["who"], temp[0]["since"], temp[0]["until"]),
                         ("alice", "2026-12-02T22:00:00Z", "manual"))

    def test_objective_overlay_scope_precedence_for_profiles_review_family_and_follow_up(self):
        base = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "  claude/claude-sonnet-5-5/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "profiles:\n"
            "  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.2-sol/medium\n"
            "  review-codex: review codex/gpt-6.1-terra/high\n"
            "  scout: investigate antigravity/gemini-4-neon/medium codex/gpt-6.2-sol/medium\n"
        )
        # Objective overlay set BEFORE a later host overlay STILL beats the host overlay for its objective.
        text = base + (
            "overlays:\n"
            "  - name: obj-686-first\n"
            "    kind: profile\n"
            "    scope: objective:issue-686\n"
            "    until: closed:objective:issue-686\n"
            '    words: "first 686"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-02T22:00:00Z\n"
            "    change:\n"
            "      build-fast: antigravity/gemini-4-neon/medium\n"
            "      scout: claude/claude-sonnet-5-5/high\n"
            "  - name: obj-686-second\n"
            "    kind: profile\n"
            "    scope: objective:issue-686\n"
            "    until: closed:objective:issue-686\n"
            '    words: "686 builders on claude sonnet"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-02T22:01:00Z\n"
            "    change:\n"
            "      build-fast: claude/claude-sonnet-5-5/high\n"
            "  - name: host-later\n"
            "    kind: profile\n"
            "    scope: host\n"
            "    until: manual\n"
            '    words: "codex first host-wide"\n'
            "    set_by: bob\n"
            "    set_at: 2026-12-02T22:02:00Z\n"
            "    change:\n"
            "      build-fast: codex/gpt-6.2-sol/medium\n"
            "  - name: rf-686\n"
            "    kind: review-family\n"
            "    scope: objective:issue-686\n"
            "    until: closed:objective:issue-686\n"
            '    words: "codex reviews on 686"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-02T22:03:00Z\n"
            "    change:\n"
            "      - codex\n"
        )
        prefs = routefile.load(self.write_routes(text))
        self.assertEqual(prefs.status, "ok", prefs.problem)

        # Host-effective view ignores objective overlays; objective-effective applies host then objective (last set wins per scope).
        self.assertEqual(routefile.effective_profiles(prefs)["build-fast"].routes, ("codex/gpt-6.2-sol/medium",))
        self.assertEqual(routefile.routing_policy(prefs)["profiles"]["build-fast"]["routes"], ["codex/gpt-6.2-sol/medium"])
        self.assertEqual(
            routefile.effective_profiles(prefs, objective="issue-686")["build-fast"].routes,
            ("claude/claude-sonnet-5-5/high",),
        )
        self.assertEqual(
            routefile.effective_profiles(prefs, objective="issue-999")["build-fast"].routes,
            ("codex/gpt-6.2-sol/medium",),
        )

        # resolve_dispatch respects objective scope for both profile and review-family overlays.
        self.assertEqual(
            routefile.resolve_dispatch(prefs, profile="build-fast", objective="issue-686").route,
            "claude/claude-sonnet-5-5/high",
        )
        self.assertEqual(
            routefile.resolve_dispatch(prefs, profile="build-fast", objective="issue-999").route,
            "codex/gpt-6.2-sol/medium",
        )
        # Objective-scoped review-family overlay applies on a pinned same-family route for its objective only.
        pinned_prefs = routefile.load(self.write_routes(text.replace("pinned: null", "pinned: codex/gpt-6.1-terra/high")))
        rev_686 = routefile.resolve_dispatch(pinned_prefs, role="review", author_families={"OpenAI"}, objective="issue-686")
        self.assertEqual((rev_686.ok, rev_686.route, rev_686.review_family_overlay),
                         (True, "codex/gpt-6.1-terra/high", "rf-686"))
        rev_999 = routefile.resolve_dispatch(pinned_prefs, role="review", author_families={"OpenAI"}, objective="issue-999")
        self.assertEqual((rev_999.ok, rev_999.error_code), (False, "reviewer_same_family"))

        # check_follow_up enforces objective overlay parity only for that objective.
        with self.assertRaises(PodError) as caught:
            routefile.check_follow_up(prefs, "antigravity/gemini-4-neon/medium", profile="scout", objective="issue-686")
        self.assertEqual(caught.exception.code, "overlay_route_changed")
        routefile.check_follow_up(prefs, "antigravity/gemini-4-neon/medium", profile="scout", objective="issue-999")

        # temporary_view and all_active_overlays include objective overlays with their scope.
        self.assertEqual(
            [(item["name"], item["scope"], item["until"]) for item in routefile.temporary_view(prefs)],
            [
                ("obj-686-first", "objective:issue-686", "closed:objective:issue-686"),
                ("obj-686-second", "objective:issue-686", "closed:objective:issue-686"),
                ("host-later", "host", "manual"),
                ("rf-686", "objective:issue-686", "closed:objective:issue-686"),
            ],
        )

    def test_profile_on_refusal_parses_formats_validates_and_survives_profile_overlay(self):
        spec = ("review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
                "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high")
        prof = routefile.parse_profile("review-deep", spec)
        self.assertEqual(prof.routes, ("codex/gpt-6.2-sol/high", "antigravity/gemini-4-neon/high"))
        self.assertEqual(prof.refusal_routes, ("claude/claude-opus-5-5/high", "antigravity/gemini-4-neon/high"))
        self.assertEqual(routefile.format_profile(prof), spec)
        for bad in (
            "review on-refusal claude/claude-opus-5-5/high",
            "review codex/gpt-6.2-sol/high on-refusal",
            "review codex/gpt-6.2-sol/high on-refusal claude/claude-opus-5-5/high on-refusal antigravity/gemini-4-neon/high",
            "review codex/gpt-6.2-sol/high on-refusal not-a-route",
            "review codex/gpt-6.2-sol/high on-refusal claude/claude-opus-5-5/high claude/claude-opus-5-5/high",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                routefile.parse_profile("review-deep", bad)
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "profiles:\n"
            f"  review-deep: {spec}\n"
            "overlays:\n"
            "  - name: codex-only\n"
            "    kind: profile\n"
            "    scope: host\n"
            "    until: manual\n"
            '    words: "codex only"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-03T00:00:00Z\n"
            "    change:\n"
            "      review-deep: codex/gpt-6.2-sol/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        self.assertEqual(prefs.status, "ok", prefs.problem)
        eff = routefile.effective_profiles(prefs)["review-deep"]
        self.assertEqual(eff.routes, ("codex/gpt-6.2-sol/high",))
        self.assertEqual(eff.refusal_routes, ("claude/claude-opus-5-5/high", "antigravity/gemini-4-neon/high"))
        policy_prof = routefile.routing_policy(prefs)["profiles"]["review-deep"]
        self.assertEqual(policy_prof["routes"], ["codex/gpt-6.2-sol/high"])
        self.assertEqual(policy_prof["refusal_routes"], ["claude/claude-opus-5-5/high", "antigravity/gemini-4-neon/high"])
        self.assertIn("on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high", policy_prof["spec"])

    def test_resolve_dispatch_refusal_hop_policy_and_claude_after_restriction(self):
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.3-astra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  build-deep: implement codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high\n"
            "  review-deep: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
            "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        # Normal refusal hop skips review_agents and picks Claude Opus high in configured order.
        hop = routefile.resolve_dispatch(prefs, profile="review-deep", author_families={"Google"},
                                         refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"})
        self.assertEqual((hop.ok, hop.route, hop.review_independence),
                         (True, "claude/claude-opus-5-5/high", "cross_provider_fallback"))
        # Claude-authored diff (Anthropic) skips Claude -> picks Gemini (cross_provider_fallback).
        claude_auth = routefile.resolve_dispatch(prefs, profile="review-deep", author_families={"Anthropic"},
                                                 refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"})
        self.assertEqual((claude_auth.ok, claude_auth.route, claude_auth.review_independence),
                         (True, "antigravity/gemini-4-neon/high", "cross_provider_fallback"))
        # Claude paused on Google-authored diff -> picks Gemini as same_family_fallback.
        paused_claude = routefile.load(self.write_routes(cfg + "paused_agents: [claude-max]\n"))
        gem_fb = routefile.resolve_dispatch(paused_claude, profile="review-deep", author_families={"Google"},
                                            refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"})
        self.assertEqual((gem_fb.ok, gem_fb.route, gem_fb.review_independence),
                         (True, "antigravity/gemini-4-neon/high", "same_family_fallback"))
        self.assertEqual(gem_fb.same_family_fallback["unusable_routes"][0]["reason"], "paused")
        # Both refusal routes held -> no_eligible_route.
        both_held = routefile.load(self.write_routes(cfg + "paused_agents: [claude-max, agy-gemini]\n"))
        blocked = routefile.resolve_dispatch(both_held, profile="review-deep", author_families={"Google"},
                                             refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"})
        self.assertEqual((blocked.ok, blocked.error_code), (False, "no_eligible_route"))
        # Profile without refusal_routes skips every route on the refused agent.
        build_hop = routefile.resolve_dispatch(prefs, profile="build-deep", refusal_hop=True, refused_agents={"codex"})
        self.assertEqual((build_hop.ok, build_hop.route), (True, "antigravity/gemini-4-neon/high"))
        self.assertEqual([step.code for step in build_hop.trace], ["provider_refusal", "provider_refusal", "selected"])
        # allow_claude_exception=False keeps Claude closed while opening non-Claude routes.
        no_claude = routefile.resolve_dispatch(prefs, role="review", route="claude/claude-opus-5-5/high", reason="r",
                                               allow_review_exception=True, allow_claude_exception=False)
        self.assertEqual((no_claude.ok, no_claude.error_code), (False, "reviewer_agent_not_allowed"))
        with_claude = routefile.resolve_dispatch(prefs, role="review", route="claude/claude-opus-5-5/high", reason="r",
                                                 allow_review_exception=True, allow_claude_exception=True)
        self.assertEqual((with_claude.ok, with_claude.route), (True, "claude/claude-opus-5-5/high"))

    def test_r4_anthropic_review_routes_require_words_and_refusal_hop_edge_rules(self):
        cfg = (
            "schema: pod/v2\n"
            "routes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.3-astra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  build-deep: implement codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high\n"
            "  review-deep: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
            "on-refusal antigravity/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
        )
        # a2.1: Outside R3, any Anthropic-family review route (claude/* or antigravity/claude-*) requires --words,
        # whether review_agents is [codex, antigravity], [codex, antigravity, claude], or [], and across --route / Pin / chain.
        for ra_line in ("review_agents: [codex, antigravity]\n", "review_agents: [codex, antigravity, claude]\n", "review_agents: []\n"):
            base_cfg = cfg.replace("review_agents: [codex, antigravity]\n", ra_line)
            prefs = routefile.load(self.write_routes(base_cfg))
            for claude_route in ("claude/claude-opus-5-5/high", "antigravity/claude-opus-5-5/high"):
                with self.subTest(ra=ra_line.strip(), route=claude_route):
                    blocked = routefile.resolve_dispatch(prefs, profile="review-deep", route=claude_route, reason="r")
                    self.assertEqual((blocked.ok, blocked.error_code), (False, "reviewer_agent_not_allowed"))
                    after_blocked = routefile.resolve_dispatch(
                        prefs, profile="review-deep", route=claude_route, reason="r",
                        allow_review_exception=True, allow_claude_exception=False,
                    )
                    self.assertEqual((after_blocked.ok, after_blocked.error_code), (False, "reviewer_agent_not_allowed"))
                    words_ok = routefile.resolve_dispatch(
                        prefs, profile="review-deep", route=claude_route, reason="r",
                        allow_review_exception=True, allow_claude_exception=True,
                    )
                    self.assertEqual((words_ok.ok, words_ok.route), (True, claude_route))
                    pin_prefs = routefile.load(self.write_routes(base_cfg.replace("pinned: null", f"pinned: {claude_route}")))
                    pin_blocked = routefile.resolve_dispatch(pin_prefs, profile="review-deep")
                    self.assertEqual((pin_blocked.ok, pin_blocked.error_code), (False, "reviewer_agent_not_allowed"))
                    pin_words = routefile.resolve_dispatch(pin_prefs, profile="review-deep",
                                                           allow_review_exception=True, allow_claude_exception=True)
                    self.assertEqual((pin_words.ok, pin_words.route), (True, claude_route))

        # Inside a refusal hop, prefer non-author family; if none usable, Anthropic route is allowed as same_family_fallback with no overlay needed.
        paused_gem = routefile.load(self.write_routes(cfg + "paused_agents: [agy-gemini]\n"))
        anthropic_fb = routefile.resolve_dispatch(
            paused_gem, profile="review-deep", author_families={"Anthropic"},
            refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((anthropic_fb.ok, anthropic_fb.route, anthropic_fb.review_independence, anthropic_fb.review_family_overlay),
                         (True, "antigravity/claude-opus-5-5/high", "same_family_fallback", None))
        self.assertEqual(
            [(u["route"], u["family"], u["reason"]) for u in anthropic_fb.same_family_fallback["unusable_routes"]],
            [
                ("antigravity/gemini-4-neon/high", "Google", "paused"),
                ("codex/gpt-6.2-sol/high", "OpenAI", "refused"),
            ],
        )

        # a2.3: Review refusal hops skip per refused ROUTE, not the whole agent, so antigravity/gemini-4-neon/high
        # remains eligible after codex/gpt-6.2-sol/high and antigravity/claude-opus-5-5/high both refused.
        prefs = routefile.load(self.write_routes(cfg))
        second_hop = routefile.resolve_dispatch(
            prefs, profile="review-deep", author_families={"Google"},
            refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high", "antigravity/claude-opus-5-5/high"},
        )
        self.assertEqual((second_hop.ok, second_hop.route, second_hop.review_independence),
                         (True, "antigravity/gemini-4-neon/high", "same_family_fallback"))
        self.assertEqual([step.code for step in second_hop.trace], ["provider_refusal", "provider_refusal", "selected"])
        self.assertEqual(
            [(u["route"], u["family"], u["reason"]) for u in second_hop.same_family_fallback["unusable_routes"]],
            [
                ("antigravity/claude-opus-5-5/high", "Anthropic", "refused"),
                ("codex/gpt-6.2-sol/high", "OpenAI", "refused"),
            ],
        )
        # When Gemini refuses and Claude is paused on an OpenAI-authored diff, refusal hop falls back to non-refused normal-chain Codex.
        paused_claude = routefile.load(self.write_routes(cfg + "paused_agents: [agy-claude]\n"))
        codex_fb = routefile.resolve_dispatch(
            paused_claude, profile="review-deep", author_families={"OpenAI"},
            author_routes={"codex/gpt-6.2-sol/high"},
            refusal_hop=True, refused_routes={"antigravity/gemini-4-neon/high"},
        )
        self.assertEqual((codex_fb.ok, codex_fb.route, codex_fb.review_independence),
                         (True, "codex/gpt-6.2-sol/high", "same_family_fallback"))
        self.assertEqual(
            [(u["route"], u["family"], u["reason"]) for u in codex_fb.same_family_fallback["unusable_routes"]],
            [
                ("antigravity/claude-opus-5-5/high", "Anthropic", "paused"),
                ("antigravity/gemini-4-neon/high", "Google", "refused"),
            ],
        )
        # Profiles without on-refusal still skip the whole refused agent.
        build_hop = routefile.resolve_dispatch(
            prefs, profile="build-deep", refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((build_hop.ok, build_hop.route), (True, "antigravity/gemini-4-neon/high"))
        self.assertEqual([step.code for step in build_hop.trace], ["provider_refusal", "provider_refusal", "selected"])

        # a2.4: Settled refusal takes precedence over Pin so Pin never relaunches a refused route.
        pinned_codex = routefile.load(self.write_routes(cfg.replace("pinned: null", "pinned: codex/gpt-6.2-sol/high")))
        pin_rev_hop = routefile.resolve_dispatch(
            pinned_codex, profile="review-deep", author_families={"Google"},
            refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((pin_rev_hop.ok, pin_rev_hop.route), (True, "antigravity/claude-opus-5-5/high"))
        pin_build_hop = routefile.resolve_dispatch(
            pinned_codex, profile="build-deep", refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((pin_build_hop.ok, pin_build_hop.route), (True, "antigravity/gemini-4-neon/high"))

        # a2.9: parse_overlay_routes rejects on-refusal with a base-profile-only message.
        with self.assertRaises(ValueError) as caught:
            routefile.parse_overlay_routes(
                "review-deep", "codex/gpt-6.2-sol/high on-refusal claude/claude-opus-5-5/high"
            )
        self.assertIn("on-refusal", str(caught.exception))
        self.assertIn("base profile only", str(caught.exception))

    def test_on_refusal_rejected_for_implement_and_investigate_profiles_and_kept_off_refusal_chain(self):
        for role_head in ("implement", "implement+mcp", "investigate", "investigate+mcp:full"):
            spec = f"{role_head} codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high on-refusal codex/gpt-6.3-astra/high"
            with self.subTest(role_head=role_head), self.assertRaises(ValueError) as caught:
                routefile.parse_profile("custom", spec)
            self.assertIn("on-refusal", str(caught.exception))
            self.assertIn("review profiles", str(caught.exception))
        # Config load rejects on-refusal on implement/investigate profiles and in overlays.
        for bad_cfg in (
            "schema: pod/v2\nroutes:\n  codex/gpt-6.2-sol/high: enabled\n  codex/gpt-6.3-astra/high: enabled\n"
            "preferred: null\npinned: null\nprofiles:\n"
            "  build-deep: implement codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high on-refusal codex/gpt-6.3-astra/high\n",
            "schema: pod/v2\nroutes:\n  codex/gpt-6.1-terra/low: enabled\n  antigravity/gemini-4-neon/low: enabled\n"
            "preferred: null\npinned: null\nprofiles:\n"
            "  scout-fast: investigate codex/gpt-6.1-terra/low on-refusal antigravity/gemini-4-neon/low\n",
            "schema: pod/v2\nroutes:\n  codex/gpt-6.2-sol/high: enabled\n  codex/gpt-6.3-astra/high: enabled\n"
            "preferred: null\npinned: null\nprofiles:\n"
            "  build-deep: implement codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high\n"
            "overlays:\n  - name: bad-ov\n    kind: profile\n    scope: host\n    until: manual\n"
            '    words: "try"\n    set_by: alice\n    set_at: 2026-12-04T00:00:00Z\n    change:\n'
            "      build-deep: codex/gpt-6.2-sol/high on-refusal codex/gpt-6.3-astra/high\n",
        ):
            prefs = routefile.load(self.write_routes(bad_cfg))
            self.assertEqual(prefs.status, "invalid")
            self.assertIn("on-refusal", prefs.problem)
        # Defense in depth: even a non-review Profile object with refusal_routes keeps whole-agent skip on the normal chain.
        valid_cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.3-astra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "preferred: null\npinned: null\nprofiles:\n"
            "  build-deep: implement codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high\n"
        )
        prefs = routefile.load(self.write_routes(valid_cfg))
        prefs.profiles["build-deep"] = routefile.Profile(
            name="build-deep", role="implement", mcp=False,
            routes=("codex/gpt-6.2-sol/high", "codex/gpt-6.3-astra/high", "antigravity/gemini-4-neon/high"),
            refusal_routes=("codex/gpt-6.3-astra/high",),
        )
        hop = routefile.resolve_dispatch(
            prefs, profile="build-deep", refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((hop.ok, hop.route), (True, "antigravity/gemini-4-neon/high"))
        self.assertEqual([step.code for step in hop.trace], ["provider_refusal", "provider_refusal", "selected"])

    def test_refusal_hop_matches_resolved_launch_identity_for_model_suffix_aliases(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "  antigravity/claude-opus-5-5-high/high: enabled\n"
            "  antigravity/claude-opus-5-5/medium: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  review-suffixed: review codex/gpt-6.2-sol/high "
            "on-refusal antigravity/claude-opus-5-5-high/high antigravity/gemini-4-neon/high\n"
            "  review-canonical: review codex/gpt-6.2-sol/high "
            "on-refusal antigravity/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
            "  review-effort: review codex/gpt-6.2-sol/high "
            "on-refusal antigravity/claude-opus-5-5/high antigravity/claude-opus-5-5/medium\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        # Canonical refused route skips suffixed alias that resolves to the same Orca launch identity.
        res1 = routefile.resolve_dispatch(
            prefs, profile="review-suffixed", author_families={"OpenAI"},
            refusal_hop=True, refused_routes={"antigravity/claude-opus-5-5/high"},
        )
        self.assertEqual((res1.ok, res1.route), (True, "antigravity/gemini-4-neon/high"))
        self.assertEqual([step.code for step in res1.trace], ["provider_refusal", "selected"])
        # Suffixed refused route skips canonical alias that resolves to the same Orca launch identity.
        res2 = routefile.resolve_dispatch(
            prefs, profile="review-canonical", author_families={"OpenAI"},
            refusal_hop=True, refused_routes={"antigravity/claude-opus-5-5-high/high"},
        )
        self.assertEqual((res2.ok, res2.route), (True, "antigravity/gemini-4-neon/high"))
        self.assertEqual([step.code for step in res2.trace], ["provider_refusal", "selected"])
        # A different effort resolves to a distinct launch identity and remains eligible.
        res3 = routefile.resolve_dispatch(
            prefs, profile="review-effort", author_families={"Google"},
            refusal_hop=True, refused_routes={"antigravity/claude-opus-5-5/high"},
        )
        self.assertEqual((res3.ok, res3.route), (True, "antigravity/claude-opus-5-5/medium"))

    def test_no_eligible_route_hint_names_words_for_r4_anthropic_block(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "profiles:\n"
            "  review-claude: review claude/claude-opus-5-5/high antigravity/claude-opus-5-5/high\n"
            "  review-codex: review codex/gpt-6.2-sol/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        # Normal chain with only eligible Claude routes falls back to Claude last.
        last_res = routefile.resolve_dispatch(prefs, profile="review-claude")
        self.assertEqual((last_res.ok, last_res.route, last_res.review_independence),
                         (True, "claude/claude-opus-5-5/high", "claude_last_fallback"))
        # Blocked Claude routes (via --after/--why or review_agents) still hint --words (not review_agents).
        r4_after = routefile.resolve_dispatch(
            prefs, profile="review-claude", allow_review_exception=True, allow_claude_exception=False,
        )
        self.assertEqual((r4_after.ok, r4_after.error_code), (False, "no_eligible_route"))
        self.assertIn("--words", r4_after.error_fix)
        self.assertNotIn("review_agents", r4_after.error_fix)
        ra_claude_prefs = routefile.load(self.write_routes(cfg.replace("review_agents: [codex, antigravity, claude]", "review_agents: [codex]")))
        r4_ra = routefile.resolve_dispatch(ra_claude_prefs, profile="review-claude")
        self.assertEqual((r4_ra.ok, r4_ra.error_code), (False, "no_eligible_route"))
        self.assertIn("--words", r4_ra.error_fix)
        self.assertNotIn("review_agents", r4_ra.error_fix)
        # Non-Claude route outside review_agents still suggests review_agents (not --words).
        non_claude_prefs = routefile.load(self.write_routes(cfg.replace("review_agents: [codex, antigravity, claude]", "review_agents: [antigravity]")))
        ra_res = routefile.resolve_dispatch(non_claude_prefs, profile="review-codex")
        self.assertEqual((ra_res.ok, ra_res.error_code), (False, "no_eligible_route"))
        self.assertIn("review_agents", ra_res.error_fix)
        self.assertNotIn("--words", ra_res.error_fix)

    def test_refusal_hop_checks_normal_chain_before_same_family_fallback(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.3-astra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  review-cross: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
            "on-refusal antigravity/claude-opus-5-5/high\n"
            "  review-astra: review codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high "
            "on-refusal antigravity/claude-opus-5-5/high codex/gpt-6.2-sol/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        # A usable same-family on-refusal route must NOT stop scanning the normal chain for a different-family route.
        cross = routefile.resolve_dispatch(
            prefs, profile="review-cross", author_families={"Anthropic"},
            author_routes={"claude/claude-opus-5-5/high"},
            refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((cross.ok, cross.route, cross.review_independence, cross.same_family_fallback),
                         (True, "antigravity/gemini-4-neon/high", "cross_provider_fallback", None))
        # When on-refusal only offers the author's Sol (Claude paused, Gemini refused), normal-chain Astra wins
        # as a different resolved model instead of stopping at Sol.
        paused_cl = routefile.load(self.write_routes(cfg + "paused_agents: [agy-claude]\n"))
        astra = routefile.resolve_dispatch(
            paused_cl, profile="review-astra", author_families={"OpenAI"},
            author_routes={"codex/gpt-6.2-sol/high"},
            refusal_hop=True, refused_routes={"antigravity/gemini-4-neon/high"},
        )
        self.assertEqual((astra.ok, astra.route, astra.review_independence),
                         (True, "codex/gpt-6.3-astra/high", "same_family_fallback"))

    def test_review_profile_order_wins_over_review_agents_order(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  review-gem-first: review antigravity/gemini-4-neon/high codex/gpt-6.2-sol/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        # Both agents are allowed by review_agents; profile order (antigravity first) decides.
        res = routefile.resolve_dispatch(prefs, profile="review-gem-first", author_families={"Anthropic"})
        self.assertEqual((res.ok, res.route, res.review_independence),
                         (True, "antigravity/gemini-4-neon/high", "cross_provider_fallback"))
        # review_agents still filters out disallowed agents.
        codex_only = routefile.load(self.write_routes(cfg.replace("review_agents: [codex, antigravity]", "review_agents: [codex]")))
        filtered = routefile.resolve_dispatch(codex_only, profile="review-gem-first", author_families={"Anthropic"})
        self.assertEqual((filtered.ok, filtered.route, filtered.review_independence),
                         (True, "codex/gpt-6.2-sol/high", "cross_provider"))

    def test_refusal_hop_skips_per_route_across_normal_chain_on_review_profile_with_on_refusal(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.3-astra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "paused_agents: [agy-claude]\n"
            "profiles:\n"
            "  review-with-refusal: review codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high "
            "on-refusal antigravity/claude-opus-5-5/high\n"
            "  review-no-refusal: review codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        # Review profile with on-refusal: untried codex/gpt-6.3-astra/high stays eligible when codex/gpt-6.2-sol/high refused.
        per_route = routefile.resolve_dispatch(
            prefs, profile="review-with-refusal", author_families={"Google"},
            refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((per_route.ok, per_route.route, per_route.review_independence),
                         (True, "codex/gpt-6.3-astra/high", "cross_provider_fallback"))
        # Profile without on-refusal keeps whole-agent skip across all codex routes.
        whole_agent = routefile.resolve_dispatch(
            prefs, profile="review-no-refusal", author_families={"Anthropic"},
            refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((whole_agent.ok, whole_agent.route), (True, "antigravity/gemini-4-neon/high"))
        self.assertEqual([step.code for step in whole_agent.trace], ["provider_refusal", "provider_refusal", "selected"])

    def test_same_family_model_and_effort_ranking_uses_resolved_launch_identity(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/gemini-4-neon-medium/medium: enabled\n"
            "  antigravity/gemini-4-neon-high/high: enabled\n"
            "  antigravity/gemini-4-pro/medium: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [antigravity]\n"
            "profiles:\n"
            "  review-canon: review antigravity/gemini-4-neon/high antigravity/gemini-4-pro/medium\n"
            "  review-suffix: review antigravity/gemini-4-neon-medium/medium antigravity/gemini-4-pro/medium\n"
            "  review-effort-suffix: review antigravity/gemini-4-neon-medium/medium antigravity/gemini-4-neon-high/high\n"
        )
        prefs = routefile.load(self.write_routes(cfg))
        # Suffixed author route resolves to gemini-4-neon, so genuinely different model gemini-4-pro beats neon/high.
        res1 = routefile.resolve_dispatch(
            prefs, profile="review-canon", author_families={"Google"},
            author_routes={"antigravity/gemini-4-neon-medium/medium"},
        )
        self.assertEqual((res1.ok, res1.route, res1.review_independence),
                         (True, "antigravity/gemini-4-pro/medium", "same_family_fallback"))
        # Canonical author route matches suffixed candidate alias, so gemini-4-pro beats neon-medium/medium.
        res2 = routefile.resolve_dispatch(
            prefs, profile="review-suffix", author_families={"Google"},
            author_routes={"antigravity/gemini-4-neon/medium"},
        )
        self.assertEqual((res2.ok, res2.route, res2.review_independence),
                         (True, "antigravity/gemini-4-pro/medium", "same_family_fallback"))
        # Same resolved model with suffixed spellings still ranks higher effort first.
        res3 = routefile.resolve_dispatch(
            prefs, profile="review-effort-suffix", author_families={"Google"},
            author_routes={"antigravity/gemini-4-neon/medium"},
        )
        self.assertEqual((res3.ok, res3.route, res3.review_independence),
                         (True, "antigravity/gemini-4-neon-high/high", "same_family_fallback"))

    def test_claude_last_fallback_selection_and_boundaries(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "profiles:\n"
            "  build-deep: implement codex/gpt-6.2-sol/high antigravity/claude-opus-5-5/high\n"
            "  scout: investigate antigravity/gemini-4-neon/high antigravity/claude-opus-5-5/high\n"
            "  review-deep: review codex/gpt-6.2-sol/high codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high "
            "antigravity/claude-opus-5-5/high claude/claude-opus-5-5/high\n"
            "  review-claude-early: review antigravity/claude-opus-5-5/high codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high\n"
            "  review-refusal: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
            "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
        )
        # PoD#1: every non-Anthropic route paused/drained -> picks first eligible Claude route with claude_last_fallback record.
        held_non_claude = routefile.load(self.write_routes(
            cfg + "paused_agents:\n  codex: scheduled maintenance\nsoft_drained_agents:\n  agy-gemini: weekly_10pct\n"
        ))
        res1 = routefile.resolve_dispatch(held_non_claude, profile="review-deep", author_families={"OpenAI"})
        self.assertEqual((res1.ok, res1.route, res1.review_independence, res1.same_family_fallback),
                         (True, "antigravity/claude-opus-5-5/high", "claude_last_fallback", None))
        self.assertTrue(res1.review_fallback_reason.startswith("no non-Anthropic review route usable:"))
        self.assertIsInstance(res1.claude_last_fallback, dict)
        self.assertEqual(res1.claude_last_fallback["reason"], res1.review_fallback_reason)
        self.assertEqual(
            [(u["route"], u["family"], u["reason"]) for u in res1.claude_last_fallback["unusable_routes"]],
            [
                ("codex/gpt-6.2-sol/high", "OpenAI", "paused"),
                ("codex/gpt-6.1-terra/high", "OpenAI", "paused"),
                ("antigravity/gemini-4-neon/high", "Google", "quota"),
            ],
        )
        self.assertTrue(all(u.get("detail") for u in res1.claude_last_fallback["unusable_routes"]))
        # Trace lists genuinely skipped routes and selection, never spurious skips for held-back Claude routes.
        self.assertEqual(
            [(step.route, step.code) for step in res1.trace],
            [
                ("codex/gpt-6.2-sol/high", "paused_agent"),
                ("codex/gpt-6.1-terra/high", "paused_agent"),
                ("antigravity/gemini-4-neon/high", "soft_drained_agent"),
                ("antigravity/claude-opus-5-5/high", "selected"),
            ],
        )
        # First Claude route paused -> falls through to second Claude route; agy-claude pause stays in trace.
        held_agy_claude = routefile.load(self.write_routes(
            cfg + "paused_agents: [codex, agy-gemini, agy-claude]\n"
        ))
        res_second = routefile.resolve_dispatch(held_agy_claude, profile="review-deep", author_families={"Google"})
        self.assertEqual((res_second.ok, res_second.route, res_second.review_independence),
                         (True, "claude/claude-opus-5-5/high", "claude_last_fallback"))
        self.assertEqual(
            [step.route for step in res_second.trace if step.status == "skipped"],
            ["codex/gpt-6.2-sol/high", "codex/gpt-6.1-terra/high", "antigravity/gemini-4-neon/high",
             "antigravity/claude-opus-5-5/high"],
        )
        self.assertTrue(all(u["family"] != "Anthropic" for u in res_second.claude_last_fallback["unusable_routes"]))
        # review_agents still gates held-back Claude routes.
        no_claude_ra = routefile.load(self.write_routes(
            cfg.replace("review_agents: [codex, antigravity, claude]", "review_agents: [codex, antigravity]")
            + "paused_agents: [codex, agy-gemini, agy-claude]\n"
        ))
        self.assertEqual(
            (routefile.resolve_dispatch(no_claude_ra, profile="review-deep").ok,
             routefile.resolve_dispatch(no_claude_ra, profile="review-deep").error_code),
            (False, "no_eligible_route"),
        )
        # Anthropic author with all non-Anthropic routes unusable: keeps claude_last_fallback tag and notes same family.
        anth_author = routefile.resolve_dispatch(held_non_claude, profile="review-deep", author_families={"Anthropic"})
        self.assertEqual((anth_author.ok, anth_author.route, anth_author.review_independence),
                         (True, "antigravity/claude-opus-5-5/high", "claude_last_fallback"))
        self.assertIn("same family", anth_author.review_fallback_reason)
        self.assertIn("same family", anth_author.claude_last_fallback["reason"])

        # review_agents omitted or [] also lets enabled Anthropic routes run as claude_last_fallback.
        for ra_line in ("", "review_agents: []\n"):
            open_ra = routefile.load(self.write_routes(
                cfg.replace("review_agents: [codex, antigravity, claude]\n", ra_line)
                + "paused_agents: [codex, agy-gemini]\n"
            ))
            res_open = routefile.resolve_dispatch(open_ra, profile="review-deep", author_families={"OpenAI"})
            self.assertEqual((res_open.ok, res_open.route, res_open.review_independence),
                             (True, "antigravity/claude-opus-5-5/high", "claude_last_fallback"))

        # PoD#2: any non-Anthropic route usable (different family OR same family with mixed Codex+Gemini authors) -> never Claude.
        prefs = routefile.load(self.write_routes(cfg))
        diff_fam = routefile.resolve_dispatch(
            prefs, profile="review-claude-early", author_families={"OpenAI"},
        )
        self.assertEqual((diff_fam.ok, diff_fam.route, diff_fam.review_independence, diff_fam.claude_last_fallback),
                         (True, "antigravity/gemini-4-neon/high", "cross_provider_fallback", None))
        self.assertEqual(
            [(step.route, step.status, step.code) for step in diff_fam.trace],
            [
                ("antigravity/claude-opus-5-5/high", "skipped", "claude_last_deferred"),
                ("codex/gpt-6.2-sol/high", "skipped", "author_family"),
                ("antigravity/gemini-4-neon/high", "selected", "selected"),
            ],
        )
        mixed_same = routefile.resolve_dispatch(
            prefs, profile="review-deep", author_families={"OpenAI", "Google"},
            author_routes={"codex/gpt-6.2-sol/high", "antigravity/gemini-4-neon/high"},
        )
        self.assertEqual((mixed_same.ok, mixed_same.route, mixed_same.review_independence, mixed_same.claude_last_fallback),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback", None))
        self.assertIsNotNone(mixed_same.same_family_fallback)
        codex_only_usable = routefile.load(self.write_routes(cfg + "paused_agents: [agy-gemini]\n"))
        same_codex = routefile.resolve_dispatch(
            codex_only_usable, profile="review-deep", author_families={"OpenAI"},
            author_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((same_codex.ok, same_codex.route, same_codex.review_independence, same_codex.claude_last_fallback),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback", None))

        # PoD#3: Pin and explicit --route Claude without --words refused; refusal hop and build/scout unchanged.
        for claude_route in ("antigravity/claude-opus-5-5/high", "claude/claude-opus-5-5/high"):
            explicit_refused = routefile.resolve_dispatch(
                held_non_claude, profile="review-deep", route=claude_route,
            )
            self.assertEqual((explicit_refused.ok, explicit_refused.error_code), (False, "reviewer_agent_not_allowed"))
            explicit_words = routefile.resolve_dispatch(
                held_non_claude, profile="review-deep", route=claude_route,
                allow_review_exception=True, allow_claude_exception=True,
            )
            self.assertEqual((explicit_words.ok, explicit_words.route, explicit_words.claude_last_fallback),
                             (True, claude_route, None))
            pinned_prefs = routefile.load(self.write_routes(cfg.replace("pinned: null", f"pinned: {claude_route}")))
            pin_refused = routefile.resolve_dispatch(pinned_prefs, profile="review-deep")
            self.assertEqual((pin_refused.ok, pin_refused.error_code), (False, "reviewer_agent_not_allowed"))
            pin_words = routefile.resolve_dispatch(
                pinned_prefs, profile="review-deep", allow_review_exception=True, allow_claude_exception=True,
            )
            self.assertEqual((pin_words.ok, pin_words.route, pin_words.claude_last_fallback),
                             (True, claude_route, None))
        # Refusal hop (on-refusal) unchanged; exhausted on-refusal chain never falls back to Claude in normal tail.
        hop = routefile.resolve_dispatch(
            prefs, profile="review-refusal", author_families={"OpenAI"},
            refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((hop.ok, hop.route, hop.review_independence, hop.claude_last_fallback),
                         (True, "claude/claude-opus-5-5/high", "cross_provider_fallback", None))
        refusal_tail_cfg = (
            cfg
            + "  review-refusal-tail: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
            "antigravity/claude-opus-5-5/high "
            "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
            + "paused_agents: [claude-max, agy-gemini]\n"
        )
        refusal_tail_prefs = routefile.load(self.write_routes(refusal_tail_cfg))
        exhausted_hop = routefile.resolve_dispatch(
            refusal_tail_prefs, profile="review-refusal-tail", author_families={"Google"},
            refusal_hop=True, refused_routes={"codex/gpt-6.2-sol/high"},
        )
        self.assertEqual((exhausted_hop.ok, exhausted_hop.error_code, exhausted_hop.claude_last_fallback),
                         (False, "no_eligible_route", None))
        # Build and scout profiles unchanged.
        build = routefile.resolve_dispatch(held_non_claude, profile="build-deep")
        self.assertEqual((build.ok, build.route, build.review_independence, build.claude_last_fallback),
                         (True, "antigravity/claude-opus-5-5/high", None, None))
        scout = routefile.resolve_dispatch(held_non_claude, profile="scout")
        self.assertEqual((scout.ok, scout.route, scout.review_independence, scout.claude_last_fallback),
                         (True, "antigravity/claude-opus-5-5/high", None, None))
