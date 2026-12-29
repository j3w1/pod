import os
import unittest.mock

from pod import cli, commands, log, maintenance, orca, routefile, state
from pod.errors import PodError
from tests.core.support import CoreCase, ROUTES


class DispatchTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.opened()

    def start(self, **options):
        return commands.dispatch(self.repo, None, **{"role": "implement", "title": "write", "spec": "Do it.", **options})

    def test_an_objective_that_names_removed_routes_still_loads_and_finishes(self):
        removed = ("antigravity/gemini-4-hydrogen/high", "claude/claude-opus-5-5/high")
        self.write_routes("schema: pod/v2\nroutes:\n" + "".join(f"  {route}: enabled\n" for route in removed)
                          + "preferred: null\npinned: null\n")
        for route in removed:
            commands.dispatch(self.repo, None, role="investigate", route=route, reason="older record",
                              title="older work", spec="Look.")
        self.write_routes("schema: pod/v2\nroutes:\n  claude/claude-opus-5-6/high: enabled\n"
                          "preferred: null\npinned: null\n")
        started = [item for item in self.entries("issue-5") if item["fact"] == "assignment"]
        for item in started:
            self.finish(item["task"], {"outcome": "succeeded"})
            commands.accept(self.repo, None, item["id"])
        document = commands.status(self.repo, None, remote=False, typed=True)
        self.assertEqual(["/".join(item["requested_route"][key] for key in ("agent", "model", "effort"))
                          for item in document["assignment_records"]], list(removed))

    def test_it_starts_one_worker_on_the_requested_route_with_a_frozen_packet(self):
        started = self.start(paths_=["src/"], route="codex/sol/high", reason="test route")
        task = self.orca()["tasks"][started["task"]]
        self.assertEqual(task["task_title"], "[widget:a1] implement · sol/high · write")
        self.assertIn("Change only: src", task["spec"])
        self.assertIn('"outcome"', task["spec"])
        self.assertIn("Run tests in the foreground.", task["spec"])     # a builder never ends a turn on a background run
        self.assertIn("Never end a turn while a background run is pending", task["spec"])
        self.assertIn("when you cannot finish, with what blocked you", task["spec"])   # a blocked builder still reports
        row = {**self.entries("widget")[-2], **self.entries("widget")[-1]}
        self.assertEqual((row["route"], row["paths"], row["task"], row["dispatch"]),
                         ("codex/sol/high", ["src"], started["task"], started["dispatch"]))
        import hashlib
        self.assertEqual(row["packet"], hashlib.sha256(task["spec"].encode()).hexdigest())
        self.assertNotIn("spec", row)                # the task text is Orca's; Pod keeps its digest

    def test_a_review_brief_says_a_required_finding_is_about_a_file_of_the_commit(self):
        self.commit({"src/a.py": "a\n"})
        started = self.start(role="review", route="codex/sol/high", reason="test route")
        spec = self.orca()["tasks"][started["task"]]["spec"]
        self.assertIn("A required finding is about a file of the commit.", spec)
        self.assertIn("name the path of the file that should hold it", spec)
        self.assertIn("such as the pull request description, is advisory", spec)

    def test_status_lists_typed_routes_and_events_next_to_the_strings(self):
        self.start(paths_=["src/"], route="codex/sol/high", reason="test route", title="typed status")
        view = commands.status(self.repo, None, remote=False, typed=True)
        self.assertTrue(view["assignments"][0].startswith("a1 implement"))      # the string list stays
        record = view["assignment_records"][0]
        self.assertEqual(record["requested_route"],
                         {"agent": "codex", "model": "sol", "effort": "high", "fallback_tag": None})
        self.assertEqual(record["effective_route"]["model"], "sol")
        self.assertEqual([item["kind"] for item in record["events"]], ["dispatched"])
        self.assertIsInstance(record["events"][0]["at"], int)
        self.assertEqual(record["events"][0]["detail"], "typed status")
        self.assertNotIn("assignment_records", commands.resume(self.repo, None))     # only the status surface
        plain = commands.status(self.repo, None, remote=False)
        self.assertNotIn("assignment_records", plain)                               # plain status is unchanged
        self.assertEqual(commands.status(self.repo, None, remote=False, typed=True)["events"], [])
        self.assertEqual(record["effective_route"], {**record["requested_route"]})

    def test_typed_status_handles_two_part_routes_unconfirmed_starts_and_event_order(self):
        base = [{"kind": "objective", "id": "o", "at": "2026-01-01T00:00:00Z"},
                {"kind": "assignment", "id": "a1", "role": "review", "route": "antigravity/gemini-4-neon/high",
                 "effective": "antigravity/gemini-4-neon", "dispatch": "d1", "title": "two part"},
                {"kind": "fact", "fact": "review", "reviewer": "a1", "verdict": "pass"},
                {"kind": "fact", "fact": "result", "assignment": "a1", "decision": "read", "outcome": "done"},
                {"kind": "assignment", "id": "a2", "role": "implement", "route": "codex/sol/high", "title": "lost reply",
                 "requested_review_fallback_reason": "mixed authors: x"},
                {"kind": "assignment", "id": "a3", "role": "implement", "route": "codex/sol/high", "dispatch": "d3",
                 "effective_unknown": True, "title": "unknown effective"},
                {"kind": "assignment", "id": "a5", "role": "implement", "route": "codex/sol/high", "dispatch": "d5",
                 "title": "no launch observed"},
                {"kind": "assignment", "id": "a4", "role": "implement", "route": "codex/sol/high", "void": True,
                 "dispatch": "d4", "title": "failed start"},
                {"kind": "effect", "effect": "merge", "phase": "outcome", "id": "m", "merged": True, "observed": "merged"}]
        stamps = ["2026-01-01T00:00:00Z", "2026-01-01T00:00:05Z", "bad", "2026-01-01T00:00:03Z"] + ["2026-01-01T00:01:00Z"] * 6
        folded = state.fold([{**entry, "n": i, "at": stamps[i]} for i, entry in enumerate(base)])
        records, merges = commands._assignment_records(folded)
        by = {row["assignment"]: row for row in records}
        self.assertEqual(by["a1"]["effective_route"]["effort"], None)
        self.assertEqual(by["a2"]["requested_route"]["fallback_reason"], "mixed authors: x")
        self.assertEqual([e["kind"] for e in by["a1"]["events"]], ["dispatched", "review_verdict", "accepted"])
        self.assertIsNone(by["a1"]["events"][1]["at"])                      # unknown time keeps log order
        self.assertEqual((by["a2"]["events"], by["a2"]["effective_route"]), ([], None))
        self.assertIsNone(by["a3"]["effective_route"])
        self.assertIsNone(by["a4"]["effective_route"])
        self.assertIsNone(by["a5"]["effective_route"])                      # no observed launch: ambiguous stays null
        self.assertEqual(commands._assignment_records(state.fold([{**base[0], "n": 0, "at": stamps[0]}])), ([], []))
        self.assertEqual([m["kind"] for m in merges], ["merged"])           # with or without assignments
        self.assertEqual(commands._assignment_records(state.fold(
            [{**base[0], "n": 0, "at": stamps[0]}, {**base[-1], "n": 1, "at": stamps[1]}]))[1][0]["kind"], "merged")

    def test_the_worker_tab_is_renamed_and_a_failed_rename_only_adds_a_note(self):
        started = self.start(title="roles cards", route="codex/sol/high", reason="test route", paths_=["first/"])
        self.assertEqual(self.orca()["titles"], {f"term_{started['dispatch']}": "Builder │ sol/high │ roles cards"})
        self.assertNotIn("note", started)
        self.set_orca(rename_fails=True, titles={"term_ctx_2": "worker-task_2"})
        later = self.start(title="x" * 80, paths_=["other/"], worktree="new-child")
        self.assertIn("terminal_not_found", later["note"])
        self.assertTrue(self.entries("widget")[-1]["dispatch"])
        self.assertNotIn("void", self.entries("widget")[-1])
        self.assertEqual(self.orca()["titles"][f"term_{later['dispatch']}"], f"worker-{later['task']}")
        self.assertEqual(self.orca()["starts"], 2)
        self.set_orca(rename_fails=False)
        long = self.start(title="y" * 80, paths_=["third/"], worktree="new-child")
        long_title = self.orca()["titles"][f"term_{long['dispatch']}"]
        self.assertTrue(long_title.startswith("Builder │ opus/high │ "), long_title)
        self.assertTrue(long_title.endswith("…"))
        self.assertLessEqual(len(long_title.split(" │ ")[2]), 34)

    def test_the_tab_title_shows_the_route_orca_started(self):
        self.set_orca(effective={"agent": "codex", "model": "sol", "effort": "low"})
        started = self.start(title="t", route="codex/sol/high", reason="test route", paths_=["e/"])
        self.assertEqual(self.orca()["titles"][f"term_{started['dispatch']}"], "Builder │ sol/low │ t")

    def test_tab_title_uses_ce_dev_role_words_and_short_models(self):
        role_cases = (
            (None, "implement", "Builder"),
            (None, "review", "Reviewer"),
            (None, "investigate", "Scout"),
            ("build-fast", "implement", "Builder"),
            ("build-deep", "implement", "Builder (deep)"),
            ("ui-design", "implement", "Builder (UI)"),
            ("ui-light", "implement", "Builder (UI)"),
            ("ui-accessibility", "implement", "Builder (UI)"),
            ("ui-analyst", "implement", "Builder (UI)"),
            ("ui-challenger", "implement", "Builder (UI)"),
            ("review-fast", "review", "Reviewer (fast)"),
            ("review-deep", "review", "Reviewer (deep)"),
            ("scout", "investigate", "Scout"),
            ("scout-fast", "investigate", "Scout"),
            ("scout-deep", "investigate", "Scout (deep)"),
            ("analyst", "investigate", "Analyst"),
            ("analyst-deep", "investigate", "Analyst"),
            ("repo-analyst", "investigate", "Analyst"),
            ("challenger", "review", "Challenger"),
            ("challenger-deep", "investigate", "Challenger"),
            ("custom-worker", "implement", "Builder"),
            ("custom-worker", "review", "Reviewer"),
            ("custom-worker", "investigate", "Scout"),
        )
        for profile, role, expected in role_cases:
            with self.subTest(profile=profile, role=role):
                rendered = commands._tab_title(profile, role, "codex/gpt-6.2-sol/high", "check tabs")
                self.assertEqual(rendered, f"{expected} │ sol/high │ check tabs")
                first_word = rendered.split(" │ ", 1)[0].lower()
                self.assertNotIn(first_word, ("implement", "investigate", "review"))
                if profile:
                    self.assertNotIn(profile, rendered)
        # Long topics and 96-character model tokens stay <= 60 chars while keeping role, topic and effort.
        long_rev = commands._tab_title("review-deep", "review", "codex/gpt-6.3-astra/xhigh", "very " * 20)
        self.assertTrue(long_rev.startswith("Reviewer (deep) │ astra/xhigh │ "))
        self.assertTrue(long_rev.endswith("…"))
        self.assertLessEqual(len(long_rev.split(" │ ")[2]), 34)
        long_model = commands._tab_title("review-deep", "review", "codex/" + "m" * 96 + "/high", "audit tab title length")
        self.assertEqual(long_model, f"Reviewer (deep) │ {'m' * 16}/high │ audit tab title length")
        model_cases = (
            ("claude/claude-opus-5-6/high", "opus/high"),
            ("claude/claude-sonnet-5-6/medium", "sonnet/med"),
            ("claude/claude-opus-5-5/high", "opus/high"),
            ("claude/claude-sonnet-5-5/medium", "sonnet/med"),
            ("claude/claude-haiku-5-5/low", "haiku/low"),
            ("claude/claude-fable-5-2/high", "fable/high"),
            ("antigravity/gemini-4-neon/xhigh", "neon/xhigh"),
            ("antigravity/gemini-4-neon", "neon"),
            ("antigravity/gemini-helium/medium", "helium/med"),
            ("antigravity/gemini-4-hydrogen/medium", "hydrogen/med"),
            ("antigravity/gemini-4-hydrogen/xhigh", "hydrogen/xhigh"),
            ("antigravity/gemini-4-hydrogen", "hydrogen"),
            ("codex/gpt-6.2-sol/medium", "sol/med"),
            ("codex/gpt-6.1-terra/low", "terra/low"),
            ("codex/gpt-6.3-astra/high", "astra/high"),
            ("codex/gpt-6.2-astra/high", "astra/high"),
            ("codex/gpt-6-luna/low", "luna/low"),
            ("codex/acme-7-nova-2.1/high", "nova/high"),
            ("codex/vendor-zephyr-v3/medium", "zephyr/med"),
            ("codex/1-2-3/low", "1-2-3/low"),
            ("codex/4.0-5.1/high", "4.0-5.1/high"),
        )
        self.assertEqual(commands.SHORT_MODELS["gemini-4-hydrogen"], "hydrogen")
        self.assertEqual(commands.SHORT_MODELS["gpt-6.3-astra"], "astra")
        self.assertEqual(commands.SHORT_MODELS["gpt-6.2-astra"], "astra")
        for route, expected_tail in model_cases:
            with self.subTest(route=route):
                self.assertEqual(commands._tab_title("build-fast", "implement", route, "topic"),
                                 f"Builder │ {expected_tail} │ topic")
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.1-terra/low: enabled\n"
            "preferred: null\npinned: null\n"
            "profiles:\n"
            "  build-deep: implement antigravity/gemini-4-neon/high\n"
            "  ui-analyst: implement claude/claude-opus-5-5/high\n"
            "  ui-design: implement claude/claude-opus-5-5/high\n"
            "  analyst-deep: investigate antigravity/gemini-4-neon/high\n"
            "  challenger: review codex/gpt-6.2-sol/medium\n"
            "  review-fast: review codex/gpt-6.1-terra/high\n"
            "  scout-deep: investigate antigravity/gemini-4-neon/high\n"
        )
        self.write_routes(cfg)
        self.commit({"src/a.py": "a\n"})
        deep = commands.dispatch(self.repo, None, profile="build-deep", title="core refactor", spec="Build.", paths_=["src/"])
        ui = commands.dispatch(self.repo, None, profile="ui-analyst", title="card contrast", spec="Style.", paths_=["ui/"],
                               worktree="new-child")
        analyst = commands.dispatch(self.repo, None, profile="analyst-deep", title="latency study", spec="Study.")
        challenger = commands.dispatch(self.repo, None, profile="challenger", title="stress check", spec="Challenge.")
        reviewer = commands.dispatch(self.repo, None, profile="review-fast", title="check diff", spec="Review.")
        scout = commands.dispatch(self.repo, None, profile="scout-deep", title="find callers", spec="Search.")
        titles = self.orca()["titles"]
        self.assertEqual(titles[f"term_{deep['dispatch']}"], "Builder (deep) │ neon/high │ core refactor")
        self.assertEqual(titles[f"term_{ui['dispatch']}"], "Builder (UI) │ opus/high │ card contrast")
        look = commands.dispatch(self.repo, None, profile="ui-design", title="look b", spec="Style.", paths_=["look/"],
                                 worktree="new-child")
        self.assertEqual(self.orca()["titles"][f"term_{look['dispatch']}"],
                         "Builder (UI) │ opus/high │ look b")          # a ui-design worker in a Git worktree builds UI
        self.assertEqual(titles[f"term_{analyst['dispatch']}"], "Analyst │ neon/high │ latency study")
        self.assertEqual(titles[f"term_{challenger['dispatch']}"], "Challenger │ sol/med │ stress check")
        self.assertEqual(titles[f"term_{reviewer['dispatch']}"], "Reviewer (fast) │ terra/high │ check diff")
        self.assertEqual(titles[f"term_{scout['dispatch']}"], "Scout (deep) │ neon/high │ find callers")
        # worker-start --task-title starts with the stable '[<objective>:<ident>]' marker used by the naming daemon.
        self.assertTrue(
            self.orca()["tasks"][deep["task"]]["task_title"].startswith(f"[widget:{deep['assignment']}] ")
        )
        # Exact example string, stripping accidental objective:aN prefix from topic.
        self.assertEqual(
            commands._tab_title("build-deep", "implement", "antigravity/gemini-4-neon/high",
                                "#520 lifecycle implementation"),
            "Builder (deep) │ neon/high │ #520 lifecycle implementation",
        )
        self.assertEqual(
            commands._tab_title("build-deep", "implement", "antigravity/gemini-4-neon/high",
                                "issue-520-v5:a11 #520 lifecycle implementation"),
            "Builder (deep) │ neon/high │ #520 lifecycle implementation",
        )
        director_case = commands._tab_title(
            "build-deep", "implement", "antigravity/gemini-4-neon/high",
            "issue-588:a27 Finish native Analyst projection",
        )
        self.assertEqual(director_case, "Builder (deep) │ neon/high │ Finish native Analyst projection")
        self.assertEqual(director_case.count("neon/high"), 1)
        self.assertTrue(director_case.startswith("Builder (deep) │ "))
        # Role comes only from profile (never 'Reviewer · build-deep …'), and dispatch refuses role/profile mismatch.
        self.assertEqual(
            commands._tab_title("build-deep", "review", "antigravity/gemini-4-neon/high", "check diff"),
            "Builder (deep) │ neon/high │ check diff",
        )
        self.refused("profile_role_mismatch", commands.dispatch, self.repo, None,
                     role="review", profile="build-deep", title="mismatch", spec="Review.")

    def test_explicit_tab_role_overrides_profile_and_rejects_invalid_names(self):
        self.assertEqual(commands._tab_role("scout-deep", "investigate", tab_role="Challenger"), "Challenger")
        self.assertEqual(commands._tab_role("ui-light", "implement", tab_role="Designer"), "Designer")
        self.assertEqual(commands._tab_role("ui-design", "implement", tab_role="Designer"), "Designer")
        self.assertEqual(commands._tab_role("scout-deep", "investigate"), "Scout (deep)")
        self.assertEqual(
            commands._tab_title("scout-deep", "investigate", "antigravity/gemini-4-neon/medium",
                                "challenge plan", tab_role="Challenger"),
            "Challenger │ neon/med │ challenge plan",
        )
        self.assertEqual(
            commands._tab_title("ui-light", "implement", "claude/claude-sonnet-5-5/high",
                                "sketch card", tab_role="Designer"),
            "Designer │ sonnet/high │ sketch card",
        )
        self.assertEqual(
            commands._tab_title("ui-design", "implement", "claude/claude-opus-5-5/high",
                                "draw map", tab_role="Designer"),
            "Designer │ opus/high │ draw map",
        )
        self.assertEqual(
            commands._tab_title("scout-deep", "investigate", "antigravity/gemini-4-neon/medium",
                                "challenge plan", flagged=True, tab_role="Challenger"),
            "⚑ Challenger │ neon/med │ challenge plan",
        )
        self.assertEqual(
            commands._tab_title("scout-deep", "investigate", "antigravity/gemini-4-neon/medium", "challenge plan"),
            "Scout (deep) │ neon/med │ challenge plan",
        )

        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  claude/claude-sonnet-5-5/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "profiles:\n"
            "  scout-deep: investigate antigravity/gemini-4-neon/medium\n"
            "  ui-light: implement claude/claude-sonnet-5-5/high\n"
            "  ui-design: implement claude/claude-opus-5-5/high\n"
        )
        self.write_routes(cfg)
        for bad in ("", "   ", "A" * 25, "Bad│Role", "Line\nBreak", "Carriage\rReturn", "Trail\n",
                    "Line\u2028Sep", "Trail\u2028", "Para\u2029Sep", "Next\u0085Line",
                    "Vert\vTab", "Form\fFeed", "File\x1cSep", "Group\x1dSep", "Rec\x1eSep"):
            with self.subTest(bad=bad):
                self.refused("tab_role_invalid", commands.dispatch, self.repo, None, profile="scout-deep",
                             title="t", spec="s", tab_role=bad)
                self.refused("tab_role_invalid", commands.dispatch, self.repo, None, profile="scout-deep",
                             dry_run=True, tab_role=bad)

        challenger = commands.dispatch(self.repo, None, profile="scout-deep", title="challenge plan",
                                       spec="Check it.", tab_role="  Challenger  ")
        ui_light = commands.dispatch(self.repo, None, profile="ui-light", title="sketch card",
                                     spec="Style.", paths_=["ui/"], worktree="new-child", tab_role="Designer")
        ui_design = commands.dispatch(self.repo, None, profile="ui-design", title="draw map",
                                      spec="Design.", paths_=["map/"], worktree="new-child", tab_role="Designer")
        exact_24 = commands.dispatch(self.repo, None, profile="scout-deep", title="max role",
                                     spec="Check.", tab_role="X" * 24)
        plain = commands.dispatch(self.repo, None, profile="scout-deep", title="plain scout", spec="Check.")
        titles = self.orca()["titles"]
        self.assertEqual(titles[f"term_{challenger['dispatch']}"], "Challenger │ neon/med │ challenge plan")
        self.assertEqual(titles[f"term_{ui_light['dispatch']}"], "Designer │ sonnet/high │ sketch card")
        self.assertEqual(titles[f"term_{ui_design['dispatch']}"], "Designer │ opus/high │ draw map")
        self.assertEqual(titles[f"term_{exact_24['dispatch']}"], f"{'X' * 24} │ neon/med │ max role")
        self.assertEqual(titles[f"term_{plain['dispatch']}"], "Scout (deep) │ neon/med │ plain scout")

        folded = commands.fold(self.entries("widget"))
        self.assertEqual(folded.assignments[challenger["assignment"]]["tab_role"], "Challenger")
        self.assertNotIn("tab_role", folded.assignments[plain["assignment"]])
        status_json = commands.status(self.repo, None, remote=False, typed=True)
        for rec in status_json["assignment_records"]:
            self.assertNotIn("tab_role", rec)

    def test_pre_named_tab_is_not_overwritten_and_empty_or_default_tab_is_renamed(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "preferred: null\npinned: null\n"
            "profiles:\n"
            "  build-fast: implement codex/gpt-6.2-sol/high\n"
            "  build-deep: implement antigravity/gemini-4-neon/high\n"
        )
        self.write_routes(cfg)
        task_title_4 = commands._task_title(
            "build-deep", "implement", "antigravity/gemini-4-neon/high",
            "widget", "a4", "#520 lifecycle implementation",
        )
        task_title_5 = commands._task_title(
            "build-deep", "implement", "antigravity/gemini-4-neon/high",
            "widget", "a5", "#520 lifecycle implementation",
        )
        coincidental_prefix_5 = task_title_5[:32] + "…"
        task_title_9 = commands._task_title(
            "build-deep", "implement", "antigravity/gemini-4-neon/high",
            "widget", "a9", "trailing spaces  ",
        )
        self.set_orca(titles={
            "term_ctx_1": "Coordinator · pod · sol/med",
            "term_ctx_2": "",
            "term_ctx_3": "worker-task_3",
            "term_ctx_4": task_title_4,
            "term_ctx_5": coincidental_prefix_5,
            "term_ctx_6": "worker-task_notes",
            "term_ctx_7": "Custom · build-deep…",
            "term_ctx_8": "Builder · " + task_title_4,
            "term_ctx_9": task_title_9,
        })
        preserved = commands.dispatch(self.repo, None, profile="build-fast", title="keep coordinator", spec="Do.", paths_=["a/"])
        self.assertIn("Coordinator · pod · sol/med", preserved["note"])
        self.assertEqual(self.orca()["titles"]["term_ctx_1"], "Coordinator · pod · sol/med")
        self.assertEqual(self.orca().get("rename_calls", []), [])
        empty = commands.dispatch(self.repo, None, profile="build-fast", title="empty title", spec="Do.", paths_=["b/"], worktree="new-child")
        self.assertNotIn("note", empty)
        self.assertEqual(self.orca()["titles"]["term_ctx_2"], "Builder │ sol/high │ empty title")
        self.assertEqual(len(self.orca()["rename_calls"]), 1)
        default = commands.dispatch(self.repo, None, profile="build-fast", title="default title", spec="Do.", paths_=["c/"], worktree="new-child")
        self.assertNotIn("note", default)
        self.assertEqual(self.orca()["titles"]["term_ctx_3"], "Builder │ sol/high │ default title")
        self.assertEqual(len(self.orca()["rename_calls"]), 2)
        # Exact --task-title passed to worker-start IS treated as default and renamed.
        exact_task = commands.dispatch(self.repo, None, profile="build-deep", title="#520 lifecycle implementation",
                                       spec="Do.", paths_=["d/"], worktree="new-child")
        self.assertNotIn("note", exact_task)
        self.assertEqual(self.orca()["titles"]["term_ctx_4"],
                         "Builder (deep) │ neon/high │ #520 lifecycle implementation")
        # A bare truncated task title (not Orca's default, not the daemon's role form) is never overwritten.
        commands.dispatch(self.repo, None, profile="build-deep", title="#520 lifecycle implementation",
                          spec="Do.", paths_=["e/"], worktree="new-child")
        self.assertEqual(self.orca()["titles"]["term_ctx_5"], coincidental_prefix_5)
        # Custom worker-task_notes, and arbitrary wrappers are NEVER overwritten.
        for idx, (path, expected_kept) in enumerate((
            ("f/", "worker-task_notes"),
            ("g/", "Custom · build-deep…"),
            ("h/", "Builder · " + task_title_4),
        ), start=6):
            commands.dispatch(self.repo, None, profile="build-deep", title="#520 lifecycle implementation",
                              spec="Do.", paths_=[path], worktree="new-child")
            self.assertEqual(self.orca()["titles"][f"term_ctx_{idx}"], expected_kept)
        # Exact task title with trailing spaces matches consistently and IS renamed.
        trailing = commands.dispatch(self.repo, None, profile="build-deep", title="trailing spaces  ",
                                     spec="Do.", paths_=["i/"], worktree="new-child")
        self.assertNotIn("note", trailing)
        self.assertEqual(self.orca()["titles"]["term_ctx_9"], "Builder (deep) │ neon/high │ trailing spaces")
        self.assertEqual(len(self.orca()["rename_calls"]), 4)

    def test_a_daemon_renamed_tab_carrying_this_assignments_marker_is_renamed(self):
        self.write_routes(
            "schema: pod/v2\nroutes:\n  antigravity/gemini-4-neon/high: enabled\npreferred: null\npinned: null\n"
            "profiles:\n  review-deep: review antigravity/gemini-4-neon/high\n  build-deep: implement antigravity/gemini-4-neon/high\n")
        own = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a1", "Daemon named")
        other = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a9", "Daemon named")
        self.set_orca(titles={"term_ctx_1": "Builder · " + own[:70] + "…", "term_ctx_2": "Builder · " + other})
        commands.dispatch(self.repo, None, profile="build-deep", title="Daemon named", spec="Do.", paths_=["a/"], worktree="new-child")
        self.assertEqual(self.orca()["titles"]["term_ctx_1"], "Builder (deep) │ neon/high │ Daemon named")
        commands.dispatch(self.repo, None, profile="build-deep", title="Daemon named", spec="Do.", paths_=["b/"], worktree="new-child")
        self.assertEqual(self.orca()["titles"]["term_ctx_2"], "Builder · " + other)

    def test_marker_guard_and_tab_format_edge_cases(self):
        task = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a1", "Daemon named")
        mark = "[widget:a1]"
        accepted = (f"Reviewer · {task}", f"Builder · {task[:40]}…", f"Builder · {task} · neon/high")
        for title in accepted:
            self.assertTrue(orca._is_default_tab_title(title, "t", task, mark), title)
        suffix_task = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a1", "Compatibility · sol/high")
        self.assertTrue(orca._is_default_tab_title(f"Builder · {suffix_task}", "t", suffix_task, mark))
        for title in (f"Human notes {mark}", f"Builder · [widget:a9] compare with {mark} · sol/high", "Builder · other",
                      f"{mark} my notes", "Builder (deep) │ neon/high │ Daemon named"):
            self.assertFalse(orca._is_default_tab_title(title, "t", task, mark), title)
        # Orca's own short title starts with the marker's words and has no punctuation.
        obs_task = commands._task_title("scout-deep", "investigate", "antigravity/gemini-4-neon/medium",
                                        "issue-696", "a4", "Investigate follow-up tab title")
        for title in ("Issue 696 a4 scout deep gemini 4 neon", "Issue 696 a4"):
            self.assertTrue(orca._is_default_tab_title(title, "t", obs_task, "[issue-696:a4]"), title)
        for title in ("Issue 696", "Issue 696 a5 scout deep gemini 4 neon", "Issue 696 a40 scout deep gemini 4 neon",
                      "Issue 697 a4 scout deep gemini 4 neon", "Scout (deep) │ neon/med │ Investigate", "Custom tab"):
            self.assertFalse(orca._is_default_tab_title(title, "t", obs_task, "[issue-696:a4]"), title)
        self.assertEqual(commands._tab_title("review-fast", "review", "codex/gpt-6.1-terra/high", "[widget:a1] review notes"),
                         "Reviewer (fast) │ terra/high │ review notes")
        self.assertEqual(commands._tab_title("build-fast", "implement", "codex/gpt-6.2-sol/high", "Fix[widget:a1] regression"),
                         "Builder │ sol/high │ Fix regression")
        self.assertEqual(commands._tab_title("build-fast", "implement", "codex/gpt-6.2-sol/high", "Fix[widget:a1], then test"),
                         "Builder │ sol/high │ Fix, then test")
        self.assertEqual(commands._tab_title("build-fast", "implement", "codex/gpt-6.2-sol/high", "Fix (issue [widget:a1])"),
                         "Builder │ sol/high │ Fix (issue)")
        self.assertEqual(commands._tab_title("build-fast", "implement", "codex/gpt-6.2-sol/high", "Vérifier : tests"),
                         "Builder │ sol/high │ Vérifier : tests")
        self.assertEqual(commands._tab_title("build-fast", "implement", "codex/gpt-6.2-sol/None", "x", "codex/gpt-6.2-sol/high"),
                         "Builder │ sol/high │ x")

    def test_orca_cut_task_title_is_renamed_and_non_matching_dotted_titles_are_kept(self):
        self.write_routes(
            "schema: pod/v2\nroutes:\n  antigravity/gemini-4-neon/high: enabled\npreferred: null\npinned: null\n"
            "profiles:\n  review-deep: review antigravity/gemini-4-neon/high\n  build-deep: implement antigravity/gemini-4-neon/high\n")
        long_title = "Deep review: the real long topic here"
        very_long_title = "Deep review: the real long topic here with extra detail past eighty"
        task_1 = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a1", long_title)
        task_2 = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a2", long_title)
        task_3 = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a3", very_long_title)
        other_task = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a99", long_title)
        task_8 = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a8", long_title)
        task_10 = commands._task_title("build-deep", "implement", "antigravity/gemini-4-neon/high", "widget", "a10", long_title)
        kept = {
            4: other_task[:77] + "...",
            5: "[widget:a5] build-deep · gemini-4-neon/high · Different topic...",
            6: "[widget:a6]...",
            7: "[widget:a7] ...",
            8: task_8[:77] + "…",
            9: "[widget:a9] my notes",
            10: task_10 + "...",
        }
        self.set_orca(titles={
            "term_ctx_1": task_1[:77] + "...",
            "term_ctx_2": task_2[:35] + "...",
            "term_ctx_3": task_3[:85] + "...",
            **{f"term_ctx_{idx}": title for idx, title in kept.items()},
        })
        expected_renamed = "Builder (deep) │ neon/high │ Deep review: the real long topic…"
        for idx, title in ((1, long_title), (2, long_title), (3, very_long_title)):
            res = commands.dispatch(self.repo, None, profile="build-deep", title=title,
                                    spec="Do.", paths_=[f"p{idx}/"], worktree="new-child")
            self.assertNotIn("note", res)
            self.assertEqual(self.orca()["titles"][f"term_ctx_{idx}"], expected_renamed)
        for idx, expected_kept in kept.items():
            res = commands.dispatch(self.repo, None, profile="build-deep", title=long_title,
                                    spec="Do.", paths_=[f"p{idx}/"], worktree="new-child")
            self.assertIn(expected_kept, res["note"])
            self.assertEqual(self.orca()["titles"][f"term_ctx_{idx}"], expected_kept)
        self.assertEqual(len(self.orca()["rename_calls"]), 3)

    def test_is_default_tab_title_cut_task_title_edges(self):
        task = commands._task_title(
            "review-deep", "review", "antigravity/gemini-4-neon/high", "widget", "a11",
            "Deep review: the real long description that goes well past eighty characters in total",
        )
        other = commands._task_title(
            "review-deep", "review", "antigravity/gemini-4-neon/high", "widget", "a12",
            "Deep review: the real long description that goes well past eighty characters in total",
        )
        mark = "[widget:a11]"
        for title in (
            task[:77] + "...",
            task[:30] + "...",
            task[:95] + "...",
            f"{mark} r...",
        ):
            self.assertTrue(orca._is_default_tab_title(title, "t", task, mark), title)
        for title in (
            other[:77] + "...",
            f"{mark} review-deep · gemini-4-neon/high · Other...",
            f"{mark} my notes...",
            f"{mark}...",
            f"{mark} ...",
            task[:77] + "…",
            f"{mark} my notes",
            task + "...",
            task[:77] + "..",
            task[:76] + "....",
            "Human notes...",
        ):
            self.assertFalse(orca._is_default_tab_title(title, "t", task, mark), title)
        self.assertFalse(orca._is_default_tab_title(task[:77] + "...", "t", None, mark))
        self.assertFalse(orca._is_default_tab_title(task[:77] + "...", "t", task, None))

    def test_unreadable_tab_title_returns_a_note_and_does_not_rename(self):
        self.set_orca(list_fails=True, titles={"term_ctx_1": "worker-task_1", "term_ctx_2": "worker-task_2"})
        failed_list = self.start(title="first", paths_=["a/"])
        self.assertIn("terminal_list_failed", failed_list["note"])
        self.assertEqual(self.orca()["titles"][f"term_{failed_list['dispatch']}"], f"worker-{failed_list['task']}")
        self.assertEqual(self.orca().get("rename_calls", []), [])
        self.set_orca(list_fails=False, omit_title=True)
        missing_title = self.start(title="second", paths_=["b/"], worktree="new-child")
        self.assertIn("could not be read", missing_title["note"])
        self.assertEqual(self.orca()["titles"][f"term_{missing_title['dispatch']}"], f"worker-{missing_title['task']}")
        self.assertEqual(self.orca().get("rename_calls", []), [])
        calls = []
        original_workers, original_call = orca.workers, orca.call
        try:
            orca.workers = lambda run, *rest: [{"dispatch": "ctx_9", "handle": "term_ctx_9", "worktree": None}]
            orca.call = lambda *args, **kw: (calls.append(args), {"terminals": []})[1]
            self.assertEqual(orca.rename("run_1", {"dispatch": "ctx_9"}, "Builder │ sol/high │ x"),
                             "terminal title could not be read")
            self.assertEqual(calls, [("terminal", "list")])
        finally:
            orca.workers, orca.call = original_workers, original_call

    def test_the_worker_lookup_stops_at_the_matching_page(self):
        pages = {None: ([{"dispatchId": "d1", "agentTerminalHandle": "t1"}], "c2"),
                 "c2": ([{"dispatchId": "d2", "agentTerminalHandle": "t2"}], None)}
        asked = []
        def fake_call(*args, **kw):
            cursor = args[args.index("--cursor") + 1] if "--cursor" in args else None
            asked.append(cursor)
            rows, nxt = pages[cursor]
            return {"workers": rows, "page": {"hasMore": bool(nxt), "nextCursor": nxt}}
        original = orca.call
        try:
            orca.call = fake_call
            self.assertEqual(len(orca.workers("r", 15, "d1")), 1)
            self.assertEqual(asked, [None])
            self.assertEqual(len(orca.workers("r")), 2)
        finally:
            orca.call = original

    def test_a_rename_that_raises_anything_or_finds_no_terminal_is_only_a_note(self):
        original = orca.workers
        try:
            orca.workers = lambda run, *rest: (_ for _ in ()).throw(TypeError("odd reply"))
            self.assertEqual(self.start(paths_=["a/"])["note"], "the worker tab may keep Orca's title (rename: TypeError)")
            orca.workers = lambda run, *rest: []
            self.assertIn("no terminal", self.start(paths_=["b/"], worktree="new-child")["note"])
        finally:
            orca.workers = original
        self.refused("dispatch_incomplete", self.start, title="   ")
        self.refused("dispatch_incomplete", self.start, title=None)

    def test_only_enabled_routes_and_the_pin_are_used(self):
        self.refused("route_not_enabled", self.start, route="codex/sol/low")
        self.refused("route_not_enabled", self.start, route="codex/unlisted/high")
        self.write_routes(ROUTES.replace("pinned: null", "pinned: codex/sol/high"))
        self.refused("route_not_pinned", self.start, route="claude/opus/high")
        self.assertEqual(self.start()["route"], "codex/sol/high")
        self.assertEqual(self.orca()["starts"], 1)

    def test_without_a_pin_or_preferred_route_one_must_be_named(self):
        self.write_routes(ROUTES.replace("preferred: claude/opus/high", "preferred: null"))
        self.assertIn("claude/opus/high", self.refused("route_required", self.start).fix)

    def test_one_writer_per_overlapping_path_set_and_one_builder_per_worktree_at_a_time(self):
        first = self.start(paths_=["src/app"])
        self.refused("paths_overlap", self.start, paths_=["src"])
        self.refused("paths_overlap", self.start, paths_=["src/app/main.py"])
        self.refused("paths_overlap", self.start)                         # no declared paths means the whole tree
        # Disjoint path in the same worktree is refused with worktree_busy; --worktree new-child is allowed.
        busy = self.refused("worktree_busy", self.start, paths_=["docs"])
        self.assertIn("--worktree new-child", busy.fix)
        self.start(paths_=["docs"], worktree="new-child")
        self.finish(first["task"], {"outcome": "succeeded"})
        self.assertEqual(self.start(paths_=["src"])["assignment"], "a3")
        self.assertEqual(self.orca()["starts"], 3)

    def test_worktree_busy_allows_concurrent_scouts_and_reviewers(self):
        self.commit({"src/a.py": "a\n"})
        self.start(paths_=["src"])
        for index in range(4):
            self.assertEqual(self.start(role="investigate", title=f"scout-{index}")["assignment"], f"a{index + 2}")
        for index in range(2):
            self.assertEqual(self.start(role="review", title=f"rev-{index}",
                                        route="codex/sol/high", reason="test review")["assignment"], f"a{index + 6}")
        self.assertEqual(self.orca()["starts"], 7)

    def test_a_lost_start_reply_is_settled_by_reading_orca_and_never_starts_a_second_worker(self):
        self.set_orca(lose_reply=True)
        problem = self.refused("orca_unknown", self.start, paths_=["src"])
        self.assertIn("pod dispatch --retry a1", problem.fix)
        self.assertEqual(self.orca()["starts"], 1)
        self.refused("paths_overlap", self.start, paths_=["src"])          # unknown counts as running
        settled = commands.dispatch(self.repo, None, retry="a1")
        self.assertEqual((settled["task"], settled["dispatch"]), ("task_1", "ctx_1"))
        self.assertEqual(commands.dispatch(self.repo, None, retry="a1")["already"], True)
        self.assertEqual(self.orca()["starts"], 1)

    def test_retry_binds_the_packet_even_when_another_title_quotes_its_markers(self):
        other = self.start(role="investigate", title="Quote [widget:a2] · widget:a2 in notes")
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src"])
        native = self.orca()
        receipt = next(row["receipt"] for row in native["requests"].values() if row["receipt"]["taskId"] != other["task"])
        self.set_orca(requests={})

        recovered = commands.dispatch(self.repo, None, retry="a2")
        self.assertEqual((recovered["task"], recovered["dispatch"]), (receipt["taskId"], receipt["dispatchId"]))
        self.assertEqual(self.orca()["starts"], 2)

    def test_retry_voids_a_missing_start_after_an_unrelated_task_has_settled(self):
        scout = self.start(role="investigate", title="Quote [widget:a2] · widget:a2 in notes")
        self.finish(scout["task"], {"outcome": "succeeded"})
        self.set_orca(fail="worker-start")
        self.refused("orca_unknown", self.start, paths_=["src"])

        self.refused("paths_overlap", self.start, paths_=["src"])
        self.refused("worktree_busy", self.start, paths_=["docs"])
        self.assertTrue(commands.dispatch(self.repo, None, retry="a2")["void"])
        self.assertEqual(self.orca()["starts"], 1)
        self.assertEqual(self.start(paths_=["src"])["assignment"], "a3")

    def fork_in_run(self):
        fork = self.tmp / "fork"
        self.git(self.tmp, "clone", "-q", str(self.repo), str(fork))
        self.git(fork, "remote", "set-url", "origin", "https://github.com/fork-owner/widgets.git")
        run = state.fold(self.entries("widget")).objective["run"]
        commands.open_(fork, text="Fork the widget", objective="widget", criteria=["it works"], run=run)
        return fork

    def test_retry_excludes_a_different_repository_request_in_the_same_run(self):
        original = self.start(paths_=["src"])
        self.finish(original["task"], {"outcome": "succeeded"})
        fork = self.fork_in_run()
        self.set_orca(fail="worker-start")
        self.refused("orca_unknown", commands.dispatch, fork, None, role="implement", title="write", spec="Do it.", paths_=["src"])

        self.assertTrue(commands.dispatch(fork, None, retry="a1")["void"])
        self.assertEqual(self.orca()["starts"], 1)

    def test_retry_never_binds_an_unscoped_packet_even_if_the_digest_matches(self):
        render = commands.packet

        def unmarked(*args):
            return "\n".join(line for line in render(*args).split("\n") if not line.startswith("Pod request: "))

        with unittest.mock.patch.object(commands, "packet", side_effect=unmarked):
            original = self.start(paths_=["src"])
            self.finish(original["task"], {"outcome": "succeeded"})
            fork = self.fork_in_run()
            self.set_orca(fail="worker-start")
            self.refused("orca_unknown", commands.dispatch, fork, None, role="implement", title="write", spec="Do it.", paths_=["src"])
        row = log.read(log.path("fork-owner--widgets", "widget"))[-1]
        self.assertEqual(row["packet"], self.entries("widget")[-2]["packet"])
        self.assertNotEqual(row["request"], self.entries("widget")[-2]["request"])

        problem = self.refused("start_unknown", commands.dispatch, fork, None, retry="a1")
        self.assertIn("pod accept a1 --discarded", problem.fix)
        self.assertEqual(log.read(log.path("fork-owner--widgets", "widget"))[-1], row)
        self.assertEqual(self.orca()["starts"], 1)

    def test_retry_can_void_a_row_without_a_digest_when_the_run_has_only_unrelated_tasks(self):
        scout = self.start(role="investigate", title="Look around")
        self.finish(scout["task"], {"outcome": "succeeded"})
        tasks = self.orca()["tasks"]
        heading, _, rest = tasks[scout["task"]]["spec"].split("\n", 2)
        tasks[scout["task"]]["spec"] = f"{heading}\n{rest}"
        self.set_orca(tasks=tasks)
        with log.writer(log.path("acme--widgets", "widget")) as writer:
            writer.append({"kind": "assignment", "id": "a2", "role": "implement", "paths": ["src"],
                           "request": orca.request_id("acme--widgets", "widget", "a2", 1), "worktree": "current"})

        self.assertTrue(commands.dispatch(self.repo, None, retry="a2")["void"])
        self.assertEqual(self.start(paths_=["src"])["assignment"], "a3")

    def test_retry_holds_when_orca_lists_a_live_worker_without_its_task(self):
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src"])
        self.set_orca(tasks={}, requests={})

        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a1")
        self.refused("start_unknown", commands.accept, self.repo, None, "a1", discarded=True)
        self.refused("paths_overlap", self.start, paths_=["src"])

    def test_a_held_start_can_be_discarded_only_after_every_possible_dispatch_is_settled(self):
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src"])
        self.finish("task_1", {"outcome": "succeeded"})
        native = self.orca()
        native["tasks"]["task_other"] = {**native["tasks"]["task_1"], "id": "task_other"}
        native["workers"]["ctx_other"] = {**native["workers"]["ctx_1"], "dispatchId": "ctx_other", "taskId": "task_other",
                                          "workerState": "running", "dispatchStatus": "dispatched"}
        self.set_orca(tasks=native["tasks"], workers=native["workers"], requests={})
        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a1")
        self.refused("start_unknown", commands.accept, self.repo, None, "a1", discarded=True)

        native["workers"]["ctx_other"].update(workerState="abandoned", dispatchStatus="failed",
                                               projection={"liveness": {"verdict": "unverifiable"}})
        self.set_orca(workers=native["workers"])
        self.refused("start_unknown", commands.accept, self.repo, None, "a1", discarded=True)
        self.refused("paths_overlap", self.start, paths_=["src"])
        native["workers"]["ctx_other"]["workerState"] = "stopped"
        native["tasks"]["task_other"].update(status="blocked", result=None)
        self.set_orca(tasks=native["tasks"], workers=native["workers"])
        self.assertEqual(commands.accept(self.repo, None, "a1", discarded=True, why="settled without attribution"),
                         {"assignment": "a1", "void": True, "decision": "discarded"})
        row = state.fold(self.entries("widget")).assignments["a1"]
        self.assertEqual((row["refused"], row["why"]), ("start_discarded", "settled without attribution"))
        self.assertNotIn("task", row)
        self.assertNotIn("dispatch", row)
        self.assertEqual(self.orca()["starts"], 1)
        self.assertEqual(self.start(paths_=["src"])["assignment"], "a2")

    def test_accept_discarded_refuses_an_absent_receipt_start_that_uniquely_recovers(self):
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src"])
        self.finish("task_1", {"outcome": "succeeded"})
        self.set_orca(requests={})
        before = self.entries("widget")

        problem = self.refused("start_unknown", commands.accept, self.repo, None, "a1", discarded=True)
        self.assertIn("pod dispatch --retry a1", problem.fix)
        self.assertEqual(self.entries("widget"), before)

        recovered = commands.dispatch(self.repo, None, retry="a1")
        self.assertEqual((recovered["task"], recovered["dispatch"]), ("task_1", "ctx_1"))
        self.assertEqual(commands.accept(self.repo, None, "a1", discarded=True, why="not wanted")["decision"], "discarded")
        row = state.fold(self.entries("widget")).assignments["a1"]
        self.assertEqual((row["task"], row["dispatch"]), ("task_1", "ctx_1"))

        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src"])
        self.finish("task_2", {"outcome": "succeeded"})
        native = self.orca()
        native["workers"]["ctx_2b"] = {**native["workers"]["ctx_2"], "dispatchId": "ctx_2b"}
        self.set_orca(workers=native["workers"], requests={})
        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a2")
        self.assertEqual(commands.accept(self.repo, None, "a2", discarded=True),
                         {"assignment": "a2", "void": True, "decision": "discarded"})

    def test_retry_holds_when_a_listed_task_has_no_available_spec(self):
        scout = self.start(role="investigate", title="Look around")
        self.finish(scout["task"], {"outcome": "succeeded"})
        tasks = self.orca()["tasks"]
        tasks[scout["task"]].pop("spec")
        self.set_orca(tasks=tasks, fail="worker-start")
        self.refused("orca_unknown", self.start, paths_=["src"])

        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a2")
        self.assertNotIn("void", state.fold(self.entries("widget")).assignments["a2"])
        self.refused("paths_overlap", self.start, paths_=["src"])

    def test_retry_holds_a_row_without_a_digest_when_an_unscoped_task_matches_its_heading(self):
        scout = self.start(role="investigate", title="Look around")
        self.finish(scout["task"], {"outcome": "succeeded"})
        tasks = self.orca()["tasks"]
        tasks[scout["task"]]["spec"] = "# Assignment widget a2 (implement)\n\nDo it.\n"
        self.set_orca(tasks=tasks)
        with log.writer(log.path("acme--widgets", "widget")) as writer:
            writer.append({"kind": "assignment", "id": "a2", "role": "implement", "paths": ["src"],
                           "request": orca.request_id("acme--widgets", "widget", "a2", 1), "worktree": "current"})

        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a2")
        self.assertNotIn("void", state.fold(self.entries("widget")).assignments["a2"])
        self.refused("paths_overlap", self.start, paths_=["src"])

    def test_start_attempt_settled_accepts_exited_liveness_only_on_settled_dispatches(self):
        self.assertTrue(orca.start_attempt_settled({"state": "failed", "status": "failed", "liveness": "exited"}))
        self.assertTrue(orca.start_attempt_settled({"state": "abandoned", "status": "failed", "liveness": "exited"}))
        self.assertFalse(orca.start_attempt_settled({"state": "running", "status": "dispatched", "liveness": "exited"}))
        self.assertFalse(orca.start_attempt_settled({"state": "abandoned", "status": "failed", "liveness": "unverifiable"}))
        self.assertFalse(orca.start_attempt_settled({"state": "failed", "status": "failed", "liveness": None}))

        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src"])
        native = self.orca()
        native["tasks"]["task_1"]["status"] = "failed"
        native["workers"]["ctx_1"].update(workerState="failed", dispatchStatus="failed",
                                          projection={"liveness": {"verdict": "exited"}})
        native["tasks"]["task_other"] = {**native["tasks"]["task_1"], "id": "task_other"}
        native["workers"]["ctx_other"] = {**native["workers"]["ctx_1"], "dispatchId": "ctx_other", "taskId": "task_other",
                                          "workerState": "abandoned", "dispatchStatus": "failed",
                                          "projection": {"liveness": {"verdict": "exited"}}}
        self.set_orca(tasks=native["tasks"], workers=native["workers"], requests={})

        self.assertEqual(commands.accept(self.repo, None, "a1", discarded=True),
                         {"assignment": "a1", "void": True, "decision": "discarded"})

    def test_retry_holds_when_two_tasks_have_the_same_packet(self):
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src"])
        native = self.orca()
        original = next(iter(native["tasks"].values()))
        native["tasks"]["task_duplicate"] = {**original, "id": "task_duplicate"}
        self.set_orca(tasks=native["tasks"], requests={})

        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a1")
        self.refused("paths_overlap", self.start, paths_=["src"])
        self.assertEqual(self.orca()["starts"], 1)

    def test_retry_recovers_an_80_character_objective_under_task_title_truncation(self):
        objective = "p" * 80
        commands.open_(self.repo, text="Long objective ID", objective=objective, criteria=["it works"])
        self.set_orca(lose_reply=True, task_title_limit=77)
        self.refused("orca_unknown", commands.dispatch, self.repo, objective, role="implement", title="write",
                     spec="Vérifier le résultat.", paths_=["src"])
        native = self.orca()
        task = next(iter(native["tasks"].values()))
        dispatch_id = next(iter(native["workers"]))
        self.set_orca(requests={})
        readback = orca.call("orchestration", "task-list", "--run", task["run_id"])["tasks"][0]
        self.assertEqual(readback["task_title"], task["task_title"][:76] + "…")
        self.assertNotIn(f"[{objective}:a1]", readback["task_title"])

        recovered = commands.dispatch(self.repo, objective, retry="a1")
        self.assertEqual((recovered["task"], recovered["dispatch"]), (task["id"], dispatch_id))
        self.assertEqual(self.orca()["starts"], 1)

    def test_retry_keeps_paths_held_when_a_completed_unknown_receipt_has_no_visible_dispatch(self):
        self.set_orca(start_task_only=True)
        self.refused("orca_unknown", self.start, paths_=["src"])
        native = self.orca()
        receipt = next(iter(native["requests"].values()))["receipt"]
        self.assertEqual(receipt["state"], "outcome_unknown")
        self.assertIn(receipt["taskId"], native["tasks"])
        self.assertNotIn("dispatchId", receipt)
        self.assertEqual(native["workers"], {})

        for reported_dispatch in (None, "ctx_not_listed"):
            with self.subTest(reported_dispatch=reported_dispatch):
                if reported_dispatch:
                    receipt["dispatchId"] = reported_dispatch
                    self.set_orca(requests=native["requests"])
                self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a1")
                self.assertNotIn("dispatch", state.fold(self.entries("widget")).assignments["a1"])
                self.refused("paths_overlap", self.start, paths_=["src"])
        self.assertEqual(self.orca()["starts"], 1)

    def test_a_start_that_never_reached_orca_is_voided_and_frees_its_paths(self):
        self.set_orca(fail="worker-start")
        self.refused("orca_unknown", self.start, paths_=["src"])
        self.assertEqual(commands.dispatch(self.repo, None, retry="a1")["void"], True)
        self.assertEqual(self.start(paths_=["src"])["assignment"], "a2")
        self.assertEqual(self.orca()["starts"], 1)

    def test_retry_returns_the_logged_void_after_new_work_has_started(self):
        self.set_orca(fail="worker-start")
        self.refused("orca_unknown", self.start, paths_=["src"])
        self.assertTrue(commands.dispatch(self.repo, None, retry="a1")["void"])
        self.assertEqual(self.start(paths_=["src"])["assignment"], "a2")
        self.set_orca(fail="request-show")
        self.assertEqual(commands.dispatch(self.repo, None, retry="a1")["refused"], "start_not_recorded")

        self.set_orca(fail=None, start_fails="setup failed")
        self.refused("start_failed", self.start, role="investigate")
        self.assertTrue(self.entries("widget")[-1]["dispatch"])
        self.assertEqual(commands.dispatch(self.repo, None, retry="a3")["refused"], "start failed")

    def test_the_same_assignment_always_carries_the_same_request(self):
        self.assertEqual(orca.request_id("acme--widgets", "widget", "a1", 1), orca.request_id("acme--widgets", "widget", "a1", 1))
        self.assertNotEqual(orca.request_id("acme--widgets", "widget", "a1", 1), orca.request_id("acme--widgets", "widget", "a2", 1))
        self.start(paths_=["src"])
        self.assertEqual(self.entries("widget")[-2]["request"], orca.request_id("acme--widgets", "widget", "a1", 1))
        self.assertIn(orca.request_id("acme--widgets", "widget", "a1", 1), self.orca()["requests"])

    def test_a_second_coordinator_cannot_start_work_until_it_takes_the_run_over(self):
        self.start(paths_=["src"])
        before = self.entries("widget")
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        problem = self.refused("not_current_owner", self.start, paths_=["docs"], worktree="new-child")
        self.assertIn("pod resume", problem.fix)
        self.assertEqual(self.orca()["starts"], 1)
        self.assertEqual(self.entries("widget"), before)
        commands.resume(self.repo, None)
        self.refused("paths_overlap", self.start, paths_=["src"])          # it sees the first coordinator's worker
        self.assertEqual(self.start(paths_=["docs"], worktree="new-child")["assignment"], "a2")
        before = self.entries("widget")
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"
        self.refused("not_current_owner", self.start, paths_=["tests"], worktree="new-child")
        self.assertEqual(self.orca()["starts"], 2)
        self.assertEqual(self.entries("widget"), before)

    def test_a_route_orca_did_not_honour_is_recorded_and_shown(self):
        self.set_orca(effective={"agent": "codex", "model": "sol", "effort": "low"})
        started = self.start(route="codex/sol/high", reason="test route")
        self.assertEqual(started["route_mismatch"], "asked for codex/sol/high, Orca started codex/sol/low")
        self.assertEqual(self.entries("widget")[-1]["effective"], "codex/sol/low")

    def test_a_review_freezes_the_commit_and_the_paths_it_covers(self):
        commit = self.commit({"src/a.py": "a\n", "docs/b.md": "b\n"})
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.", paths_=["src"],
                                    context=["docs/b.md"], route="codex/sol/high", reason="test review")
        row = self.entries("widget")[-2]
        self.assertEqual((row["base"], row["paths"], row["context"]), (commit, ["src/a.py"], ["docs/b.md"]))
        self.assertIn(f"Review commit {commit}", self.orca()["tasks"][started["task"]]["spec"])
        self.refused("nothing_to_review", commands.dispatch, self.repo, None, role="review", title="r", spec="x",
                     paths_=["nowhere"], route="codex/sol/high", reason="test review")

    def test_deleted_finding_paths_can_be_the_entire_review_scope(self):
        names = ["src/a.py", "src/a.py:111"]
        self.commit(dict.fromkeys(names, "bad\n"))
        self.review("fail", [{"path": p, "required": True, "text": "remove this"}
                             for p in ("src/a.py:12:2", "src/a.py:111")])
        self.commit(dict.fromkeys(names))
        self.assertEqual(self.git(self.repo, "diff", "--name-only", "origin/main", "HEAD"), "")
        for requested, expected in (([names[0]], [names[0]]), ([names[1]], [names[1]]), (["src"], names), (None, names)):
            with self.subTest(requested=requested):
                self.review("pass", paths_=requested)
                self.assertEqual(self.entries("widget")[-1]["paths"], expected)
        self.refused("nothing_to_review", commands.dispatch, self.repo, None, role="review", title="r", spec="Review.",
                     paths_=["missing.py"], route="codex/sol/high", reason="test review")

    def test_a_new_worktree_starts_from_the_objectives_branch(self):
        here = self.start(title="#520 lifecycle implementation", paths_=["src"])
        there = self.start(title="#520 lifecycle implementation", paths_=["docs"], worktree="new-child")
        custom = self.start(title="#520 lifecycle implementation", paths_=["tests"], worktree="new-child", name="Custom WT")
        tasks = self.orca()["tasks"]
        self.assertEqual((tasks[here["task"]]["base_branch"], tasks[there["task"]]["base_branch"]), (None, "work"))
        self.assertEqual((tasks[here["task"]]["repo"], tasks[there["task"]]["repo"]), (None, f"path:{self.repo}"))
        # Current worktree gets no creation flags; new-child nests under caller workspace with human --display-name/--name.
        self.assertEqual(tasks[here["task"]]["worktree"], f"path:{self.repo}")
        self.assertEqual(tasks[there["task"]]["worktree"], "new-child")
        self.assertEqual(tasks[custom["task"]]["worktree"], "new-child")
        self.assertEqual((tasks[here["task"]]["name"], tasks[here["task"]]["worktree_display_name"]), (None, None))
        self.assertEqual(tasks[there["task"]]["worktree_display_name"], "#520 lifecycle implementation")
        self.assertEqual(tasks[there["task"]]["name"], "520-lifecycle-implementation")
        self.assertEqual(tasks[custom["task"]]["worktree_display_name"], "Custom WT")
        self.assertEqual(tasks[custom["task"]]["name"], "custom-wt")

    def test_a_new_worktree_from_a_linked_worktree_names_the_main_checkout_as_the_repository(self):
        linked = self.tmp / "linked"
        self.git(self.repo, "worktree", "add", "-q", "-b", "linked", str(linked))
        commands.open_(linked, text="Linked work", objective="linked", criteria=["it works"])
        started = commands.dispatch(linked, None, role="implement", title="child", spec="Do it.", paths_=["src"],
                                    worktree="new-child")
        task = self.orca()["tasks"][started["task"]]
        # Orca resolves `path:` only for a registered repository: the main checkout, never the linked worktree.
        self.assertEqual((task["repo"], task["base_branch"]), (f"path:{self.repo}", "linked"))
        self.git(linked, "switch", "-q", "-c", "elsewhere")             # the objective's branch, not the current one
        later = commands.dispatch(linked, "linked", role="implement", title="later", spec="Do it.", paths_=["docs"],
                                  worktree="new-child")
        self.assertEqual(self.orca()["tasks"][later["task"]]["base_branch"], "linked")

    def test_new_child_sets_coordinator_as_parent_when_parent_is_null(self):
        # PoD#1: fake Orca returns null parentWorktreeId -> Pod calls worktree set with coordinator as parent.
        started = self.start(paths_=["docs"], worktree="new-child")
        state_ = self.orca()
        new_wt = state_["workers"][started["dispatch"]]["resource"]["worktreeId"]
        new_path = new_wt.partition("::")[2]
        self.assertEqual(state_.get("worktree_set_calls"),
                         [{"worktree": f"id:{new_wt}", "parent_worktree": f"id:repo::{self.repo}"}])
        self.assertEqual(state_["worktree_parents"][new_path], f"repo::{self.repo}")
        # When worker-start omits worktree effects, Pod falls back to worker-show and still sets the parent.
        self.set_orca(omit_start_worktree=True, worktree_set_calls=[])
        fallback = self.start(paths_=["tests"], worktree="new-child")
        state_ = self.orca()
        fb_wt = state_["workers"][fallback["dispatch"]]["resource"]["worktreeId"]
        self.assertEqual(state_.get("worktree_set_calls"),
                         [{"worktree": f"id:{fb_wt}", "parent_worktree": f"id:repo::{self.repo}"}])
        # From a linked worktree, the parent is the coordinator's linked worktree, not the main checkout.
        linked = self.tmp / "linked-parent"
        self.git(self.repo, "worktree", "add", "-q", "-b", "linked-parent", str(linked))
        commands.open_(linked, text="Linked work", objective="linked-parent", criteria=["it works"])
        self.set_orca(omit_start_worktree=False, worktree_set_calls=[])
        child = commands.dispatch(linked, None, role="implement", title="child", spec="Do it.", paths_=["src"],
                                  worktree="new-child")
        state_ = self.orca()
        child_wt = state_["workers"][child["dispatch"]]["resource"]["worktreeId"]
        self.assertEqual(state_.get("worktree_set_calls"),
                         [{"worktree": f"id:{child_wt}", "parent_worktree": f"id:repo::{linked}"}])

    def test_new_child_skips_worktree_set_when_parent_already_matches(self):
        # PoD#2: when Orca already reports the coordinator as parent, no worktree set call is made.
        self.set_orca(new_child_parent=f"repo::{self.repo}")
        self.start(paths_=["docs"], worktree="new-child")
        self.assertEqual(self.orca().get("worktree_set_calls", []), [])

    def test_new_child_parent_failure_warns_without_failing_dispatch(self):
        # PoD#3: refused set, orca_unknown, or missing worktree leaves the assignment active and prints one warning.
        import contextlib
        import io
        cases = (
            ("refused_set", {"worktree_set_fails": True}, "a/"),
            ("unknown_set", {"worktree_set_fails": {"code": "runtime_unavailable", "message": "orca busy"}}, "b/"),
            ("missing_show", {"worktree_set_fails": False, "worktree_show_fails": True}, "c/"),
        )
        for label, flags, path in cases:
            with self.subTest(case=label):
                self.set_orca(**flags)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    started = self.start(paths_=[path], worktree="new-child")
                new_path = self.orca()["workers"][started["dispatch"]]["resource"]["worktreeId"].partition("::")[2]
                row = state.fold(self.entries("widget")).assignments[started["assignment"]]
                self.assertFalse(row.get("void"))
                self.assertEqual(row.get("dispatch"), started["dispatch"])
                lines = [line for line in err.getvalue().splitlines() if line.strip()]
                self.assertEqual(len(lines), 1, err.getvalue())
                self.assertIn(new_path, lines[0])

    def test_non_new_child_worktrees_make_no_parent_set_call(self):
        self.start(paths_=["src"], worktree="current")
        self.start(paths_=["docs"], worktree="new-top-level")
        self.start(role="investigate", title="read", spec="Read.", worktree=f"path:{self.repo}")
        self.assertEqual(self.orca().get("worktree_set_calls", []), [])
        self.assertEqual(self.orca().get("shows", 0), 0)

    def test_retry_of_new_child_sets_coordinator_as_parent_and_skips_non_new_child(self):
        import contextlib
        import io
        # Start reply lost (orca_unknown), then --retry recovers the new-child worker -> sets coordinator as parent.
        self.set_orca(lose_reply=True)
        problem = self.refused("orca_unknown", self.start, paths_=["docs"], worktree="new-child")
        self.assertIn("pod dispatch --retry a1", problem.fix)
        self.assertEqual(self.orca().get("worktree_set_calls", []), [])
        settled = commands.dispatch(self.repo, None, retry="a1")
        state_ = self.orca()
        new_wt = state_["workers"][settled["dispatch"]]["resource"]["worktreeId"]
        new_path = new_wt.partition("::")[2]
        self.assertEqual(state_.get("worktree_set_calls"),
                         [{"worktree": f"id:{new_wt}", "parent_worktree": f"id:repo::{self.repo}"}])
        self.assertEqual(state_["worktree_parents"][new_path], f"repo::{self.repo}")
        # Parent set failure on --retry warns once on stderr without failing the retry.
        self.set_orca(lose_reply=True, worktree_set_fails=True, worktree_set_calls=[])
        self.refused("orca_unknown", self.start, paths_=["tests"], worktree="new-child")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            warned = commands.dispatch(self.repo, None, retry="a2")
        warn_path = self.orca()["workers"][warned["dispatch"]]["resource"]["worktreeId"].partition("::")[2]
        row = state.fold(self.entries("widget")).assignments["a2"]
        self.assertFalse(row.get("void"))
        self.assertEqual(row.get("dispatch"), warned["dispatch"])
        lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, err.getvalue())
        self.assertIn(warn_path, lines[0])
        # Retry of a non-new-child assignment makes no worktree set or show calls.
        self.set_orca(lose_reply=True, worktree_set_fails=False, worktree_set_calls=[], shows=0)
        self.refused("orca_unknown", self.start, paths_=["src"], worktree="new-top-level")
        commands.dispatch(self.repo, None, retry="a3")
        self.assertEqual(self.orca().get("worktree_set_calls", []), [])
        self.assertEqual(self.orca().get("shows", 0), 0)

    def test_the_main_checkout_is_read_whole_when_its_path_holds_a_newline(self):
        odd = self.tmp / "odd\nname"
        self.git(self.tmp, "init", "-q", "-b", "main", str(odd))
        self.git(odd, "commit", "-q", "--allow-empty", "-m", "start")
        self.git(odd, "worktree", "add", "-q", "-b", "side", str(self.tmp / "side"))
        from pod import gitio
        self.assertEqual(gitio.main_checkout(self.tmp / "side"), odd)

    def test_a_start_orca_reports_as_failed_is_a_refusal_with_its_reason_and_holds_no_paths(self):
        self.set_orca(start_fails="fatal: invalid reference: work")
        problem = self.refused("start_failed", self.start, paths_=["src"], worktree="new-child")
        self.assertIn("invalid reference", str(problem))
        self.assertTrue(self.entries("widget")[-1]["void"])
        self.set_orca(start_fails=None)
        self.assertEqual(self.start(paths_=["src"])["assignment"], "a2")

    def test_a_closed_objective_starts_nothing(self):
        commands.drop(self.repo, None, why="stopped")
        self.refused("objective_closed", self.start)
        self.assertFalse(self.orca_file.exists())

    def start_review(self, **options):
        return self.start(role="review", title="review", **options)

    def test_review_agents_absent_or_empty_leaves_route_selection_unchanged(self):
        self.commit({"src/a.py": "a\n"})
        non_claude = ROUTES.replace("preferred: claude/opus/high", "preferred: codex/sol/high")
        self.write_routes(non_claude)
        self.assertEqual(self.start_review()["route"], "codex/sol/high")
        self.write_routes(non_claude + "review_agents: []\n")
        self.assertEqual(self.start_review()["route"], "codex/sol/high")
        # R4: even with review_agents absent or empty, Anthropic-family review routes still require --words.
        self.write_routes(ROUTES)
        self.refused("reviewer_agent_not_allowed", self.start_review)
        self.write_routes(ROUTES + "review_agents: []\n")
        self.refused("reviewer_agent_not_allowed", self.start_review)

    def test_disallowed_review_route_refuses_before_any_write_or_worker_start(self):
        self.commit({"src/a.py": "a\n"})
        preferences = ROUTES + "review_agents: [codex]\n"
        entries = self.entries("widget")
        for source, config, options in (
            ("explicit", preferences, {"route": "claude/opus/high"}),
            ("pinned", preferences.replace("pinned: null", "pinned: claude/opus/high"), {}),
            ("preferred", preferences, {}),
        ):
            with self.subTest(source=source):
                self.write_routes(config)
                refusal = self.refused("reviewer_agent_not_allowed", self.start_review, **options)
                self.assertIn("codex/sol/high", refusal.fix)
                self.assertEqual(self.entries("widget"), entries)
                self.assertFalse(self.orca_file.exists())

    def test_other_roles_can_still_use_agents_outside_the_review_list(self):
        self.write_routes(ROUTES + "review_agents: [codex]\n")
        self.assertEqual(self.start()["route"], "claude/opus/high")
        self.assertEqual(self.start(role="investigate")["route"], "claude/opus/high")

    def test_review_refusal_with_a_disallowed_pin_and_no_allowed_route_explains_both_changes(self):
        self.commit({"src/a.py": "a\n"})
        self.write_routes(ROUTES.replace("pinned: null", "pinned: claude/opus/high") + "review_agents: [other]\n")
        refusal = self.refused("reviewer_agent_not_allowed", self.start_review)
        self.assertIn("enable", refusal.fix)
        self.assertIn("Pin", refusal.fix)

    def test_words_exception_is_written_on_the_initial_assignment(self):
        self.commit({"src/a.py": "a\n"})
        self.write_routes(ROUTES + "review_agents: [codex]\n")
        words = "Please use Claude for this review."
        args = cli.parser().parse_args(["dispatch", "--role", "review", "--title", "review", "--spec", "Review.",
                                       "--words", words])
        started = cli.execute(args, self.repo)
        initial = self.entries("widget")[-2]
        self.assertEqual(initial["id"], started["assignment"])
        self.assertEqual(initial["review_exception"], {"kind": "words", "words": words})
        self.assertNotIn("dispatch", initial)

    def test_empty_words_are_refused_without_effects(self):
        self.commit({"src/a.py": "a\n"})
        self.write_routes(ROUTES + "review_agents: [codex]\n")
        entries = self.entries("widget")
        self.refused("review_exception_invalid", self.start_review, words=" ")
        self.assertEqual(self.entries("widget"), entries)
        self.assertFalse(self.orca_file.exists())

    def test_lost_reply_and_retry_keep_the_exception_even_after_preferences_change(self):
        self.commit({"src/a.py": "a\n"})
        self.write_routes(ROUTES + "review_agents: [codex]\n")
        self.set_orca(lose_reply=True)
        words = "Please use Claude for this review."
        problem = self.refused("orca_unknown", self.start_review, words=words)
        self.assertIn("--retry a1", problem.fix)
        self.write_routes(ROUTES + "review_agents: invalid\n")
        self.assertEqual(commands.dispatch(self.repo, None, retry="a1")["dispatch"], "ctx_1")
        self.assertTrue(commands.dispatch(self.repo, None, retry="a1")["already"])
        row = state.fold(self.entries("widget")).assignments["a1"]
        self.assertEqual(row["review_exception"], {"kind": "words", "words": words})
        self.assertEqual(self.orca()["starts"], 1)

    def test_antigravity_wire_translation_omits_effort_and_avoids_false_route_mismatch(self):
        self.write_routes(
            ROUTES.replace("routes:\n", "routes:\n  antigravity/gemini-4-neon/high: enabled\n")
        )
        started = self.start(paths_=["src"], route="antigravity/gemini-4-neon/high", reason="test route")
        self.assertEqual(started["route"], "antigravity/gemini-4-neon/high")
        self.assertNotIn("route_mismatch", started)
        req = next(iter(self.orca()["requests"].values()))["receipt"]["launch"]["requested"]
        self.assertEqual(req, {"agent": "antigravity", "model": "gemini-4-neon-high", "effort": None})
        # Genuine mismatch on AGY (low instead of high) is still flagged.
        self.set_orca(effective={"agent": "antigravity", "model": "gemini-4-neon-low", "effort": None})
        mismatch = self.start(paths_=["docs"], route="antigravity/gemini-4-neon/high", reason="test route", worktree="new-child")
        self.assertEqual(mismatch["route_mismatch"],
                         "asked for antigravity/gemini-4-neon/high, Orca started antigravity/gemini-4-neon/low")

    def profile_routes(self):
        return (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  claude/claude-sonnet-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  scout: investigate+mcp antigravity/gemini-4-neon/medium claude/claude-sonnet-5-5/high\n"
            "  build-deep: implement antigravity/gemini-4-neon/high codex/gpt-6.1-terra/high\n"
            "  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high on-refusal claude/claude-sonnet-5-5/high antigravity/gemini-4-neon/high\n"
        )

    def assert_implement_exclusion_refused(self, **options):
        self.write_routes(self.profile_routes() + "default_profiles:\n  implement: build-deep\n")
        before = self.entries("widget")
        with self.subTest(dry_run=True):
            dry = commands.dispatch(self.repo, None, **options, dry_run=True)
            self.assertFalse(dry["pass"])
            self.assertEqual(dry["profile"], "build-deep")
            self.assertEqual(dry["refused"]["code"], "exclude_agent_implement")
            self.assertIn("omit --exclude-agent", dry["refused"]["fix"])
            self.assertEqual(dry["trace"], [])
        with self.subTest(dry_run=False):
            error = self.refused("exclude_agent_implement", commands.dispatch, self.repo, None,
                                 **options, title="build", spec="Build it.")
            self.assertIn("omit --exclude-agent", error.fix)
            self.assertEqual(self.entries("widget"), before)
            self.assertFalse(self.orca_file.exists())

    def test_implement_exclusion_agent(self):
        self.assert_implement_exclusion_refused(profile="build-deep", exclude_agents=["codex"])

    def test_implement_exclusion_pool(self):
        self.assert_implement_exclusion_refused(profile="build-deep", exclude_agents=["agy-gemini"])

    def test_implement_exclusion_default_profile(self):
        self.assert_implement_exclusion_refused(role="implement", exclude_agents=["claude", "codex"])

    def test_exclusions_preserve_unaffected_profiles_and_explicit_routes(self):
        self.write_routes(self.profile_routes() +
                          "  ui-design: implement claude/claude-sonnet-5-5/high antigravity/gemini-4-neon/high\n")
        for selection, expected in (
            ({"profile": "ui-design"}, "claude/claude-sonnet-5-5/high"),
            ({"profile": "review-fast"}, "antigravity/gemini-4-neon/high"),
            ({"role": "implement", "route": "antigravity/gemini-4-neon/high"}, "antigravity/gemini-4-neon/high"),
        ):
            with self.subTest(selection=selection):
                dry = commands.dispatch(self.repo, None, **selection, exclude_agents=["codex"], dry_run=True)
                self.assertEqual(dry["route"], expected)

    def test_profile_dispatch_dry_run_paused_agents_and_review_tags_end_to_end(self):
        cfg = self.profile_routes()
        self.write_routes(cfg)
        before_entries = self.entries("widget")
        dry = commands.dispatch(self.repo, None, profile="scout", exclude_agents=["antigravity"], dry_run=True)
        self.assertTrue(dry["dry_run"] and dry["pass"])
        self.assertEqual((dry["route"], dry["mcp"]), ("claude/claude-sonnet-5-5/high", True))
        self.assertEqual(self.entries("widget"), before_entries)
        self.assertFalse(self.orca_file.exists())
        # Implement with Neon via build-deep
        built = commands.dispatch(self.repo, None, profile="build-deep", title="build", spec="Build it.")
        self.assertEqual((built["route"], built["profile"], built["mcp"]),
                         ("antigravity/gemini-4-neon/high", "build-deep", False))
        commit = self.commit({"src/a.py": "a\n"})
        self.finish(built["task"], {"outcome": "succeeded", "commit": commit})
        commands.accept(self.repo, None, built["assignment"], integrated=commit)
        # Pause Codex -> normal review-fast never picks Claude; chain order picks Gemini (same_provider_fallback).
        self.write_routes(cfg + "paused_agents: [codex]\n")
        rev = commands.dispatch(self.repo, None, profile="review-fast", title="rev", spec="Review it.")
        self.assertEqual((rev["route"], rev["review_independence"]),
                         ("antigravity/gemini-4-neon/high", "same_provider_fallback"))
        self.assertNotIn("same_family_fallback", rev)
        self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        accepted = commands.accept(self.repo, None, rev["assignment"])
        self.assertEqual(accepted["review_independence"], "same_provider_fallback")
        review_fact = [e for e in self.entries("widget") if e.get("fact") == "review"][-1]
        self.assertEqual(review_fact["review_independence"], "same_provider_fallback")

    def test_same_session_review_covers_nothing_and_never_persists_handles(self):
        from pod import proof
        commit, _ = self.implement({"src/a.py": "a\n"})
        rev = commands.dispatch(self.repo, None, role="review", title="rev", spec="Review.",
                                route="codex/sol/high", reason="test review")
        # Simulate Orca reporting the same terminal handle as the implementer (a1 -> ctx_1).
        native = self.orca()
        native["workers"][rev["dispatch"]]["agentTerminalHandle"] = native["workers"]["ctx_1"]["agentTerminalHandle"]
        self.set_orca(**native)
        self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        accepted = commands.accept(self.repo, None, rev["assignment"])
        self.assertIn("same session", accepted["note"])
        folded = state.fold(self.entries("widget"))
        review_fact = folded.of("review")[-1]
        self.assertTrue(review_fact["same_session"])
        # Same-session review covers nothing.
        base = self.git(self.repo, "merge-base", commit, "origin/main")
        self.assertEqual(proof.coverage(self.repo, folded, commit, base)["uncovered"], ["src/a.py"])
        # Never persist terminal handles into the objective log.
        import json as _json
        log_text = _json.dumps(self.entries("widget"))
        self.assertNotIn("term_", log_text)
        self.assertNotIn("handle", log_text)

    def test_mixed_authorship_soft_drain_and_persisted_reviewer_notes_survive_handoff(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  claude/claude-sonnet-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  build-deep: implement antigravity/gemini-4-neon/high codex/gpt-6.2-sol/high claude/claude-sonnet-5-5/high\n"
            "  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high on-refusal claude/claude-sonnet-5-5/high antigravity/gemini-4-neon/high\n"
        )
        self.write_routes(cfg)
        # Step 1: Antigravity implements part 1 and integrates WIP.
        b1 = commands.dispatch(self.repo, None, profile="build-deep", title="part1", spec="Part 1.")
        c1 = self.commit({"src/a.py": "part1\n"})
        self.finish(b1["task"], {"outcome": "succeeded", "commit": c1})
        commands.accept(self.repo, None, b1["assignment"], integrated=c1)
        # Step 2: Antigravity is soft-drained -> successor Builder falls back to Codex (mixed authorship).
        self.write_routes(cfg + "soft_drained_agents:\n  antigravity: quota_low\n")
        b2 = commands.dispatch(self.repo, None, profile="build-deep", title="part2", spec="Part 2.")
        self.assertEqual(b2["route"], "codex/gpt-6.2-sol/high")
        self.assertTrue(any("soft-drained" in line for line in b2["trace"]))
        c2 = self.commit({"src/b.py": "part2\n"})
        self.finish(b2["task"], {"outcome": "succeeded", "commit": c2})
        commands.accept(self.repo, None, b2["assignment"], integrated=c2)
        # Step 3: Review under mixed authorship {Google, OpenAI} -> picks first route in chain order (same_provider).
        self.write_routes(cfg)
        rev1 = commands.dispatch(self.repo, None, profile="review-fast", title="rev1", spec="Review.")
        self.assertEqual((rev1["route"], rev1["review_independence"], rev1["author_families"]),
                         ("codex/gpt-6.1-terra/high", "same_provider", ["Google", "OpenAI"]))
        self.assertNotIn("same_family_fallback", rev1)
        self.assertEqual(self.orca()["tasks"][rev1["task"]]["task_title"],
                         "[widget:a3] review-fast · gpt-6.1-terra/high · rev1")
        # Starved/interrupted Reviewer emits notes + partial finding without verdict -> persisted on result fact.
        self.finish(rev1["task"], {
            "outcome": "failed",
            "notes": "Checked src/a.py; still need to verify src/b.py error handling.",
            "findings": [{"path": "src/a.py", "required": True, "text": "missing null guard"}],
        }, outcome="failed")
        acc1 = commands.accept(self.repo, None, rev1["assignment"])
        self.assertIn("Checked src/a.py", acc1["reviewer_notes"])
        self.assertEqual(len(acc1["partial_findings"]), 1)
        # Dry-run and status surface persisted reviewer notes & mixed authors.
        dry = commands.dispatch(self.repo, None, profile="review-fast", dry_run=True)
        self.assertEqual(dry["author_families"], ["Google", "OpenAI"])
        self.assertTrue(any("Checked src/a.py" in line for line in dry["reviewer_notes"]))
        # Successor Reviewer packet carries Prior reviewer notes!
        rev2 = commands.dispatch(self.repo, None, profile="review-fast", title="rev2", spec="Finish review.")
        rev2_spec = self.orca()["tasks"][rev2["task"]]["spec"]
        self.assertIn("## Prior reviewer notes", rev2_spec)
        self.assertIn("Checked src/a.py", rev2_spec)
        self.finish(rev2["task"], {
            "outcome": "succeeded", "verdict": "fail",
            "notes": "Verified both files; fix src/a.py guard.",
            "findings": [{"path": "src/a.py", "required": True, "text": "missing null guard"}],
        })
        acc2 = commands.accept(self.repo, None, rev2["assignment"])
        self.assertEqual(acc2["notes"], "Verified both files; fix src/a.py guard.")
        self.assertEqual(acc2["author_families"], ["Google", "OpenAI"])
        # Successor Builder packet receives Reviewer context automatically!
        b3 = commands.dispatch(self.repo, None, profile="build-deep", title="fix", spec="Fix finding.")
        b3_spec = self.orca()["tasks"][b3["task"]]["spec"]
        self.assertIn("## Reviewer context", b3_spec)
        self.assertIn("Verified both files; fix src/a.py guard.", b3_spec)

    def test_agy_claude_review_of_neon_is_cross_provider_and_of_claude_is_same_provider(self):
        import json as _json
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  build-deep: implement antigravity/gemini-4-neon/high claude/claude-opus-5-5/high\n"
            "  review-deep: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
            "on-refusal antigravity/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
        )
        self.write_routes(cfg)
        b1 = commands.dispatch(self.repo, None, profile="build-deep", title="neon work", spec="Build.")
        c1 = self.commit({"src/a.py": "neon\n"})
        self.finish(b1["task"], {"outcome": "succeeded", "commit": c1})
        commands.accept(self.repo, None, b1["assignment"], integrated=c1)
        # First review runs on Codex and is refused; pause agy-gemini -> refusal hop picks antigravity/claude-opus-5-5 (agy-claude pool) as cross_provider_fallback.
        prior = commands.dispatch(self.repo, None, profile="review-deep", title="codex review", spec="Review.")
        native = self.orca()
        native["tasks"][prior["task"]]["status"] = "blocked"
        native["workers"][prior["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(_json.dumps(native))
        commands.accept(self.repo, None, prior["assignment"], refused=True)
        self.write_routes(cfg + "paused_agents: [agy-gemini]\n")
        rev = commands.dispatch(self.repo, None, profile="review-deep", title="opus review", spec="Review.")
        self.assertEqual((rev["route"], rev["review_independence"], rev["author_families"]),
                         ("antigravity/claude-opus-5-5/high", "cross_provider_fallback", ["Google"]))
        self.assertEqual(self.orca()["tasks"][rev["task"]]["task_title"],
                         "[widget:a3] review-deep · claude-opus-5-5/high · opus review")
        self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        acc = commands.accept(self.repo, None, rev["assignment"])
        self.assertEqual((acc["review_independence"], acc["author_families"]),
                         ("cross_provider_fallback", ["Google"]))
        # Now claude/claude-opus-5-5 also integrates -> authors = [Anthropic, Google];
        # antigravity/claude-opus-5-5 reviewing Anthropic diff is same_provider (and requires --words under R4)!
        b2 = commands.dispatch(self.repo, None, role="implement", route="claude/claude-opus-5-5/high",
                               title="claude work", spec="Edit.")
        c2 = self.commit({"src/b.py": "claude\n"})
        self.finish(b2["task"], {"outcome": "succeeded", "commit": c2})
        commands.accept(self.repo, None, b2["assignment"], integrated=c2)
        self.write_routes(cfg.replace("review_agents: [codex, antigravity]\n", ""))
        self.refused("reviewer_agent_not_allowed", commands.dispatch, self.repo, None,
                     role="review", route="antigravity/claude-opus-5-5/high", title="same family", spec="Review.")
        rev2 = commands.dispatch(self.repo, None, role="review", route="antigravity/claude-opus-5-5/high",
                                 title="same family", spec="Review.", words="Use AGY Claude.")
        self.assertEqual(rev2["review_independence"], "same_provider")

    def test_two_part_antigravity_effective_route_never_crashes_dispatch_or_wedges_objective(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "profiles:\n"
            "  build-deep: implement antigravity/gemini-4-neon/high\n"
            "  review-deep: review antigravity/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
        )
        self.write_routes(cfg)
        # Orca reports a two-part effective launch for implementer -> recorded as route_mismatch without wedging.
        self.set_orca(effective={"agent": "antigravity", "model": "gemini-4-neon", "effort": None})
        built = commands.dispatch(self.repo, None, profile="build-deep", title="build", spec="Build.")
        self.assertEqual(built["route_mismatch"],
                         "asked for antigravity/gemini-4-neon/high, Orca started antigravity/gemini-4-neon")
        commit = self.commit({"src/a.py": "a\n"})
        self.finish(built["task"], {"outcome": "succeeded", "commit": commit})
        commands.accept(self.repo, None, built["assignment"], integrated=commit)
        # Subsequent dry-run, review dispatch (also with two-part effective), and review accept all succeed cleanly.
        dry = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True, words="Use AGY Claude.")
        self.assertEqual((dry["ok"], dry["author_families"], dry["review_independence"]),
                         (True, ["Google"], "cross_provider_fallback"))
        self.set_orca(effective={"agent": "antigravity", "model": "claude-opus-5-5", "effort": None})
        rev = commands.dispatch(self.repo, None, profile="review-deep", title="rev", spec="Review.",
                                words="Use AGY Claude.")
        self.assertEqual((rev["review_independence"], rev["author_families"]),
                         ("cross_provider_fallback", ["Google"]))
        self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        accepted = commands.accept(self.repo, None, rev["assignment"])
        self.assertEqual((accepted["verdict"], accepted["review_independence"], accepted["author_families"]),
                         ("pass", "cross_provider_fallback", ["Google"]))

    def test_role_only_dispatch_uses_default_profiles_and_chain_order_for_review(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/low: enabled\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  build-fast: implement codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium\n"
            "  build-deep: implement antigravity/gemini-4-neon/high codex/gpt-6.2-sol/medium\n"
            "  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high claude/claude-opus-5-5/high\n"
            "  scout: investigate+mcp antigravity/gemini-4-neon/low codex/gpt-6.2-sol/medium\n"
        )
        self.write_routes(cfg)
        # No --profile and no --route -> implement->build-fast, investigate->scout, review->review-fast.
        built = commands.dispatch(self.repo, None, role="implement", title="ship feature", spec="Build.", paths_=["src/"])
        self.assertEqual((built["profile"], built["route"]), ("build-fast", "codex/gpt-6.2-sol/medium"))
        scout = commands.dispatch(self.repo, None, role="investigate", title="check callers", spec="Read.")
        self.assertEqual((scout["profile"], scout["mcp"], scout["route"]),
                         ("scout", True, "antigravity/gemini-4-neon/low"))
        commit = self.commit({"src/a.py": "openai\n"})
        self.finish(built["task"], {"outcome": "succeeded", "commit": commit})
        commands.accept(self.repo, None, built["assignment"], integrated=commit)
        # Role-only review uses review-fast in chain order (picks Codex directly even though OpenAI authored).
        rev = commands.dispatch(self.repo, None, role="review", title="audit change", spec="Review.")
        self.assertEqual((rev["profile"], rev["route"], rev["review_independence"]),
                         ("review-fast", "codex/gpt-6.1-terra/high", "same_provider"))
        self.assertNotIn("same_family_fallback", rev)
        self.assertNotIn("trace", rev)
        # Same-family manual Pin dispatches without --words (and rejects unnecessary --words).
        self.write_routes(cfg.replace("pinned: null", "pinned: codex/gpt-6.1-terra/high"))
        pin_dry = commands.dispatch(self.repo, None, role="review", dry_run=True)
        self.assertEqual((pin_dry["ok"], pin_dry["route"], pin_dry["review_independence"]),
                         (True, "codex/gpt-6.1-terra/high", "same_provider"))
        pin_words_bad = commands.dispatch(self.repo, None, role="review", dry_run=True, words="not needed")
        self.assertEqual((pin_words_bad["ok"], pin_words_bad["refused"]["code"]), (False, "review_exception_invalid"))
        pin_rev = commands.dispatch(self.repo, None, role="review", title="pinned same family", spec="Review.")
        self.assertEqual((pin_rev["route"], pin_rev["review_independence"]), ("codex/gpt-6.1-terra/high", "same_provider"))
        # For an agent outside review_agents, dry-run validates --words cleanly.
        self.write_routes(
            cfg.replace("review_agents: [codex, antigravity]", "review_agents: [codex]")
               .replace("codex/gpt-6.1-terra/high: enabled", "codex/gpt-6.1-terra/high: disabled")
               .replace("claude/claude-opus-5-5/high: enabled", "claude/claude-opus-5-5/high: disabled")
        )
        bad_dry = commands.dispatch(self.repo, None, role="review", dry_run=True, words="   ")
        self.assertEqual((bad_dry["ok"], bad_dry["refused"]["code"]), (False, "review_exception_invalid"))
        # An unresolvable commit refuses with commit_unknown in dry-run, just like real dispatch.
        self.refused("commit_unknown", commands.dispatch, self.repo, None, role="review", dry_run=True,
                     commit="no-such-ref", words="Use Gemini.")
        exc_rev = commands.dispatch(self.repo, None, role="review", title="outside review_agents override", spec="Review.",
                                    words="Only Gemini is available; run the review on Gemini.")
        self.assertEqual((exc_rev["route"], exc_rev["review_independence"]),
                         ("antigravity/gemini-4-neon/high", "cross_provider_fallback"))
        self.assertEqual(self.entries("widget")[-2]["review_exception"],
                         {"kind": "words", "words": "Only Gemini is available; run the review on Gemini."})
        # Configurable default_profiles in config.yaml overrides the role default.
        self.write_routes(cfg + "default_profiles:\n  implement: build-deep\n")
        dry = commands.dispatch(self.repo, None, role="implement", dry_run=True)
        self.assertEqual((dry["ok"], dry["profile"], dry["route"]), (True, "build-deep", "antigravity/gemini-4-neon/high"))

    def test_route_outside_every_profile_requires_reason_and_records_it_on_assignment(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  codex/gpt-6.2-sol/ultra: enabled\n"
            "preferred: null\npinned: null\n"
            "profiles:\n"
            "  build-fast: implement antigravity/gemini-4-neon/medium\n"
        )
        self.write_routes(cfg)
        entries_before = self.entries("widget")
        self.refused("route_outside_profiles", commands.dispatch, self.repo, None,
                     role="implement", route="codex/gpt-6.2-sol/ultra", title="deep dive", spec="Do it.", paths_=["src/"])
        self.assertEqual(self.entries("widget"), entries_before)
        self.assertFalse(self.orca_file.exists())
        # Empty/absent profiles AND route == Pin still require --reason for explicit --route.
        self.write_routes(ROUTES.replace("pinned: null", "pinned: codex/sol/high"))
        self.refused("route_outside_profiles", commands.dispatch, self.repo, None,
                     role="implement", route="codex/sol/high", title="pinned", spec="Do it.", paths_=["src/"])
        pinned_ok = commands.dispatch(self.repo, None, role="implement", route="codex/sol/high",
                                      reason="explicit pinned route", title="pinned", spec="Do it.", paths_=["pin/"])
        self.assertEqual(pinned_ok["reason"], "explicit pinned route")
        self.assertEqual(self.entries("widget")[-2]["reason"], "explicit pinned route")
        # Supplying --reason through CLI succeeds and persists reason on the assignment row.
        self.write_routes(cfg)
        args = cli.parser().parse_args([
            "dispatch", "--role", "implement", "--route", "codex/gpt-6.2-sol/ultra",
            "--reason", "benchmark verification requires ultra",
            "--title", "deep dive", "--spec", "Do it.", "--paths", "src/", "--worktree", "new-child",
        ])
        started = cli.execute(args, self.repo)
        self.assertEqual((started["route"], started["reason"]),
                         ("codex/gpt-6.2-sol/ultra", "benchmark verification requires ultra"))
        initial = self.entries("widget")[-2]
        self.assertEqual(initial["id"], started["assignment"])
        self.assertEqual(initial["reason"], "benchmark verification requires ultra")
        # Route inside a configured profile needs no --reason.
        in_profile = commands.dispatch(self.repo, None, role="implement", route="antigravity/gemini-4-neon/medium",
                                       title="normal", spec="Do it.", paths_=["docs/"], worktree="new-child")
        self.assertNotIn("reason", in_profile)
        self.assertNotIn("reason", self.entries("widget")[-2])

    def test_review_launch_mismatch_and_lost_reply_retry_rename(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  build-fast: implement codex/gpt-6.2-sol/medium\n"
            "  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high\n"
        )
        self.write_routes(cfg)
        built = commands.dispatch(self.repo, None, role="implement", title="build", spec="Build.", paths_=["src/"])
        commit = self.commit({"src/a.py": "openai\n"})
        self.finish(built["task"], {"outcome": "succeeded", "commit": commit})
        commands.accept(self.repo, None, built["assignment"], integrated=commit)

        # Pod requests Codex, Orca launches Gemini -> review_independence binds to observed launch (cross_provider_fallback).
        self.set_orca(effective={"agent": "antigravity", "model": "gemini-4-neon-high", "effort": None})
        mismatched = commands.dispatch(self.repo, None, role="review", title="mismatch review", spec="Review.")
        self.assertEqual(mismatched["review_independence"], "cross_provider_fallback")
        self.assertIn("route_mismatch", mismatched)
        row1 = state.fold(self.entries("widget")).assignments[mismatched["assignment"]]
        self.assertEqual(row1["effective"], "antigravity/gemini-4-neon/high")
        self.assertEqual(row1["review_independence"], "cross_provider_fallback")
        self.finish(mismatched["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        acc1 = commands.accept(self.repo, None, mismatched["assignment"])
        self.assertEqual(acc1["review_independence"], "cross_provider_fallback")

        # Lost-reply + --retry reads receipt.launch.effective, binds proof to Gemini, and renames default tab title.
        self.set_orca(lose_reply=True, effective={"agent": "antigravity", "model": "gemini-4-neon-high", "effort": None})
        problem = self.refused("orca_unknown", commands.dispatch, self.repo, None,
                               role="review", title="lost reply review", spec="Review.")
        retry_id = problem.fix.split("--retry ")[1].split("`")[0]
        settled = commands.dispatch(self.repo, None, retry=retry_id)
        self.assertEqual(settled["review_independence"], "cross_provider_fallback")
        self.assertIn("route_mismatch", settled)
        self.assertEqual(self.orca()["titles"][f"term_{settled['dispatch']}"],
                         "Reviewer (fast) │ neon/high │ lost reply review")


class WorkerCapTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.opened()
        self.commit({"README.md": "candidate\n"})
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"

    def start(self, role="implement", *, objective="widget", **options):
        return commands.dispatch(self.repo, objective, role=role, title="work", spec="Do it.", **options)

    def row(self, ident, *, verdict="live", terminal="active", status="dispatched", reason=None):
        liveness = {"verdict": verdict}
        if reason is not None:
            liveness["reason"] = reason
        return {"dispatchId": ident, "runId": "another-run", "terminalState": terminal, "dispatchStatus": status,
                "resource": {"worktreeId": "repo::/another-workspace"},
                "projection": {"liveness": liveness}}

    def test_host_cap_counts_unclassified_live_workers_and_leaves_scouts_out(self):
        non_claude = ROUTES.replace("preferred: claude/opus/high", "preferred: codex/sol/high")
        self.write_routes(non_claude + "max_active_workers: 1\n")
        self.set_orca(workers={"exited": self.row("exited", verdict="exited"),
                               "idle": self.row("idle", terminal="retained", status="completed", verdict="exited"),
                               "finished": self.row("finished", status="completed", verdict="exited"),
                               "released": self.row("released", terminal="released")})
        with unittest.mock.patch.object(orca, "call", wraps=orca.call) as native_call:
            self.assertTrue(self.start("investigate", dry_run=True)["pass"])
            native_call.assert_not_called()
        scout = self.start("investigate")
        self.assertNotIn("capacity_reads", self.orca())
        self.assertTrue(self.start("review", dry_run=True)["pass"])

        native = self.orca()
        native["workers"]["foreign"] = self.row("foreign", terminal="retained")
        self.set_orca(workers=native["workers"])
        entries = self.entries("widget")
        dry = self.start("review", dry_run=True)
        error = self.refused("worker_cap", self.start, "review")
        self.assertEqual(dry["refused"], error.as_dict())
        self.assertEqual(str(error), "1 running (cap 1), retry later")
        self.assertIn("wait for a worker to finish", error.fix)
        self.assertEqual(self.entries("widget"), entries)
        self.assertEqual(self.orca()["starts"], 1)
        self.assertEqual(self.orca()["capacity_reads"], 6)
        self.assertNotEqual(self.start("investigate")["dispatch"], scout["dispatch"])
        self.assertEqual(self.orca()["capacity_reads"], 6)
        self.write_routes(non_claude + "max_active_workers: 1\nmax_active_workers_by_role:\n  investigate: 4\n")
        error = self.refused("worker_cap", self.start, "implement")
        self.assertEqual(str(error), "3 running (cap 1), retry later")
        self.assertEqual(self.orca()["capacity_reads"], 8)

    def test_role_caps_join_active_dispatches_from_other_runs(self):
        non_claude = ROUTES.replace("preferred: claude/opus/high", "preferred: codex/sol/high")
        self.write_routes(non_claude + "max_active_workers_by_role:\n  implement: 1\n  review: 1\n")
        self.start("implement")
        commands.open_(self.repo, objective="second", text="Separate work")
        second = self.start("review", objective="second")
        native = self.orca()
        review = native["workers"][second["dispatch"]]
        self.assertEqual(native["bound"]["term_one"], review["runId"])
        review["terminalState"] = "retained"
        review["projection"] = {"liveness": {"verdict": "live"}}
        self.set_orca(workers=native["workers"])
        before = self.entries("second")
        for role in ("implement", "review"):
            with self.subTest(role=role):
                error = self.refused("worker_cap", self.start, role, objective="second")
                self.assertEqual(error.detail, {"scope": role})
                self.assertEqual(str(error), "1 running (cap 1), retry later")
        self.assertEqual(self.entries("second"), before)
        self.assertEqual(self.orca()["starts"], 2)
        self.assertEqual(self.orca()["capacity_reads"], 8)

    def test_unknown_worker_count_refuses_before_creating_a_run_or_logging(self):
        self.write_routes(ROUTES + "max_active_workers: 3\n")
        entries = self.entries("widget")
        for changes in ({"fail": "worker-list"}, {"capacity_scope": "bound"}):
            with self.subTest(case=next(iter(changes))):
                self.set_orca(fail=None, capacity_scope=None, workers={})
                self.set_orca(**changes)
                self.refused("orca_unknown", self.start)
                self.assertEqual(self.entries("widget"), entries)
                self.assertEqual(self.orca()["runs"], {})
                self.assertEqual(self.orca()["starts"], 0)

    def test_unverifiable_workers_do_not_fill_host_cap(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        for terminal in ("active", "retained"):
            for state, status, reason in (("abandoned", "failed", "missing_status"),
                                          ("ready", "dispatched", "stale_status")):
                with self.subTest(terminal=terminal, reason=reason):
                    row = self.row(reason, terminal=terminal, status=status, verdict="unverifiable", reason=reason)
                    self.set_orca(workers={reason: {**row, "workerState": state}})
                    self.assertTrue(self.start(dry_run=True)["pass"])
        self.assertEqual(self.start()["assignment"], "a1")
        self.assertEqual(self.orca()["starts"], 1)

    def test_fenced_workers_with_retained_processes_count_by_liveness(self):
        workers = {}
        for ident, worker_state, status, verdict in (
            ("abandoned-live", "abandoned", "failed", "live"),
            ("abandoned-unknown", "abandoned", "failed", "unverifiable"),
            ("abandoned-exited", "abandoned", "failed", "exited"),
            ("externally-completed", "abandoned", "completed", "live"),
            ("context-only-fenced", "unsupervised", "failed", "unverifiable"),
            ("context-only-breaker", "unsupervised", "circuit_broken", "live"),
            ("worker-reported", "succeeded", "completed", "live"),
        ):
            workers[ident] = {**self.row(ident, terminal="retained", status=status, verdict=verdict),
                              "workerState": worker_state}
        self.set_orca(workers=workers)
        self.write_routes(ROUTES + "max_active_workers: 4\n")
        error = self.refused("worker_cap", self.start)
        self.assertEqual(str(error), "4 running (cap 4), retry later")
        self.assertEqual(error.detail, {"scope": "host"})

    def test_census_omits_only_workers_with_an_identified_remote_host(self):
        workers = {}
        for ident, host in (
            ("local", {"kind": "local", "id": "local"}),
            ("paired", {"kind": "remote", "id": "paired-server"}),
            ("unknown", {"kind": "remote", "id": "unknown"}),
            ("no-host-id", {"kind": "remote"}),
        ):
            workers[ident] = self.row(ident)
            workers[ident]["projection"]["host"] = host
        workers["no-host"] = self.row("no-host", terminal="retained")
        self.set_orca(workers=workers)
        expected = {("another-run", ident) for ident in workers if ident != "paired"}
        with unittest.mock.patch.object(orca, "call", wraps=orca.call) as native_call:
            self.assertEqual(orca.active_workers(), expected)
        self.assertEqual(native_call.call_args_list, [
            unittest.mock.call("orchestration", "worker-list", "--environment", "local",
                               "--terminal-state", terminal, "--limit", "100", timeout=15, all_runs=True)
            for terminal in ("active", "retained")
        ])

    def test_dispatch_that_becomes_retained_counts_once_across_lists(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        self.set_orca(workers={"before": self.row("moving"),
                               "after": self.row("moving", terminal="retained")})
        error = self.refused("worker_cap", self.start)
        self.assertEqual(str(error), "1 running (cap 1), retry later")
        self.assertEqual(error.detail, {"scope": "host"})
        self.assertEqual(self.orca()["capacity_reads"], 2)

    def test_census_refuses_a_repeated_dispatch_within_one_list(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        workers = {str(index): self.row(str(index), terminal="retained", status="completed") for index in range(100)}
        workers["repeat"] = self.row("0", terminal="retained", status="completed")
        self.set_orca(workers=workers)
        self.refused("orca_unknown", self.start)
        self.assertEqual(self.orca()["capacity_reads"], 3)

    def test_paginates_to_a_live_retained_worker_after_finished_rows(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        workers = {str(index): self.row(str(index), terminal="retained", status="completed", verdict="exited")
                   for index in range(200)}
        workers["live"] = self.row("live", terminal="retained")
        self.set_orca(workers=workers)
        entries = self.entries("widget")
        error = self.refused("worker_cap", self.start)
        self.assertEqual(str(error), "1 running (cap 1), retry later")
        logged = self.entries("widget")
        self.assertEqual(logged[:-1], entries)
        self.assertEqual(logged[-1]["kind"], "objective")
        self.assertEqual(logged[-1]["run"], self.orca()["bound"]["term_one"])
        self.assertEqual(self.orca()["starts"], 0)
        self.assertEqual(self.orca()["capacity_reads"], 4)

    def test_retained_pagination_refuses_a_later_page_failure_or_repeated_cursor(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        self.set_orca(workers={str(index): self.row(str(index), terminal="retained", status="completed")
                               for index in range(201)})
        entries = self.entries("widget")
        for failure, reads in (("capacity_page_failure", 3), ("capacity_repeat_cursor", 3)):
            with self.subTest(failure=failure):
                self.set_orca(capacity_page_failure=False, capacity_repeat_cursor=False, capacity_reads=0)
                self.set_orca(**{failure: True})
                self.refused("orca_unknown", self.start)
                self.assertEqual(self.entries("widget"), entries)
                self.assertEqual(self.orca()["capacity_reads"], reads)
                self.assertEqual(self.orca()["runs"], {})

    def test_worker_census_refuses_at_the_shared_page_bound(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        self.set_orca(workers={str(index): self.row(str(index), terminal="retained", status="completed")
                               for index in range(101)})
        with unittest.mock.patch.object(orca, "WORKER_PAGE_BUDGET", 2):
            error = self.refused("orca_unknown", self.start)
        self.assertIn("exceeded the 2-page limit", str(error))
        self.assertEqual(self.orca()["capacity_reads"], 2)
        self.assertEqual(self.orca()["runs"], {})

    def test_retry_settles_a_start_even_when_it_fills_the_cap(self):
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start)
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        self.assertEqual(commands.dispatch(self.repo, "widget", retry="a1")["dispatch"], "ctx_1")
        self.assertEqual(self.orca()["starts"], 1)
        self.assertNotIn("capacity_reads", self.orca())

    def test_follow_up_and_preview_apply_the_investigate_cap_before_sending(self):
        parent = self.start("investigate")
        self.finish(parent["task"], {"outcome": "succeeded"})
        active = self.start("investigate")
        self.write_routes(ROUTES + "max_active_workers_by_role:\n  investigate: 1\n")
        follow = {"follow_up": parent["assignment"], "spec": "Next step."}
        before = self.entries("widget")
        dry = commands.dispatch(self.repo, "widget", dry_run=True, **follow)
        error = self.refused("worker_cap", commands.dispatch, self.repo, "widget", **follow)
        self.assertEqual(dry["refused"], error.as_dict())
        self.assertEqual(error.detail["scope"], "investigate")
        self.assertEqual(self.entries("widget"), before)
        self.assertNotIn("sends", self.orca())
        self.assertEqual(self.orca()["capacity_reads"], 4)
        self.finish(active["task"], {"outcome": "succeeded"})
        self.assertTrue(commands.dispatch(self.repo, "widget", dry_run=True, **follow)["pass"])
        self.assertEqual(self.entries("widget"), before)
        self.assertNotIn("sends", self.orca())
        self.assertEqual(commands.dispatch(self.repo, "widget", **follow)["follows"], parent["assignment"])
        self.assertEqual(self.orca()["capacity_reads"], 8)


class BrowserScopeTests(CoreCase):
    """A worker's browser scope is only what its profile declares; everything else is none."""

    PROFILES = ("profiles:\n  look-full: investigate+mcp:full codex/sol/high\n  look-read: investigate+mcp:readonly codex/sol/high\n"
                "  look-none: investigate+mcp:none codex/sol/high\n  look-bare: investigate+mcp codex/sol/high\n"
                "  look-cli: investigate codex/sol/high\n")

    def setUp(self):
        super().setUp()
        self.write_routes(ROUTES + self.PROFILES)
        commands.open_(self.repo, text="Look around", objective="look", criteria=["seen"])

    def scopes(self):
        rows = [row for row in commands.listing()["objectives"] if row["objective"] == "look"]
        return {item["assignment"]: item["browser_scope"] for item in rows[0]["unaccepted"]} if rows else {}

    def test_each_profile_forwards_exactly_its_declared_scope_and_nothing_else_widens_it(self):
        started = {name: commands.dispatch(self.repo, None, profile=name, title=name, spec="Read.")
                   for name in ("look-full", "look-read", "look-none", "look-bare", "look-cli")}
        made = {name: result["assignment"] for name, result in started.items()}
        raw = commands.dispatch(self.repo, None, role="investigate", route="claude/opus/high", reason="no profile fits",
                                title="raw", spec="Read.")["assignment"]
        plain = commands.dispatch(self.repo, None, role="investigate", title="default", spec="Read.")["assignment"]
        scopes = self.scopes()
        self.assertEqual({name: scopes[ident] for name, ident in made.items()},
                         {"look-full": "full", "look-read": "readonly", "look-none": "none", "look-bare": "none",
                          "look-cli": "none"})
        self.assertEqual((scopes[raw], scopes[plain]), ("none", "none"))
        packets = {name: self.orca()["tasks"][result["task"]]["spec"] for name, result in started.items()}
        self.assertIn("- Browser scope: full", packets["look-full"])
        self.assertIn("- Browser scope: none", packets["look-bare"])
        for other in (raw, plain):                                  # no profile: the packet still says none
            spec = next(task["spec"] for task in self.orca()["tasks"].values() if f" {other} " in task["spec"].split("\n")[0] + " ")
            self.assertIn("- Browser scope: none", spec)
        entries = log.read(log.path(commands.gitio.repository(self.repo)[0], "look"))
        rows = {entry["id"]: entry for entry in entries if entry.get("kind") == "assignment" and entry.get("role")}
        self.assertEqual(rows[made["look-full"]]["browser_scope"], "full")      # recorded before the start
        self.finish(started["look-full"]["task"], {"outcome": "succeeded", "summary": "seen"})
        commands.accept(self.repo, None, made["look-full"])
        self.assertNotIn(made["look-full"], self.scopes())                         # a settled assignment publishes nothing
        target = log.path(commands.gitio.repository(self.repo)[0], "look")
        with log.writer(target) as writer:                          # an old or damaged value is never passed on
            writer.append({"kind": "assignment", "id": made["look-read"], "browser_scope": "FULL"})
            writer.append({"kind": "assignment", "id": made["look-none"], "browser_scope": None})
        self.assertEqual((self.scopes()[made["look-read"]], self.scopes()[made["look-none"]]), ("none", "none"))

    def test_a_scope_is_parsed_exactly_and_bare_mcp_is_reported_by_doctor(self):
        for bad in ("investigate+mcp:admin", "investigate+mcp:", "investigate+mcpfull", "investigate+mcp:Full"):
            with self.subTest(head=bad), self.assertRaises(ValueError):
                routefile.parse_profile("x", f"{bad} codex/sol/high")
        full = routefile.parse_profile("x", "investigate+mcp:full codex/sol/high")
        self.assertEqual((full.mcp, full.browser_scope, routefile.format_profile(full)),
                         (True, "full", "investigate+mcp:full codex/sol/high"))
        self.assertEqual(routefile.parse_profile("x", "investigate+mcp codex/sol/high").browser_scope, None)
        self.assertEqual(maintenance.doctor()["preferences"]["browser_scope_missing"]["profiles"], ["look-bare"])


class RoleHoldTests(CoreCase):
    CFG = ("schema: pod/v2\nroutes:\n"
           "  antigravity/gemini-4-neon/medium: enabled\n"
           "  codex/gpt-6.1-terra/high: enabled\n"
           "  claude/claude-sonnet-5-5/high: enabled\n"
           "preferred: null\npinned: null\n"
           "review_agents: [codex, claude, antigravity]\n"
           "profiles:\n"
           "  scout: investigate+mcp antigravity/gemini-4-neon/medium claude/claude-sonnet-5-5/high\n"
           "  build: implement codex/gpt-6.1-terra/high claude/claude-sonnet-5-5/high\n"
           "  review-x: review codex/gpt-6.1-terra/high claude/claude-sonnet-5-5/high\n"
           "default_profiles:\n  implement: build\n")
    HOLDS = ("role_holds:\n"
             "  implement: owner=ce-dev-quota both pools at 0%\n"
             "  review: owner=ce-dev-quota both pools at 0%\n")

    def setUp(self):
        super().setUp()
        self.opened()

    def refused(self, **options):
        before = self.entries("widget")
        with self.assertRaises(PodError) as caught:
            commands.dispatch(self.repo, None, **{"title": "t", "spec": "Do it.", **options})
        self.assertEqual(caught.exception.code, "role_held")
        self.assertIn("ce-dev-quota", str(caught.exception))
        self.assertIn("investigate", caught.exception.fix)
        self.assertEqual(self.entries("widget"), before)
        return caught.exception

    def test_held_roles_are_refused_before_any_route_and_investigate_still_runs(self):
        self.write_routes(self.CFG + self.HOLDS)
        self.refused(profile="build")
        self.refused(role="implement")                              # through the default profile
        self.refused(role="implement", route="claude/claude-sonnet-5-5/high", reason="any other provider")
        self.refused(profile="build", paths_=["../outside"])     # admission is decided before paths are checked
        self.refused(profile="review-x", context=["../outside"])
        self.refused(profile="review-x")
        self.refused(role="review", route="claude/claude-sonnet-5-5/high", reason="r",
                     words="go ahead")             # a reviewer exception does not reach past it
        self.assertFalse(self.orca_file.exists())
        dry = commands.dispatch(self.repo, None, profile="build", dry_run=True)
        self.assertEqual((dry["pass"], dry["refused"]["code"], dry["trace"], dry["role_holds"]),
                         (False, "role_held", [], ["implement", "review"]))
        scout = commands.dispatch(self.repo, None, profile="scout", title="look", spec="Look.")
        self.assertEqual(scout["route"], "antigravity/gemini-4-neon/medium")
        view = commands.status(self.repo, None, remote=False)
        self.assertEqual([(row["role"], row["owner"]) for row in view["role_holds"]],
                         [("implement", "ce-dev-quota"), ("review", "ce-dev-quota")])

    def test_one_held_role_leaves_the_other_and_a_released_hold_admits_again(self):
        self.write_routes(self.CFG + "role_holds:\n  review: owner=ce-dev-quota\n")
        self.refused(profile="review-x")
        built = commands.dispatch(self.repo, None, profile="build", title="b", spec="Build.")
        self.assertEqual(built["route"], "codex/gpt-6.1-terra/high")
        self.write_routes(self.CFG + "role_holds: {}\n")
        self.assertTrue(commands.dispatch(self.repo, None, profile="review-x", dry_run=True)["pass"])
        self.assertNotIn("role_holds", commands.status(self.repo, None, remote=False))

    def test_a_malformed_or_unowned_hold_is_an_invalid_preference_file(self):
        for holds in ("role_holds:\n  implement: quota out\n",
                      "role_holds:\n  implement: quota out owner=ce-dev-quota\n",
                      "role_holds:\n  implement: owner=ce-dev-quota until=2030-01-01T00:00:00Z\n",
                      "role_holds:\n  investigate: owner=ce-dev-quota\n",
                      "role_holds:\n  implement: owner=a owner=b\n",
                      "role_holds: [implement]\n"):
            self.write_routes(self.CFG + holds)
            self.assertEqual(routefile.load().status, "invalid", holds)


class RoleHoldResolutionTests(CoreCase):
    CFG = RoleHoldTests.CFG.replace(
        "default_profiles:", "  review-g: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/medium\ndefault_profiles:")

    def test_a_pin_and_a_reviewer_exception_that_would_resolve_are_still_held(self):
        pinned = self.CFG.replace("pinned: null", "pinned: codex/gpt-6.1-terra/high")
        free = routefile.load(self.write_routes(pinned))
        self.assertEqual(routefile.resolve_dispatch(free, role="implement").route, "codex/gpt-6.1-terra/high")
        held = routefile.load(self.write_routes(pinned + RoleHoldTests.HOLDS))
        for role in ("implement", "review"):
            res = routefile.resolve_dispatch(held, role=role)
            self.assertEqual((res.ok, res.error_code, res.trace), (False, "role_held", []), role)
        options = {"profile": "review-g", "author_families": {"Google"}, "exclude_agents": ["codex"],
                   "allow_review_exception": True}
        free = routefile.load(self.write_routes(self.CFG))
        eligible = routefile.resolve_dispatch(free, **options)
        self.assertEqual((eligible.ok, eligible.review_independence), (True, "same_provider_fallback"))
        held = routefile.load(self.write_routes(self.CFG + RoleHoldTests.HOLDS))
        res = routefile.resolve_dispatch(held, **options)
        self.assertEqual((res.ok, res.error_code, res.trace), (False, "role_held", []))
        self.assertTrue(routefile.resolve_dispatch(held, profile="scout").ok)

    def test_pod_config_json_lists_holds(self):
        import contextlib, io, json
        from pod import cli as pod_cli
        self.write_routes(self.CFG + "role_holds:\n  review: owner=ce-dev-quota out of quota\n")
        self.assertEqual(routefile.load().status, "ok")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pod_cli.main(["config", "--json"])
        self.assertEqual(json.loads(out.getvalue())["role_holds"],
                         [{"role": "review", "owner": "ce-dev-quota", "reason": "out of quota"}])

    def test_a_quoted_reason_reads_literally(self):
        self.write_routes(RoleHoldTests.CFG + 'role_holds:\n  implement: "owner=ce-dev-quota see #369"\n')
        self.assertEqual(routefile.load().role_holds["implement"].reason, "see #369")


class DryRunParityTests(CoreCase):
    CFG = (
        "schema: pod/v2\nroutes:\n"
        "  codex/gpt-6.2-sol/high: enabled\n"
        "  claude/claude-opus-5-5/high: enabled\n"
        "  antigravity/gemini-4-neon/medium: enabled\n"
        "preferred: null\npinned: null\n"
        "review_agents: [codex]\n"
        "profiles:\n"
        "  review-deep: review codex/gpt-6.2-sol/high\n"
        "default_profiles:\n"
        "  review: review-deep\n"
    )

    def setUp(self):
        super().setUp()
        self.write_routes(self.CFG)
        self.commit({"src/a.py": "change\n"})
        commands.open_(self.repo, text="Parity check", objective="widget", criteria=["done"])

    def _dispatch_result(self, objective, *, dry_run: bool, cwd=None, **kwargs):
        call = dict(kwargs)
        call.setdefault("role", "review")
        if not dry_run:
            call.setdefault("title", "review")
            call.setdefault("spec", "Review.")
        try:
            res = commands.dispatch(cwd or self.repo, objective, dry_run=dry_run, **call)
        except PodError as exc:
            return ("refused", exc.code)
        if dry_run and not res["ok"]:
            return ("refused", res["refused"]["code"])
        return ("ok", res["route"])

    def test_unresolvable_commit_agrees_in_preview_and_real_dispatch(self):
        for objective in (None, "widget"):
            for extra in ({}, {"route": "claude/claude-opus-5-5/high", "reason": "r", "words": "Use Claude."}):
                with self.subTest(objective=objective, extra=extra):
                    preview = self._dispatch_result(objective, dry_run=True, commit="no-such-ref", **extra)
                    real = self._dispatch_result(objective, dry_run=False, commit="no-such-ref", **extra)
                    self.assertEqual(preview, ("refused", "commit_unknown"))
                    self.assertEqual(preview, real)

    def test_exception_route_resolved_before_exception_flags_and_agrees_with_real_dispatch(self):
        # 1. Exception whose route only becomes eligible once the exception applies.
        for objective in (None, "widget"):
            for expected_route, flags in (
                ("claude/claude-opus-5-5/high", {"route": "claude/claude-opus-5-5/high", "reason": "need claude", "words": "Use Claude."}),
                ("antigravity/gemini-4-neon/medium", {"route": "antigravity/gemini-4-neon/medium", "reason": "need gemini",
                                                      "words": "Use Gemini."}),
            ):
                with self.subTest(case="accepted", objective=objective, flags=flags):
                    preview = self._dispatch_result(objective, dry_run=True, **flags)
                    real = self._dispatch_result(objective, dry_run=False, **flags)
                    self.assertEqual(preview, ("ok", expected_route))
                    self.assertEqual(preview, real)

        # 2. Route enabled by exception still fails resolution (missing --reason) BEFORE flag validation:
        # even with invalid exception flags, both preview and real dispatch refuse with route_outside_profiles.
        for objective in (None, "widget"):
            for flags in (
                {"route": "antigravity/gemini-4-neon/medium", "words": "   "},
                {"route": "claude/claude-opus-5-5/high", "words": "   "},
            ):
                with self.subTest(case="route_before_flags", objective=objective, flags=flags):
                    preview = self._dispatch_result(objective, dry_run=True, **flags)
                    real = self._dispatch_result(objective, dry_run=False, **flags)
                    self.assertEqual(preview, ("refused", "route_outside_profiles"))
                    self.assertEqual(preview, real)

    def test_refused_exception_agrees_in_preview_and_real_dispatch(self):
        for objective in (None, "widget"):
            for expected, flags in (
                ("review_exception_invalid", {"route": "claude/claude-opus-5-5/high", "reason": "r", "words": "   "}),
                ("review_exception_invalid", {"words": "not needed"}),
                ("route_not_enabled", {"route": "antigravity/gemini-4-neon/high", "reason": "r", "words": "Use Gemini."}),
            ):
                with self.subTest(objective=objective, expected=expected, flags=flags):
                    preview = self._dispatch_result(objective, dry_run=True, **flags)
                    real = self._dispatch_result(objective, dry_run=False, **flags)
                    self.assertEqual(preview, ("refused", expected))
                    self.assertEqual(preview, real)

    def test_role_hold_precedes_bad_commit_in_preview_and_real_dispatch(self):
        self.write_routes(self.CFG + "role_holds:\n  review: owner=ce-dev-quota out of quota\n")
        for objective in (None, "widget"):
            for extra in ({}, {"role": None, "profile": "review-deep"}):
                with self.subTest(objective=objective, extra=extra):
                    preview = self._dispatch_result(objective, dry_run=True, commit="bad-ref", **extra)
                    real = self._dispatch_result(objective, dry_run=False, commit="bad-ref", **extra)
                    self.assertEqual(preview, ("refused", "role_held"))
                    self.assertEqual(preview, real)

    def test_role_hold_precedes_folder_flags_in_preview_and_real_dispatch(self):
        project = "11111111-2222-3333-4444-555555555555"
        folder = (self.tmp / "analysts").resolve()
        folder.mkdir(parents=True)
        self.set_orca(
            folders=[
                {"id": "folder:f-1", "repoId": project, "path": str(folder), "address": "folder:f-1", "instanceId": "i-1"},
                {"id": "folder:f-2", "repoId": project, "path": str(folder), "address": "folder:f-2", "instanceId": "i-2"},
            ],
            repos={project: "folder"},
            terminals={"term_a": "folder:f-1"},
        )
        with unittest.mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_a"}):
            commands.open_(folder, text="Folder parity", objective="layout", criteria=["done"], delivery=False)
            self.write_routes(self.CFG + "role_holds:\n  review: owner=ce-dev-quota out of quota\n")
            for objective in (None, "layout"):
                for flags in (
                    {"commit": "bad-ref"},
                    {"worktree": "new-child"},
                    {"worktree": "folder:f-2"},
                ):
                    with self.subTest(objective=objective, flags=flags):
                        preview = self._dispatch_result(objective, dry_run=True, cwd=folder, **flags)
                        real = self._dispatch_result(objective, dry_run=False, cwd=folder, **flags)
                        self.assertEqual(preview, ("refused", "role_held"))
                        self.assertEqual(preview, real)


class RefusalRoutingTests(CoreCase):
    CFG = (
        "schema: pod/v2\nroutes:\n"
        "  codex/gpt-6.1-terra/low: enabled\n"
        "  codex/gpt-6.1-terra/high: enabled\n"
        "  codex/gpt-6.2-sol/high: enabled\n"
        "  codex/gpt-6.3-astra/high: enabled\n"
        "  codex/gpt-6-luna/low: enabled\n"
        "  antigravity/gemini-4-neon/low: enabled\n"
        "  antigravity/gemini-4-neon/high: enabled\n"
        "  antigravity/claude-opus-5-5/high: enabled\n"
        "  claude/claude-sonnet-5-5/high: enabled\n"
        "  claude/claude-opus-5-5/high: enabled\n"
        "preferred: null\npinned: null\n"
        "review_agents: [codex, antigravity]\n"
        "default_profiles:\n"
        "  implement: build-deep\n"
        "  review: review-fast\n"
        "  investigate: scout-fast\n"
        "profiles:\n"
        "  scout-fast: investigate codex/gpt-6.1-terra/low codex/gpt-6-luna/low antigravity/gemini-4-neon/low\n"
        "  build-deep: implement codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high\n"
        "  review-fast: review codex/gpt-6.1-terra/high codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
        "on-refusal claude/claude-sonnet-5-5/high antigravity/gemini-4-neon/high\n"
        "  review-deep: review codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high "
        "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
    )

    def setUp(self):
        super().setUp()
        self.write_routes(self.CFG)
        self.opened()

    def _stop_and_refuse(self, started: dict, *, why: str | None = None) -> dict:
        import json as _json
        native = self.orca()
        native["tasks"][started["task"]]["status"] = "blocked"
        native["workers"][started["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(_json.dumps(native))
        return commands.accept(self.repo, None, started["assignment"], refused=True, why=why)

    def _author(self, route: str, files: dict) -> str:
        built = commands.dispatch(self.repo, None, role="implement", route=route, reason="author",
                                  title="author", spec="Write.", paths_=list(files))
        commit = self.commit(files)
        self.finish(built["task"], {"outcome": "succeeded", "commit": commit})
        commands.accept(self.repo, None, built["assignment"], integrated=commit)
        return commit

    def test_pod1_refused_review_reroutes_automatically_by_depth_and_surfaces_in_status(self):
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "v1\n"})
        # review-deep Codex refused -> settle -> next dispatch of review-deep lands on Claude Opus high with no exception args.
        first = commands.dispatch(self.repo, None, profile="review-deep", title="deep rev", spec="Review.")
        self.assertEqual(first["route"], "codex/gpt-6.2-sol/high")
        settled = self._stop_and_refuse(first, why="Codex content refusal")
        self.assertEqual((settled["decision"], settled["void"], settled["refusal"]), ("refused", True, "provider_refusal"))
        dry = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry["ok"], dry["profile"], dry["route"], dry["review_independence"]),
                         (True, "review-deep", "claude/claude-opus-5-5/high", "cross_provider_fallback"))
        self.assertEqual(dry["refusal_of"], {
            "assignment": first["assignment"], "task": first["task"], "dispatch": first["dispatch"],
        })
        hop = commands.dispatch(self.repo, None, profile="review-deep", title="deep rev retry", spec="Review.")
        self.assertEqual((hop["profile"], hop["route"], hop["review_independence"]),
                         ("review-deep", "claude/claude-opus-5-5/high", "cross_provider_fallback"))
        self.assertEqual(hop["refusal_of"], {
            "assignment": first["assignment"], "task": first["task"], "dispatch": first["dispatch"],
        })
        # Refusal hop is not a manual exception, so its worker tab does not carry the exception flag.
        self.assertFalse(self.orca()["titles"][f"term_{hop['dispatch']}"].startswith("⚑"))
        self.finish(hop["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        acc = commands.accept(self.repo, None, hop["assignment"])
        self.assertEqual((acc["verdict"], acc["review_independence"]), ("pass", "cross_provider_fallback"))

        # pod status --json shows refusal on first and refusal_of + review_independence on hop, inside assignment_records[] only.
        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        by_id = {rec["assignment"]: rec for rec in status_doc["assignment_records"]}
        first_rec = by_id[first["assignment"]]
        self.assertTrue(first_rec["void"])
        self.assertNotIn("accepted", first_rec)
        self.assertEqual([event["kind"] for event in first_rec["events"]], ["dispatched"])
        self.assertEqual(first_rec["refusal"], {
            "kind": "provider_refusal",
            "task": first["task"],
            "dispatch": first["dispatch"],
            "why": "Codex content refusal",
        })
        hop_rec = by_id[hop["assignment"]]
        self.assertFalse(hop_rec["void"])
        self.assertEqual(hop_rec["refusal_of"], {
            "assignment": first["assignment"],
            "task": first["task"],
            "dispatch": first["dispatch"],
        })
        self.assertEqual(hop_rec["review_independence"], "cross_provider_fallback")
        self.assertEqual(hop_rec["effective_route"]["fallback_tag"], "cross_provider_fallback")
        self.assertEqual([event["kind"] for event in hop_rec["events"]], ["dispatched", "accepted", "review_verdict"])
        self.assertEqual([event["kind"] for event in by_id["a1"]["events"]], ["dispatched", "accepted"])
        listing = commands.listing(typed=True)
        row = listing["objectives"][0]
        self.assertNotIn("refusal", row)
        self.assertNotIn("refusal_of", row)

        # review-fast Codex refused -> settle -> next dispatch lands on Claude Sonnet high.
        self.commit({"src/b.py": "v2\n"})
        fast = commands.dispatch(self.repo, None, profile="review-fast", title="fast rev", spec="Review.")
        self.assertEqual(fast["route"], "codex/gpt-6.1-terra/high")
        self._stop_and_refuse(fast)
        fast_hop = commands.dispatch(self.repo, None, role="review", title="fast rev retry", spec="Review.")
        self.assertEqual((fast_hop["profile"], fast_hop["route"], fast_hop["review_independence"]),
                         ("review-fast", "claude/claude-sonnet-5-5/high", "cross_provider_fallback"))
        self.assertEqual(fast_hop["refusal_of"]["assignment"], fast["assignment"])

    def test_pod2_fallbacks_inside_refusal_route_author_claude_and_holds(self):
        # 1. Claude-authored diff (via claude/*) -> refusal hop takes on-refusal chain order (Claude first, same_provider_fallback).
        self._author("claude/claude-opus-5-5/high", {"src/c1.py": "claude\n"})
        r1 = commands.dispatch(self.repo, None, profile="review-deep", title="r1", spec="Review.")
        self.assertEqual(r1["route"], "codex/gpt-6.2-sol/high")
        self._stop_and_refuse(r1)
        h1 = commands.dispatch(self.repo, None, profile="review-deep", title="h1", spec="Review.")
        self.assertEqual((h1["route"], h1["review_independence"]),
                         ("claude/claude-opus-5-5/high", "same_provider_fallback"))
        self.assertEqual(h1["refusal_of"]["assignment"], r1["assignment"])

        # 2. Claude-authored diff via antigravity/claude-* (AGY Claude) -> also follows on-refusal chain order.
        commands.drop(self.repo, None, why="fresh objective for AGY Claude test")
        commands.open_(self.repo, text="AGY Claude test", objective="agy-claude", criteria=["done"])
        self._author("antigravity/claude-opus-5-5/high", {"src/c2.py": "agy claude\n"})
        r2 = commands.dispatch(self.repo, "agy-claude", profile="review-deep", title="r2", spec="Review.")
        self.assertEqual(r2["route"], "codex/gpt-6.2-sol/high")
        native = self.orca()
        native["tasks"][r2["task"]]["status"] = "blocked"
        native["workers"][r2["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        import json as _json
        self.orca_file.write_text(_json.dumps(native))
        commands.accept(self.repo, "agy-claude", r2["assignment"], refused=True)
        h2 = commands.dispatch(self.repo, "agy-claude", profile="review-deep", title="h2", spec="Review.")
        self.assertEqual((h2["route"], h2["review_independence"]),
                         ("claude/claude-opus-5-5/high", "same_provider_fallback"))

        # 3. Google-authored diff, Claude paused or soft-drained -> skips Claude; picks 2nd on-refusal route
        #    (Gemini) in chain order; if Gemini is also held, picks untried normal-chain codex/gpt-6.3-astra/high.
        commands.drop(self.repo, "agy-claude", why="fresh objective for holds test")
        commands.open_(self.repo, text="Holds test", objective="holds", criteria=["done"])
        self._author("antigravity/gemini-4-neon/high", {"src/g1.py": "google\n"})
        r3 = commands.dispatch(self.repo, "holds", profile="review-deep", title="r3", spec="Review.")
        self.assertEqual(r3["route"], "codex/gpt-6.2-sol/high")
        native = self.orca()
        native["tasks"][r3["task"]]["status"] = "blocked"
        native["workers"][r3["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(_json.dumps(native))
        commands.accept(self.repo, "holds", r3["assignment"], refused=True)

        for hold_cfg in ("paused_agents: [claude-max]\n", "soft_drained_agents: [claude]\n"):
            with self.subTest(hold_cfg=hold_cfg.strip()):
                self.write_routes(self.CFG + hold_cfg)
                dry_gem = commands.dispatch(self.repo, "holds", profile="review-deep", dry_run=True)
                self.assertEqual((dry_gem["ok"], dry_gem["route"], dry_gem["review_independence"]),
                                 (True, "antigravity/gemini-4-neon/high", "same_provider_fallback"))
                self.write_routes(self.CFG + hold_cfg.replace("]", ", agy-gemini]"))
                dry_astra = commands.dispatch(self.repo, "holds", profile="review-deep", dry_run=True)
                self.assertEqual((dry_astra["ok"], dry_astra["route"], dry_astra["review_independence"]),
                                 (True, "codex/gpt-6.3-astra/high", "cross_provider_fallback"))

        # 4. All eligible routes held (Claude, Gemini, and remaining Codex) -> no_eligible_route.
        self.write_routes(self.CFG + "paused_agents: [claude-max, agy-gemini, codex]\n")
        self.refused("no_eligible_route", commands.dispatch, self.repo, "holds",
                     profile="review-deep", title="all held", spec="Review.")

        # 5. Chained refusal (Codex Sol refused, then Claude refused) -> 2nd on-refusal Gemini runs in chain order;
        #    once Gemini also refuses, untried normal-chain Codex Astra runs.
        self.write_routes(self.CFG)
        h3 = commands.dispatch(self.repo, "holds", profile="review-deep", title="h3", spec="Review.")
        self.assertEqual(h3["route"], "claude/claude-opus-5-5/high")
        native = self.orca()
        native["tasks"][h3["task"]]["status"] = "blocked"
        native["workers"][h3["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(_json.dumps(native))
        commands.accept(self.repo, "holds", h3["assignment"], refused=True)
        h4 = commands.dispatch(self.repo, "holds", profile="review-deep", title="h4", spec="Review.")
        self.assertEqual((h4["route"], h4["review_independence"]),
                         ("antigravity/gemini-4-neon/high", "same_provider_fallback"))
        self.assertEqual(h4["refusal_of"]["assignment"], h3["assignment"])
        native = self.orca()
        native["tasks"][h4["task"]]["status"] = "blocked"
        native["workers"][h4["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(_json.dumps(native))
        commands.accept(self.repo, "holds", h4["assignment"], refused=True)
        h5 = commands.dispatch(self.repo, "holds", profile="review-deep", title="h5", spec="Review.")
        self.assertEqual((h5["route"], h5["review_independence"]),
                         ("codex/gpt-6.3-astra/high", "cross_provider_fallback"))
        self.assertEqual(h5["refusal_of"]["assignment"], h4["assignment"])

    def test_pod2b_refused_build_or_scout_skips_every_route_of_refused_agent(self):
        # Refused Codex build-deep (sol) -> skips BOTH codex/sol AND codex/astra -> lands on antigravity/gemini-4-neon/high.
        b1 = commands.dispatch(self.repo, None, profile="build-deep", title="build", spec="Build.", paths_=["src/a.py"])
        self.assertEqual(b1["route"], "codex/gpt-6.2-sol/high")
        self._stop_and_refuse(b1)
        # Unrelated paths do not inherit the refusal.
        other = commands.dispatch(self.repo, None, profile="build-deep", paths_=["src/other.py"], dry_run=True)
        self.assertEqual(other["route"], "codex/gpt-6.2-sol/high")
        self.assertNotIn("refusal_of", other)
        # Same paths skip every Codex route in build-deep.
        b2 = commands.dispatch(self.repo, None, profile="build-deep", title="build retry", spec="Build.", paths_=["src/a.py"])
        self.assertEqual(b2["route"], "antigravity/gemini-4-neon/high")
        self.assertEqual(b2["refusal_of"], {
            "assignment": b1["assignment"], "task": b1["task"], "dispatch": b1["dispatch"],
        })
        self.finish(b2["task"], {"outcome": "succeeded", "commit": self.commit({"src/a.py": "done\n"})})
        commands.accept(self.repo, None, b2["assignment"], integrated="HEAD")

        # Refused Codex scout-fast (terra) -> skips BOTH codex/terra AND codex/luna -> lands on antigravity/gemini-4-neon/low.
        s1 = commands.dispatch(self.repo, None, profile="scout-fast", title="scout", spec="Look.")
        self.assertEqual(s1["route"], "codex/gpt-6.1-terra/low")
        self._stop_and_refuse(s1)
        s2 = commands.dispatch(self.repo, None, profile="scout-fast", title="scout retry", spec="Look.")
        self.assertEqual(s2["route"], "antigravity/gemini-4-neon/low")
        self.assertEqual(s2["refusal_of"]["assignment"], s1["assignment"])
        self.finish(s2["task"], {"outcome": "succeeded", "summary": "found"})
        commands.accept(self.repo, None, s2["assignment"])
        # Once s2 succeeded, a later fresh scout returns to the normal chain.
        s3 = commands.dispatch(self.repo, None, profile="scout-fast", dry_run=True)
        self.assertEqual(s3["route"], "codex/gpt-6.1-terra/low")
        self.assertNotIn("refusal_of", s3)

    def test_pod3_claude_stays_closed_on_quota_fallback_and_after_while_words_still_opens_it(self):
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "google\n"})
        # 1. Quota fallback on normal chain (no Claude in normal chain) never picks Claude.
        self.write_routes(self.CFG + "paused_agents:\n  codex: quota\n")
        quota_dry = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((quota_dry["ok"], quota_dry["route"], quota_dry["review_independence"]),
                         (True, "antigravity/gemini-4-neon/high", "same_provider_fallback"))
        self.write_routes(self.CFG + "paused_agents:\n  codex: quota\n  agy-gemini: quota\n")
        self.refused("no_eligible_route", commands.dispatch, self.repo, None,
                     profile="review-deep", title="no claude on quota", spec="Review.")

        # 2. Outside R3, explicit --route claude/* or antigravity/claude-* refuses without --words
        #    (even when review_agents includes antigravity or claude).
        self.write_routes(self.CFG)
        prior = commands.dispatch(self.repo, None, profile="review-deep", title="r1", spec="Review.")
        self.finish(prior["task"], None, outcome="failed")
        for ra_line in ("review_agents: [codex, antigravity]\n", "review_agents: [codex, antigravity, claude]\n"):
            self.write_routes(self.CFG.replace("review_agents: [codex, antigravity]\n", ra_line))
            for claude_route in ("claude/claude-opus-5-5/high", "antigravity/claude-opus-5-5/high"):
                with self.subTest(ra=ra_line.strip(), claude_route=claude_route):
                    self.refused("reviewer_agent_not_allowed", commands.dispatch, self.repo, None,
                                 profile="review-deep", route=claude_route, reason="try claude",
                                 title="r_no_words", spec="Review.")
                    # 3. --words still opens Claude.
                    opened = commands.dispatch(self.repo, None, role="review", route=claude_route, reason="try claude",
                                               title="r3", spec="Review.", words="Use Claude for this review.")
                    self.assertEqual(opened["route"], claude_route)

    def test_refusal_hop_takes_precedence_over_pin_and_ignores_other_or_deleted_profiles(self):
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "v1\n"})
        # a2.4: Pin set to codex/gpt-6.2-sol/high -> refused review-deep hops to Claude Opus with refusal_of.
        pinned_cfg = self.CFG.replace("pinned: null", "pinned: codex/gpt-6.2-sol/high")
        self.write_routes(pinned_cfg)
        first = commands.dispatch(self.repo, None, profile="review-deep", title="pinned rev", spec="Review.")
        self.assertEqual(first["route"], "codex/gpt-6.2-sol/high")
        self._stop_and_refuse(first, why="Codex refused under Pin")
        dry = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry["ok"], dry["route"]), (True, "claude/claude-opus-5-5/high"))
        self.assertEqual(dry["refusal_of"]["assignment"], first["assignment"])
        hop = commands.dispatch(self.repo, None, profile="review-deep", title="pinned hop", spec="Review.")
        self.assertEqual(hop["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(hop["refusal_of"], {
            "assignment": first["assignment"], "task": first["task"], "dispatch": first["dispatch"],
        })
        # Also verify build-deep under Pin skips refused Codex and lands on Gemini with refusal_of.
        b1 = commands.dispatch(self.repo, None, profile="build-deep", title="pinned build", spec="Build.", paths_=["src/b.py"])
        self.assertEqual(b1["route"], "codex/gpt-6.2-sol/high")
        self._stop_and_refuse(b1)
        b_hop = commands.dispatch(self.repo, None, profile="build-deep", title="pinned build hop", spec="Build.", paths_=["src/b.py"])
        self.assertEqual(b_hop["route"], "antigravity/gemini-4-neon/high")
        self.assertEqual(b_hop["refusal_of"]["assignment"], b1["assignment"])

        # a2.5: Refusal recorded under review-deep must NOT hop when dispatching role=review (resolves review-fast)
        # or when review-deep is deleted from config.yaml.
        self.write_routes(self.CFG)
        self.commit({"src/c.py": "v2\n"})
        deep = commands.dispatch(self.repo, None, profile="review-deep", title="deep only", spec="Review.")
        self._stop_and_refuse(deep)
        # role=review resolves default review-fast -> normal routing, no refusal_of!
        role_only_dry = commands.dispatch(self.repo, None, role="review", dry_run=True)
        self.assertEqual((role_only_dry["ok"], role_only_dry["profile"], role_only_dry["route"]),
                         (True, "review-fast", "codex/gpt-6.1-terra/high"))
        self.assertNotIn("refusal_of", role_only_dry)
        # Deleting review-deep from config.yaml -> role=review still stays on review-fast with no refusal_of.
        without_deep = "\n".join(line for line in self.CFG.splitlines() if "review-deep:" not in line) + "\n"
        self.write_routes(without_deep)
        after_del = commands.dispatch(self.repo, None, role="review", dry_run=True)
        self.assertEqual((after_del["ok"], after_del["profile"], after_del["route"]),
                         (True, "review-fast", "codex/gpt-6.1-terra/high"))
        self.assertNotIn("refusal_of", after_del)

    def test_agy_claude_refusal_leaves_agy_gemini_eligible(self):
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "v1\n"})
        agy_cfg = self.CFG.replace(
            "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high",
            "on-refusal antigravity/claude-opus-5-5/high antigravity/gemini-4-neon/high",
        )
        self.write_routes(agy_cfg)
        # Codex Sol refuses -> AGY Claude runs and refuses -> AGY Gemini (same agent as refused AGY Claude)
        # stays eligible as 2nd on-refusal route; once Gemini also refuses, untried Codex Astra runs.
        r1 = commands.dispatch(self.repo, None, profile="review-deep", title="r1", spec="Review.")
        self.assertEqual(r1["route"], "codex/gpt-6.2-sol/high")
        self._stop_and_refuse(r1)
        r2 = commands.dispatch(self.repo, None, profile="review-deep", title="r2", spec="Review.")
        self.assertEqual(r2["route"], "antigravity/claude-opus-5-5/high")
        self._stop_and_refuse(r2)
        r3 = commands.dispatch(self.repo, None, profile="review-deep", title="r3", spec="Review.")
        self.assertEqual((r3["route"], r3["review_independence"]),
                         ("antigravity/gemini-4-neon/high", "same_provider_fallback"))
        self.assertEqual(r3["refusal_of"]["assignment"], r2["assignment"])
        self._stop_and_refuse(r3)
        r4 = commands.dispatch(self.repo, None, profile="review-deep", title="r4", spec="Review.")
        self.assertEqual((r4["route"], r4["review_independence"]),
                         ("codex/gpt-6.3-astra/high", "cross_provider_fallback"))
        self.assertEqual(r4["refusal_of"]["assignment"], r3["assignment"])

    def test_refusal_result_fact_alone_drives_routing_status_and_idempotency(self):
        # a2.7: Even if a log contains ONLY the single result fact (no assignment update line),
        # routing, status JSON and accept idempotency all agree.
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "v1\n"})
        first = commands.dispatch(self.repo, None, profile="review-deep", title="rev", spec="Review.")
        self.assertEqual(first["route"], "codex/gpt-6.2-sol/high")
        before = self.entries("widget")
        self._stop_and_refuse(first, why="Codex refused")
        added = self.entries("widget")[len(before):]
        self.assertEqual(len(added), 1)
        self.assertEqual((added[0]["kind"], added[0]["fact"], added[0]["decision"], added[0]["refusal"]),
                         ("fact", "result", "refused", "provider_refusal"))
        # Routing sees refusal -> hops to Claude Opus high with refusal_of.
        dry = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry["ok"], dry["route"]), (True, "claude/claude-opus-5-5/high"))
        self.assertEqual(dry["refusal_of"]["assignment"], first["assignment"])
        # Status JSON sees void + refusal metadata.
        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        rec = next(item for item in status_doc["assignment_records"] if item["assignment"] == first["assignment"])
        self.assertTrue(rec["void"])
        self.assertEqual(rec["refusal"]["kind"], "provider_refusal")
        # Repeat accept is idempotent with void + refusal.
        repeat = commands.accept(self.repo, None, first["assignment"], refused=True)
        self.assertEqual(repeat, {
            "assignment": first["assignment"], "already": True, "decision": "refused",
            "void": True, "refusal": "provider_refusal",
        })

    def test_live_unsettled_refusal_hop_keeps_refusal_in_force_until_settled(self):
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "v1\n"})
        pinned_cfg = self.CFG.replace("pinned: null", "pinned: codex/gpt-6.2-sol/high")
        self.write_routes(pinned_cfg)
        first = commands.dispatch(self.repo, None, profile="review-deep", title="pinned rev", spec="Review.")
        self.assertEqual(first["route"], "codex/gpt-6.2-sol/high")
        self._stop_and_refuse(first, why="Codex refused under Pin")
        hop1 = commands.dispatch(self.repo, None, profile="review-deep", title="hop 1", spec="Review.")
        self.assertEqual(hop1["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(hop1["refusal_of"]["assignment"], first["assignment"])
        # While hop1 is still running (unsettled), Pin and later dispatches still honor the refusal.
        dry_while_live = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry_while_live["ok"], dry_while_live["route"]), (True, "claude/claude-opus-5-5/high"))
        self.assertEqual(dry_while_live["refusal_of"]["assignment"], first["assignment"])
        hop2 = commands.dispatch(self.repo, None, profile="review-deep", title="hop 2", spec="Review.")
        self.assertEqual(hop2["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(hop2["refusal_of"]["assignment"], first["assignment"])
        # Once a hop is settled with a result, Pin takes effect again with no refusal_of.
        self.finish(hop1["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, hop1["assignment"])
        after_settled = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((after_settled["ok"], after_settled["route"]), (True, "codex/gpt-6.2-sol/high"))
        self.assertNotIn("refusal_of", after_settled)

    def test_unrelated_settled_assignment_does_not_clear_pending_refusal_while_hop_is_live(self):
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "v1\n"})
        pinned_cfg = self.CFG.replace("pinned: null", "pinned: codex/gpt-6.2-sol/high")
        self.write_routes(pinned_cfg)
        first = commands.dispatch(self.repo, None, profile="review-deep", title="pinned rev 1", spec="Review.")
        second = commands.dispatch(self.repo, None, profile="review-deep", title="pinned rev 2", spec="Review.")
        self.assertEqual(first["route"], "codex/gpt-6.2-sol/high")
        self.assertEqual(second["route"], "codex/gpt-6.2-sol/high")
        self.assertNotIn("refusal_of", second)
        self._stop_and_refuse(first, why="Codex refused under Pin")
        hop = commands.dispatch(self.repo, None, profile="review-deep", title="claude hop", spec="Review.")
        self.assertEqual(hop["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(hop["refusal_of"]["assignment"], first["assignment"])
        # Accept the unrelated second assignment (started before the refusal, no refusal_of) while hop is live.
        self.finish(second["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, second["assignment"])
        # Dry-run and real dispatch must still honor the pending refusal rather than selecting the refused Codex Pin.
        dry_after_unrelated = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry_after_unrelated["ok"], dry_after_unrelated["route"]),
                         (True, "claude/claude-opus-5-5/high"))
        self.assertEqual(dry_after_unrelated["refusal_of"]["assignment"], first["assignment"])
        hop2 = commands.dispatch(self.repo, None, profile="review-deep", title="claude hop 2", spec="Review.")
        self.assertEqual(hop2["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(hop2["refusal_of"]["assignment"], first["assignment"])
        # Only settling an assignment whose refusal_of names first clears the refusal.
        self.finish(hop["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, hop["assignment"])
        dry_after_hop = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry_after_hop["ok"], dry_after_hop["route"]), (True, "codex/gpt-6.2-sol/high"))
        self.assertNotIn("refusal_of", dry_after_hop)
        after_hop = commands.dispatch(self.repo, None, profile="review-deep", title="pinned again", spec="Review.")
        self.assertEqual(after_hop["route"], "codex/gpt-6.2-sol/high")
        self.assertNotIn("refusal_of", after_hop)
        # Chained refusals (r1 -> r2 -> h3): settling h3 clears both r2 and its ancestor r1.
        self.commit({"src/b.py": "v2\n"})
        r1 = commands.dispatch(self.repo, None, profile="review-deep", title="chain r1", spec="Review.")
        self._stop_and_refuse(r1)
        r2 = commands.dispatch(self.repo, None, profile="review-deep", title="chain r2", spec="Review.")
        self.assertEqual(r2["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(r2["refusal_of"]["assignment"], r1["assignment"])
        self._stop_and_refuse(r2)
        h3 = commands.dispatch(self.repo, None, profile="review-deep", title="chain h3", spec="Review.")
        self.assertEqual(h3["route"], "antigravity/gemini-4-neon/high")
        self.assertEqual(h3["refusal_of"]["assignment"], r2["assignment"])
        self.finish(h3["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, h3["assignment"])
        dry_after_chain = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry_after_chain["ok"], dry_after_chain["route"]), (True, "codex/gpt-6.2-sol/high"))
        self.assertNotIn("refusal_of", dry_after_chain)

    def test_settled_hop_clears_earlier_same_work_refusals_but_keeps_post_hop_refusals_pending(self):
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "v1\n"})
        pinned_cfg = self.CFG.replace("pinned: null", "pinned: codex/gpt-6.2-sol/high")
        self.write_routes(pinned_cfg)
        # Two concurrent same-work assignments, both refused before the hop -> hop links only to the latest ->
        # once the hop settles, both refusals clear and the next dispatch takes the normal chain with no refusal_of.
        first = commands.dispatch(self.repo, None, profile="review-deep", title="concurrent 1", spec="Review.")
        second = commands.dispatch(self.repo, None, profile="review-deep", title="concurrent 2", spec="Review.")
        self.assertEqual((first["route"], second["route"]), ("codex/gpt-6.2-sol/high", "codex/gpt-6.2-sol/high"))
        self._stop_and_refuse(first, why="first refused")
        self._stop_and_refuse(second, why="second refused")
        hop = commands.dispatch(self.repo, None, profile="review-deep", title="hop", spec="Review.")
        self.assertEqual(hop["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(hop["refusal_of"]["assignment"], second["assignment"])
        self.finish(hop["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, hop["assignment"])
        dry_normal = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry_normal["ok"], dry_normal["route"]), (True, "codex/gpt-6.2-sol/high"))
        self.assertNotIn("refusal_of", dry_normal)
        normal = commands.dispatch(self.repo, None, profile="review-deep", title="normal again", spec="Review.")
        self.assertEqual(normal["route"], "codex/gpt-6.2-sol/high")
        self.assertNotIn("refusal_of", normal)

        # A refusal recorded AFTER the hop was dispatched stays pending (concurrent pre-hop assignment refused later).
        self.commit({"src/b.py": "v2\n"})
        c1 = commands.dispatch(self.repo, None, profile="review-deep", title="c1", spec="Review.")
        c2 = commands.dispatch(self.repo, None, profile="review-deep", title="c2", spec="Review.")
        self._stop_and_refuse(c1, why="c1 refused before hop")
        hop_c = commands.dispatch(self.repo, None, profile="review-deep", title="hop c", spec="Review.")
        self.assertEqual(hop_c["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(hop_c["refusal_of"]["assignment"], c1["assignment"])
        self._stop_and_refuse(c2, why="c2 refused after hop dispatched")
        self.finish(hop_c["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, hop_c["assignment"])
        dry_pending = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry_pending["ok"], dry_pending["route"]), (True, "claude/claude-opus-5-5/high"))
        self.assertEqual(dry_pending["refusal_of"]["assignment"], c2["assignment"])
        hop_c2 = commands.dispatch(self.repo, None, profile="review-deep", title="hop c2", spec="Review.")
        self.assertEqual(hop_c2["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(hop_c2["refusal_of"]["assignment"], c2["assignment"])
        self.finish(hop_c2["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, hop_c2["assignment"])
        dry_cleared = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry_cleared["ok"], dry_cleared["route"]), (True, "codex/gpt-6.2-sol/high"))
        self.assertNotIn("refusal_of", dry_cleared)

        # A refusal on an assignment dispatched AFTER the hop also stays pending once the earlier hop settles.
        self.commit({"src/c.py": "v3\n"})
        p1 = commands.dispatch(self.repo, None, profile="review-deep", title="p1", spec="Review.")
        self._stop_and_refuse(p1, why="p1 refused")
        h1 = commands.dispatch(self.repo, None, profile="review-deep", title="h1", spec="Review.")
        h2 = commands.dispatch(self.repo, None, profile="review-deep", title="h2", spec="Review.")
        self.assertEqual((h1["route"], h2["route"]), ("claude/claude-opus-5-5/high", "claude/claude-opus-5-5/high"))
        self._stop_and_refuse(h2, why="h2 refused after h1 dispatched")
        self.finish(h1["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, h1["assignment"])
        dry_after_h1 = commands.dispatch(self.repo, None, profile="review-deep", dry_run=True)
        self.assertEqual((dry_after_h1["ok"], dry_after_h1["route"]), (True, "antigravity/gemini-4-neon/high"))
        self.assertEqual(dry_after_h1["refusal_of"]["assignment"], h2["assignment"])

    def test_refusal_hop_skips_model_suffix_alias_with_same_launch_identity(self):
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "v1\n"})
        alias_cfg = self.CFG.replace(
            "  antigravity/claude-opus-5-5/high: enabled\n",
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "  antigravity/claude-opus-5-5-high/high: enabled\n",
        ).replace(
            "codex/gpt-6.2-sol/high codex/gpt-6.3-astra/high antigravity/gemini-4-neon/high "
            "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high",
            "codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
            "on-refusal antigravity/claude-opus-5-5/high antigravity/claude-opus-5-5-high/high antigravity/gemini-4-neon/high",
        )
        self.write_routes(alias_cfg)
        r1 = commands.dispatch(self.repo, None, profile="review-deep", title="r1", spec="Review.")
        self.assertEqual(r1["route"], "codex/gpt-6.2-sol/high")
        self._stop_and_refuse(r1)
        r2 = commands.dispatch(self.repo, None, profile="review-deep", title="r2", spec="Review.")
        self.assertEqual(r2["route"], "antigravity/claude-opus-5-5/high")
        self._stop_and_refuse(r2)
        r3 = commands.dispatch(self.repo, None, profile="review-deep", title="r3", spec="Review.")
        self.assertEqual(r3["route"], "antigravity/gemini-4-neon/high")
        self.assertEqual(r3["refusal_of"]["assignment"], r2["assignment"])

    def test_observed_launch_proof_binding_compares_resolved_launch_identity(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/claude-opus-5-5-high/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "paused_agents: [codex]\n"
            "profiles:\n"
            "  review-suffix: review codex/gpt-6.2-sol/high antigravity/claude-opus-5-5-high/high\n"
        )
        self.write_routes(cfg)
        self._author("antigravity/gemini-4-neon/medium", {"src/s.py": "google\n"})
        # Orca launches the same resolved identity (canonical_effective normalizes to antigravity/claude-opus-5-5/high):
        # proof binding compares resolved launch identity and keeps claude_last_fallback.
        self.set_orca(effective={"agent": "antigravity", "model": "claude-opus-5-5-high", "effort": None})
        rev = commands.dispatch(self.repo, None, profile="review-suffix", title="suffix binding", spec="Review.")
        self.assertEqual((rev["route"], rev["review_independence"]),
                         ("antigravity/claude-opus-5-5-high/high", "claude_last_fallback"))
        self.assertIsNotNone(rev.get("claude_last_fallback"))
        self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        acc = commands.accept(self.repo, None, rev["assignment"])
        self.assertEqual(acc["review_independence"], "claude_last_fallback")
        self.assertEqual(acc["claude_last_fallback"], rev["claude_last_fallback"])
        # When Orca actually launches a different effort (distinct resolved launch identity), proof downgrades.
        self.set_orca(effective={"agent": "antigravity", "model": "claude-opus-5-5-medium", "effort": None})
        mismatch = commands.dispatch(self.repo, None, profile="review-suffix", title="effort mismatch", spec="Review.")
        self.assertEqual(mismatch["review_independence"], "cross_provider_fallback")
        self.assertNotIn("claude_last_fallback", mismatch)
        self.finish(mismatch["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        acc_m = commands.accept(self.repo, None, mismatch["assignment"])
        self.assertEqual(acc_m["review_independence"], "cross_provider_fallback")
        self.assertNotIn("claude_last_fallback", acc_m)

    def test_pre_02337_fallback_assignments_keep_recorded_classification_without_structured_record(self):
        commit = self._author("codex/gpt-6.2-sol/high", {"src/a.py": "openai\n"})
        self._author("antigravity/gemini-4-neon/high", {"src/b.py": "google\n"})
        head = self.commit({"src/c.py": "both\n"})
        target, _, _, _ = commands.locate(self.repo, None)
        with commands._write_objective(target) as (writer, _):
            # 1. Quota fallback started under 0.23.36 (reason string only, no structured same_family_fallback).
            writer.append({
                "kind": "assignment", "id": "a10", "role": "review", "title": "old quota",
                "paths": ["src/a.py", "src/b.py", "src/c.py"], "base": head,
                "route": "codex/gpt-6.1-terra/high", "request": "req-old-quota",
                "requested_review_fallback_reason": "antigravity paused (quota)",
            })
            writer.append({
                "kind": "assignment", "id": "a10", "task": "task_old_q", "dispatch": "ctx_old_q",
                "effective_seen": True,
                "review_independence": "same_provider_fallback",
                "review_fallback_reason": "antigravity paused (quota)",
            })
            # 2. Mixed-author fallback started under 0.23.36 (reason string only, no structured same_family_fallback).
            writer.append({
                "kind": "assignment", "id": "a11", "role": "review", "title": "old mixed",
                "paths": ["src/a.py", "src/b.py", "src/c.py"], "base": head,
                "route": "codex/gpt-6.2-sol/high", "request": "req-old-mixed",
                "requested_review_fallback_reason": "mixed authors: Google 1, OpenAI 1",
            })
            writer.append({
                "kind": "assignment", "id": "a11", "task": "task_old_m", "dispatch": "ctx_old_m",
                "effective_seen": True,
                "review_independence": "mixed_author_fallback",
                "review_fallback_reason": "mixed authors: Google 1, OpenAI 1",
            })
            # 3. Unsettled 0.23.36 mixed-author assignment awaiting --retry (no structured same_family_fallback).
            writer.append({
                "kind": "assignment", "id": "a12", "role": "review", "title": "old retry",
                "paths": ["src/a.py", "src/b.py", "src/c.py"], "base": head,
                "route": "codex/gpt-6.2-sol/high", "request": "req-old-retry",
                "requested_review_fallback_reason": "mixed authors: Google 1, OpenAI 1",
            })
            # 4. Row carrying same_family_fallback tag without a structured same_family_fallback object.
            writer.append({
                "kind": "assignment", "id": "a13", "role": "review", "title": "unstructured tag",
                "paths": ["src/a.py"], "base": commit,
                "route": "codex/gpt-6.1-terra/high", "request": "req-unstructured",
                "task": "task_unstr", "dispatch": "ctx_unstr", "effective_seen": True,
                "review_independence": "same_family_fallback",
                "review_fallback_reason": "antigravity paused (quota)",
            })

            # 5. Row carrying removed same_family_fallback, review_family_overlay and author_family skip fields.
            writer.append({
                "kind": "assignment", "id": "a14", "role": "review", "title": "old structured same family",
                "paths": ["src/a.py"], "base": commit,
                "route": "codex/gpt-6.1-terra/high", "request": "req-old-sff",
                "task": "task_old_sff", "dispatch": "ctx_old_sff", "effective_seen": True,
                "review_independence": "same_family_fallback",
                "review_fallback_reason": "no different-family review route usable: antigravity/gemini-4-neon/high (quota)",
                "requested_same_family_fallback": {"reason": "old", "unusable_routes": []},
                "same_family_fallback": {"reason": "old", "unusable_routes": []},
                "review_family_overlay": "codex-ok",
                "route_skips": [{"route": "codex/gpt-6.1-terra/high", "code": "author_family", "detail": "same family"}],
            })

        import json as _json
        native = self.orca()
        run_id = next(iter(native["runs"]))
        for task_id in ("task_old_q", "task_old_m", "task_unstr", "task_old_sff"):
            native["tasks"][task_id] = {
                "id": task_id, "run_id": run_id, "task_title": task_id,
                "status": "dispatched", "result": None, "spec": "Review.",
            }
        native["requests"]["req-old-retry"] = {
            "state": "completed",
            "receipt": {
                "taskId": "task_old_r", "dispatchId": "ctx_old_r", "state": "ready",
                "launch": {"effective": {"agent": "codex", "model": "gpt-6.2-sol", "effort": "high"}},
            },
        }
        self.orca_file.write_text(_json.dumps(native))
        self.finish("task_old_q", {"outcome": "succeeded", "verdict": "pass", "findings": []})
        self.finish("task_old_m", {"outcome": "succeeded", "verdict": "pass", "findings": []})
        self.finish("task_unstr", {"outcome": "succeeded", "verdict": "pass", "findings": []})
        self.finish("task_old_sff", {"outcome": "succeeded", "verdict": "pass", "findings": []})

        acc_q = commands.accept(self.repo, None, "a10")
        self.assertEqual(acc_q["review_independence"], "same_provider_fallback")
        self.assertEqual(acc_q["review_fallback_reason"], "antigravity paused (quota)")
        self.assertNotIn("same_family_fallback", acc_q)

        acc_m = commands.accept(self.repo, None, "a11")
        self.assertEqual(acc_m["review_independence"], "mixed_author_fallback")
        self.assertEqual(acc_m["review_fallback_reason"], "mixed authors: Google 1, OpenAI 1")
        self.assertNotIn("same_family_fallback", acc_m)

        acc_u = commands.accept(self.repo, None, "a13")
        self.assertEqual(acc_u["review_independence"], "same_family_fallback")
        self.assertEqual(acc_u["review_fallback_reason"], "antigravity paused (quota)")
        self.assertNotIn("same_family_fallback", acc_u)

        acc_sff = commands.accept(self.repo, None, "a14")
        self.assertEqual(acc_sff["review_independence"], "same_family_fallback")
        self.assertNotIn("same_family_fallback", acc_sff)
        self.assertNotIn("review_family_overlay", acc_sff)

        retried = commands.dispatch(self.repo, None, retry="a12")
        self.assertEqual(retried["review_independence"], "same_provider")
        self.assertNotIn("same_family_fallback", retried)

        review_facts = {e["reviewer"]: e for e in self.entries("widget") if e.get("fact") == "review"}
        self.assertEqual(review_facts["a10"]["review_independence"], "same_provider_fallback")
        self.assertNotIn("same_family_fallback", review_facts["a10"])
        self.assertEqual(review_facts["a11"]["review_independence"], "mixed_author_fallback")
        self.assertNotIn("same_family_fallback", review_facts["a11"])
        self.assertEqual(review_facts["a13"]["review_independence"], "same_family_fallback")
        self.assertEqual(review_facts["a13"]["review_fallback_reason"], "antigravity paused (quota)")
        self.assertNotIn("same_family_fallback", review_facts["a13"])
        self.assertEqual(review_facts["a14"]["review_independence"], "same_family_fallback")
        self.assertNotIn("same_family_fallback", review_facts["a14"])
        self.assertNotIn("review_family_overlay", review_facts["a14"])

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        by_id = {rec["assignment"]: rec for rec in status_doc["assignment_records"]}
        self.assertEqual(by_id["a10"]["review_independence"], "same_provider_fallback")
        self.assertEqual(by_id["a11"]["review_independence"], "mixed_author_fallback")
        self.assertEqual(by_id["a12"]["review_independence"], "same_provider")
        self.assertEqual(by_id["a13"]["review_independence"], "same_family_fallback")
        self.assertEqual(by_id["a13"]["effective_route"]["fallback_tag"], "same_family_fallback")
        self.assertEqual(by_id["a13"]["effective_route"]["fallback_reason"], "antigravity paused (quota)")
        self.assertEqual(by_id["a14"]["review_independence"], "same_family_fallback")
        for ident in ("a10", "a11", "a12", "a13", "a14"):
            self.assertNotIn("same_family_fallback", by_id[ident])
            self.assertNotIn("review_family_overlay", by_id[ident])

    def test_accept_keeps_recorded_same_provider_for_02336_inflight_assignment(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/gemini-4-neon-high/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "paused_agents:\n  codex: quota\n"
            "profiles:\n"
            "  build-deep: implement antigravity/gemini-4-neon/high\n"
            "  review-deep: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon-high/high\n"
        )
        self.write_routes(cfg)
        commit = self._author("antigravity/gemini-4-neon/high", {"src/a.py": "google\n"})
        target, _, _, _ = commands.locate(self.repo, None)
        with commands._write_objective(target) as (writer, _):
            # In-flight 0.23.36 assignment: Codex held, requested suffixed route, observed canonical route,
            # recorded same_provider with a requested quota-fallback reason and no structured same_family_fallback.
            writer.append({
                "kind": "assignment", "id": "a10", "role": "review", "title": "0.23.36 suffix quota",
                "paths": ["src/a.py"], "base": commit,
                "route": "antigravity/gemini-4-neon-high/high", "request": "req-02336-suffix",
                "requested_review_fallback_reason": "codex paused (quota)",
            })
            writer.append({
                "kind": "assignment", "id": "a10", "task": "task_02336_s", "dispatch": "ctx_02336_s",
                "effective": "antigravity/gemini-4-neon/high", "effective_seen": True,
                "review_independence": "same_provider",
            })
        import json as _json
        native = self.orca()
        run_id = next(iter(native["runs"]))
        native["tasks"]["task_02336_s"] = {
            "id": "task_02336_s", "run_id": run_id, "task_title": "task_02336_s",
            "status": "dispatched", "result": None, "spec": "Review.",
        }
        self.orca_file.write_text(_json.dumps(native))
        self.finish("task_02336_s", {"outcome": "succeeded", "verdict": "pass", "findings": []})

        acc = commands.accept(self.repo, None, "a10")
        self.assertEqual(acc["review_independence"], "same_provider")
        self.assertNotIn("review_fallback_reason", acc)
        self.assertNotIn("same_family_fallback", acc)

        review_fact = next(e for e in self.entries("widget") if e.get("fact") == "review" and e.get("reviewer") == "a10")
        self.assertEqual(review_fact["review_independence"], "same_provider")
        self.assertNotIn("review_fallback_reason", review_fact)
        self.assertNotIn("same_family_fallback", review_fact)

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        rec = next(item for item in status_doc["assignment_records"] if item["assignment"] == "a10")
        self.assertEqual(rec["review_independence"], "same_provider")
        self.assertEqual(rec["effective_route"]["fallback_tag"], "same_provider")
        self.assertNotIn("fallback_reason", rec["effective_route"])
        self.assertEqual(rec["requested_route"]["fallback_reason"], "codex paused (quota)")
        self.assertNotIn("same_family_fallback", rec)

    def test_accept_and_status_keep_cross_provider_classification_when_later_author_integrates(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  build-fast: implement codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high\n"
            "  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high\n"
        )
        self.write_routes(cfg)
        c1 = self._author("codex/gpt-6.2-sol/high", {"src/a.py": "openai\n"})

        # Pod requests Codex, Orca launches Gemini -> cross_provider_fallback against OpenAI author.
        self.set_orca(effective={"agent": "antigravity", "model": "gemini-4-neon-high", "effort": None})
        rev = commands.dispatch(self.repo, None, profile="review-fast", title="codex requested launched gemini", spec="Review.")
        self.assertEqual(rev["route"], "codex/gpt-6.1-terra/high")
        self.assertEqual(rev["review_independence"], "cross_provider_fallback")
        self.assertNotIn("same_family_fallback", rev)
        self.assertNotIn("review_fallback_reason", rev)

        # Assignment log records dispatch-time author_families; status assignment_records never exposes it.
        rev_row = state.fold(self.entries("widget")).assignments[rev["assignment"]]

        # While the review runs, a Gemini-authored change to another file is integrated.
        self.write_routes(cfg)
        self.set_orca(effective=None)
        self._author("antigravity/gemini-4-neon/high", {"src/b.py": "google\n"})
        self.assertEqual(state.fold(self.entries("widget")).author_families(), {"Google", "OpenAI"})

        # Status before accept, accept result, review fact, and status after accept all say cross_provider_fallback.
        pre_status = commands.status(self.repo, None, remote=False, typed=True)
        pre_rec = next(item for item in pre_status["assignment_records"] if item["assignment"] == rev["assignment"])
        self.assertEqual(pre_rec["review_independence"], "cross_provider_fallback")
        self.assertEqual(pre_rec["effective_route"]["fallback_tag"], "cross_provider_fallback")
        self.assertNotIn("same_family_fallback", pre_rec)
        self.assertNotIn("author_families", pre_rec)

        self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        acc = commands.accept(self.repo, None, rev["assignment"])
        self.assertEqual(acc["review_independence"], "cross_provider_fallback")
        self.assertEqual(rev_row.get("author_families"), ["OpenAI"])
        self.assertEqual(acc["author_families"], ["OpenAI"])
        self.assertNotIn("same_family_fallback", acc)
        self.assertNotIn("review_fallback_reason", acc)

        review_fact = next(e for e in self.entries("widget") if e.get("fact") == "review" and e.get("reviewer") == rev["assignment"])
        self.assertEqual(review_fact["review_independence"], "cross_provider_fallback")
        self.assertEqual(review_fact["author_families"], ["OpenAI"])
        self.assertNotIn("same_family_fallback", review_fact)
        self.assertNotIn("review_fallback_reason", review_fact)

        post_status = commands.status(self.repo, None, remote=False, typed=True)
        post_rec = next(item for item in post_status["assignment_records"] if item["assignment"] == rev["assignment"])
        self.assertEqual(post_rec["review_independence"], "cross_provider_fallback")
        self.assertEqual(post_rec["effective_route"]["fallback_tag"], "cross_provider_fallback")
        self.assertNotIn("same_family_fallback", post_rec)
        self.assertNotIn("author_families", post_rec)

        # First-observed-at-accept (no classification stored yet): computes once from dispatch-time author_families
        # (never current author_families()) and stores it on the assignment so status matches.
        target, _, _, _ = commands.locate(self.repo, None)
        with commands._write_objective(target) as (writer, _):
            writer.append({
                "kind": "assignment", "id": "a20", "role": "review", "title": "first observed mismatch at accept",
                "paths": ["src/a.py"], "base": c1,
                "route": "codex/gpt-6.1-terra/high", "request": "req-first-mismatch",
                "author_families": ["OpenAI"],
                "task": "task_first_m", "dispatch": "ctx_first_m",
                "effective": "antigravity/gemini-4-neon/high", "effective_seen": True,
            })
            writer.append({
                "kind": "assignment", "id": "a21", "role": "review", "title": "first observed same launch at accept",
                "paths": ["src/a.py"], "base": c1,
                "route": "codex/gpt-6.1-terra/high", "request": "req-first-same",
                "author_families": ["OpenAI"],
                "task": "task_first_s", "dispatch": "ctx_first_s",
                "effective_seen": True,
            })
        import json as _json
        native = self.orca()
        run_id = next(iter(native["runs"]))
        for tid in ("task_first_m", "task_first_s"):
            native["tasks"][tid] = {
                "id": tid, "run_id": run_id, "task_title": tid,
                "status": "dispatched", "result": None, "spec": "Review.",
            }
        self.orca_file.write_text(_json.dumps(native))
        self.finish("task_first_m", {"outcome": "succeeded", "verdict": "pass", "findings": []})
        self.finish("task_first_s", {"outcome": "succeeded", "verdict": "pass", "findings": []})

        acc_m = commands.accept(self.repo, None, "a20")
        self.assertEqual(acc_m["review_independence"], "cross_provider_fallback")
        self.assertNotIn("same_family_fallback", acc_m)
        self.assertNotIn("review_fallback_reason", acc_m)

        acc_s = commands.accept(self.repo, None, "a21")
        self.assertEqual(acc_s["review_independence"], "same_provider")
        self.assertNotIn("same_family_fallback", acc_s)

        facts_by_rev = {e["reviewer"]: e for e in self.entries("widget") if e.get("fact") == "review"}
        self.assertEqual(facts_by_rev["a20"]["review_independence"], "cross_provider_fallback")
        self.assertNotIn("same_family_fallback", facts_by_rev["a20"])
        self.assertEqual(facts_by_rev["a21"]["review_independence"], "same_provider")
        self.assertNotIn("same_family_fallback", facts_by_rev["a21"])

        final_status = commands.status(self.repo, None, remote=False, typed=True)
        by_id = {item["assignment"]: item for item in final_status["assignment_records"]}
        self.assertEqual(by_id["a20"]["review_independence"], "cross_provider_fallback")
        self.assertEqual(by_id["a20"]["effective_route"]["fallback_tag"], "cross_provider_fallback")
        self.assertNotIn("same_family_fallback", by_id["a20"])
        self.assertEqual(by_id["a21"]["review_independence"], "same_provider")
        self.assertEqual(by_id["a21"]["effective_route"]["fallback_tag"], "same_provider")
        self.assertNotIn("same_family_fallback", by_id["a21"])

    def test_accept_reads_receipt_launch_when_start_lacks_launch(self):
        self._author("codex/gpt-6.2-sol/high", {"src/a.py": "openai\n"})
        # Pause non-Anthropic routes on a Claude-allowed review profile so review-fast requests claude_last_fallback,
        # while Orca's start reply omits launch and the completion receipt records a different model.
        claude_cfg = (
            self.CFG.replace("review_agents: [codex, antigravity]", "review_agents: [codex, antigravity, claude]")
            .replace(
                "review-fast: review codex/gpt-6.1-terra/high codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high on-refusal claude/claude-sonnet-5-5/high antigravity/gemini-4-neon/high",
                "review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high claude/claude-sonnet-5-5/high",
            )
            + "paused_agents:\n  codex: quota\n  antigravity: quota\n"
        )
        self.write_routes(claude_cfg)
        for label, eff, expected_tag, expected_route in (
            (
                "different_family",
                {"agent": "antigravity", "model": "gemini-4-neon-high", "effort": None},
                "cross_provider_fallback",
                {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high", "fallback_tag": "cross_provider_fallback"},
            ),
            (
                "different_same_family_model",
                {"agent": "codex", "model": "gpt-6.2-sol", "effort": "high"},
                "same_provider",
                {"agent": "codex", "model": "gpt-6.2-sol", "effort": "high", "fallback_tag": "same_provider"},
            ),
        ):
            with self.subTest(case=label):
                self.set_orca(omit_start_launch=True, effective=eff)
                rev = commands.dispatch(self.repo, None, profile="review-fast", title=f"no launch {label}", spec="Review.")
                self.assertEqual(rev["route"], "claude/claude-sonnet-5-5/high")
                self.assertNotIn("review_independence", rev)
                self.assertNotIn("claude_last_fallback", rev)
                self.assertNotIn("review_fallback_reason", rev)

                pre_row = state.fold(self.entries("widget")).assignments[rev["assignment"]]
                self.assertTrue(pre_row.get("effective_unknown"))
                self.assertNotIn("effective", pre_row)
                self.assertNotIn("effective_seen", pre_row)
                self.assertNotIn("review_independence", pre_row)

                pre_status = commands.status(self.repo, None, remote=False, typed=True)
                pre_rec = next(item for item in pre_status["assignment_records"] if item["assignment"] == rev["assignment"])
                self.assertIsNone(pre_rec["effective_route"])
                self.assertNotIn("review_independence", pre_rec)
                self.assertNotIn("same_family_fallback", pre_rec)

                self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
                acc = commands.accept(self.repo, None, rev["assignment"])
                self.assertEqual(acc["review_independence"], expected_tag)
                self.assertNotIn("same_family_fallback", acc)
                self.assertNotIn("review_fallback_reason", acc)

                entries = self.entries("widget")
                tagged_updates = [
                    e for e in entries
                    if e.get("kind") == "assignment" and e.get("id") == rev["assignment"] and "review_independence" in e
                ]
                self.assertEqual(len(tagged_updates), 1)
                self.assertEqual(tagged_updates[0]["review_independence"], expected_tag)

                review_fact = next(e for e in entries if e.get("fact") == "review" and e.get("reviewer") == rev["assignment"])
                self.assertEqual(review_fact["review_independence"], expected_tag)
                self.assertNotIn("same_family_fallback", review_fact)
                self.assertNotIn("review_fallback_reason", review_fact)

                post_status = commands.status(self.repo, None, remote=False, typed=True)
                post_rec = next(item for item in post_status["assignment_records"] if item["assignment"] == rev["assignment"])
                self.assertEqual(post_rec["review_independence"], expected_tag)
                self.assertEqual(post_rec["effective_route"], expected_route)
                self.assertNotIn("same_family_fallback", post_rec)

                # Repeat accept is idempotent and stores no duplicate assignment entry.
                repeat = commands.accept(self.repo, None, rev["assignment"])
                self.assertTrue(repeat["already"])
                self.assertEqual(len(self.entries("widget")), len(entries))

    def test_accept_stores_no_classification_without_observed_launch(self):
        commit = self._author("codex/gpt-6.2-sol/high", {"src/a.py": "openai\n"})
        target, _, _, _ = commands.locate(self.repo, None)
        with commands._write_objective(target) as (writer, _):
            writer.append({
                "kind": "assignment", "id": "a10", "role": "review", "title": "unobserved review",
                "paths": ["src/a.py"], "base": commit,
                "route": "antigravity/gemini-4-neon/high", "request": "req-unobserved-no-launch",
                "task": "task_unobs", "dispatch": "ctx_unobs",
            })
        import json as _json
        native = self.orca()
        run_id = next(iter(native["runs"]))
        native["tasks"]["task_unobs"] = {
            "id": "task_unobs", "run_id": run_id, "task_title": "task_unobs",
            "status": "dispatched", "result": None, "spec": "Review.",
        }
        native["requests"]["req-unobserved-no-launch"] = {
            "spec": "Review.",
            "receipt": {"taskId": "task_unobs", "dispatchId": "ctx_unobs", "state": "ready"},
        }
        self.orca_file.write_text(_json.dumps(native))
        self.finish("task_unobs", {"outcome": "succeeded", "verdict": "pass", "findings": []})

        before = self.entries("widget")
        acc = commands.accept(self.repo, None, "a10")
        self.assertEqual(acc["verdict"], "pass")
        self.assertNotIn("review_independence", acc)
        self.assertNotIn("review_fallback_reason", acc)
        self.assertNotIn("same_family_fallback", acc)

        added = self.entries("widget")[len(before):]
        self.assertEqual([e for e in added if e.get("kind") == "assignment"], [])
        review_fact = next(e for e in added if e.get("fact") == "review" and e.get("reviewer") == "a10")
        self.assertNotIn("review_independence", review_fact)
        self.assertNotIn("review_fallback_reason", review_fact)
        self.assertNotIn("same_family_fallback", review_fact)

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        rec = next(item for item in status_doc["assignment_records"] if item["assignment"] == "a10")
        self.assertIsNone(rec["effective_route"])
        self.assertNotIn("review_independence", rec)
        self.assertNotIn("same_family_fallback", rec)

    def test_accept_succeeds_without_classification_when_request_show_raises(self):
        commit = self._author("codex/gpt-6.2-sol/high", {"src/a.py": "openai\n"})
        target, _, _, _ = commands.locate(self.repo, None)
        with commands._write_objective(target) as (writer, _):
            writer.append({
                "kind": "assignment", "id": "a10", "role": "review", "title": "unobserved request-show fails",
                "paths": ["src/a.py"], "base": commit,
                "route": "antigravity/gemini-4-neon/high", "request": "req-show-raises",
                "task": "task_show_raises", "dispatch": "ctx_show_raises",
            })
        import json as _json
        native = self.orca()
        run_id = next(iter(native["runs"]))
        native["tasks"]["task_show_raises"] = {
            "id": "task_show_raises", "run_id": run_id, "task_title": "task_show_raises",
            "status": "dispatched", "result": None, "spec": "Review.",
        }
        self.orca_file.write_text(_json.dumps(native))
        self.finish("task_show_raises", {"outcome": "succeeded", "verdict": "pass", "findings": []})
        self.set_orca(fail="request-show")

        before = self.entries("widget")
        acc = commands.accept(self.repo, None, "a10")
        self.assertEqual(acc["verdict"], "pass")
        self.assertIsNone(self.orca()["fail"])
        self.assertNotIn("review_independence", acc)
        self.assertNotIn("review_fallback_reason", acc)
        self.assertNotIn("same_family_fallback", acc)

        added = self.entries("widget")[len(before):]
        self.assertEqual([e for e in added if e.get("kind") == "assignment"], [])
        review_fact = next(e for e in added if e.get("fact") == "review" and e.get("reviewer") == "a10")
        self.assertNotIn("review_independence", review_fact)
        self.assertNotIn("review_fallback_reason", review_fact)
        self.assertNotIn("same_family_fallback", review_fact)

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        rec = next(item for item in status_doc["assignment_records"] if item["assignment"] == "a10")
        self.assertIsNone(rec["effective_route"])
        self.assertNotIn("review_independence", rec)
        self.assertNotIn("same_family_fallback", rec)

    def test_claude_last_fallback_dispatch_accept_status_and_observed_launch(self):
        base_cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "profiles:\n"
            "  build-deep: implement codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high\n"
            "  review-deep: review codex/gpt-6.2-sol/high codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high "
            "antigravity/claude-opus-5-5/high claude/claude-opus-5-5/high\n"
        )
        self.write_routes(base_cfg)
        self._author("codex/gpt-6.2-sol/high", {"src/a.py": "openai\n"})

        # Baseline normal review keys for PoD#4 key-set comparison.
        normal_rev = commands.dispatch(self.repo, None, profile="review-deep", title="normal rev", spec="Review.")
        self.assertEqual((normal_rev["route"], normal_rev["review_independence"]),
                         ("codex/gpt-6.2-sol/high", "same_provider"))
        self.assertNotIn("claude_last_fallback", normal_rev)
        baseline_status = commands.status(self.repo, None, remote=False, typed=True)
        baseline_list = commands.listing(typed=True)
        baseline_status_keys = set(baseline_status)
        baseline_obj_keys = set(baseline_list["objectives"][0])
        baseline_unaccepted_keys = set(baseline_list["objectives"][0]["unaccepted"][0])
        self.finish(normal_rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, normal_rev["assignment"])

        # Pause codex and drain agy-gemini -> PoD#1: review-deep chooses antigravity/claude-opus-5-5/high as claude_last_fallback.
        held_cfg = (
            base_cfg
            + "paused_agents:\n  codex: scheduled maintenance\n"
            + "soft_drained_agents:\n  agy-gemini: weekly_10pct\n"
        )
        self.write_routes(held_cfg)

        preview = commands.dispatch(self.repo, None, profile="review-deep", title="dry", spec="Review.", dry_run=True)
        self.assertTrue(preview["ok"])
        self.assertEqual((preview["route"], preview["review_independence"]),
                         ("antigravity/claude-opus-5-5/high", "claude_last_fallback"))
        self.assertIsInstance(preview.get("claude_last_fallback"), dict)
        self.assertNotIn("same_family_fallback", preview)
        self.assertEqual(
            [(u["route"], u["family"], u["reason"]) for u in preview["claude_last_fallback"]["unusable_routes"]],
            [
                ("codex/gpt-6.2-sol/high", "OpenAI", "paused"),
                ("codex/gpt-6.1-terra/high", "OpenAI", "paused"),
                ("antigravity/gemini-4-neon/high", "Google", "quota"),
            ],
        )

        # Explicit --route Claude without --words is still refused even while non-Anthropic routes are held.
        with self.assertRaises(PodError) as explicit_err:
            commands.dispatch(self.repo, None, profile="review-deep", route="antigravity/claude-opus-5-5/high",
                              title="explicit", spec="Review.")
        self.assertEqual(explicit_err.exception.code, "reviewer_agent_not_allowed")

        # Real dispatch records claude_last_fallback on observed launch and clean route_skips.
        rev = commands.dispatch(self.repo, None, profile="review-deep", title="claude last", spec="Review.")
        self.assertEqual((rev["route"], rev["review_independence"]),
                         ("antigravity/claude-opus-5-5/high", "claude_last_fallback"))
        self.assertEqual(rev["claude_last_fallback"], preview["claude_last_fallback"])
        self.assertEqual(rev["review_fallback_reason"], preview["review_fallback_reason"])
        self.assertNotIn("same_family_fallback", rev)

        # PoD#4: status top-level keys, listing objective keys, and unaccepted[] item keys are unchanged;
        # claude_last_fallback appears only inside assignment_records[].
        pre_status = commands.status(self.repo, None, remote=False, typed=True)
        pre_list = commands.listing(typed=True)
        self.assertEqual(set(pre_status), baseline_status_keys)
        self.assertEqual(set(pre_list["objectives"][0]), baseline_obj_keys)
        self.assertEqual(set(pre_list["objectives"][0]["unaccepted"][0]), baseline_unaccepted_keys)
        self.assertNotIn("claude_last_fallback", pre_status)
        self.assertNotIn("claude_last_fallback", pre_list["objectives"][0])
        rec = next(item for item in pre_status["assignment_records"] if item["assignment"] == rev["assignment"])
        self.assertEqual(rec["review_independence"], "claude_last_fallback")
        self.assertEqual(rec["claude_last_fallback"], rev["claude_last_fallback"])
        self.assertEqual(rec["effective_route"]["fallback_tag"], "claude_last_fallback")
        self.assertEqual(rec["effective_route"]["fallback_reason"], rev["review_fallback_reason"])
        self.assertEqual(rec["requested_route"]["fallback_reason"], rev["review_fallback_reason"])
        self.assertEqual(
            [item["route"] for item in rec["route_skips"]],
            ["codex/gpt-6.2-sol/high", "codex/gpt-6.1-terra/high", "antigravity/gemini-4-neon/high"],
        )

        # Clear all holds BEFORE accept: accept must copy the stored claude_last_fallback verbatim!
        self.write_routes(base_cfg)
        self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        acc = commands.accept(self.repo, None, rev["assignment"])
        self.assertEqual(acc["review_independence"], "claude_last_fallback")
        self.assertEqual(acc["review_fallback_reason"], rev["review_fallback_reason"])
        self.assertEqual(acc["claude_last_fallback"], rev["claude_last_fallback"])
        self.assertNotIn("same_family_fallback", acc)
        review_fact = next(
            e for e in self.entries("widget") if e.get("fact") == "review" and e.get("reviewer") == rev["assignment"]
        )
        self.assertEqual(review_fact["review_independence"], "claude_last_fallback")
        self.assertEqual(review_fact["review_fallback_reason"], rev["review_fallback_reason"])
        self.assertEqual(review_fact["claude_last_fallback"], rev["claude_last_fallback"])

        # Once non-Anthropic route is usable again, next review returns to non-Anthropic in chain order (never Claude).
        back = commands.dispatch(self.repo, None, profile="review-deep", title="back", spec="Review.")
        self.assertEqual((back["route"], back["review_independence"]),
                         ("codex/gpt-6.2-sol/high", "same_provider"))
        self.assertNotIn("claude_last_fallback", back)
        self.finish(back["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, back["assignment"])

        # Observed-launch rule: if Orca actually launched a different route, never record claude_last_fallback.
        self.write_routes(held_cfg)
        self.set_orca(effective={"agent": "antigravity", "model": "claude-opus-5-5-medium", "effort": None})
        mismatch = commands.dispatch(self.repo, None, profile="review-deep", title="mismatch", spec="Review.")
        self.assertNotEqual(mismatch.get("review_independence"), "claude_last_fallback")
        self.assertNotIn("claude_last_fallback", mismatch)
        self.assertNotIn("review_fallback_reason", mismatch)
        self.finish(mismatch["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        acc_m = commands.accept(self.repo, None, mismatch["assignment"])
        self.assertNotEqual(acc_m.get("review_independence"), "claude_last_fallback")
        self.assertNotIn("claude_last_fallback", acc_m)

        # Observed-launch rule: missing launch.effective at dispatch holds back claude_last_fallback until observed;
        # when receipt has the matching launch, accept records it once; when receipt is unavailable, nothing is fabricated.
        self.set_orca(effective=None, omit_start_launch=True)
        deferred = commands.dispatch(self.repo, None, profile="review-deep", title="deferred launch", spec="Review.")
        self.assertNotIn("review_independence", deferred)
        self.assertNotIn("claude_last_fallback", deferred)
        self.assertNotIn("review_fallback_reason", deferred)
        self.finish(deferred["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        acc_d = commands.accept(self.repo, None, deferred["assignment"])
        self.assertEqual(acc_d["review_independence"], "claude_last_fallback")
        self.assertEqual(acc_d["claude_last_fallback"], preview["claude_last_fallback"])

        self.set_orca(effective=None, omit_start_launch=True)
        unknown = commands.dispatch(self.repo, None, profile="review-deep", title="unknown launch", spec="Review.")
        self.assertNotIn("review_independence", unknown)
        self.assertNotIn("claude_last_fallback", unknown)
        self.finish(unknown["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        self.set_orca(fail="request-show")
        acc_u = commands.accept(self.repo, None, unknown["assignment"])
        self.assertNotIn("review_independence", acc_u)
        self.assertNotIn("claude_last_fallback", acc_u)
        post_status = commands.status(self.repo, None, remote=False, typed=True)
        unk_rec = next(item for item in post_status["assignment_records"] if item["assignment"] == unknown["assignment"])
        self.assertNotIn("review_independence", unk_rec)
        self.assertNotIn("claude_last_fallback", unk_rec)
        self.assertIsNone(unk_rec["effective_route"])

        # --retry recovers claude_last_fallback from a lost start once Orca's receipt shows the matching launch.
        self.set_orca(omit_start_launch=False, lose_reply=True)
        with self.assertRaises(PodError) as lost:
            commands.dispatch(self.repo, None, profile="review-deep", title="retry claude", spec="Review.")
        self.assertEqual(lost.exception.code, "orca_unknown")
        pending_id = [e["id"] for e in self.entries("widget") if e.get("kind") == "assignment" and e.get("title") == "retry claude"][-1]
        retried = commands.dispatch(self.repo, None, retry=pending_id)
        self.assertEqual(retried["review_independence"], "claude_last_fallback")
        self.assertEqual(retried["claude_last_fallback"], preview["claude_last_fallback"])

    def test_claude_last_fallback_never_fires_during_pending_refusal_hop(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  antigravity/claude-opus-5-5/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity, claude]\n"
            "profiles:\n"
            "  build-deep: implement antigravity/gemini-4-neon/high codex/gpt-6.2-sol/high\n"
            "  review-deep: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
            "antigravity/claude-opus-5-5/high "
            "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
        )
        self.write_routes(cfg)
        self._author("antigravity/gemini-4-neon/high", {"src/a.py": "google\n"})

        # Initial review picks Codex; worker stops with no report and is settled as refused.
        rev1 = commands.dispatch(self.repo, None, profile="review-deep", title="rev1", spec="Review.")
        self.assertEqual(rev1["route"], "codex/gpt-6.2-sol/high")
        self._stop_and_refuse(rev1, why="provider refused")

        # Pause claude-max and agy-gemini so the on-refusal chain is exhausted; AGY Claude in the normal
        # chain must NOT trigger claude_last_fallback during the pending refusal hop.
        self.write_routes(cfg + "paused_agents: [claude-max, agy-gemini]\n")
        dry = commands.dispatch(self.repo, None, profile="review-deep", title="hop", spec="Review.", dry_run=True)
        self.assertFalse(dry["ok"])
        self.assertEqual(dry["refused"]["code"], "no_eligible_route")
        self.assertNotIn("claude_last_fallback", dry)
        with self.assertRaises(PodError) as err:
            commands.dispatch(self.repo, None, profile="review-deep", title="hop", spec="Review.")
        self.assertEqual(err.exception.code, "no_eligible_route")
        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        self.assertFalse(any("claude_last_fallback" in rec for rec in status_doc["assignment_records"]))


class TaskCreateDisplayNameTests(CoreCase):
    """pod#534: task-create with --display-name before worker-start --task, two-call recovery, and tab-name note."""

    def setUp(self):
        super().setUp()
        self.opened()

    def start(self, **options):
        return commands.dispatch(self.repo, None, **{"role": "implement", "title": "write", "spec": "Do it.", **options})

    def test_start_creates_task_with_display_name_and_skips_rename_when_route_matches(self):
        req_start = orca.request_id("acme--widgets", "widget", "a1", 1)
        req_create = orca.task_request_id("acme--widgets", "widget", "a1", 1)
        self.assertEqual(req_create, orca.task_request_id("acme--widgets", "widget", "a1", 1))
        self.assertNotEqual(req_create, req_start)
        self.assertNotEqual(req_create, orca.task_request_id("acme--widgets", "widget", "a2", 1))

        short = self.start(title="short topic", route="codex/sol/high", reason="test route", paths_=["a/"])
        self.assertNotIn("note", short)
        self.assertEqual(self.orca().get("rename_calls", []), [])
        short_task = self.orca()["tasks"][short["task"]]
        self.assertTrue(short_task["task_title"].startswith(f"[widget:{short['assignment']}] "))
        self.assertEqual(short_task["display_name"], "Builder │ sol/high │ short topic")
        self.assertEqual(self.orca()["titles"][f"term_{short['dispatch']}"], "Builder │ sol/high │ short topic")
        self.assertIn(req_create, self.orca()["task_requests"])
        self.assertIn(req_start, self.orca()["requests"])

        long_title = "Deep review: a task title that is intentionally well above eighty characters in total length"
        long_res = self.start(title=long_title, route="codex/sol/high", reason="test route",
                              paths_=["b/"], worktree="new-child")
        self.assertNotIn("note", long_res)
        self.assertEqual(self.orca().get("rename_calls", []), [])
        long_task = self.orca()["tasks"][long_res["task"]]
        self.assertGreater(len(long_task["task_title"]), 80)
        self.assertTrue(long_task["task_title"].startswith(f"[widget:{long_res['assignment']}] "))
        expected_long_tab = commands._tab_title(None, "implement", "codex/sol/high", long_title)
        self.assertEqual(long_task["display_name"], expected_long_tab)
        self.assertEqual(self.orca()["titles"][f"term_{long_res['dispatch']}"], expected_long_tab)
        # worker-start --display-name keeps its new-workspace meaning alongside task-create --display-name.
        expected_wt_name = commands._worktree_display_name(long_title, long_res["assignment"])
        self.assertEqual(long_task["worktree_display_name"], expected_wt_name)
        self.assertNotEqual(long_task["worktree_display_name"], long_task["display_name"])

        # Repeating task-create with the same request replays the Task; different input refuses with request_mismatch.
        run_id = state.fold(self.entries("widget")).objective["run"]
        replayed = orca.call("orchestration", "task-create", "--spec-file", "-", "--task-title", short_task["task_title"],
                             "--display-name", short_task["display_name"], "--run", run_id,
                             "--retry-request", req_create, stdin=short_task["spec"])
        self.assertEqual(replayed["task"]["id"], short["task"])
        self.assertTrue(replayed["mutation"]["replayed"])
        self.refused("request_mismatch", orca.call, "orchestration", "task-create", "--spec-file", "-",
                     "--task-title", short_task["task_title"], "--display-name", "Different tab name",
                     "--run", run_id, "--retry-request", req_create, stdin=short_task["spec"])

        # When Orca starts a different route, Pod accepts the display name it gave by equality and renames once.
        self.set_orca(effective={"agent": "codex", "model": "sol", "effort": "low"})
        mismatched = self.start(title="route shift", route="codex/sol/high", reason="test route",
                                paths_=["c/"], worktree="new-child")
        self.assertNotIn("note", mismatched)
        self.assertEqual(self.orca()["tasks"][mismatched["task"]]["display_name"], "Builder │ sol/high │ route shift")
        self.assertEqual(self.orca()["titles"][f"term_{mismatched['dispatch']}"], "Builder │ sol/low │ route shift")
        self.assertEqual(len(self.orca()["rename_calls"]), 1)

        # Even on route mismatch, a person's custom title stays protected and yields one note naming it.
        self.set_orca(titles={**self.orca()["titles"], "term_ctx_4": "Human custom tab"})
        protected = self.start(title="keep mine", route="codex/sol/high", reason="test route",
                               paths_=["d/"], worktree="new-child")
        self.assertEqual(self.orca()["titles"][f"term_{protected['dispatch']}"], "Human custom tab")
        self.assertEqual(len(self.orca()["rename_calls"]), 1)
        self.assertIn("Human custom tab", protected["note"])
        self.assertNotIn("\n", protected["note"])

    def test_two_call_start_recovery_and_refusal_in_worktree(self):
        # 1. Refused task-create voids the assignment and creates no Task or worker.
        self.set_orca(create_refuses="invalid_argument")
        self.refused("invalid_argument", self.start, paths_=["src/"])
        a1 = state.fold(self.entries("widget")).assignments["a1"]
        self.assertTrue(a1["void"])
        self.assertEqual(a1["refused"], "invalid_argument")
        self.assertEqual(self.orca()["tasks"], {})
        self.assertEqual(self.orca()["starts"], 0)

        # 2. Refused worker-start voids the assignment and sets the created unused Task to failed.
        self.set_orca(create_refuses=None, start_refuses="worktree_not_found")
        self.refused("worktree_not_found", self.start, paths_=["src/"])
        a2 = state.fold(self.entries("widget")).assignments["a2"]
        self.assertTrue(a2["void"])
        self.assertEqual(a2["refused"], "worktree_not_found")
        self.assertEqual(self.orca()["tasks"]["task_1"]["status"], "failed")
        self.assertEqual(self.orca()["workers"], {})
        self.assertEqual(self.orca()["starts"], 0)

        # 3. Lost reply to task-create -> retry voids as start_not_recorded and fails the unused Task.
        self.set_orca(start_refuses=None, lose_create_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src/"])
        self.assertEqual(self.orca()["tasks"]["task_2"]["status"], "ready")
        self.assertEqual(self.orca()["workers"], {})
        self.refused("paths_overlap", self.start, paths_=["src/"])
        # accept --discarded points to --retry rather than discarding an unconfirmed ready Task.
        self.assertIn("--retry a3", self.refused("start_unknown", commands.accept, self.repo, None, "a3", discarded=True).fix)
        settled = commands.dispatch(self.repo, None, retry="a3")
        self.assertTrue(settled["void"])
        a3 = state.fold(self.entries("widget")).assignments["a3"]
        self.assertEqual((a3["refused"], a3["task"]), ("start_not_recorded", "task_2"))
        self.assertEqual(self.orca()["tasks"]["task_2"]["status"], "failed")
        self.assertEqual(self.orca()["starts"], 0)

        # 4. Stop between task-create and worker-start (even if task_requests was pruned) -> retry voids and fails Task.
        self.set_orca(fail="worker-start")
        self.refused("orca_unknown", self.start, paths_=["src/"])
        self.assertEqual(self.orca()["tasks"]["task_3"]["status"], "ready")
        self.set_orca(task_requests={})
        settled4 = commands.dispatch(self.repo, None, retry="a4")
        self.assertTrue(settled4["void"])
        self.assertEqual(self.orca()["tasks"]["task_3"]["status"], "failed")
        self.assertEqual(self.orca()["starts"], 0)

        # 5. Lost reply to worker-start -> retry recovers the exact one worker without starting a second.
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src/"])
        self.assertEqual(self.orca()["starts"], 1)
        recovered = commands.dispatch(self.repo, None, retry="a5")
        self.assertEqual((recovered["task"], recovered["dispatch"]), ("task_4", "ctx_4"))
        self.assertEqual(self.orca()["starts"], 1)
        self.assertNotIn("note", recovered)
        self.assertEqual(self.orca().get("rename_calls", []), [])
        self.finish("task_4", {"outcome": "succeeded"})
        commands.accept(self.repo, None, "a5", discarded=True)

        # 6. Doubt cases stay start_unknown (or start_pending when task-create is still pending).
        self.set_orca(lose_create_reply=True)
        self.refused("orca_unknown", self.start, paths_=["src/"])
        a6_create = orca.task_request_id("acme--widgets", "widget", "a6", 1)
        self.set_orca(pending_requests=[a6_create])
        self.refused("start_pending", commands.dispatch, self.repo, None, retry="a6")
        # If the Task is already marked dispatched despite no listed worker, doubt keeps start_unknown.
        native = self.orca()
        native["pending_requests"] = []
        native["tasks"]["task_5"]["status"] = "dispatched"
        self.set_orca(pending_requests=[], tasks=native["tasks"])
        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a6")
        self.assertFalse(state.fold(self.entries("widget")).assignments["a6"].get("void"))
        self.assertEqual(self.orca()["tasks"]["task_5"]["status"], "dispatched")
        # If task-create receipt names a Task that task-list omits, doubt keeps start_unknown (never voiding task=None).
        missing = {key: value for key, value in self.orca()["tasks"].items() if key != "task_5"}
        self.set_orca(tasks=missing)
        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a6")
        self.assertFalse(state.fold(self.entries("widget")).assignments["a6"].get("void"))

    def test_tab_name_note_for_other_name_refused_rename_unreadable_and_none_when_correct(self):
        # Correct name gives no note and no rename call.
        ok = self.start(title="exact name", paths_=["a/"])
        self.assertNotIn("note", ok)
        self.assertEqual(self.orca().get("rename_calls", []), [])

        # Tab with another name (including embedded newline) keeps the name and gives one single-line note naming it.
        self.set_orca(titles={**self.orca()["titles"], "term_ctx_2": "Other Tab\nLine 2"})
        other = self.start(title="kept tab", paths_=["b/"], worktree="new-child")
        self.assertEqual(self.orca()["titles"][f"term_{other['dispatch']}"], "Other Tab\nLine 2")
        self.assertEqual(self.orca().get("rename_calls", []), [])
        self.assertIn("Other Tab\\nLine 2", other["note"])
        self.assertNotIn("\n", other["note"])
        self.assertFalse(state.fold(self.entries("widget")).assignments[other["assignment"]].get("void"))

        # Refused backstop rename gives one note naming both the refusal and the title found.
        self.set_orca(rename_fails=True, effective={"agent": "claude", "model": "opus", "effort": "low"})
        refused_ren = self.start(title="refused backstop", paths_=["c/"], worktree="new-child")
        self.assertIn("terminal_not_found", refused_ren["note"])
        self.assertIn("Builder │ opus/high │ refused backstop", refused_ren["note"])
        self.assertNotIn("\n", refused_ren["note"])
        self.assertFalse(state.fold(self.entries("widget")).assignments[refused_ren["assignment"]].get("void"))

        # Unreadable title gives one note and makes no rename call.
        renames_before = len(self.orca()["rename_calls"])
        self.set_orca(rename_fails=False, effective=None, omit_title=True)
        unreadable = self.start(title="no title field", paths_=["d/"], worktree="new-child")
        self.assertIn("could not be read", unreadable["note"])
        self.assertNotIn("\n", unreadable["note"])
        self.assertEqual(len(self.orca()["rename_calls"]), renames_before)
        self.assertFalse(state.fold(self.entries("widget")).assignments[unreadable["assignment"]].get("void"))

    def test_reason_on_profiles_dispatch_dry_run_recording_and_failed_review_exemption(self):
        base = (
            ROUTES
            + "review_agents: [codex]\n"
            + "profiles:\n"
            + "  build-fast: implement claude/opus/high\n"
            + "  build-deep: implement claude/opus/high\n"
            + "  review-fast: review codex/sol/high\n"
            + "  review-deep: review codex/sol/high\n"
            + "default_profiles:\n"
            + "  implement: build-deep\n"
        )
        # Empty/missing list changes nothing in pod config or dispatch.
        self.write_routes(base)
        self.assertNotIn("reason_on_profiles", cli._config(False))
        self.write_routes(base + "reason_on_profiles: []\n")
        self.assertNotIn("reason_on_profiles", cli._config(False))
        self.assertTrue(commands.dispatch(self.repo, None, role="implement", dry_run=True)["ok"])

        # Listed profile refuses before starting any worker, for --profile, default profile, and --dry-run.
        self.write_routes(base + "reason_on_profiles:\n  - build-deep\n  - review-deep\n")
        self.assertEqual(cli._config(False)["reason_on_profiles"], ["build-deep", "review-deep"])
        self.refused("profile_reason_required", self.start, role=None, profile="build-deep", paths_=["a/"])
        self.refused("profile_reason_required", self.start, role="implement", reason="  ", paths_=["a/"])
        self.assertFalse(self.orca_file.exists())
        for kwargs in ({"profile": "build-deep"}, {"role": "implement"}):
            preview = commands.dispatch(self.repo, None, dry_run=True, **kwargs)
            self.assertEqual((preview["ok"], preview["refused"]["code"]), (False, "profile_reason_required"))
            self.assertIn("lighter profile", preview["refused"]["fix"])
        # Explicit --route without --profile is unaffected.
        self.assertTrue(commands.dispatch(self.repo, None, role="implement", route="claude/opus/high", dry_run=True)["ok"])

        # Giving --reason succeeds and records it in the existing assignment `reason` field.
        started = self.start(role=None, profile="build-deep", paths_=["src/"], reason="needs deep analysis")
        self.assertEqual(started["reason"], "needs deep analysis")
        row = state.fold(self.entries("widget")).assignments[started["assignment"]]
        self.assertEqual(row["reason"], "needs deep analysis")
        sha1 = self.commit({"src/a.py": "a\n"})
        self.finish(started["task"], {"outcome": "succeeded"})
        commands.accept(self.repo, None, started["assignment"], integrated=sha1)

        # A non-counting failed review (completed=False) does not exempt implement.
        rev0 = commands.dispatch(self.repo, None, profile="review-fast", title="rev0", spec="Review.")
        self.finish(rev0["task"], {"outcome": "failed", "verdict": "fail",
                                   "findings": [{"path": "src/a.py", "required": True, "text": "bug"}]},
                    outcome="failed")
        commands.accept(self.repo, None, rev0["assignment"])
        self.refused("profile_reason_required", self.start, role=None, profile="build-deep", paths_=["src/"])

        # A counting failed review on the same objective exempts implement (both real and --dry-run), not review.
        rev1 = commands.dispatch(self.repo, None, profile="review-fast", title="rev1", spec="Review.")
        self.finish(rev1["task"], {"outcome": "succeeded", "verdict": "fail",
                                   "findings": [{"path": "src/a.py", "required": True, "text": "still broken"}]})
        commands.accept(self.repo, None, rev1["assignment"])
        self.assertTrue(commands.dispatch(self.repo, None, profile="build-deep", dry_run=True)["ok"])
        fix_run = self.start(role=None, profile="build-deep", paths_=["src/"])
        self.assertNotIn("reason", fix_run)
        sha2 = self.commit({"src/a.py": "fixed\n"})
        self.finish(fix_run["task"], {"outcome": "succeeded"})
        commands.accept(self.repo, None, fix_run["assignment"], integrated=sha2)
        self.refused("profile_reason_required", commands.dispatch, self.repo, None,
                     profile="review-deep", title="rev-deep", spec="Review.")

        # Once a later counting review passes, implement requires --reason again.
        rev2 = commands.dispatch(self.repo, None, profile="review-fast", title="rev2", spec="Review.")
        self.finish(rev2["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, rev2["assignment"])
        self.refused("profile_reason_required", self.start, role=None, profile="build-deep", paths_=["src/"])


