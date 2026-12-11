import os
import stat

from pod import routefile
from pod.errors import PodError
from pod.models import edit
from tests.models.support import ModelCase, ROUTES


class EditTests(ModelCase):
    def changed_lines(self, before: str, after: str) -> list:
        old, new = before.split("\n"), after.split("\n")
        return [line for line in new if line not in old] + [f"-{line}" for line in old if line not in new]

    def test_one_change_rewrites_one_line_and_keeps_every_other_byte(self):
        target = self.write_routes(ROUTES)
        result = edit.apply(routes={"codex/gpt-6.1-sol/medium": "enabled"})
        after = target.read_text()
        self.assertEqual(self.changed_lines(ROUTES, after),
                         ["  codex/gpt-6.1-sol/medium: enabled   # kept comment",
                          "-  codex/gpt-6.1-sol/medium: disabled   # kept comment"])
        self.assertEqual(result.routes["codex/gpt-6.1-sol/medium"], "enabled")
        self.assertIn("decision_policy:\n  preset: hands_off\n  categories:\n    merge_publish: any_agent\n", after)

    def test_a_new_route_is_added_inside_the_routes_block(self):
        target = self.write_routes(ROUTES)
        edit.apply(routes={"claude/claude-fable-5-2/high": "enabled"})
        self.assertEqual(target.read_text(), ROUTES.replace(
            "  claude/claude-opus-5-5/high: enabled\n",
            "  claude/claude-opus-5-5/high: enabled\n  claude/claude-fable-5-2/high: enabled\n"))

    def test_preferred_and_pin_change_only_their_own_lines(self):
        target = self.write_routes(ROUTES)
        edit.apply(preferred="codex/gpt-6.1-sol/high", pinned="claude/claude-opus-5-5/high")
        self.assertEqual(target.read_text(), ROUTES.replace("preferred: null", "preferred: codex/gpt-6.1-sol/high")
                         .replace("pinned: null", "pinned: claude/claude-opus-5-5/high"))
        edit.apply(pinned=None)
        self.assertEqual(routefile.load().pinned, None)
        self.assertEqual(routefile.load().preferred, "codex/gpt-6.1-sol/high")

    def test_windows_line_endings_and_missing_keys_survive(self):
        text = "schema: pod/v2\r\nroutes:\r\n  codex/gpt-6.1-sol/high: disabled\r\n"
        target = self.write_routes("")
        target.write_bytes(text.encode())
        edit.apply(routes={"codex/gpt-6.1-sol/high": "enabled"}, preferred="codex/gpt-6.1-sol/high")
        self.assertEqual(target.read_bytes(), b"schema: pod/v2\r\nroutes:\r\n  codex/gpt-6.1-sol/high: enabled\r\n"
                                              b"preferred: codex/gpt-6.1-sol/high\r\n")

    def test_an_inline_empty_routes_value_becomes_a_block(self):
        target = self.write_routes("schema: pod/v2\nroutes: {}\npreferred: null\n")
        edit.apply(routes={"codex/gpt-6.1-sol/low": "enabled"})
        self.assertEqual(target.read_text(),
                         "schema: pod/v2\nroutes:\n  codex/gpt-6.1-sol/low: enabled\npreferred: null\n")

    def test_the_first_explicit_change_creates_the_file_private_to_the_person(self):
        target = routefile.load().path
        self.assertFalse(target.exists())
        edit.apply(routes={"codex/gpt-6.1-sol/low": "enabled"})
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        loaded = routefile.load()
        self.assertEqual(loaded.status, "ok")
        self.assertEqual(loaded.enabled(), ["codex/gpt-6.1-sol/low"])
        self.assertEqual((loaded.preferred, loaded.pinned, loaded.merge_authorization), (None, None, "person"))
        self.assertEqual(loaded.review_agents, ["codex", "antigravity", "claude"])
        self.assertIn("scout-fast", loaded.profiles)
        self.assertIn("scout-deep", loaded.profiles)
        self.assertTrue(loaded.profiles["scout"].mcp)
        self.assertTrue(loaded.profiles["scout-deep"].mcp)

    def test_profiles_and_paused_agents_edit_surgically_and_preserve_every_other_byte(self):
        target = self.write_routes(ROUTES)
        result = edit.apply(
            paused_agents=["antigravity"],
            profiles={"scout-fast": "investigate antigravity/gemini-4-neon/low codex/gpt-6.1-terra/low"},
        )
        self.assertEqual(result.paused_agents, ["antigravity"])
        self.assertEqual(result.profiles["scout-fast"].routes,
                         ("antigravity/gemini-4-neon/low", "codex/gpt-6.1-terra/low"))
        after = target.read_text()
        self.assertIn("  codex/gpt-6.1-sol/medium: disabled   # kept comment\n", after)
        self.assertIn("decision_policy:\n  preset: hands_off\n", after)
        self.assertIn("paused_agents: [antigravity]\n", after)
        updated = edit.apply(
            paused_agents=[],
            profiles={"scout-fast": "investigate+mcp antigravity/gemini-4-neon/low"},
        )
        self.assertEqual(updated.paused_agents, [])
        self.assertTrue(updated.profiles["scout-fast"].mcp)
        removed = edit.apply(profiles={"scout-fast": None})
        self.assertEqual(removed.profiles, {})
        self.assertEqual(routefile.load().status, "ok")
        with self.assertRaises(PodError) as caught:
            edit.apply(profiles={"bad": "unknownrole codex/gpt-6.1-sol/high"})
        self.assertEqual(caught.exception.code, "profile_invalid")
        with self.assertRaises(PodError) as caught:
            edit.apply(paused_agents=["Not Valid"])
        self.assertEqual(caught.exception.code, "agent_invalid")

    def test_paused_and_soft_drained_holds_with_reason_and_ttl_round_trip_cleanly(self):
        target = self.write_routes(ROUTES)
        hold = routefile.AgentHold("antigravity", reason="rate_limit", until="2026-11-26T04:00:00Z", ttl=1800)
        drain = routefile.AgentHold("claude", reason="weekly_10pct", until="2026-11-26T06:00:00Z", ttl=7200)
        res = edit.apply(paused_agents={"antigravity": hold}, soft_drained_agents={"claude": drain})
        self.assertEqual(res.paused_meta["antigravity"], hold)
        self.assertEqual(res.soft_drained_meta["claude"], drain)
        text = target.read_text()
        self.assertIn("  codex/gpt-6.1-sol/medium: disabled   # kept comment\n", text)
        self.assertIn("paused_agents:\n  antigravity: rate_limit ttl=1800 until=2026-11-26T04:00:00Z\n", text)
        self.assertIn("soft_drained_agents:\n  claude: weekly_10pct ttl=7200 until=2026-11-26T06:00:00Z\n", text)
        # Transition mapping back to simple inline list and then empty list
        res2 = edit.apply(paused_agents=["codex"], soft_drained_agents=[])
        self.assertEqual((res2.paused_agents, res2.soft_drained_agents), (["codex"], []))
        self.assertIn("paused_agents: [codex]\n", target.read_text())
        self.assertIn("soft_drained_agents: []\n", target.read_text())

    def test_an_invalid_file_is_refused_and_left_untouched(self):
        target = self.write_routes("schema: pod/v2\nroutes: [a, b]\n")
        before = target.read_bytes()
        with self.assertRaises(PodError) as caught:
            edit.apply(routes={"codex/gpt-6.1-sol/low": "enabled"})
        self.assertEqual(caught.exception.code, "preferences_invalid")
        self.assertIn("pod config edit", caught.exception.fix)
        self.assertEqual(target.read_bytes(), before)

    def test_refusals_change_nothing(self):
        target = self.write_routes(ROUTES.replace("pinned: null", "pinned: codex/gpt-6.1-sol/high"))
        before = target.read_bytes()
        cases = {
            "route_not_routable": dict(routes={"codex/gpt-9/low": "enabled"}),
            "route_in_use": dict(routes={"codex/gpt-6.1-sol/high": "disabled"}),
            "route_not_enabled": dict(preferred="codex/gpt-6.1-sol/medium"),
            "route_invalid": dict(routes={"codex/gpt-6.1-sol/high": "on"}),
            "preferences_changed": dict(routes={"codex/gpt-6.1-sol/medium": "enabled"}, expected=b"earlier"),
        }
        for code, changes in cases.items():
            with self.subTest(code), self.assertRaises(PodError) as caught:
                edit.apply(**changes)
            self.assertEqual(caught.exception.code, code)
            self.assertTrue(caught.exception.fix)
            self.assertEqual(target.read_bytes(), before)

    def test_a_stored_key_outside_the_registry_can_be_disabled_but_not_enabled(self):
        self.write_routes(ROUTES.replace("routes:\n", "routes:\n  codex/gpt-9/low: enabled\n"))
        edit.apply(routes={"codex/gpt-9/low": "disabled"})
        self.assertEqual(routefile.load().routes["codex/gpt-9/low"], "disabled")
        with self.assertRaises(PodError):
            edit.apply(routes={"codex/gpt-9/low": "enabled"})

    def test_removed_gpt_6_2_astra_route_parses_disables_and_refuses_re_enable(self):
        self.write_routes(ROUTES.replace("routes:\n", "routes:\n  codex/gpt-6.2-astra/high: enabled\n"))
        loaded = routefile.load()
        self.assertEqual(loaded.status, "ok")
        self.assertIn("codex/gpt-6.2-astra/high", loaded.enabled())
        edit.apply(routes={"codex/gpt-6.2-astra/high": "disabled"})
        self.assertEqual(routefile.load().routes["codex/gpt-6.2-astra/high"], "disabled")
        with self.assertRaises(PodError) as caught:
            edit.apply(routes={"codex/gpt-6.2-astra/high": "enabled"})
        self.assertEqual(caught.exception.code, "route_not_routable")

    def test_a_pin_can_be_cleared_and_its_route_disabled_in_one_change(self):
        self.write_routes(ROUTES.replace("pinned: null", "pinned: codex/gpt-6.1-sol/high"))
        result = edit.apply(routes={"codex/gpt-6.1-sol/high": "disabled"}, pinned=None)
        self.assertEqual((result.pinned, result.routes["codex/gpt-6.1-sol/high"]), (None, "disabled"))

    def test_no_change_does_not_touch_the_file(self):
        target = self.write_routes(ROUTES)
        os.utime(target, (1, 1))
        edit.apply(routes={"codex/gpt-6.1-sol/high": "enabled"}, preferred=None)
        self.assertEqual(target.stat().st_mtime, 1)
        self.assertEqual(sorted(os.listdir(target.parent)), [".config.lock", "config.yaml"])

    def test_default_profiles_edit_and_refuse_deleting_in_use_profile(self):
        self.write_routes(ROUTES)
        res = edit.apply(
            profiles={
                "build-fast": "implement codex/gpt-6.1-sol/high",
                "build-deep": "implement claude/claude-opus-5-5/high",
            },
            default_profiles={"implement": "build-fast"},
        )
        self.assertEqual(res.default_profiles, {"implement": "build-fast"})
        with self.assertRaises(PodError) as caught:
            edit.apply(profiles={"build-fast": None})
        self.assertEqual(caught.exception.code, "profile_in_use")
        moved = edit.apply(profiles={"build-fast": None}, default_profiles={"implement": "build-deep"})
        self.assertEqual(moved.default_profiles, {"implement": "build-deep"})
        self.assertNotIn("build-fast", moved.profiles)
        cleared = edit.apply(default_profiles={"implement": None})
        self.assertEqual(cleared.default_profiles, {})

    def test_default_profiles_quotes_yaml_literals_supports_none_null_and_preserves_comments(self):
        target = self.write_routes(ROUTES + "default_profiles: {} # owner comment\n")
        # YAML literal profile names 'true', 'none' and 'null' round-trip cleanly as strings.
        res = edit.apply(
            profiles={
                "true": "implement codex/gpt-6.1-sol/high",
                "null": "review codex/gpt-6.1-sol/high",
                "none": "investigate codex/gpt-6.1-sol/high",
            },
            default_profiles={"implement": "true", "review": "null", "investigate": "none"},
        )
        self.assertEqual(res.default_profiles, {"implement": "true", "review": "null", "investigate": "none"})
        text = target.read_text()
        self.assertIn("default_profiles: # owner comment\n", text)
        self.assertIn("  implement: 'true'\n", text)
        self.assertIn("  review: 'null'\n", text)
        self.assertIn("  investigate: none\n", text)
        # Clearing the last default preserves the header comment when converting back to inline `{}`.
        cleared = edit.apply(default_profiles={"implement": None, "review": None, "investigate": None})
        self.assertEqual(cleared.default_profiles, {})
        self.assertIn("default_profiles: {} # owner comment\n", target.read_text())

    def test_overlay_add_and_end_preserve_base_bytes_comments_and_end_audit(self):
        base = (
            ROUTES
            + "profiles:\n"
            + "  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.1-sol/high  # base comment\n"
            + "overlays: []  # keep overlay header comment\n"
            + "extra_key: kept_verbatim\n"
        )
        target = self.write_routes(base)
        ov = routefile.Overlay(
            name="codex-first",
            kind="profile",
            change={"build-fast": ("codex/gpt-6.1-sol/high",)},
            scope="host",
            until="manual",
            words="Codex first until the reset",
            reason="quota",
            source="card-1",
            set_by="alice",
            set_at="2026-12-02T22:00:00Z",
        )
        res = edit.apply(overlay_add=ov)
        self.assertEqual(len(routefile.active_overlays(res)), 1)
        after_set = target.read_text()
        self.assertIn("  codex/gpt-6.1-sol/medium: disabled   # kept comment\n", after_set)
        self.assertIn("  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.1-sol/high  # base comment\n", after_set)
        self.assertIn("overlays:  # keep overlay header comment\n", after_set)
        self.assertIn("extra_key: kept_verbatim\n", after_set)
        # Duplicate active overlay name and deleting covered profile are refused without touching the file.
        before_refusal = target.read_bytes()
        for code, kwargs in (
            ("overlay_exists", dict(overlay_add=ov)),
            ("profile_in_use", dict(profiles={"build-fast": None})),
        ):
            with self.subTest(code=code), self.assertRaises(PodError) as caught:
                edit.apply(**kwargs)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(target.read_bytes(), before_refusal)
        # Base profile edit INCLUDING a role change is allowed under an active overlay (a2.7).
        role_changed = edit.apply(profiles={"build-fast": "review codex/gpt-6.1-sol/high"})
        self.assertEqual(role_changed.profiles["build-fast"].role, "review")
        self.assertEqual(routefile.effective_profiles(role_changed)["build-fast"].role, "review")
        self.assertEqual(routefile.effective_profiles(role_changed)["build-fast"].routes, ("codex/gpt-6.1-sol/high",))
        # Restore base profile before ending.
        edit.apply(profiles={"build-fast": "implement antigravity/gemini-4-neon/medium codex/gpt-6.1-sol/high"})
        # Ending removes from `overlays` and records audit in `ended_overlays`.
        res_end, ended = edit.end_overlay(
            name="codex-first", by="bob", at="2026-12-02T22:30:00Z",
            words="back to normal", reason="reset done", source="card-2",
        )
        self.assertEqual(len(ended), 1)
        self.assertEqual((ended[0].ended_by, ended[0].ended_at, ended[0].ended_words, ended[0].ended_reason, ended[0].ended_source),
                         ("bob", "2026-12-02T22:30:00Z", "back to normal", "reset done", "card-2"))
        self.assertEqual(res_end.overlays, [])
        self.assertEqual(len(res_end.ended_overlays), 1)
        self.assertIn("overlays: []  # keep overlay header comment\n", target.read_text())
        # Setting the same overlay name again succeeds and keeps the earlier ended entry in ended_overlays.
        ov2 = routefile.Overlay(
            name="codex-first", kind="profile",
            change={"build-fast": ("codex/gpt-6.1-sol/high",)},
            scope="host", until="manual", words="again", set_by="alice", set_at="2026-12-02T22:45:00Z",
        )
        res2 = edit.apply(overlay_add=ov2)
        self.assertEqual(len(res2.overlays), 1)
        self.assertEqual(len(res2.ended_overlays), 1)

    def test_overlay_edits_preserve_inline_and_standalone_comments_inside_block(self):
        # a2.1: inline comment on a record and standalone (indented + unindented) comments between two records survive ending either.
        template = (
            ROUTES
            + "profiles:\n"
            + "  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.1-sol/high\n"
            + "  ui-light: implement antigravity/claude-sonnet-5-5/high codex/gpt-6.1-sol/high\n"
            + "overlays:  # keep header\n"
            + "  - name: first  # inline on first\n"
            + "    kind: profile\n"
            + "    scope: host\n"
            + "    until: manual\n"
            + '    words: "first words"  # inline note on first\n'
            + "    set_by: alice\n"
            + "    set_at: 2026-12-02T22:00:00Z\n"
            + "    change:\n"
            + "      build-fast: codex/gpt-6.1-sol/high\n"
            + "  # indented standalone owner comment\n"
            + "# unindented standalone owner comment\n"
            + "  - name: second  # inline on second\n"
            + "    kind: profile\n"
            + "    scope: host\n"
            + "    until: manual\n"
            + '    words: "second words"  # inline note on second\n'
            + "    set_by: alice\n"
            + "    set_at: 2026-12-02T22:05:00Z\n"
            + "    change:\n"
            + "      ui-light: codex/gpt-6.1-sol/high\n"
            + "extra_key: untouched\n"
        )
        # End first: second (with its inline comments) and both standalone comments stay intact.
        target = self.write_routes(template)
        res, _ = edit.end_overlay(name="first", by="bob", at="2026-12-02T22:10:00Z", words="end first")
        self.assertEqual([ov.name for ov in res.overlays], ["second"])
        text = target.read_text()
        for kept in (
            "overlays:  # keep header\n",
            "  # indented standalone owner comment\n",
            "# unindented standalone owner comment\n",
            "  - name: second  # inline on second\n",
            '    words: "second words"  # inline note on second\n',
            "extra_key: untouched\n",
        ):
            self.assertIn(kept, text)
        self.assertNotIn("first words", text.split("ended_overlays:", 1)[0])

        # End second from the same template: first (with its inline comments) and both standalone comments stay intact.
        target = self.write_routes(template)
        res, _ = edit.end_overlay(name="second", by="bob", at="2026-12-02T22:10:00Z", words="end second")
        self.assertEqual([ov.name for ov in res.overlays], ["first"])
        text = target.read_text()
        for kept in (
            "overlays:  # keep header\n",
            "  - name: first  # inline on first\n",
            '    words: "first words"  # inline note on first\n',
            "  # indented standalone owner comment\n",
            "# unindented standalone owner comment\n",
            "extra_key: untouched\n",
        ):
            self.assertIn(kept, text)
        self.assertNotIn("second words", text.split("ended_overlays:", 1)[0])

    def test_ended_overlays_bounded_to_20_and_near_256k_limit_always_endable(self):
        # a2.2: ended_overlays holds at most the 20 most recent ended entries; older drop off.
        target = self.write_routes(
            ROUTES + "profiles:\n  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.1-sol/high\n"
        )
        for idx in range(23):
            ov = routefile.Overlay(
                name=f"ov-{idx:02d}", kind="profile",
                change={"build-fast": ("codex/gpt-6.1-sol/high",)},
                scope="host", until="manual", words=f"set {idx}", set_by="alice",
                set_at=f"2026-12-02T22:{idx:02d}:00Z",
            )
            edit.apply(overlay_add=ov)
            res, _ = edit.end_overlay(name=f"ov-{idx:02d}", by="alice", at=f"2026-12-02T22:{idx:02d}:30Z", words=f"end {idx}")
        self.assertEqual(res.overlays, [])
        self.assertEqual(len(res.ended_overlays), routefile.MAX_ENDED_OVERLAYS)
        self.assertEqual([ov.name for ov in res.ended_overlays], [f"ov-{idx:02d}" for idx in range(3, 23)])

        # Near the 256 KiB read limit: set that leaves too little headroom is refused without touching the file.
        base = ROUTES + "profiles:\n  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.1-sol/high\n"
        too_full = base + ("# " + ("a" * 98) + "\n") * ((routefile.MAX_BYTES - len(base) - 500) // 101)
        target = self.write_routes(too_full)
        before = target.read_bytes()
        ov_big = routefile.Overlay(
            name="big", kind="profile", change={"build-fast": ("codex/gpt-6.1-sol/high",)},
            scope="host", until="manual", words="w" * 200, set_by="alice", set_at="2026-12-02T22:00:00Z",
        )
        with self.assertRaises(PodError) as caught:
            edit.apply(overlay_add=ov_big)
        self.assertEqual(caught.exception.code, "preferences_too_large")
        self.assertEqual(target.read_bytes(), before)

        # Any admitted set near the limit can ALWAYS be ended (even with max-length 4-byte ended_* fields).
        admitted_pad_len = routefile.MAX_BYTES - len(base) - 26000
        near_limit = base + ("# " + ("b" * 98) + "\n") * (admitted_pad_len // 101)
        target = self.write_routes(near_limit)
        res_set = edit.apply(overlay_add=ov_big)
        self.assertEqual([ov.name for ov in res_set.overlays], ["big"])
        res_end, ended = edit.end_overlay(
            name="big", by="\U0001f600" * routefile.MAX_OVERLAY_ACTOR, at="2026-12-02T22:05:00Z",
            words="\U0001f600" * routefile.MAX_OVERLAY_TEXT,
            reason="\U0001f600" * routefile.MAX_OVERLAY_TEXT,
            source="\U0001f600" * routefile.MAX_OVERLAY_TEXT,
        )
        self.assertEqual((res_end.status, res_end.overlays, len(ended), len(res_end.ended_overlays)), ("ok", [], 1, 1))
        self.assertLessEqual(len(target.read_bytes()), routefile.MAX_BYTES)

        # Even if a file with an active overlay is hand-padded to the exact 256 KiB limit, end still shrinks and succeeds.
        target = self.write_routes(base)
        edit.apply(overlay_add=ov_big)
        edit.end_overlay(
            name="big", by="\U0001f600" * routefile.MAX_OVERLAY_ACTOR, at="2026-12-02T22:05:00Z",
            words="\U0001f600" * routefile.MAX_OVERLAY_TEXT,
            reason="\U0001f600" * routefile.MAX_OVERLAY_TEXT,
            source="\U0001f600" * routefile.MAX_OVERLAY_TEXT,
        )
        res_set = edit.apply(overlay_add=ov_big)
        current_bytes = target.read_bytes()
        slack = routefile.MAX_BYTES - len(current_bytes)
        if slack > 2:
            target.write_bytes(current_bytes + b"#" + (b"x" * (slack - 2)) + b"\n")
        self.assertEqual(len(target.read_bytes()), routefile.MAX_BYTES)
        res_end2, ended2 = edit.end_overlay(name="big", by="alice", at="2026-12-02T22:10:00Z", words="revert now")
        self.assertEqual((res_end2.status, res_end2.overlays, len(ended2)), ("ok", [], 1))
        self.assertLess(len(target.read_bytes()), routefile.MAX_BYTES)

    def test_staged_write_dropping_overlays_is_refused(self):
        from unittest.mock import patch

        target = self.write_routes(ROUTES + "profiles:\n  build-fast: implement codex/gpt-6.1-sol/high\n")
        before = target.read_bytes()
        ov = routefile.Overlay(
            name="codex-first", kind="profile",
            change={"build-fast": ("codex/gpt-6.1-sol/high",)},
            scope="host", until="manual", words="test", set_by="alice", set_at="2026-12-02T22:00:00Z",
        )
        with patch.object(edit, "_rewrite_record_block", lambda text, key, rem, app, **kwargs: text):
            with self.assertRaises(PodError) as caught:
                edit.apply(overlay_add=ov)
        self.assertEqual(caught.exception.code, "preferences_edit_unsafe")
        self.assertEqual(target.read_bytes(), before)

    def test_review_family_overlay_add_end_validation_and_base_profile_deletes(self):
        target = self.write_routes(
            ROUTES + "profiles:\n  build-fast: implement codex/gpt-6.1-sol/high\n"
            "  extra: review codex/gpt-6.1-sol/high\n"
            "overlays: []  # keep overlay comment\n"
        )
        ov = routefile.Overlay(
            name="codex-reviews", kind="review-family", change=("codex", "antigravity"),
            scope="host", until="manual", words="allow codex and agy",
            reason="quota window", source="card-7", set_by="alice", set_at="2026-12-02T22:00:00Z",
        )
        res = edit.apply(overlay_add=ov)
        self.assertEqual(len(res.overlays), 1)
        self.assertEqual((res.overlays[0].kind, res.overlays[0].change), ("review-family", ("codex", "antigravity")))
        self.assertIn("overlays:  # keep overlay comment\n", target.read_text())

        # A review-family overlay does NOT block deleting a base profile.
        res_del = edit.apply(profiles={"extra": None})
        self.assertNotIn("extra", res_del.profiles)
        self.assertEqual([item.name for item in res_del.overlays], ["codex-reviews"])

        # Invalid review-family payloads are refused cleanly without touching the file.
        before = target.read_bytes()
        for bad_change in ((), ("Codex",), ("codex", "codex"), ("codex/gpt-6.1-sol/high",)):
            with self.subTest(bad_change=bad_change):
                bad_ov = routefile.Overlay(
                    name="bad-rf", kind="review-family", change=bad_change,
                    scope="host", until="manual", words="bad", set_by="alice", set_at="2026-12-02T22:01:00Z",
                )
                with self.assertRaises(PodError) as caught:
                    edit.apply(overlay_add=bad_ov)
                self.assertEqual(caught.exception.code, "agent_invalid")
        self.assertEqual(target.read_bytes(), before)

        # Ending moves it to ended_overlays and restores overlays: [].
        res_end, ended = edit.end_overlay(
            name="codex-reviews", by="bob", at="2026-12-02T22:30:00Z", words="revert reviews",
        )
        self.assertEqual((res_end.overlays, len(ended), len(res_end.ended_overlays)), ([], 1, 1))
        self.assertEqual((res_end.ended_overlays[0].kind, res_end.ended_overlays[0].change),
                         ("review-family", ("codex", "antigravity")))
        self.assertIn("overlays: []  # keep overlay comment\n", target.read_text())

    def test_objective_scoped_overlay_validates_open_objective_and_preserves_setter_fields(self):
        from pod import log
        target = self.write_routes(
            ROUTES + "profiles:\n  build-fast: implement codex/gpt-6.1-sol/high\n"
        )
        ov_missing = routefile.Overlay(
            name="fix-1", kind="profile", change={"build-fast": ("codex/gpt-6.1-sol/high",)},
            scope="objective:issue-1", until="closed:objective:issue-1",
            words="only issue 1", set_by="alice", set_at="2026-12-02T22:00:00Z",
            set_run="run_9", set_handle="term_coord",
        )
        with self.assertRaises(PodError) as caught:
            edit.apply(overlay_add=ov_missing)
        self.assertEqual(caught.exception.code, "objective_unknown")

        obj_log = log.path("acme--widgets", "issue-1")
        with log.writer(obj_log, create=True) as writer:
            writer.append(
                {"kind": "objective", "id": "issue-1", "source": {"kind": "text", "text": "one"},
                 "repository": "acme--widgets", "target": "main", "worktree": "/tmp/w", "branch": "w",
                 "delivery": "none"},
                {"kind": "criterion", "id": "c1", "text": "done", "state": "open"},
            )
        res = edit.apply(overlay_add=ov_missing)
        self.assertEqual((res.overlays[0].scope, res.overlays[0].until, res.overlays[0].set_run, res.overlays[0].set_handle),
                         ("objective:issue-1", "closed:objective:issue-1", "run_9", "term_coord"))
        # Closing the objective prevents adding a new overlay targeting it.
        with log.writer(obj_log) as writer:
            writer.append({"kind": "criterion", "id": "c1", "state": "met", "facts": []})
        ov_closed = routefile.Overlay(
            name="fix-1-again", kind="profile", change={"build-fast": ("codex/gpt-6.1-sol/high",)},
            scope="objective:issue-1", until="closed:objective:issue-1",
            words="too late", set_by="alice", set_at="2026-12-02T22:05:00Z",
        )
        with self.assertRaises(PodError) as caught:
            edit.apply(overlay_add=ov_closed)
        self.assertEqual(caught.exception.code, "objective_closed")
        self.assertEqual(len(routefile.load_raw(target).overlays), 1)

    def test_profile_with_on_refusal_routes_round_trips_and_rejects_malformed_specs(self):
        target = self.write_routes(ROUTES)
        spec = ("review codex/gpt-6.1-sol/high antigravity/gemini-4-neon/high "
                "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high")
        result = edit.apply(profiles={"review-deep": spec})
        prof = result.profiles["review-deep"]
        self.assertEqual(prof.routes, ("codex/gpt-6.1-sol/high", "antigravity/gemini-4-neon/high"))
        self.assertEqual(prof.refusal_routes, ("claude/claude-opus-5-5/high", "antigravity/gemini-4-neon/high"))
        self.assertEqual(routefile.format_profile(prof), spec)
        self.assertIn(f"  review-deep: {spec}\n", target.read_text())
        before = target.read_bytes()
        for bad in (
            "review on-refusal claude/claude-opus-5-5/high",
            "review codex/gpt-6.1-sol/high on-refusal",
            "review codex/gpt-6.1-sol/high on-refusal bad-route",
            "review codex/gpt-6.1-sol/high on-refusal claude/claude-opus-5-5/high on-refusal antigravity/gemini-4-neon/high",
            "review codex/gpt-6.1-sol/high on-refusal claude/claude-opus-5-5/high claude/claude-opus-5-5/high",
        ):
            with self.subTest(bad=bad), self.assertRaises(PodError) as caught:
                edit.apply(profiles={"review-deep": bad})
            self.assertEqual(caught.exception.code, "profile_invalid")
            self.assertEqual(target.read_bytes(), before)
        for pname, bad in (
            ("build-deep", "implement codex/gpt-6.1-sol/high on-refusal antigravity/gemini-4-neon/high"),
            ("scout-fast", "investigate codex/gpt-6.1-sol/high on-refusal antigravity/gemini-4-neon/high"),
        ):
            with self.subTest(pname=pname), self.assertRaises(PodError) as caught:
                edit.apply(profiles={pname: bad})
            self.assertEqual(caught.exception.code, "profile_invalid")
            self.assertIn("review profiles", str(caught.exception))
            self.assertEqual(target.read_bytes(), before)


if __name__ == "__main__":
    import unittest
    unittest.main()
