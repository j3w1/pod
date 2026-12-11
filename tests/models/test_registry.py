import json
import unittest

from pod.models import registry
from tests.support import PodCase


class RegistryTests(unittest.TestCase):
    def test_6_3_astra_and_6_2_sol_match_exactly_at_every_verified_effort(self):
        models = registry.load()
        routes = registry.routes(models)
        astra = registry.find(models, "GPT-6.3 Astra")
        self.assertIsNotNone(astra)
        self.assertEqual((astra.id, astra.agent, astra.provider, astra.pool),
                         ("gpt-6.3-astra", "codex", "OpenAI", "codex"))
        self.assertEqual(astra.efforts, ("low", "medium", "high", "xhigh", "max"))
        for effort in astra.efforts:
            self.assertIn(f"codex/gpt-6.3-astra/{effort}", routes)
            self.assertEqual(registry.read_name(f"GPT-6.3 Astra ({effort})").base, "GPT-6.3 Astra")
        self.assertNotIn("codex/gpt-6.3-astra/ultra", routes)
        self.assertNotIn("codex/gpt-6.3-astra/persistent", routes)

        sol = registry.find(models, "GPT-6.2 Sol")
        self.assertIsNotNone(sol)
        self.assertEqual((sol.id, sol.agent, sol.provider, sol.pool),
                         ("gpt-6.2-sol", "codex", "OpenAI", "codex"))
        self.assertEqual(sol.efforts, ("low", "medium", "high", "xhigh", "max", "ultra"))
        for effort in sol.efforts:
            self.assertIn(f"codex/gpt-6.2-sol/{effort}", routes)
            self.assertEqual(registry.read_name(f"GPT-6.2 Sol ({effort})").base, "GPT-6.2 Sol")

        self.assertIsNone(registry.find(models, "GPT-6.2 Astra"))
        self.assertIsNone(registry.find_by_id(models, "codex", "gpt-6.2-astra"))
        self.assertFalse(any(route.startswith("codex/gpt-6.2-astra/") for route in routes))
        self.assertIsNone(registry.find(models, "GPT-6.2"))
        self.assertIsNone(registry.find(models, "GPT-6.3 Astra Preview"))

    def test_an_entry_is_only_identity_agent_provider_pool_efforts_and_optional_wire(self):
        document = json.loads(registry.FILE.read_text())
        self.assertEqual(set(document), {"schema", "models", "defaults"})
        for entry in document["models"]:
            self.assertLessEqual(set(entry), {"id", "name", "agent", "provider", "pool", "efforts", "wire"})
            self.assertTrue({"id", "name", "agent", "provider", "pool", "efforts"} <= set(entry))

    def test_antigravity_models_pools_and_nine_defaults_are_shipped_in_registry(self):
        models = registry.load()
        neon = registry.find(models, "Gemini 4 Neon", agent="antigravity")
        self.assertIsNotNone(neon)
        self.assertEqual((neon.id, neon.agent, neon.provider, neon.pool, neon.wire),
                         ("gemini-4-neon", "antigravity", "Google", "agy-gemini", "model-suffix"))
        self.assertEqual(neon.efforts, ("low", "medium", "high", "xhigh"))
        hydrogen = registry.find(models, "Gemini 4 Hydrogen", agent="antigravity")
        self.assertIsNotNone(hydrogen)
        self.assertEqual((hydrogen.id, hydrogen.agent, hydrogen.provider, hydrogen.pool, hydrogen.wire),
                         ("gemini-4-hydrogen", "antigravity", "Google", "agy-gemini", "model-suffix"))
        self.assertEqual(hydrogen.efforts, ("low", "medium", "high", "xhigh"))
        routes = registry.routes(models)
        for effort in ("low", "medium", "high", "xhigh"):
            self.assertIn(f"antigravity/gemini-4-hydrogen/{effort}", routes)
        from pod import routefile
        self.assertEqual(routefile.route_family("antigravity/gemini-4-hydrogen/medium"), "Google")
        self.assertEqual(routefile.route_pool("antigravity/gemini-4-hydrogen/medium"), "agy-gemini")
        self.assertEqual(routefile.wire_route("antigravity/gemini-4-hydrogen/medium"),
                         ("antigravity", "gemini-4-hydrogen-medium", None))
        self.assertEqual(routefile.canonical_effective({"agent": "antigravity", "model": "gemini-4-hydrogen-medium"}),
                         "antigravity/gemini-4-hydrogen/medium")
        self.assertEqual(
            [(m.agent, m.id) for m in models],
            [
                ("claude", "claude-opus-5-5"),
                ("claude", "claude-fable-5-1"),
                ("claude", "claude-fable-5-2"),
                ("claude", "claude-sonnet-5-5"),
                ("claude", "claude-haiku-5-5"),
                ("antigravity", "gemini-4-neon"),
                ("antigravity", "gemini-4-hydrogen"),
                ("antigravity", "claude-opus-5-5"),
                ("antigravity", "claude-sonnet-5-5"),
                ("codex", "gpt-6-astra"),
                ("codex", "gpt-6.3-astra"),
                ("codex", "gpt-6.2-sol"),
                ("codex", "gpt-6.1-sol"),
                ("codex", "gpt-6.1-terra"),
                ("codex", "gpt-6-luna"),
            ],
        )
        agy_opus = registry.find_by_id(models, "antigravity", "claude-opus-5-5")
        agy_sonnet = registry.find_by_id(models, "antigravity", "claude-sonnet-5-5")
        claude_opus = registry.find_by_id(models, "claude", "claude-opus-5-5")
        self.assertIsNotNone(agy_opus)
        self.assertIsNotNone(agy_sonnet)
        self.assertIsNotNone(claude_opus)
        self.assertEqual((agy_opus.provider, agy_opus.pool, agy_opus.wire, agy_opus.efforts),
                         ("Anthropic", "agy-claude", "model-suffix", ("low", "medium", "high")))
        self.assertEqual((agy_sonnet.provider, agy_sonnet.pool, agy_sonnet.wire, agy_sonnet.efforts),
                         ("Anthropic", "agy-claude", "model-suffix", ("low", "medium", "high")))
        self.assertEqual((claude_opus.provider, claude_opus.pool), ("Anthropic", "claude-max"))
        defaults = registry.defaults()
        self.assertEqual(defaults["schema"], "pod/v2")
        self.assertEqual(defaults["merge_authorization"], "person")
        self.assertEqual(defaults["review_agents"], ["codex", "antigravity", "claude"])
        self.assertEqual(defaults["default_profiles"],
                         {"implement": "build-fast", "review": "review-fast", "investigate": "scout"})
        self.assertEqual(set(defaults["profiles"]),
                         {"scout-fast", "scout", "scout-deep", "build-fast", "build-deep",
                          "ui-light", "ui-design", "review-fast", "review-deep"})
        self.assertTrue(defaults["profiles"]["scout-fast"].startswith("investigate codex/gpt-6.1-terra/low "))
        self.assertTrue(defaults["profiles"]["scout"].startswith("investigate+mcp antigravity/gemini-4-neon/low "))
        self.assertTrue(defaults["profiles"]["scout-deep"].startswith("investigate+mcp antigravity/claude-opus-5-5/medium "))
        self.assertTrue(defaults["profiles"]["ui-light"].startswith("implement antigravity/claude-sonnet-5-5/high "))
        self.assertTrue(defaults["profiles"]["ui-design"].startswith("implement antigravity/claude-opus-5-5/high "))
        from pod import routefile
        sd = routefile.parse_profile("scout-deep", defaults["profiles"]["scout-deep"])
        self.assertEqual(sd.role, "investigate")
        self.assertTrue(sd.mcp)
        self.assertIsNone(sd.browser_scope)
        self.assertEqual(
            sd.routes,
            (
                "antigravity/claude-opus-5-5/medium",
                "antigravity/gemini-4-hydrogen/high",
                "codex/gpt-6.2-sol/medium",
                "claude/claude-opus-5-5/medium",
            ),
        )
        bd = routefile.parse_profile("build-deep", defaults["profiles"]["build-deep"])
        self.assertEqual(
            bd.routes,
            (
                "antigravity/gemini-4-neon/high",
                "codex/gpt-6.2-sol/high",
                "antigravity/claude-opus-5-5/high",
                "codex/gpt-6.3-astra/high",
                "claude/claude-opus-5-5/high",
            ),
        )
        rf = routefile.parse_profile("review-fast", defaults["profiles"]["review-fast"])
        rd = routefile.parse_profile("review-deep", defaults["profiles"]["review-deep"])
        self.assertEqual(rf.routes, ("codex/gpt-6.1-terra/high", "codex/gpt-6.2-sol/high", "antigravity/gemini-4-neon/high"))
        self.assertEqual(rf.refusal_routes, ("claude/claude-sonnet-5-5/high", "antigravity/gemini-4-neon/high"))
        self.assertEqual(rd.routes, ("codex/gpt-6.2-sol/high", "codex/gpt-6.3-astra/high", "antigravity/gemini-4-neon/high"))
        self.assertEqual(rd.refusal_routes, ("claude/claude-opus-5-5/high", "antigravity/gemini-4-neon/high"))
        for spec in defaults["profiles"].values():
            self.assertNotIn("gpt-6.2-astra", spec)
        for pname in ("scout-fast", "scout", "scout-deep", "build-fast", "build-deep", "ui-light", "ui-design"):
            self.assertEqual(routefile.parse_profile(pname, defaults["profiles"][pname]).refusal_routes, ())

    def test_duplicate_slug_across_different_agents_loads_while_same_agent_duplicate_is_refused(self):
        import tempfile
        from pathlib import Path
        from pod.errors import PodError
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "registry.json"
            ok_doc = {"schema": "pod-registry/v1", "models": [
                {"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "agent": "claude",
                 "provider": "Anthropic", "pool": "claude-max", "efforts": ["high"]},
                {"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "agent": "antigravity",
                 "provider": "Anthropic", "pool": "agy-claude", "efforts": ["high"], "wire": "model-suffix"},
            ]}
            path.write_text(json.dumps(ok_doc))
            loaded = registry.load(path)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(registry.find(loaded, "Claude Opus 5.5", agent="claude").pool, "claude-max")
            self.assertEqual(registry.find(loaded, "Claude Opus 5.5", agent="antigravity").pool, "agy-claude")
            dup_id = {"schema": "pod-registry/v1", "models": [
                {"id": "claude-opus-5-5", "name": "A", "agent": "antigravity",
                 "provider": "Anthropic", "pool": "agy-claude", "efforts": ["high"]},
                {"id": "claude-opus-5-5", "name": "B", "agent": "antigravity",
                 "provider": "Anthropic", "pool": "agy-claude", "efforts": ["high"]},
            ]}
            path.write_text(json.dumps(dup_id))
            with self.assertRaises(PodError) as caught:
                registry.load(path)
            self.assertEqual(caught.exception.code, "registry_invalid")

    def test_fable_5_2_and_ultra_are_routable(self):
        routes = registry.routes(registry.load())
        for effort in ("low", "medium", "high", "xhigh", "max"):
            self.assertIn(f"claude/claude-fable-5-2/{effort}", routes)
        for model in ("gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-astra"):
            self.assertIn(f"codex/{model}/ultra", routes)
        self.assertNotIn("codex/gpt-6-luna/ultra", routes)
        self.assertFalse(any(key.endswith(("/none", "/non-reasoning")) for key in routes))

    def test_one_rule_reads_every_public_row_name(self):
        cases = {
            "Claude Opus 5.5 (high)": registry.RowName("Claude Opus 5.5", effort="high"),
            "Claude Opus 5.5 (high with fallback)": registry.RowName("Claude Opus 5.5", effort="high", fallback=True),
            "GPT-6.1 Terra (non-reasoning)": registry.RowName("GPT-6.1 Terra", non_reasoning=True),
            "GPT-6.1 Sol (ultra)": registry.RowName("GPT-6.1 Sol", effort="ultra"),
            "o3": registry.RowName("o3"),
            "Qwen3.8 Max (0902)": registry.RowName("Qwen3.8 Max", qualifier="0902"),
            "GPT-6 Sol (Daybreak Blue, max)": registry.RowName("GPT-6 Sol", qualifier="Daybreak Blue, max"),
        }
        for name, expected in cases.items():
            self.assertEqual(registry.read_name(name), expected, name)

    def test_names_match_exactly_and_never_by_resemblance(self):
        models = registry.load()
        self.assertEqual(registry.find(models, "gpt-6.1  sol").id, "gpt-6.1-sol")
        self.assertIsNone(registry.find(models, "GPT-6 Sol"))
        self.assertIsNone(registry.find(models, "Claude Fable 5"))

    def test_a_damaged_registry_is_refused(self):
        import tempfile
        from pathlib import Path
        from pod.errors import PodError
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "registry.json"
            base_models = [{"id": "gpt-6.2-sol", "name": "GPT-6.2 Sol", "agent": "codex",
                            "provider": "OpenAI", "pool": "codex", "efforts": ["high"]}]
            for text in (
                "{}",
                '{"schema": "pod-registry/v1", "models": [{"id": "x"}]}',
                json.dumps({"schema": "pod-registry/v1", "models": [
                    {"id": "m-1", "name": "M", "agent": "codex", "provider": "P", "efforts": ["none"]}]}),
                json.dumps({"schema": "pod-registry/v1", "models": base_models,
                            "defaults": {"profiles": {}, "default_profiles": {"implement": "build-fast"}}}),
                json.dumps({"schema": "pod-registry/v1", "models": base_models,
                            "defaults": {"profiles": {"rev": "review codex/gpt-6.2-sol/high"},
                                         "default_profiles": {"implement": "rev"}}}),
                json.dumps({"schema": "pod-registry/v1", "models": base_models,
                            "defaults": {"profiles": {"rev": "review codex/gpt-6.2-sol/high on-refusal claude/missing/high"}}}),
            ):
                path.write_text(text)
                with self.assertRaises(PodError) as caught:
                    registry.load(path)
                self.assertEqual(caught.exception.code, "registry_invalid")


class FreshConfigScoutDeepTests(PodCase):
    def test_fresh_config_resolves_scout_deep_chain_in_order(self):
        from pod import installer, routefile
        from pod.models import edit

        self.write_routes(installer.default_preferences(registry.FILE.parent.parent).decode("utf-8"))
        prefs = routefile.load()
        self.assertEqual(prefs.status, "ok", prefs.problem)
        expected_chain = (
            "antigravity/claude-opus-5-5/medium",
            "antigravity/gemini-4-hydrogen/high",
            "codex/gpt-6.2-sol/medium",
            "claude/claude-opus-5-5/medium",
        )
        for route in expected_chain:
            self.assertIn(route, prefs.enabled())

        first = routefile.resolve_dispatch(prefs, profile="scout-deep")
        self.assertTrue(first.ok, first.error_message)
        self.assertEqual((first.role, first.mcp, first.route), ("investigate", True, expected_chain[0]))

        prefs = edit.apply(paused_agents=["agy-claude"])
        second = routefile.resolve_dispatch(prefs, profile="scout-deep")
        self.assertTrue(second.ok, second.error_message)
        self.assertEqual(second.route, expected_chain[1])

        prefs = edit.apply(paused_agents=["agy-claude", "agy-gemini"])
        third = routefile.resolve_dispatch(prefs, profile="scout-deep")
        self.assertTrue(third.ok, third.error_message)
        self.assertEqual(third.route, expected_chain[2])

        prefs = edit.apply(paused_agents=["agy-claude", "agy-gemini", "codex"])
        fourth = routefile.resolve_dispatch(prefs, profile="scout-deep")
        self.assertTrue(fourth.ok, fourth.error_message)
        self.assertEqual(fourth.route, expected_chain[3])

    def test_fresh_preferences_enable_five_gpt_6_3_astra_efforts_and_no_6_2_astra(self):
        from pod import installer, routefile

        self.write_routes(installer.default_preferences(registry.FILE.parent.parent).decode("utf-8"))
        prefs = routefile.load()
        self.assertEqual(prefs.status, "ok", prefs.problem)
        enabled = set(prefs.enabled())
        for effort in ("low", "medium", "high", "xhigh", "max"):
            self.assertIn(f"codex/gpt-6.3-astra/{effort}", enabled)
        self.assertNotIn("codex/gpt-6.3-astra/ultra", enabled)
        self.assertFalse(any(route.startswith("codex/gpt-6.2-astra/") for route in enabled))


if __name__ == "__main__":
    unittest.main()
