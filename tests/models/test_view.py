from pathlib import Path

from pod import routefile
from pod.models import leaderboard, registry, table, view
from tests.models.support import FIXTURES, ModelCase, ROUTES, current_page, live_page

EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultra"]
CODEX = {"gpt-6.1-sol": EFFORTS, "gpt-6.1-terra": EFFORTS, "gpt-6-astra": EFFORTS, "gpt-6-luna": EFFORTS[:5],
         "gpt-5.6-sol": EFFORTS}


def shot(rows):
    return {"rows": rows, "methodology": "m", "fetched_at": "2026-11-12T00:00:00Z"}


def public(name, index, cost, creator="OpenAI", **extra):
    return {"name": name, "creator": creator, "index_estimated": False, "intelligence_index": index,
            "cost_per_task_usd": cost, "context_window_tokens": None, "time_per_task_min": None,
            "first_answer_token_s": None, **extra}


class ViewCase(ModelCase):
    def build(self, rows=None, routes=None, catalogs=None):
        if routes is not None:
            self.write_routes(routes)
        return view.build(shot=shot(rows) if rows is not None else None, attempt=None,
                          catalogs=catalogs or {"codex": None, "claude": None})

    def by_name(self, model, name):
        return next(row for row in model.rows if row.name == name)


class StateTests(ViewCase):
    def test_6_3_astra_and_6_2_sol_keep_unobserved_efforts_unavailable_and_enable_nothing(self):
        from pod.models import adapters
        self.codex_catalog({"gpt-6.3-astra": EFFORTS[:5], "gpt-6.2-sol": EFFORTS})
        model = self.build(leaderboard.parse(current_page())["rows"], ROUTES, adapters.catalogs())
        for effort in EFFORTS:
            row = next(row for row in model.rows if row.route == f"codex/gpt-6.2-sol/{effort}")
            self.assertEqual((row.state, row.routable, row.adapter, row.preference),
                             ("routable", True, "listed", None))
            self.assertEqual(row.observed, effort == "max")
            if effort != "max":
                self.assertTrue(all(value is None for value in row.metrics.values()))
        for effort in EFFORTS[:5]:
            row = next(row for row in model.rows if row.route == f"codex/gpt-6.3-astra/{effort}")
            self.assertEqual((row.state, row.routable, row.adapter, row.preference),
                             ("routable", True, "listed", None))
            self.assertFalse(row.observed)
            self.assertTrue(all(value is None for value in row.metrics.values()))
        self.assertFalse(any(row.route and row.route.startswith("codex/gpt-6.2-astra/") for row in model.rows))
        self.assertEqual(sorted(row.route for row in model.rows if row.state == "enabled"),
                         ["claude/claude-opus-5-6/high", "codex/gpt-6.1-sol/high"])

    def test_each_state_comes_from_its_one_source(self):
        self.codex_catalog(CODEX)
        from pod.models import adapters
        rows = [public("GPT-6.1 Sol (high)", 50, 0.59), public("Gemini 4 Carbon (high)", 60, 7.76, "Google")]
        model = self.build(rows, ROUTES, adapters.catalogs())
        enabled = self.by_name(model, "GPT-6.1 Sol (high)")
        self.assertEqual((enabled.state, enabled.observed, enabled.adapter, enabled.routable, enabled.preference),
                         ("enabled", True, "listed", True, "enabled"))
        disabled = self.by_name(model, "GPT-6.1 Sol (medium)")
        self.assertEqual((disabled.state, disabled.observed), ("disabled", False))
        unset = self.by_name(model, "GPT-6.1 Sol (ultra)")
        self.assertEqual((unset.state, unset.preference, unset.adapter), ("routable", None, "listed"))
        claude = self.by_name(model, "Claude Opus 5.6 (high)")
        self.assertEqual((claude.state, claude.adapter), ("enabled", "no catalog"))
        other = self.by_name(model, "Gemini 4 Carbon (high)")
        self.assertEqual((other.state, other.route, other.reason), ("no route", None, "not in the shipped registry"))
        adapter_only = self.by_name(model, "GPT-5.6-SOL")
        self.assertEqual((adapter_only.state, adapter_only.adapter, adapter_only.routable),
                         ("no route", "listed", False))
        self.assertIn("not in the shipped registry", adapter_only.reason)

    def test_the_context_column_is_the_public_value_and_the_adapters_is_labelled_in_the_detail(self):
        self.codex_catalog(CODEX)       # the stand-in catalog states 500000 tokens for every model
        from pod.models import adapters, table
        rows = [public("GPT-6.1 Sol (high)", 50, 0.59),
                public("GPT-6.1 Sol (max)", 55, 1.2, context_window_tokens=1_000_000)]
        model = self.build(rows, ROUTES, adapters.catalogs())
        unstated, stated, unobserved = (self.by_name(model, f"GPT-6.1 Sol ({effort})")
                                        for effort in ("high", "max", "low"))
        self.assertEqual([row.adapter_context for row in (unstated, stated, unobserved)], [500000] * 3)
        self.assertEqual([table.cells(row)["context"] for row in (unstated, stated, unobserved)],
                         ["n/a", "1M", "n/a"])
        self.assertNotIn("500k", table.plain(model, model.rows, 200))
        detail = table.detail(unstated, model.snapshot)
        self.assertIn("  Installed adapter: listed; context window stated by the adapter's catalog: 500k", detail)
        self.assertIn("  context_window_tokens: n/a", detail)

    def test_a_public_observation_never_makes_or_enables_a_route(self):
        model = self.build(leaderboard.parse(live_page())["rows"])
        self.assertEqual({row.state for row in model.rows}, {"routable", "no route"})
        self.assertTrue(all(row.provider in registry.SUPPORTED_PROVIDERS for row in model.rows))
        self.assertEqual(sum(row.routable for row in model.rows), len(registry.routes(registry.load())))
        self.assertFalse(routefile.load().path.exists())

    def test_fable_5_2_and_every_adapter_effort_are_routable_and_not_enabled(self):
        self.codex_catalog(CODEX)
        from pod.models import adapters
        catalogs = adapters.catalogs()
        model = self.build(leaderboard.parse(live_page())["rows"], ROUTES, catalogs)
        routes = registry.routes(registry.load())
        for listed in registry.load():
            for effort in (catalogs["codex"].get(listed.id) or {"efforts": []})["efforts"]:
                self.assertIn(listed.route(effort), routes)
        for key in ("claude/claude-fable-5-2/high", "codex/gpt-6.1-sol/ultra", "codex/gpt-6.1-terra/ultra"):
            row = next(row for row in model.rows if row.route == key)
            self.assertEqual((row.routable, row.state, row.preference), (True, "routable", None))
        self.assertEqual(sorted(row.route for row in model.rows if row.state == "enabled"),
                         ["claude/claude-opus-5-6/high", "codex/gpt-6.1-sol/high"])

    def test_a_non_reasoning_row_has_its_reason_its_measurements_and_no_route(self):
        self.codex_catalog(CODEX)
        from pod.models import adapters
        model = self.build(leaderboard.parse(live_page())["rows"], ROUTES, adapters.catalogs())
        row = self.by_name(model, "GPT-6.1 Terra (non-reasoning)")
        self.assertEqual((row.state, row.route, row.routable), ("no route", None, False))
        self.assertIn("installed codex offers no non-reasoning effort for gpt-6.1-terra", row.reason)
        self.assertEqual((row.metrics["intelligence_index"], row.metrics["cost_per_task_usd"]), (31, 0.23))
        self.assertFalse(row.value)

    def test_a_stored_key_the_registry_does_not_list_is_unknown_and_kept(self):
        self.write_routes(ROUTES.replace("routes:\n", "routes:\n  codex/gpt-9/low: disabled\n"))
        model = view.build(shot=None, attempt=None, catalogs={"codex": None, "claude": None})
        row = next(row for row in model.rows if row.route == "codex/gpt-9/low")
        self.assertEqual((row.state, row.routable, row.preference, row.provider),
                         ("unknown", False, "disabled", "OpenAI"))
        self.assertIn("not in the shipped registry", row.reason)

    def test_a_fallback_row_is_used_only_without_an_exact_row_and_duplicates_are_unavailable(self):
        rows = [public("GPT-6.1 Sol (high with fallback)", 49, 0.5), public("GPT-6.1 Sol (high)", 50, 0.59),
                public("GPT-6.1 Sol (low with fallback)", 30, 0.1),
                public("GPT-6.1 Sol (max)", 55, 1.2), public("GPT-6.1 Sol (max)", 56, 1.3)]
        model = self.build(rows)
        high = self.by_name(model, "GPT-6.1 Sol (high)")
        self.assertEqual((high.metrics["intelligence_index"], high.fallback), (50, False))
        low = self.by_name(model, "GPT-6.1 Sol (low)")
        self.assertEqual((low.metrics["intelligence_index"], low.fallback), (30, True))
        duplicate = self.by_name(model, "GPT-6.1 Sol (max)")
        self.assertEqual((duplicate.observed, duplicate.metrics["intelligence_index"]), (False, None))
        self.assertIn("more than once", duplicate.notes[0])
        extra = self.by_name(model, "GPT-6.1 Sol (high with fallback)")
        self.assertEqual(extra.state, "no route")
        self.assertIn("fallback profile of codex/gpt-6.1-sol/high", extra.reason)

    def test_the_browser_view_keeps_a_table_only_fallback_separate_from_its_route(self):
        rows = leaderboard.parse(current_page())["rows"]
        model = view.build(shot=shot(rows), attempt=None, catalogs={}, separate_fallback=True)
        route = self.by_name(model, "Claude Fable 5.2 (max)")
        fallback = self.by_name(model, "Claude Fable 5.2 (max with fallback)")
        self.assertEqual((route.route, route.observed, route.fallback),
                         ("claude/claude-fable-5-2/max", False, False))
        self.assertTrue(all(value is None for value in route.metrics.values()))
        self.assertEqual((fallback.route, fallback.observed, fallback.fallback, fallback.profile),
                         (None, True, True, "max with fallback"))
        self.assertEqual((fallback.metrics["time_per_task_min"], fallback.metrics["first_answer_token_s"]),
                         (40.8, 221.82))

    def test_a_public_model_with_the_same_name_from_another_provider_cannot_supply_route_metrics(self):
        model = self.build([public("GPT-6.1 Sol (high)", 65, 0.5, "Other"),
                            public("GPT-6.1 Sol (high)", 64, 0.5, "Google")])
        rows = [row for row in model.rows if row.name == "GPT-6.1 Sol (high)"]
        # Non-3-provider rows ("Other") are dropped at ingest; Google row stays separate with no model_id.
        self.assertEqual([(row.provider, row.observed, row.metrics["intelligence_index"]) for row in rows],
                         [("OpenAI", False, None), ("Google", True, 64)])
        self.assertIsNone(rows[1].model_id)

    def test_duplicate_observations_remain_inspectable_with_their_own_values(self):
        model = self.build([public("GPT-6.1 Sol (max)", 55, 1.2), public("GPT-6.1 Sol (max)", 56, 1.3)])
        rows = [row for row in model.rows if row.name == "GPT-6.1 Sol (max)"]
        self.assertEqual([(row.observed, row.routable, row.metrics["cost_per_task_usd"]) for row in rows],
                         [(False, True, None), (True, False, 1.2), (True, False, 1.3)])
        self.assertNotEqual(rows[1].public_index, rows[2].public_index)

    def test_structured_fable_fallback_links_in_plain_and_stays_separate_in_browser(self):
        identity = {"model_name": "Claude Fable 5.2", "release": "claude-fable-5-2"}
        entry = public("Claude Fable 5.2 (max with fallback)", 65, 26.54, "Anthropic",
                       **identity, profile="Max, Default Fallback",
                       time_per_task_min=40.8, first_answer_token_s=221.82)
        model = self.build([entry])
        route = self.by_name(model, "Claude Fable 5.2 (max)")
        self.assertEqual((route.observed, route.routable, route.fallback, route.profile),
                         (True, True, True, "Max, Default Fallback"))
        self.assertEqual((route.metrics["time_per_task_min"], route.metrics["first_answer_token_s"]),
                         (40.8, 221.82))
        self.assertFalse(any(row.name == "Claude Fable 5.2 (max with fallback)" for row in model.rows))

        browser = view.build(shot=shot([entry]), attempt=None, catalogs={}, separate_fallback=True)
        b_route = self.by_name(browser, "Claude Fable 5.2 (max)")
        self.assertEqual((b_route.observed, b_route.routable, b_route.metrics["time_per_task_min"]),
                         (False, True, None))
        b_fallback = self.by_name(browser, "Claude Fable 5.2 (max with fallback)")
        self.assertEqual((b_fallback.observed, b_fallback.routable, b_fallback.fallback), (True, False, True))
        self.assertEqual(b_fallback.model_name, b_route.model_name)
        self.assertEqual(b_fallback.profile, "Max, Default Fallback")
        self.assertEqual((b_fallback.metrics["time_per_task_min"], b_fallback.metrics["first_answer_token_s"]),
                         (40.8, 221.82))

        ordinary = public("Claude Fable 5.2 (max)", 65, 26.54, "Anthropic",
                          **identity, profile="Max", time_per_task_min=47.8, first_answer_token_s=245.58)
        profiles = self.build([entry, ordinary])
        route = self.by_name(profiles, ordinary["name"])
        fallback = self.by_name(profiles, entry["name"])
        self.assertEqual((route.observed, route.routable, route.fallback, route.profile), (True, True, False, "Max"))
        self.assertEqual((route.release, fallback.release), (identity["release"], identity["release"]))
        self.assertEqual((route.metrics["first_answer_token_s"], fallback.metrics["first_answer_token_s"]),
                         (245.58, 221.82))

    def test_grouped_sole_fallback_links_to_claude_route(self):
        entry = public("Claude Opus 5.6 (high with fallback)", 51.8, 12.4, "Anthropic",
                       model_name="Claude Opus 5.6", release="claude-opus-5-6", profile="High, Default Fallback")
        model = self.build([entry])
        route = next(row for row in model.rows if row.route == "claude/claude-opus-5-6/high")
        payload = view.as_json(route)
        self.assertTrue(route.observed)
        self.assertEqual(route.metrics["intelligence_index"], 51.8)
        self.assertTrue(payload["fallback_profile"])
        self.assertFalse(any(row.state == "no route" and row.name == entry["name"] for row in model.rows))

        dup = self.build([entry, {**entry, "intelligence_index": 52.0}])
        dup_route = next(row for row in dup.rows if row.route == "claude/claude-opus-5-6/high")
        self.assertFalse(dup_route.observed)
        self.assertIsNone(dup_route.metrics["intelligence_index"])
        self.assertTrue(any("more than once" in note for note in dup_route.notes))

    def test_grouped_non_fallback_wins_over_fallback(self):
        identity = {"model_name": "Claude Opus 5.5", "release": "claude-opus-5-5"}
        fb = public("Claude Opus 5.5 (high with fallback)", 51.8, 12.4, "Anthropic",
                    **identity, profile="High, Default Fallback")
        exact = public("Claude Opus 5.5 (high)", 53.2, 13.0, "Anthropic", **identity, profile="High")
        model = self.build([fb, exact])
        row = next(row for row in model.rows if row.route == "antigravity/claude-opus-5-5/high")
        self.assertEqual((row.observed, row.metrics["intelligence_index"], row.fallback), (True, 53.2, False))
        self.assertFalse(view.as_json(row)["fallback_profile"])
        extra = self.by_name(model, fb["name"])
        self.assertEqual((extra.state, extra.fallback, extra.metrics["intelligence_index"]), ("no route", True, 51.8))

    def test_a_tagged_antigravity_row_links_by_public_name_with_or_without_a_direct_row(self):
        identity = {"model_name": "Claude Opus 5.5", "release": "claude-opus-5-5"}
        high = public("Claude Opus 5.5 (high with fallback)", 51.8, 12.4, "Anthropic",
                      **identity, profile="High, Default Fallback")
        maximum = public("Claude Opus 5.5 (max with fallback)", 55.0, 18.0, "Anthropic",
                         **identity, profile="Max, Default Fallback")
        shipped = registry.load()
        direct = registry.Model("claude-opus-5-5", "Claude Opus 5.5", "claude", "Anthropic", "claude-max",
                                ("low", "medium", "high", "xhigh", "max"))
        for models, linked in ((shipped, ["antigravity"]), ([direct, *shipped], ["claude", "antigravity"])):
            with self.subTest(linked=linked):
                model = view.build(models=models, shot={"rows": [high, maximum]}, attempt=None,
                                   preferences=routefile.load(), catalogs={})
                rows = [row for row in model.rows if (row.route or "").endswith("/claude-opus-5-5/high")]
                self.assertEqual([row.agent for row in rows], linked)
                for row in rows:
                    self.assertEqual((row.observed, row.metrics["intelligence_index"], row.fallback),
                                     (True, 51.8, True))
                    self.assertTrue(view.as_json(row)["fallback_profile"])
                    self.assertEqual(row.notes, [])
                self.assertFalse(any(row.route == "antigravity/claude-opus-5-5/max" for row in model.rows))
                self.assertFalse(any(row.state == "no route" and row.name == high["name"] for row in model.rows))
        wrong_creator = self.build([public("Claude Opus 5.5 (high with fallback)", 51.8, 12.4, "Google",
                                           **identity, profile="High, Default Fallback")])
        agy_wrong = next(row for row in wrong_creator.rows if row.route == "antigravity/claude-opus-5-5/high")
        self.assertFalse(agy_wrong.observed)

    def test_a_structured_model_name_that_ends_in_effort_text_stays_unqualified(self):
        entry = public("GPT-6.1 Sol (high)", 56, 1.3,
                       model_name="GPT-6.1 Sol (high)", release="gpt-6-1-sol-high", profile=None)
        model = self.build([entry])
        route, observation = [row for row in model.rows if row.name == entry["name"]]
        self.assertEqual((route.routable, route.observed), (True, False))
        self.assertEqual((observation.model_name, observation.release, observation.profile),
                         (entry["model_name"], entry["release"], None))
        self.assertEqual((observation.routable, observation.metrics["intelligence_index"]), (False, 56))


class ValueTests(ViewCase):
    def test_the_rule_on_the_public_table(self):
        model = self.build(leaderboard.parse(live_page())["rows"])
        self.assertEqual(sorted(row.name for row in model.rows if row.value),
                         ["Claude Fable 5.2 (high)", "Claude Fable 5.2 (max)", "GPT-6.1 Sol (high)",
                          "GPT-6.1 Sol (max)", "GPT-6.1 Sol (medium)"])
        self.assertTrue(all(row.routable for row in model.rows if row.value))

    def test_tolerance_and_floor_are_the_two_constants(self):
        self.assertEqual((view.VALUE_TOLERANCE_POINTS, view.VALUE_FLOOR_QUANTILE), (2, 0.5))
        rows = [public("GPT-6.1 Sol (max)", 60, 5.0),      # beaten: xhigh is cheaper within 2 points
                public("GPT-6.1 Sol (xhigh)", 58, 2.0),    # marked
                public("GPT-6.1 Sol (high)", 55, 1.0),     # marked: 3 points below xhigh, nothing cheaper near it
                public("GPT-6.1 Sol (medium)", 40, 0.5),   # below the median of 47.5
                public("GPT-6.1 Sol (low)", 30, 0.1)]
        model = self.build(rows + [public("GPT-6.1 Terra (high)", 30, 0.2)])
        self.assertEqual(sorted(row.name for row in model.rows if row.value),
                         ["GPT-6.1 Sol (high)", "GPT-6.1 Sol (xhigh)"])

    def test_estimated_fallback_unroutable_and_unmeasured_rows_are_left_out(self):
        rows = [public("GPT-6.1 Sol (max)", 60, 5.0),
                public("GPT-6.1 Sol (xhigh)", 60, 1.0, index_estimated=True),
                public("GPT-6.1 Sol (high with fallback)", 60, 0.5),
                public("Gemini 4 Carbon (high)", 60, 0.1, "Google"),
                public("GPT-6.1 Terra (non-reasoning)", 60, 0.01),
                public("GPT-6.1 Sol (low)", 59, None)]
        model = self.build(rows)
        self.assertEqual([row.name for row in model.rows if row.value], ["GPT-6.1 Sol (max)"])

    def test_grouped_fallback_linked_routes_are_never_marked_high_value(self):
        rows = [public("GPT-6.1 Sol (max)", 60, 5.0),
                public("Claude Opus 5.5 (high with fallback)", 70, 0.1, "Anthropic",
                       model_name="Claude Opus 5.5", release="claude-opus-5-5", profile="High, Default Fallback")]
        model = self.build(rows)
        row = next(row for row in model.rows if row.route == "antigravity/claude-opus-5-5/high")
        self.assertEqual((row.observed, row.fallback, row.value), (True, True, False))
        self.assertFalse(view.as_json(row)["high_value"])
        self.assertEqual([row.name for row in model.rows if row.value], ["GPT-6.1 Sol (max)"])

    def test_marking_changes_no_state(self):
        target = self.write_routes(ROUTES)
        before = target.read_bytes()
        model = self.build(leaderboard.parse(live_page())["rows"])
        self.assertTrue(any(row.value and row.state != "enabled" for row in model.rows))
        self.assertEqual(target.read_bytes(), before)


class SelectTests(ViewCase):
    def setUp(self):
        super().setUp()
        self.model = self.build(leaderboard.parse(live_page())["rows"], ROUTES)

    def test_default_filter_keeps_routed_providers_and_all_keeps_everything(self):
        routed = view.select(self.model)
        self.assertEqual({row.provider for row in routed}, {"Anthropic", "Google", "OpenAI"})
        self.assertEqual(len(view.select(self.model, provider="all")), len(self.model.rows))
        self.assertEqual({row.provider for row in view.select(self.model, provider="Anthropic")}, {"Anthropic"})
        self.assertEqual({row.provider for row in view.select(self.model, provider="Google")}, {"Google"})

    def test_sorting_puts_unavailable_values_last_in_both_directions(self):
        for reverse in (False, True):
            rows = view.select(self.model, sort="cost", reverse=reverse)
            values = [row.metrics["cost_per_task_usd"] for row in rows]
            have = [value for value in values if value is not None]
            self.assertEqual(values[:len(have)], sorted(have, reverse=reverse))
            self.assertTrue(all(value is None for value in values[len(have):]))
        self.assertEqual(view.select(self.model)[0].name, "Claude Fable 5.2 (max)")

    def test_search_matches_names_routes_and_states(self):
        self.assertEqual({row.model_id for row in view.select(self.model, search="terra") if row.routable},
                         {"gpt-6.1-terra"})
        self.assertEqual({row.state for row in view.select(self.model, search="enabled")}, {"enabled"})
        self.assertEqual(view.select(self.model, search="no such thing"), [])


class SupplementalDetailsTests(ModelCase):
    @classmethod
    def setUpClass(cls):
        source = (FIXTURES / "leaderboard-profiles.html").read_text(encoding="utf-8")
        cls.shot = {**leaderboard.parse(source), "units": leaderboard.UNITS}

    def test_detail_shows_full_measurements_and_their_leaderboard_source(self):
        shot_doc = {"source": leaderboard.URL, "units": leaderboard.UNITS}
        row = view.Row("Claude Fable 5.2 (max with fallback)", "Anthropic", "no route",
                       observed=True, fallback=True)
        row.metrics.update(intelligence_index=64.987654, cost_per_task_usd=26.543219,
                           time_per_task_min=40.81234, first_answer_token_s=221.823456)
        lines = [line.strip() for line in table.detail(row, shot_doc)]
        self.assertIn("State: no route", lines)
        self.assertIn("intelligence_index: 64.987654  [index points]", lines)
        self.assertIn("cost_per_task_usd: 26.543219  [US dollars per benchmark task]", lines)
        self.assertIn("time_per_task_min: 40.81234  [minutes per benchmark task]", lines)
        self.assertIn("first_answer_token_s: 221.823456  [seconds]", lines)
        self.assertTrue(any(leaderboard.URL in line for line in lines))

    def test_detail_displays_exact_supplemental_metrics_and_scores_for_the_selected_profile(self):
        model = view.build(shot=self.shot, attempt=None, catalogs={})
        low = next(row for row in model.rows if row.route == "claude/claude-fable-5-2/low")
        maximum = next(row for row in model.rows if row.route == "claude/claude-fable-5-2/max")
        self.assertTrue(low.fallback and maximum.fallback)
        lines = [line.strip() for line in table.detail(low, model.snapshot)]
        for expected in (
            "Time to first token: 7.313568137324001  [seconds]",
            "Output speed: 111.74295995068549  [tokens per second]",
            "Omniscience: 62.93333333333333  [net score points]",
            "Input token price: 8  [US dollars per million tokens]",
            "Output token price: 40  [US dollars per million tokens]",
            "Cache hit price: 0.2  [US dollars per million tokens]",
            "Cache write price: 10  [US dollars per million tokens]",
            "Benchmark critpt: 0.294285714285714  [each benchmark's native score]",
            "Benchmark gdpval-aa-normalized: 1545.68  [each benchmark's native score]",
        ):
            self.assertIn(expected, lines)
        self.assertIn("Benchmark critpt: 0.354285714285714  [each benchmark's native score]",
                      [line.strip() for line in table.detail(maximum, model.snapshot)])

    def test_detail_uses_the_observation_index_for_duplicate_names_and_summarizes_missing_values(self):
        entry = next(row for row in self.shot["rows"] if row["name"] == "Claude Fable 5.2 (low with fallback)")
        duplicate = {**entry, "name": "Gemini 4 Carbon (high)", "model_name": "Gemini 4 Carbon", "creator": "Google",
                     "profile": None, "release": "gemini-4-carbon-second", "output_tokens_per_s": None,
                     "benchmark_scores": {"critpt": 0, "gpqa-diamond": None}}
        shot_doc = {**self.shot, "rows": [*self.shot["rows"], duplicate]}
        model = view.build(shot=shot_doc, attempt=None, catalogs={})
        selected = next(row for row in model.rows if row.release == duplicate["release"])
        lines = [line.strip() for line in table.detail(selected, model.snapshot)]
        self.assertIn("Benchmark critpt: 0  [each benchmark's native score]", lines)
        self.assertFalse(any("gpqa-diamond" in line for line in lines))
        summary = next(line for line in lines if line.startswith("Supplemental measurements unavailable"))
        self.assertIn("Output speed", summary)
        self.assertIn("1 of 2 benchmark scores", summary)


if __name__ == "__main__":
    import unittest
    unittest.main()
