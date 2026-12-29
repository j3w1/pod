import contextlib
import io
import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from os import terminal_size
from unittest.mock import patch

from pod import paths, routefile
from pod.models import cli, leaderboard
from tests.models.support import FIXTURES, ModelCase, ROUTES, current_page, live_page, page, without
from tests.support import ROOT


class CliCase(ModelCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class PoolHoldTests(CliCase):
    def test_owned_pause_and_drain_keep_reason_and_ttl_and_show_the_owner(self):
        from pod import cli as pod_cli

        self.write_routes(ROUTES)
        for flag, pool, owner, reason in (("--pause", "codex", "quota.monitor_1", "out of quota"),
                                          ("--drain", "claude-max", "maintenance", "draining for update")):
            self.assertEqual(self.run_cli(flag, pool, "--owner", owner, "--reason", reason, "--ttl", "30m")[0], 0)
        status = json.loads(self.run_cli("status", "--json")[1])["status"]["preferences"]
        status_text = self.run_cli("status")[1]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(pod_cli.main(["config", "--json"]), 0)
        config = json.loads(out.getvalue())
        routing = json.loads(self.run_cli("--json")[1])["routing"]["pauses"]
        for key, agents, pool, owner, reason in (
            ("paused_meta", "paused_agents", "codex", "quota.monitor_1", "out of quota"),
            ("soft_drained_meta", "soft_drained_agents", "claude-max", "maintenance", "draining for update"),
        ):
            hold = status[key][pool]
            self.assertEqual((hold["owner"], hold["reason"], hold["ttl"]), (owner, reason, 1800))
            self.assertIsNotNone(hold["until"])
            self.assertIn(f"{pool} (owner {owner}, {reason}", status_text)
            self.assertEqual(config[key][pool], hold)
            self.assertEqual(routing[agents], [{**hold, "active": True}])

    def test_until_stores_the_exact_end_and_writing_it_back_changes_nothing(self):
        target = self.write_routes(ROUTES)
        for flag, pool, key, agents in (("--pause", "codex", "paused_meta", "paused_agents"),
                                        ("--drain", "claude-max", "soft_drained_meta", "soft_drained_agents")):
            with self.subTest(flag=flag):
                hold_flags = (flag, pool, "--owner", "alice", "--reason", "quota")
                # An earlier relative hold must not leave its ttl behind.
                self.assertEqual(self.run_cli(*hold_flags, "--ttl", "30m")[0], 0)
                relative = json.loads(self.run_cli("status", "--json")[1])["status"]["preferences"][key][pool]
                code, out, err = self.run_cli(*hold_flags, "--until", "2999-12-27T10:45:20+08:00")
                self.assertEqual((code, err), (0, ""), out)
                stored = target.read_bytes()
                status = json.loads(self.run_cli("status", "--json")[1])["status"]["preferences"]
                self.assertEqual(status[agents], [pool])
                self.assertEqual(status[key][pool], {"agent": pool, "reason": "quota", "owner": "alice",
                                                     "until": "2999-12-27T02:45:20Z", "ttl": None})
                self.assertEqual(status[key][pool].keys(), relative.keys())
                self.assertEqual(self.run_cli(*hold_flags, "--until", status[key][pool]["until"])[0], 0)
                self.assertEqual(target.read_bytes(), stored)

    def test_a_refused_until_leaves_the_file_unchanged(self):
        future = "2999-12-27T02:45:20Z"
        target = self.write_routes(ROUTES + "paused_agents:\n  codex: quota  # keep\n")
        before = target.read_bytes()
        with patch.object(cli, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc)
            for flag in ("--pause", "--drain"):
                for argv in (("--until", future, "--ttl", "30m"),
                             ("--until", "2026-01-01T00:00:00Z"),
                             ("--until", "2026-01-01T07:59:59+08:00"),
                             ("--until", "2999-12-27T02:45:20"),
                             ("--until", "2999-12-27T02:45:20.500Z"),
                             ("--until", "2999-02-30T00:00:00Z"),
                             ("--until", "tomorrow"),
                             ("--until", "")):
                    with self.subTest(flag=flag, argv=argv):
                        code, out, _ = self.run_cli("--json", flag, "codex", *argv)
                        self.assertEqual(code, 2, out)
                        error = json.loads(out)["error"]
                        self.assertEqual(error["code"], "agent_invalid")
                        self.assertTrue(error["fix"])
                        self.assertEqual(target.read_bytes(), before)
        for argv, refusal in ((("--until", future), "agent_invalid"),
                              (("--unpause", "codex", "--until", future), "agent_invalid"),
                              (("--hold-role", "review", "--owner", "alice", "--until", future), "role_hold_invalid")):
            with self.subTest(argv=argv):
                code, out, _ = self.run_cli("--json", *argv)
                self.assertEqual((code, json.loads(out)["error"]["code"]), (2, refusal))
                self.assertEqual(target.read_bytes(), before)

    def test_ttl_still_stores_its_seconds_and_the_end_they_give(self):
        self.write_routes(ROUTES)
        with patch.object(cli, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2999, 1, 1, tzinfo=timezone.utc)
            for flag, pool, key in (("--pause", "codex", "paused_meta"), ("--drain", "claude", "soft_drained_meta")):
                self.assertEqual(self.run_cli(flag, pool, "--ttl", "30m")[0], 0)
                status = json.loads(self.run_cli("status", "--json")[1])["status"]["preferences"]
                self.assertEqual(status[key][pool], {"agent": pool, "reason": None,
                                                     "until": "2999-01-01T00:30:00Z", "ttl": 1800})

    def test_help_and_docs_name_until(self):
        self.assertIn("--until ISO", cli._parser().format_help())
        self.assertIn("`--until ISO`", (ROOT / "docs/architecture.md").read_text().split("- **Pool holds.**")[1])

    def test_one_wrong_owner_refuses_the_whole_edit(self):
        target = self.write_routes(ROUTES + "paused_agents: [claude]\nsoft_drained_agents:\n  codex: owner=alice\n")
        before = target.read_bytes()
        for flags in ((), ("--owner", "bob")):
            with self.subTest(flags=flags):
                code, out, _ = self.run_cli("--json", "--unpause", "claude", "--unpause", "codex",
                                            "--pause", "antigravity", *flags)
                self.assertEqual(code, 2, out)
                self.assertEqual(json.loads(out)["error"]["code"], "pool_hold_owned")
                self.assertEqual(target.read_bytes(), before)
        self.assertEqual(self.run_cli("--unpause", "codex", "--owner", "alice")[0], 0)
        prefs = routefile.load()
        self.assertEqual((prefs.paused_agents, prefs.soft_drained_agents), (["claude"], []))
        self.assertEqual(self.run_cli("--unpause", "claude")[0], 0)
        self.assertEqual(routefile.load().paused_agents, [])

    def test_reapplying_or_switching_hold_kind_requires_the_same_owner(self):
        target = self.write_routes(ROUTES + "soft_drained_agents: [codex]\n")
        self.assertEqual(self.run_cli("--drain", "codex", "--owner", "alice")[0], 0)
        self.assertEqual(routefile.load().soft_drained_meta["codex"].owner, "alice")
        before = target.read_bytes()
        for flag in ("--pause", "--drain"):
            for flags in ((), ("--owner", "bob")):
                with self.subTest(flag=flag, flags=flags):
                    code, out, _ = self.run_cli("--json", flag, "codex", *flags)
                    self.assertEqual(code, 2, out)
                    self.assertEqual(json.loads(out)["error"]["code"], "pool_hold_owned")
                    self.assertEqual(target.read_bytes(), before)
        self.assertEqual(self.run_cli("--drain", "codex", "--owner", "alice", "--reason", "quota", "--ttl", "2h")[0], 0)
        hold = routefile.load().soft_drained_meta["codex"]
        self.assertEqual((hold.owner, hold.reason, hold.ttl), ("alice", "quota", 7200))
        self.assertEqual(self.run_cli("--pause", "codex", "--owner", "alice")[0], 0)
        prefs = routefile.load()
        self.assertEqual((prefs.paused_meta["codex"].owner, prefs.soft_drained_agents), ("alice", []))

    def test_pool_edits_read_the_live_hold_map_under_the_lock(self):
        from pod.models import edit

        target = self.write_routes(ROUTES)
        locked = edit._locked
        concurrent = ROUTES + "paused_agents:\n  codex: owner=alice\n"

        @contextlib.contextmanager
        def after_concurrent_edit(path):
            target.write_text(concurrent)
            with locked(path):
                yield

        with patch.object(edit, "_locked", after_concurrent_edit):
            code, out, _ = self.run_cli("--json", "--unpause", "codex")
            self.assertEqual(code, 2, out)
            self.assertEqual(json.loads(out)["error"]["code"], "pool_hold_owned")
            self.assertEqual(target.read_text(), concurrent)
            self.assertEqual(self.run_cli("--pause", "antigravity")[0], 0)
        self.assertEqual(routefile.load().paused_agents, ["codex", "antigravity"])
        self.assertEqual(routefile.load().paused_meta["codex"].owner, "alice")

    def test_expired_owned_hold_can_be_replaced_by_a_different_owner(self):
        self.write_routes(ROUTES + "paused_agents:\n  codex: owner=alice ttl=1 until=2026-01-01T00:00:01Z\n")
        with patch.object(routefile, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc)
            self.assertEqual(self.run_cli("--drain", "codex", "--owner", "bob")[0], 0)
        prefs = routefile.load()
        self.assertEqual((prefs.paused_agents, prefs.soft_drained_meta["codex"].owner), ([], "bob"))

    def test_pool_hold_edits_preserve_comments_and_other_entries(self):
        target = self.write_routes(ROUTES + "paused_agents: [codex]  # pool holds\n"
                                   'soft_drained_agents:  # soft drains\n'
                                   '  # Leave the other hold in place.\n'
                                   '  claude-max: "weekly quota # note"  # Keep this entry verbatim.\n'
                                   '  agy-gemini: "owner=alice old reason # note"  # Owned hold.\n')
        self.assertEqual(self.run_cli("--pause", "codex", "--owner", "alice")[0], 0)
        self.assertEqual(self.run_cli("--drain", "agy-gemini", "--owner", "alice", "--reason", "quota")[0], 0)
        self.assertIn("  agy-gemini: owner=alice quota  # Owned hold.\n", target.read_text())
        self.assertEqual(self.run_cli("--unpause", "agy-gemini", "--owner", "alice")[0], 0)
        self.assertEqual(target.read_text(), ROUTES + "paused_agents:  # pool holds\n  codex: owner=alice\n"
                         'soft_drained_agents:  # soft drains\n'
                         '  # Leave the other hold in place.\n'
                         '  claude-max: "weekly quota # note"  # Keep this entry verbatim.\n'
                         '  # Owned hold.\n')

    def test_a_staged_write_that_drops_the_owner_is_refused(self):
        from pod.models import edit

        target = self.write_routes(ROUTES)
        before = target.read_bytes()
        original = edit._rewrite_holds

        def dropping(lines, key, holds, ending):
            return original(lines, key, {agent: replace(hold, owner=None) for agent, hold in holds.items()}, ending)

        with patch.object(edit, "_rewrite_holds", dropping):
            for flag in ("--pause", "--drain"):
                code, out, _ = self.run_cli("--json", flag, "codex", "--owner", "alice", "--reason", "quota")
                self.assertEqual(code, 2, out)
                self.assertEqual(json.loads(out)["error"]["code"], "preferences_edit_unsafe")
                self.assertEqual(target.read_bytes(), before)

    def test_invalid_pool_owner_and_a_reason_masquerading_as_owner_are_refused(self):
        target = self.write_routes(ROUTES + "paused_agents: [codex]\n")
        before = target.read_bytes()
        for flag in ("--pause", "--drain", "--unpause"):
            for owner in ("", "1name", "A Name", "x" * 65):
                with self.subTest(flag=flag, owner=owner):
                    code, out, _ = self.run_cli("--json", flag, "codex", "--owner", owner)
                    self.assertEqual(code, 2, out)
                    self.assertEqual(json.loads(out)["error"]["code"], "pool_hold_invalid")
                    self.assertEqual(target.read_bytes(), before)
        self.assertEqual(self.run_cli("--pause", "codex", "--reason", "owner=alice")[0], 2)
        self.assertEqual(target.read_bytes(), before)


class CliTests(CliCase):
    def test_current_refresh_and_json_expose_new_routes_without_preferences(self):
        with patch.object(leaderboard, "fetch", return_value=current_page()) as fetch:
            code, out, err = self.run_cli("refresh")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Refreshed: 197 public rows", out)
        fetch.assert_called_once_with()
        code, out, err = self.run_cli("--json")
        self.assertEqual((code, err), (0, ""))
        rows = json.loads(out)["rows"]
        sol = [row for row in rows if row["route"] and row["route"].startswith("codex/gpt-6.2-sol/")]
        self.assertEqual(len(sol), 6)
        self.assertTrue(all(row["state"] == "routable" for row in sol))
        measured = next(row for row in sol if row["route"].endswith("/max"))
        self.assertTrue(measured["observed_publicly"])
        astra = [row for row in rows if row["route"] and row["route"].startswith("codex/gpt-6.3-astra/")]
        self.assertEqual({row["route"] for row in astra},
                         {f"codex/gpt-6.3-astra/{e}" for e in ("low", "medium", "high", "xhigh", "max")})
        self.assertTrue(all(row["state"] == "routable" and row["provider"] == "OpenAI" and row["pool"] == "codex"
                            for row in astra))
        self.assertFalse(any(row["route"] and row["route"].startswith("codex/gpt-6.2-astra/") for row in rows))
        self.assertFalse(routefile.load().path.exists())

    def test_refresh_reports_success_and_failure_and_fetches_once(self):
        calls = []
        with patch.object(leaderboard, "fetch", lambda: calls.append(1) or live_page()):
            code, out, _err = self.run_cli("refresh")
        self.assertEqual((code, len(calls)), (0, 1))
        self.assertIn("Refreshed: 284 public rows", out)
        self.assertIn("No route was enabled", out)
        with patch.object(leaderboard, "fetch", lambda: page(*without("Cost per Task USD"))):
            code, out, err = self.run_cli("refresh")
        self.assertEqual(code, 1)
        self.assertIn("lacks required columns", err)
        self.assertIn("earlier snapshot was kept", err)
        with patch.object(leaderboard, "fetch", lambda: "<html></html>"):
            code, out, _err = self.run_cli("refresh", "--json")
        self.assertEqual((code, json.loads(out)["refresh"]["ok"]), (1, False))

    def test_the_plain_table_is_used_without_a_terminal(self):
        self.write_routes(ROUTES)
        self.refresh_from(live_page())
        code, out, _err = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("Model and effort", out)
        self.assertIn("enabled", out)
        self.assertIn("Gemini 4 Carbon (high)", out)
        self.assertNotIn("Qwen", out)
        self.assertNotIn("Qwen", self.run_cli("--all")[1])

    def test_narrow_plain_table_rounds_full_precision_indexes_and_keeps_the_estimate_marker(self):
        source = (FIXTURES / "leaderboard-profiles.html").read_text(encoding="utf-8")
        self.assertTrue(self.refresh_from(source.replace(">62<", ">62*<"))["ok"])
        with patch.object(cli.shutil, "get_terminal_size", return_value=terminal_size((54, 24))):
            code, out, err = self.run_cli("--plain")
        self.assertEqual((code, err), (0, ""))
        for name, index in (("GPT-6.2 Astra (max)", "62.14e"), ("GPT-6.2 Astra (xhigh)", "61.56")):
            with self.subTest(profile=name):
                line = next(line for line in out.splitlines() if name in line)
                self.assertEqual(line.split()[-2], index)
        rows = json.loads(self.run_cli("--json")[1])["rows"]
        max_profile = next(row for row in rows if row["name"] == "GPT-6.2 Astra (max)")
        self.assertEqual(max_profile["metrics"]["intelligence_index"], 62.1387990593969)
        self.assertTrue(max_profile["index_estimated"])

    def test_visible_catalog_shows_three_providers_only_and_preserves_routes(self):
        target = self.write_routes(ROUTES.replace("preferred: null",
            "  claude/claude-fable-5-2/high: enabled\npreferred: claude/claude-fable-5-2/high"))
        before = target.read_bytes()
        self.refresh_from(current_page())
        for args in ((), ("--plain",), ("--plain", "--all")):
            shown = self.run_cli(*args)[1]
            for name in ("GPT-6.2 Astra", "GPT-6.2 Sol", "Claude Opus", "Claude Sonnet", "Claude Haiku",
                         "Claude Fable", "Gemini 4 Neon", "Gemini 4 Carbon"):
                self.assertIn(name, shown)
            self.assertIn("Astra for Law 6.2", shown)  # public observation outside the registry
            for non_three in ("Qwen", "DeepSeek", "Llama"):
                self.assertNotIn(non_three, shown)
        raw = json.loads(self.run_cli("--json", "--all")[1])["rows"]
        fable = next(row for row in raw if row["route"] == "claude/claude-fable-5-2/high")
        self.assertTrue(fable["routable"] and fable["preferred"])
        self.assertEqual(fable["state"], "enabled")
        self.assertEqual(target.read_bytes(), before)

    def test_an_agent_name_alone_does_not_identify_the_provider(self):
        self.codex_catalog({"deepseek-r1": ["high"]})
        target = self.write_routes(ROUTES.replace("preferred: null", "  codex/qwen3/high: enabled\npreferred: null"))
        before = target.read_bytes()
        for args in (("--plain",), ("--plain", "--all")):
            shown = self.run_cli(*args)[1].casefold()
            self.assertNotIn("deepseek", shown)
            self.assertNotIn("qwen3", shown)
        raw = json.loads(self.run_cli("--json", "--all")[1])["rows"]
        self.assertTrue(any(row["name"] == "DEEPSEEK-R1" for row in raw))
        self.assertTrue(any(row["route"] == "codex/qwen3/high" and row["preference"] == "enabled" for row in raw))
        self.assertEqual(target.read_bytes(), before)

    def test_json_rows_keep_unavailable_as_null(self):
        self.refresh_from(live_page())
        code, out, _err = self.run_cli("--json")
        document = json.loads(out)
        self.assertEqual((code, document["schema"]), (0, "pod-models/v1"))
        ultra = next(row for row in document["rows"] if row["route"] == "codex/gpt-6.1-sol/ultra")
        self.assertEqual((ultra["state"], ultra["metrics"]["cost_per_task_usd"], ultra["observed_publicly"]),
                         ("routable", None, False))
        terra = next(row for row in document["rows"] if row["name"] == "GPT-6.1 Terra (non-reasoning)")
        self.assertEqual((terra["route"], terra["state"]), (None, "no route"))
        self.assertIn("non-reasoning", terra["reason"])

    def test_status_is_offline_and_reports_each_source(self):
        self.write_routes(ROUTES)
        with patch.object(leaderboard, "fetch", lambda *a, **k: self.fail("status must not fetch")):
            code, out, _err = self.run_cli("status", "--json")
        before_doc = json.loads(out)
        status = before_doc["status"]
        self.assertEqual(code, 0)
        self.assertIsNone(status["snapshot"])
        self.assertEqual(status["preferences"]["enabled"], 2)
        self.assertEqual(status["adapters"], {"antigravity": "no catalog", "codex": "no catalog", "claude": "no catalog"})
        self.assertEqual(status["registry"]["routes"], 73)
        self.refresh_from(page(HEADERS_WITH_UNKNOWN, ROWS_WITH_UNKNOWN))
        code, out, _err = self.run_cli("status")
        self.assertIn("Columns not known to Pod, not shown: Median Tokens/s", out)

        snap_code, snap_out, snap_err = self.run_cli("status", "--json")
        self.write_routes("not: [valid\n")
        bad_code, bad_out, bad_err = self.run_cli("status", "--json")
        pref_keys = {
            "path", "status", "problem", "enabled", "preferred", "pinned",
            "paused_agents", "paused_meta", "soft_drained_agents", "soft_drained_meta",
            "role_holds", "max_active_workers", "max_active_workers_by_role",
            "review_agents", "default_profiles", "profiles",
        }
        snap_keys = {"fetched_at", "age", "methodology", "rows", "source",
                     "unknown_columns", "absent_metrics", "diagnostics"}
        for label, rc, stderr, doc, pref_status, has_snap in (
            ("no snapshot", 0, "", before_doc, "ok", False),
            ("with snapshot", snap_code, snap_err, json.loads(snap_out), "ok", True),
            ("unreadable preferences", bad_code, bad_err, json.loads(bad_out), "invalid", True),
        ):
            with self.subTest(case=label):
                self.assertEqual((rc, stderr), (0, ""))
                self.assertEqual(set(doc), {"schema", "status"})
                self.assertEqual(doc["schema"], "pod-models/v1")
                st = doc["status"]
                self.assertEqual(set(st), {"snapshot", "last_attempt", "registry", "adapters", "preferences", "rows_by_state", "cache"})
                self.assertEqual(set(st["registry"]), {"models", "routes"})
                self.assertEqual(set(st["preferences"]), pref_keys)
                self.assertEqual(st["preferences"]["status"], pref_status)
                if has_snap:
                    self.assertEqual(set(st["snapshot"]), snap_keys)
                else:
                    self.assertIsNone(st["snapshot"])
                if pref_status == "invalid":
                    self.assertTrue(st["preferences"]["problem"])

    def test_enable_antigravity_gemini_helium_medium(self):
        self.write_routes(ROUTES)
        code, out, err = self.run_cli("--enable", "antigravity/gemini-helium/medium")
        self.assertEqual((code, err), (0, ""), out)
        loaded = routefile.load()
        self.assertEqual(loaded.routes["antigravity/gemini-helium/medium"], "enabled")
        self.assertEqual(routefile.route_family("antigravity/gemini-helium/medium"), "Google")
        self.assertEqual(routefile.route_pool("antigravity/gemini-helium/medium"), "agy-gemini")
        resolved = routefile.resolve_dispatch(
            loaded, role="investigate", route="antigravity/gemini-helium/medium",
            reason="verify helium route",
        )
        self.assertEqual(resolved.route, "antigravity/gemini-helium/medium")

    def test_removed_rows_are_not_listed_or_enabled_but_a_file_that_names_them_still_loads(self):
        removed = ("antigravity/gemini-4-hydrogen/high", "claude/claude-opus-5-5/high", "claude/claude-sonnet-5-5/high")
        self.write_routes("schema: pod/v2\nroutes:\n" + "".join(f"  {route}: enabled\n" for route in removed)
                          + "preferred: null\npinned: null\nprofiles:\n"
                          "  scout-deep: investigate antigravity/gemini-4-hydrogen/high claude/claude-opus-5-5/high\n")
        loaded = routefile.load()
        self.assertEqual((loaded.status, loaded.enabled()), ("ok", list(removed)))
        self.assertEqual(loaded.profiles["scout-deep"].routes, removed[:2])
        code, out, err = self.run_cli("--json")
        self.assertEqual((code, err), (0, ""), out)
        rows = {row["route"]: row for row in json.loads(out)["rows"] if row.get("route")}
        for route in ("claude/claude-opus-5-6/max", "claude/claude-sonnet-5-6/low", "antigravity/gemini-helium/xhigh",
                      "antigravity/claude-opus-5-5/high", "antigravity/claude-sonnet-5-5/high"):
            self.assertTrue(rows[route]["routable"], route)
        for route in removed:
            self.assertFalse(rows[route]["routable"], route)      # shown only because this file names it
        for route in removed:
            code, _out, err = self.run_cli("--disable", route)
            self.assertEqual(code, 0, err)
        self.assertEqual(routefile.load().enabled(), [])
        code, _out, err = self.run_cli("--enable", removed[0])
        self.assertNotEqual(code, 0)
        self.assertIn("not in the shipped registry", err)

    def test_explicit_flags_are_the_only_way_the_command_writes(self):
        target = self.write_routes(ROUTES)
        code, out, _err = self.run_cli("--enable", "claude/claude-fable-5-2/high",
                                       "--disable", "codex/gpt-6.1-sol/high",
                                       "--preferred", "claude/claude-fable-5-2/high")
        self.assertEqual(code, 0, out)
        loaded = routefile.load()
        self.assertEqual((loaded.routes["claude/claude-fable-5-2/high"], loaded.routes["codex/gpt-6.1-sol/high"],
                          loaded.preferred), ("enabled", "disabled", "claude/claude-fable-5-2/high"))
        before = target.read_bytes()
        code, _out, err = self.run_cli("--enable", "codex/gpt-9/low")
        self.assertEqual(code, 2)
        self.assertIn("To proceed:", err)
        code, out, _err = self.run_cli("--pin", "codex/gpt-6.1-sol/high", "--json")
        self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "route_not_enabled"))
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(self.run_cli("--preferred", "none")[0], 0)
        self.assertIsNone(routefile.load().preferred)

    def test_cli_twins_edit_profiles_paused_agents_and_review_agents(self):
        self.write_routes(ROUTES)
        code, out, err = self.run_cli(
            "--pause", "antigravity",
            "--profile", "scout-fast=investigate antigravity/gemini-4-neon/low codex/gpt-6.1-terra/low",
            "--review-agents", "codex,claude,antigravity",
        )
        self.assertEqual((code, err), (0, ""), out)
        loaded = routefile.load()
        self.assertEqual(loaded.paused_agents, ["antigravity"])
        self.assertEqual(loaded.review_agents, ["codex", "claude", "antigravity"])
        self.assertIn("scout-fast", loaded.profiles)
        code, out, err = self.run_cli("--unpause", "antigravity", "--delete-profile", "scout-fast")
        self.assertEqual((code, err), (0, ""), out)
        loaded = routefile.load()
        self.assertEqual(loaded.paused_agents, [])
        self.assertEqual(loaded.profiles, {})
        self.assertEqual(self.run_cli("--pause", "codex", "--unpause", "codex")[0], 2)
        self.assertEqual(self.run_cli("--profile", "missing_equals")[0], 2)

    def test_cli_twins_drain_and_pause_support_reason_ttl_and_unpause_clears_both(self):
        self.write_routes(ROUTES)
        code, out, err = self.run_cli("--drain", "claude", "--reason", "weekly_10pct", "--ttl", "2h")
        self.assertEqual((code, err), (0, ""), out)
        loaded = routefile.load()
        self.assertEqual(loaded.soft_drained_agents, ["claude"])
        self.assertEqual(loaded.soft_drained_meta["claude"].reason, "weekly_10pct")
        self.assertEqual(loaded.soft_drained_meta["claude"].ttl, 7200)
        self.assertIsNotNone(loaded.soft_drained_meta["claude"].until)
        code, out, err = self.run_cli("--pause", "antigravity", "--reason", "rate_limit", "--ttl", "30m")
        self.assertEqual((code, err), (0, ""), out)
        loaded = routefile.load()
        self.assertEqual(loaded.paused_agents, ["antigravity"])
        self.assertEqual(loaded.paused_meta["antigravity"].ttl, 1800)
        status = json.loads(self.run_cli("status", "--json")[1])["status"]["preferences"]
        self.assertEqual(status["soft_drained_agents"], ["claude"])
        self.assertEqual(status["paused_agents"], ["antigravity"])
        # --unpause clears both paused_agents and soft_drained_agents
        self.assertEqual(self.run_cli("--unpause", "claude", "--unpause", "antigravity")[0], 0)
        loaded = routefile.load()
        self.assertEqual((loaded.paused_agents, loaded.soft_drained_agents), ([], []))
        # Invalid combinations are refused
        self.assertEqual(self.run_cli("--pause", "claude", "--drain", "claude")[0], 2)
        self.assertEqual(self.run_cli("--reason", "orphan")[0], 2)
        self.assertEqual(self.run_cli("--drain", "claude", "--ttl", "bad")[0], 2)

    def test_cli_twins_pause_and_unpause_by_quota_pool(self):
        self.write_routes(ROUTES)
        code, out, err = self.run_cli("--pause", "agy-gemini", "--reason", "manual_1pct")
        self.assertEqual((code, err), (0, ""), out)
        loaded = routefile.load()
        self.assertEqual(loaded.paused_agents, ["agy-gemini"])
        self.assertEqual(loaded.paused_meta["agy-gemini"].reason, "manual_1pct")
        code, out, err = self.run_cli("--unpause", "agy-gemini")
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(routefile.load().paused_agents, [])

    def test_refresh_isolates_antigravity_adapter_errors_from_aa_snapshot(self):
        from pod.models import adapters
        with patch.object(leaderboard, "fetch", return_value=current_page()), \
                patch.object(adapters, "refresh_antigravity",
                             return_value={"ok": False, "installed": True, "failure": "agy failed"}):
            code, out, err = self.run_cli("refresh", "--json")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertTrue(payload["refresh"]["ok"])
        self.assertFalse(payload["adapters"]["antigravity"]["ok"])
        self.assertFalse(routefile.load().path.exists())

    def test_models_json_exposes_stable_routing_block_and_default_profile_cli_flag(self):
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/low: enabled\n"
            "  antigravity/gemini-4-neon/medium: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "  codex/gpt-6.1-terra/high: enabled\n"
            "  codex/gpt-6.2-sol/medium: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "paused_agents:\n"
            "  agy-gemini: quota_low\n"
            "soft_drained_agents:\n"
            "  agy-claude: keep_bonus_pool\n"
            "profiles:\n"
            "  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.2-sol/medium\n"
            "  build-deep: implement antigravity/gemini-4-neon/high codex/gpt-6.2-sol/medium\n"
            "  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high\n"
            "  scout: investigate+mcp antigravity/gemini-4-neon/low codex/gpt-6.2-sol/medium\n"
        )
        self.write_routes(cfg)
        code, out, err = self.run_cli("--default-profile", "implement=build-deep", "--json")
        self.assertEqual((code, err), (0, ""), out)
        document = json.loads(out)
        routing = document["routing"]
        self.assertEqual(routing["schema"], "pod-routing/v1")
        self.assertEqual(routing["status"], "ok")
        self.assertEqual(routing["default_profiles"],
                         {"implement": "build-deep", "review": "review-fast", "investigate": "scout"})
        self.assertEqual(routing["review_agents"], ["codex", "antigravity"])
        self.assertEqual(routing["profiles"]["scout"], {
            "role": "investigate",
            "mcp": True,
            "routes": ["antigravity/gemini-4-neon/low", "codex/gpt-6.2-sol/medium"],
            "refusal_routes": [],
            "spec": "investigate+mcp antigravity/gemini-4-neon/low codex/gpt-6.2-sol/medium",
        })
        self.assertEqual(routing["pauses"]["paused_agents"],
                         [{"agent": "agy-gemini", "reason": "quota_low", "until": None, "ttl": None, "active": True}])
        self.assertEqual(routing["pauses"]["soft_drained_agents"],
                         [{"agent": "agy-claude", "reason": "keep_bonus_pool", "until": None, "ttl": None, "active": True}])
        self.assertEqual(document["default_profiles"], routing["default_profiles"])
        self.assertEqual(document["review_agents"], ["codex", "antigravity"])
        self.assertEqual(self.run_cli("--default-profile", "missing_equals")[0], 2)
        # Profiles named 'none'/'null' can be set via --default-profile and cleared unambiguously via --clear-default.
        code, out, err = self.run_cli(
            "--profile", "null=implement codex/gpt-6.2-sol/medium",
            "--default-profile", "implement=null",
        )
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(routefile.load().default_profiles["implement"], "null")
        code, out, err = self.run_cli("--clear-default", "implement")
        self.assertEqual((code, err), (0, ""), out)
        self.assertNotIn("implement", routefile.load().default_profiles)
        self.assertEqual(self.run_cli("--default-profile", "implement=build-deep", "--clear-default", "implement")[0], 2)

    def test_profile_on_refusal_round_trips_through_models_and_config_json(self):
        from pod import cli as pod_cli

        self.write_routes(ROUTES)
        spec = ("review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
                "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high")
        code, out, err = self.run_cli("--profile", f"review-deep={spec}", "--json")
        self.assertEqual((code, err), (0, ""), out)
        document = json.loads(out)
        self.assertEqual(document["profiles"]["review-deep"], spec)
        self.assertEqual(document["routing"]["profiles"]["review-deep"], {
            "role": "review",
            "mcp": False,
            "routes": ["codex/gpt-6.2-sol/high", "antigravity/gemini-4-neon/high"],
            "refusal_routes": ["claude/claude-opus-5-5/high", "antigravity/gemini-4-neon/high"],
            "spec": spec,
        })
        cfg_out = io.StringIO()
        with contextlib.redirect_stdout(cfg_out):
            self.assertEqual(pod_cli.main(["config", "--json"]), 0)
        cfg_doc = json.loads(cfg_out.getvalue())
        self.assertEqual(cfg_doc["profiles"]["review-deep"], spec)
        self.assertIsInstance(cfg_doc["profiles"]["review-deep"], str)
        # pod models status --json preserves pod-models/v1 preferences contract.
        status_doc = json.loads(self.run_cli("status", "--json")[1])
        self.assertEqual(status_doc["schema"], "pod-models/v1")
        prefs = status_doc["status"]["preferences"]
        self.assertEqual(set(prefs["paused_agents"]), set(prefs["paused_meta"]))
        self.assertEqual(set(prefs["soft_drained_agents"]), set(prefs["soft_drained_meta"]))

    def test_overlay_set_rejects_on_refusal_with_base_profile_only_message(self):
        self.write_routes(ROUTES)
        code, out, err = self.run_cli(
            "overlay", "set", "bad-refusal",
            "--profile", "review-deep=codex/gpt-6.2-sol/high on-refusal claude/claude-opus-5-5/high",
            "--words", "try on-refusal in overlay",
            "--json",
        )
        self.assertEqual(code, 2, out + err)
        doc = json.loads(out)
        self.assertEqual(doc["error"]["code"], "profile_invalid")
        self.assertIn("on-refusal", doc["error"]["message"])
        self.assertIn("base profile only", doc["error"]["message"])
        self.assertIn("pod models --profile", doc["error"]["fix"])
        self.assertIn("review base profile", doc["error"]["fix"])
        for pname, spec in (
            ("build-deep", "implement codex/gpt-6.2-sol/high on-refusal antigravity/gemini-4-neon/high"),
            ("scout-fast", "investigate codex/gpt-6.2-sol/high on-refusal antigravity/gemini-4-neon/high"),
        ):
            with self.subTest(pname=pname):
                code, out, err = self.run_cli("--profile", f"{pname}={spec}", "--json")
                self.assertEqual(code, 2, out + err)
                doc = json.loads(out)
                self.assertEqual(doc["error"]["code"], "profile_invalid")
                self.assertIn("review profiles", doc["error"]["message"])
                self.assertIn("implement and investigate", doc["error"]["fix"])
                self.assertIn("only review profiles accept", doc["error"]["fix"])
        code, out, err = self.run_cli(
            "overlay", "set", "bad-build-refusal",
            "--profile", "build-deep=codex/gpt-6.2-sol/high on-refusal antigravity/gemini-4-neon/high",
            "--words", "try on-refusal on build overlay",
            "--json",
        )
        self.assertEqual(code, 2, out + err)
        doc = json.loads(out)
        self.assertEqual(doc["error"]["code"], "profile_invalid")
        self.assertIn("review profiles only", doc["error"]["message"])
        self.assertIn("review base profile", doc["error"]["fix"])
        self.assertIn("pod models --profile", doc["error"]["fix"])

    def test_default_profile_against_absent_config_creates_file_even_when_matching_seed(self):
        target = routefile.load().path
        self.assertFalse(target.exists())
        code, out, err = self.run_cli("--default-profile", "implement=build-fast")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("Saved ", out)
        self.assertTrue(target.exists())
        loaded = routefile.load(target)
        self.assertEqual(loaded.status, "ok", loaded.problem)
        self.assertEqual(loaded.default_profiles["implement"], "build-fast")


from tests.models.support import HEADERS, ROWS  # noqa: E402

HEADERS_WITH_UNKNOWN = HEADERS[:5] + ["Median Tokens/s"] + HEADERS[5:]
ROWS_WITH_UNKNOWN = [row[:5] + ["123"] + row[5:] for row in ROWS]


class IsolationTests(CliCase):
    def test_coordination_loads_no_workspace_parsing_or_network_code(self):
        code = ("import sys, pod.routefile, pod.paths, pod.yamlsubset, pod.errors\n"
                "bad = sorted(name for name in sys.modules if name.split('.')[0] in "
                "('curses', 'urllib', 'html', 'http', 'socket', 'ssl', 'zlib') or name.startswith('pod.models'))\n"
                "print(bad)")
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                env={"PYTHONPATH": str(ROOT / "skills"), "PATH": "/usr/bin:/bin"})
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "[]"), result.stderr)

    def test_the_plain_paths_never_load_curses(self):
        code = ("import sys\nfrom pod.models import cli\ncli.main(['status'])\ncli.main(['--plain'])\n"
                "print('curses' in sys.modules, file=sys.stderr)")
        import os
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                env={**os.environ, "PYTHONPATH": str(ROOT / "skills")})
        self.assertEqual((result.returncode, result.stderr.strip()), (0, "False"), result.stderr)



class WorkerCapCliTests(CliCase):
    def test_sets_and_clears_caps_preserving_comments_and_reports_both_views(self):
        from pod import cli as pod_cli

        path = self.write_routes(ROUTES + "max_active_workers: 6  # headroom\n"
                                 "max_active_workers_by_role:  # per role\n  review: 3  # review ceiling\n")
        self.assertEqual(self.run_cli("--max-workers", "8", "--max-workers-role", "review=2",
                                      "--max-workers-role", "implement=3")[0], 0)
        expected = {"max_active_workers": 8, "max_active_workers_by_role": {"review": 2, "implement": 3}}
        status = json.loads(self.run_cli("status", "--json")[1])["status"]["preferences"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(pod_cli.main(["config", "--json"]), 0)
        config = json.loads(out.getvalue())
        for view in (status, config):
            self.assertEqual({key: view[key] for key in expected}, expected)
        self.assertIn("Worker caps: host 8, by role implement 3, review 2", self.run_cli("status")[1])
        self.assertIn("max_active_workers: 8  # headroom", path.read_text())
        self.assertIn("review: 2  # review ceiling", path.read_text())
        self.assertEqual(self.run_cli("--max-workers", "none", "--max-workers-role", "review=none")[0], 0)
        prefs = routefile.load()
        self.assertEqual((prefs.status, prefs.max_active_workers, prefs.max_active_workers_by_role),
                         ("ok", None, {"implement": 3}))
        for comment in ("# headroom", "# per role", "# review ceiling"):
            self.assertIn(comment, path.read_text())
        self.assertNotIn("max_active_workers:", path.read_text())

    def test_invalid_edits_and_wrong_staging_leave_preferences_untouched(self):
        from pod.models import edit

        path = self.write_routes(ROUTES)
        before = path.read_bytes()
        for args in (("--max-workers", "0"), ("--max-workers-role", "review=0"),
                     ("--max-workers-role", "build=none"), ("--max-workers-role", "review"),
                     ("status", "--max-workers", "2")):
            with self.subTest(args=args):
                code, out, _ = self.run_cli(*args, "--json")
                self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "worker_cap_invalid"))
                self.assertEqual(path.read_bytes(), before)

        rewrite = edit._rewrite
        with patch.object(edit, "_rewrite", side_effect=lambda *args, **kwargs: rewrite(*args, **kwargs)
                          .replace("review: 2", "review: 3").replace("max_active_workers: 5", "max_active_workers: 6")):
            for args in (("--max-workers", "5"), ("--max-workers-role", "review=2")):
                with self.subTest(args=args):
                    code, out, _ = self.run_cli(*args, "--json")
                    self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "preferences_edit_unsafe"))
                    self.assertEqual(path.read_bytes(), before)


class RoleHoldCliTests(CliCase):
    def test_owned_role_hold_is_set_shown_and_released_only_by_its_owner(self):
        self.write_routes(ROUTES)
        code, out, err = self.run_cli("--hold-role", "implement", "--hold-role", "review", "--owner", "ce-dev-quota",
                                      "--reason", "both quota pools at 0%")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("Held implement (owner ce-dev-quota", out)
        held = routefile.load().role_holds
        self.assertEqual(sorted(held), ["implement", "review"])
        self.assertEqual((held["review"].owner, held["review"].reason), ("ce-dev-quota", "both quota pools at 0%"))
        rows = json.loads(self.run_cli("status", "--json")[1])["status"]["preferences"]["role_holds"]
        self.assertEqual(rows, [{"role": "implement", "owner": "ce-dev-quota", "reason": "both quota pools at 0%"},
                                {"role": "review", "owner": "ce-dev-quota", "reason": "both quota pools at 0%"}])
        before = paths.route_file().read_bytes()
        # Another owner can neither replace nor release it.
        code, out, err = self.run_cli("--json", "--release-role", "implement", "--owner", "someone-else")
        self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "role_hold_owned"))
        code, out, err = self.run_cli("--json", "--hold-role", "review", "--owner", "someone-else")
        self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "role_hold_owned"))
        self.assertEqual(paths.route_file().read_bytes(), before)
        # Re-applying by the same owner is idempotent; its owner releases it.
        self.assertEqual(self.run_cli("--hold-role", "implement", "--owner", "ce-dev-quota",
                                      "--reason", "both quota pools at 0%")[0], 0)
        self.assertEqual(paths.route_file().read_bytes(), before)
        code, out, err = self.run_cli("--release-role", "implement", "--release-role", "review", "--owner", "ce-dev-quota")
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(routefile.load().role_holds, {})
        self.assertEqual(routefile.load().status, "ok")

    def test_investigate_cannot_be_held_and_a_hold_names_its_owner(self):
        self.write_routes(ROUTES)
        for argv in (("--hold-role", "investigate", "--owner", "ce-dev-quota"),
                     ("--hold-role", "implement"),
                     ("--owner", "ce-dev-quota"),
                     ("--hold-role", "implement", "--release-role", "implement", "--owner", "x"),
                     ("--hold-role", "implement", "--owner", "Bad Owner")):
            code, out, err = self.run_cli("--json", *argv)
            self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "role_hold_invalid"), argv)
        self.assertEqual(routefile.load().role_holds, {})


class RoleHoldEditTests(CliCase):
    def test_reason_is_literal_text_and_releasing_one_role_keeps_the_other(self):
        self.write_routes(ROUTES)
        code, out, err = self.run_cli("--json", "--hold-role", "implement", "--owner", "ce-dev-quota",
                                      "--reason", "held owner=someone-else")
        self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "role_hold_invalid"))
        self.assertEqual(routefile.load().role_holds, {})
        self.assertEqual(self.run_cli("--hold-role", "implement", "--hold-role", "review", "--owner", "ce-dev-quota",
                                      "--reason", "quota low (0%), see issue 369")[0], 0)
        held = routefile.load().role_holds
        self.assertEqual((held["implement"].reason, held["review"].reason), ("quota low (0%), see issue 369",) * 2)
        self.assertEqual(self.run_cli("--release-role", "implement", "--owner", "ce-dev-quota")[0], 0)
        held = routefile.load().role_holds
        self.assertEqual((list(held), held["review"].reason), (["review"], "quota low (0%), see issue 369"))

    def test_a_role_hold_is_an_edit_on_its_own_and_has_no_expiry(self):
        self.write_routes(ROUTES)
        before = paths.route_file().read_bytes()
        for argv in (("--ttl", "999999999999d"), ("--ttl", "2h"), ("--unpause", "codex"), ("--pause", "codex"),
                     ("--enable", "codex/gpt-6.1-terra/high"), ("--review-agents", "codex")):
            code, out, err = self.run_cli("--json", "--hold-role", "implement", "--owner", "ce-dev-quota", *argv)
            self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "role_hold_invalid"), argv)
        code, out, err = self.run_cli("--json", "--release-role", "implement", "--owner", "ce-dev-quota",
                                      "--reason", "done")
        self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "role_hold_invalid"))
        self.assertEqual(paths.route_file().read_bytes(), before)
        for bad_reason in ("provider's message was \"quota exhausted\"", 'the "quota exhausted" message'):
            code, out, err = self.run_cli("--json", "--hold-role", "implement", "--owner", "ce-dev-quota",
                                          "--reason", bad_reason)
            self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "role_hold_invalid"), bad_reason)
        self.assertEqual(self.run_cli("--hold-role", "implement", "--owner", "ce-dev-quota",
                                      "--reason", "the quota exhausted message")[0], 0)
        self.assertEqual(routefile.load().role_holds["implement"].reason, "the quota exhausted message")

    def test_unrelated_edits_keep_holds_and_a_write_that_drops_one_is_refused(self):
        from pod.models import edit
        self.write_routes(ROUTES)
        self.assertEqual(self.run_cli("--hold-role", "review", "--owner", "ce-dev-quota", "--reason", "see issue 1")[0], 0)
        for argv in (("--pause", "codex"), ("--drain", "claude"), ("--unpause", "codex", "--unpause", "claude"),
                     ("--review-agents", "codex,claude")):
            self.assertEqual(self.run_cli(*argv)[0], 0, argv)
            self.assertEqual(routefile.load().role_holds["review"].reason, "see issue 1", argv)
        before = paths.route_file().read_bytes()
        original = edit._rewrite_holds

        def dropping(lines, key, holds, ending):
            return original(lines, key, {} if key == "role_holds" else holds, ending)

        with patch.object(edit, "_rewrite_holds", dropping):
            code, out, err = self.run_cli("--json", "--hold-role", "implement", "--owner", "ce-dev-quota")
        self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "preferences_edit_unsafe"))
        self.assertEqual(paths.route_file().read_bytes(), before)


class RoleHoldStrictnessTests(CliCase):
    def test_a_role_hold_with_another_action_or_view_option_does_nothing_and_says_so(self):
        self.write_routes(ROUTES)
        before = paths.route_file().read_bytes()
        from pod.models import snapshot
        with patch.object(snapshot, "refresh", side_effect=AssertionError("refresh ran")):
            for argv in (("status",), ("refresh",), ("--plain",), ("--all",)):
                code, out, err = self.run_cli("--json", *argv, "--hold-role", "implement", "--owner", "alice")
                self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "role_hold_invalid"), argv)
        self.assertEqual(paths.route_file().read_bytes(), before)

    def test_quoted_reserved_words_are_refused(self):
        self.write_routes(ROUTES)
        for reason in ('"until=1h"', "'owner=alice'", '"ttl=7200"', "(until=soon)"):
            code, out, err = self.run_cli("--json", "--hold-role", "implement", "--owner", "alice", "--reason", reason)
            self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "role_hold_invalid"), reason)
        self.assertEqual(routefile.load().role_holds, {})

    def test_releasing_one_hold_keeps_comments_and_the_other_entry(self):
        self.write_routes(ROUTES.rstrip("\n") + "\n"
                          "role_holds:  # set by the quota monitor\n"
                          "  # keep review held until Friday\n"
                          "  implement: owner=alice quota out\n"
                          "  review: owner=bob quota out  # ask bob\n")
        self.assertEqual(routefile.load().status, "ok")
        self.assertEqual(self.run_cli("--release-role", "implement", "--owner", "alice")[0], 0)
        text = paths.route_file().read_text()
        for kept in ("role_holds:  # set by the quota monitor\n", "  # keep review held until Friday\n",
                     "  review: owner=bob quota out  # ask bob\n"):
            self.assertIn(kept, text)
        self.assertNotIn("alice", text)
        self.assertEqual(list(routefile.load().role_holds), ["review"])
        self.assertEqual(self.run_cli("--hold-role", "implement", "--owner", "alice", "--reason", "again")[0], 0)
        self.assertIn("  review: owner=bob quota out  # ask bob\n", paths.route_file().read_text())
        self.assertEqual(sorted(routefile.load().role_holds), ["implement", "review"])


class HoldReasonCharacterSetTests(CliCase):
    DISALLOWED_REASONS = (
        "ref#369",
        "see #369",
        'note:"until=1h"',
        "[quota,ttl=1h]",
        '"owner=alice"',
        "until=2026-01-01T00:00:00Z owner=alice",
        "it's out",
        'say "hi"',
        "café",
        "quota\u00a0low",
        "quota\tlow",
        "quota\nlow",
        "quota\rlow",
        "quota\x07low",
    )

    def test_disallowed_hold_reasons_are_refused_before_writing_for_role_and_pool_holds(self):
        from pod.errors import PodError
        from pod.models import edit

        target = self.write_routes(ROUTES)
        before = target.read_bytes()
        for reason in self.DISALLOWED_REASONS:
            with self.subTest(kind="role", reason=reason):
                code, out, _ = self.run_cli("--json", "--hold-role", "implement", "--owner", "alice",
                                            "--reason", reason)
                err = json.loads(out)["error"]
                self.assertEqual((code, err["code"]), (2, "role_hold_invalid"))
                self.assertIn(routefile.HOLD_REASON_ALLOWED, err["fix"])
                self.assertEqual(target.read_bytes(), before)
            for flags in (("--pause", "codex"), ("--pause", "codex", "--owner", "alice"),
                          ("--drain", "codex"), ("--drain", "codex", "--owner", "alice")):
                with self.subTest(kind=flags, reason=reason):
                    code, out, _ = self.run_cli("--json", *flags, "--reason", reason)
                    err = json.loads(out)["error"]
                    self.assertEqual((code, err["code"]), (2, "agent_invalid"))
                    self.assertIn(routefile.HOLD_REASON_ALLOWED, err["fix"])
                    self.assertEqual(target.read_bytes(), before)
        for raw_spec in ("owner=alice ref#369", 'note:"until=1h"', "until=2026-01-01T00:00:00Z owner=alice",
                         "quota\tlow"):
            with self.subTest(raw_spec=raw_spec), self.assertRaises(PodError) as caught:
                edit.apply(paused_agents={"codex": raw_spec})
            self.assertEqual(caught.exception.code, "agent_invalid")
            self.assertIn(routefile.HOLD_REASON_ALLOWED, caught.exception.fix)
            self.assertEqual(target.read_bytes(), before)

    def test_every_allowed_character_and_yaml_edge_reasons_round_trip_for_role_and_pool_holds(self):
        target = self.write_routes(ROUTES.rstrip("\n") + "\n"
                                   "paused_agents:\n"
                                   "  codex: initial  # keep pool comment\n"
                                   "role_holds:\n"
                                   "  implement: owner=alice initial  # keep role comment\n")
        all_allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZ abcdefghijklmnopqrstuvwxyz 0123456789 .,:;-_/%()"
        reasons = (
            all_allowed,
            "note: quota 50% (a/b; c_d-e, f.g) 09",
            "%50",
            "429",
            "-1",
            "null",
            "true",
            "false",
            "end:",
            "- dash",
        )
        for reason in reasons:
            with self.subTest(reason=reason):
                code, out, err = self.run_cli("--hold-role", "implement", "--owner", "alice", "--reason", reason)
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(routefile.load().role_holds["implement"].reason, reason)
                self.assertIn("# keep role comment", target.read_text())

                code, out, err = self.run_cli("--pause", "codex", "--reason", reason)
                self.assertEqual((code, err), (0, ""), out)
                self.assertEqual(routefile.load().paused_meta["codex"].reason, reason)
                self.assertIn("# keep pool comment", target.read_text())

                code, out, err = self.run_cli("--drain", "claude-max", "--owner", "bob",
                                              "--reason", reason, "--ttl", "30m")
                self.assertEqual((code, err), (0, ""), out)
                hold = routefile.load().soft_drained_meta["claude-max"]
                self.assertEqual((hold.owner, hold.reason, hold.ttl), ("bob", reason, 1800))

    def test_existing_on_disk_holds_with_disallowed_reasons_still_load_and_survive_unrelated_edits(self):
        from pod.models import edit

        target = self.write_routes(
            ROUTES.rstrip("\n") + "\n"
            "paused_agents:\n"
            '  claude-max: "weekly quota #369, it\'s out"\n'
            "soft_drained_agents:\n"
            '  agy-gemini: \'owner=alice note:"until=1h" [quota,ttl=1h] café\'\n'
            "role_holds:\n"
            '  implement: "owner=alice see #369, it\'s out"\n'
            '  review: \'owner=bob note:"until=1h" [quota] café\'\n'
        )
        loaded = routefile.load(target)
        self.assertEqual(loaded.status, "ok", loaded.problem)
        self.assertEqual(loaded.paused_meta["claude-max"].reason, "weekly quota #369, it's out")
        self.assertEqual(loaded.soft_drained_meta["agy-gemini"].owner, "alice")
        self.assertEqual(loaded.soft_drained_meta["agy-gemini"].reason, 'note:"until=1h" [quota,ttl=1h] café')
        self.assertEqual(loaded.role_holds["implement"].reason, "see #369, it's out")
        self.assertEqual(loaded.role_holds["review"].reason, 'note:"until=1h" [quota] café')

        # Unrelated CLI and TUI-style map edits keep untouched existing holds intact.
        self.assertEqual(self.run_cli("--pause", "codex", "--reason", "quota low")[0], 0)
        self.assertEqual(self.run_cli("--review-agents", "codex")[0], 0)
        updated = edit.apply(paused_agents={**routefile.load().paused_meta, "antigravity": routefile.AgentHold("antigravity")})
        self.assertEqual(updated.paused_meta["claude-max"].reason, "weekly quota #369, it's out")
        self.assertEqual(updated.role_holds["implement"].reason, "see #369, it's out")
        self.assertEqual(updated.role_holds["review"].reason, 'note:"until=1h" [quota] café')

        # Existing holds can still be replaced with a valid reason or cleared.
        self.assertEqual(self.run_cli("--hold-role", "implement", "--owner", "alice", "--reason", "ref 369")[0], 0)
        self.assertEqual(routefile.load().role_holds["implement"].reason, "ref 369")
        self.assertEqual(self.run_cli("--unpause", "claude-max")[0], 0)
        self.assertNotIn("claude-max", routefile.load().paused_meta)

    def test_unformattable_existing_pool_reasons_refuse_with_pod_error_instead_of_value_error(self):
        from pod.errors import PodError
        from pod.models import edit

        both_quotes = 'it\'s a "bad" day'
        target = self.write_routes(
            ROUTES.rstrip("\n") + "\n"
            "paused_agents:\n"
            f"  codex: {both_quotes}\n"
            '  agy-gemini: "quota\tlow ttl=60"\n'
        )
        loaded = routefile.load(target)
        self.assertEqual(loaded.status, "ok", loaded.problem)
        self.assertEqual(loaded.paused_meta["codex"].reason, both_quotes)
        before = target.read_bytes()

        for replacement in (
            {"codex": routefile.AgentHold("codex", reason=both_quotes, ttl=60)},
            {"codex": f"{both_quotes} ttl=60"},
        ):
            with self.subTest(replacement=replacement), self.assertRaises(PodError) as caught:
                edit.apply(paused_agents=replacement)
            self.assertEqual(caught.exception.code, "agent_invalid")
            self.assertIn("reason", str(caught.exception).lower())
            self.assertIn("both single and double quotes", str(caught.exception))
            self.assertEqual(target.read_bytes(), before)

        with self.assertRaises(PodError) as caught:
            edit.apply(paused_agents={"agy-gemini": "quota\tlow ttl=120"})
        self.assertEqual(caught.exception.code, "agent_invalid")
        self.assertIn("reason", str(caught.exception).lower())
        self.assertEqual(target.read_bytes(), before)

        with self.assertRaises(PodError) as caught:
            edit._rewrite_holds(
                target.read_text().split("\n"),
                "paused_agents",
                {"codex": routefile.AgentHold("codex", reason=both_quotes, ttl=60)},
                "",
            )
        self.assertEqual(caught.exception.code, "agent_invalid")
        self.assertIn("both single and double quotes", str(caught.exception))

    def test_apply_refuses_metadata_only_rewrite_that_turns_existing_reason_into_metadata(self):
        from pod.errors import PodError
        from pod.models import edit

        for key in ("paused_agents", "soft_drained_agents"):
            with self.subTest(key=key):
                target = self.write_routes(
                    ROUTES.rstrip("\n") + "\n"
                    f"{key}:\n"
                    "  codex: ttl=5 owner=x stuck\n"
                )
                loaded = routefile.load(target)
                self.assertEqual(loaded.status, "ok", loaded.problem)
                meta = loaded.paused_meta if key == "paused_agents" else loaded.soft_drained_meta
                self.assertEqual(meta["codex"], routefile.AgentHold("codex", reason="owner=x stuck", ttl=5))
                before = target.read_bytes()

                for replacement in (
                    {"codex": "ttl=10 owner=x stuck"},
                    {"codex": routefile.AgentHold("codex", reason="owner=x stuck", ttl=10)},
                    {"codex": routefile.AgentHold("codex", reason="owner=x stuck", until="2026-12-31T00:00:00Z")},
                ):
                    with self.subTest(replacement=replacement), self.assertRaises(PodError) as caught:
                        edit.apply(**{key: replacement})
                    self.assertEqual(caught.exception.code, "agent_invalid")
                    self.assertIn("metadata", str(caught.exception).lower())
                    self.assertEqual(target.read_bytes(), before)

                # Leaving the existing hold untouched while adding another hold succeeds unchanged.
                updated = edit.apply(**{key: {"codex": meta["codex"], "claude-max": "quota low"}})
                after_meta = updated.paused_meta if key == "paused_agents" else updated.soft_drained_meta
                self.assertEqual(after_meta["codex"], routefile.AgentHold("codex", reason="owner=x stuck", ttl=5))
                self.assertEqual(after_meta["claude-max"], routefile.AgentHold("claude-max", reason="quota low"))

        for bad_reason in ("ttl=5 stuck", "until=2026-12-31T00:00:00Z stuck"):
            prev = {"codex": routefile.AgentHold("codex", reason=bad_reason, ttl=5)}
            with self.subTest(bad_reason=bad_reason), self.assertRaises(PodError) as caught:
                edit._validate_holds(
                    {"codex": routefile.AgentHold("codex", reason=bad_reason, ttl=10)},
                    "paused_agents",
                    unchanged=prev,
                )
            self.assertEqual(caught.exception.code, "agent_invalid")


class OverlayCliTests(CliCase):
    BASE = (
        "schema: pod/v2\nroutes:\n"
        "  antigravity/gemini-4-neon/medium: enabled\n"
        "  antigravity/claude-sonnet-5-5/high: enabled\n"
        "  codex/gpt-6.2-sol/medium: enabled\n"
        "  codex/gpt-6.2-sol/high: enabled\n"
        "  claude/claude-sonnet-5-5/high: enabled\n"
        "preferred: null\npinned: null\n"
        "profiles:\n"
        "  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.2-sol/medium\n"
        "  ui-light: implement antigravity/claude-sonnet-5-5/high claude/claude-sonnet-5-5/high\n"
    )

    def test_invalid_time_reset_and_when_flags_refuse_clearly(self):
        from datetime import datetime, timezone
        from pod import overlays
        target = self.write_routes(self.BASE)
        before = target.read_bytes()
        fixed_now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        cases = (
            ("past time", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                           "--until", "time:2026-12-11T11:59:59Z", "--words", "past", "--json")),
            ("equal time", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                            "--until", "time:2026-12-11T12:00:00Z", "--words", "now", "--json")),
            ("bad iso", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                         "--until", "time:not-a-date", "--words", "bad", "--json")),
            ("missing tz", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                            "--until", "time:2026-12-12T00:00:00", "--words", "no tz", "--json")),
            ("non-T separator", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                 "--until", "time:2026-12-12Q00:00:00Z", "--words", "Q sep", "--json")),
            ("space separator", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                 "--until", "time:2026-12-12 00:00:00Z", "--words", "space sep", "--json")),
            ("invalid offset minute", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                       "--until", "time:2026-12-12T00:00:00+00:60", "--words", "bad min", "--json")),
            ("invalid offset hour", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                     "--until", "time:2026-12-12T00:00:00+24:00", "--words", "bad hr", "--json")),
            ("fractional seconds", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                    "--until", "time:2026-12-12T00:00:00.900Z", "--words", "frac", "--json")),
            ("empty time", ("overlay", "set", "timed", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                            "--until", "time:", "--words", "empty", "--json")),
            ("bad pool upper", ("overlay", "set", "reset", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                "--until", "reset:Codex", "--words", "bad pool", "--json")),
            ("bad pool empty", ("overlay", "set", "reset", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                "--until", "reset:", "--words", "empty pool", "--json")),
            ("bad pool dot", ("overlay", "set", "reset", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                              "--until", "reset:codex.pool", "--words", "dot pool", "--json")),
            ("when without at", ("overlay", "end", "--when", "reset:codex", "--source", "reading-1", "--json")),
            ("when bad at Q", ("overlay", "end", "--when", "reset:codex", "--at", "2026-12-11Q13:00:00Z", "--source", "reading-1", "--json")),
            ("when bad at offset", ("overlay", "end", "--when", "reset:codex", "--at", "2026-12-11T13:00:00+00:60", "--source", "reading-1", "--json")),
            ("when bad at frac", ("overlay", "end", "--when", "reset:codex", "--at", "2026-12-11T13:00:00.900Z", "--source", "reading-1", "--json")),
            ("when without source", ("overlay", "end", "--when", "reset:codex", "--at", "2026-12-11T13:00:00Z", "--json")),
            ("when whitespace source", ("overlay", "end", "--when", "reset:codex", "--at", "2026-12-11T13:00:00Z", "--source", "   ", "--json")),
            ("when with name", ("overlay", "end", "timed", "--when", "reset:codex", "--at", "2026-12-11T13:00:00Z", "--source", "reading-1", "--json")),
            ("when with empty name", ("overlay", "end", "", "--when", "reset:codex", "--at", "2026-12-11T13:00:00Z", "--source", "reading-1", "--json")),
            ("when with all", ("overlay", "end", "--all", "--when", "reset:codex", "--at", "2026-12-11T13:00:00Z", "--source", "reading-1", "--json")),
            ("when bad pool", ("overlay", "end", "--when", "reset:Codex", "--at", "2026-12-11T13:00:00Z", "--source", "reading-1", "--json")),
            ("when manual", ("overlay", "end", "--when", "manual", "--at", "2026-12-11T13:00:00Z", "--source", "reading-1", "--json")),
            ("when time", ("overlay", "end", "--when", "time:2026-12-12T00:00:00Z", "--at", "2026-12-11T13:00:00Z", "--source", "reading-1", "--json")),
            ("at without when", ("overlay", "end", "timed", "--at", "2026-12-11T13:00:00Z", "--words", "nope", "--json")),
            ("empty name with all", ("overlay", "end", "", "--all", "--words", "nope", "--json")),
            ("empty name alone", ("overlay", "end", "", "--words", "nope", "--json")),
        )
        with patch.object(overlays, "now_utc", return_value=fixed_now):
            for label, argv in cases:
                with self.subTest(label=label, argv=argv):
                    code, out, _ = self.run_cli(*argv)
                    self.assertEqual(code, 2, out)
                    err = json.loads(out)["error"]
                    self.assertEqual(err["code"], "overlay_invalid")
        self.assertEqual(target.read_bytes(), before)

    def test_time_normalizes_to_utc_and_reset_hook_works_without_words(self):
        from datetime import datetime, timezone
        from pod import overlays
        self.write_routes(self.BASE)
        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        with patch.object(overlays, "now_utc", return_value=t0):
            # Non-UTC offset normalizes to UTC Z.
            code, out, err = self.run_cli(
                "overlay", "set", "timed-tz",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "time:2026-12-11T22:30:00+08:00",
                "--words", "until 22:30 China time",
                "--json",
            )
            self.assertEqual((code, err), (0, ""), out)
            self.assertEqual(json.loads(out)["overlay"]["until"], "time:2026-12-11T14:30:00Z")
            self.assertEqual(routefile.load_raw().overlays[0].until, "time:2026-12-11T14:30:00Z")

            # reset:POOL stores label; end --when works without --words and is idempotent.
            code, out, err = self.run_cli(
                "overlay", "set", "codex-reset",
                "--profile", "ui-light=codex/gpt-6.2-sol/high",
                "--until", "reset:codex",
                "--words", "until codex resets",
                "--json",
            )
            self.assertEqual((code, err), (0, ""), out)
            self.assertEqual(json.loads(out)["overlay"]["until"], "reset:codex")

            code, out, err = self.run_cli(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T20:00:01+08:00",
                "--source", "reading-99", "--json",
            )
            self.assertEqual((code, err), (0, ""), out)
            doc = json.loads(out)
            self.assertEqual([item["name"] for item in doc["ended"]], ["codex-reset"])
            self.assertEqual(doc["ended"][0]["ended_source"], "reading-99")
            self.assertEqual(doc["ended"][0]["ended_by"], "host")
            self.assertEqual(doc["ended"][0]["ended_words"], "auto: reset:codex")
            self.assertEqual(doc["ended"][0]["ended_reason"], "pool codex reset at 2026-12-11T12:00:01Z")
            self.assertEqual([item["name"] for item in doc["overlays"]], ["timed-tz"])

            # Second identical call succeeds idempotently with nothing ended (text & JSON).
            code, out, err = self.run_cli(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T12:00:01Z", "--source", "reading-99",
            )
            self.assertEqual((code, err), (0, ""), out)
            self.assertIn("No active overlays matching reset:codex", out)
            code, out, err = self.run_cli(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T12:00:01Z", "--source", "reading-99", "--json",
            )
            self.assertEqual((code, err), (0, ""), out)
            self.assertEqual(json.loads(out)["ended"], [])

    def test_reset_hook_reason_budget_refused_before_any_write(self):
        from datetime import datetime, timezone
        from pod import overlays
        target = self.write_routes(self.BASE)
        t_set = datetime(2026, 12, 11, 11, 0, 0, tzinfo=timezone.utc)
        t_now = datetime(2026, 12, 11, 13, 0, 0, tzinfo=timezone.utc)
        with patch.object(overlays, "now_utc", return_value=t_set):
            self.assertEqual(self.run_cli(
                "overlay", "set", "due-timed",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "time:2026-12-11T12:00:00Z",
                "--words", "expires before hook",
            )[0], 0)
            self.assertEqual(self.run_cli(
                "overlay", "set", "codex-reset",
                "--profile", "ui-light=codex/gpt-6.2-sol/high",
                "--until", "reset:codex",
                "--words", "reset overlay",
            )[0], 0)
        before = target.read_bytes()
        with patch.object(overlays, "now_utc", return_value=t_now):
            for length in (2000, 1969):
                with self.subTest(reason_length=length):
                    code, out, _ = self.run_cli(
                        "overlay", "end", "--when", "reset:codex",
                        "--at", "2026-12-11T13:00:00Z", "--source", "reading-1",
                        "--reason", "r" * length, "--json",
                    )
                    self.assertEqual(code, 2, out)
                    err_doc = json.loads(out)["error"]
                    self.assertEqual(err_doc["code"], "overlay_invalid")
                    self.assertIn("1968", err_doc["message"])
                    self.assertEqual(target.read_bytes(), before)

            # Exact remaining budget (1968 chars + 32-char suffix = 2000 chars) succeeds cleanly.
            code, out, err = self.run_cli(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T13:00:00Z", "--source", "reading-1",
                "--reason", "r" * 1968, "--json",
            )
            self.assertEqual((code, err), (0, ""), out)
            doc = json.loads(out)
            self.assertEqual(len(doc["ended"]), 1)
            self.assertEqual(doc["ended"][0]["ended_reason"], "r" * 1968 + " (reset at 2026-12-11T13:00:00Z)")
            self.assertEqual(len(doc["ended"][0]["ended_reason"]), routefile.MAX_OVERLAY_TEXT)
            self.assertEqual(routefile.load_raw(target).status, "ok")

    def test_words_is_required_and_validated_verbatim_with_length_bound(self):
        target = self.write_routes(self.BASE)
        before = target.read_bytes()
        for argv in (
            ("overlay", "set", "codex-first", "--profile", "build-fast=codex/gpt-6.2-sol/medium", "--json"),
            ("overlay", "set", "codex-first", "--profile", "build-fast=codex/gpt-6.2-sol/medium", "--words", "   ", "--json"),
            ("overlay", "end", "codex-first", "--json"),
            ("overlay", "end", "--all", "--json"),
            ("overlay", "end", "--all", "--words", " ", "--json"),
        ):
            with self.subTest(argv=argv):
                code, out, _ = self.run_cli(*argv)
                self.assertEqual(code, 2, out)
                self.assertEqual(json.loads(out)["error"]["code"], "overlay_words_required")
        # Multi-line words, mixed quotes, and >2000 char words/reason/source are refused cleanly.
        for label, extra in (
            ("newline", ["--words", "line one\nline two"]),
            ("both quotes", ["--words", "use 'codex' and \"sol\""]),
            ("long words", ["--words", "w" * 2001]),
            ("long reason", ["--words", "ok", "--reason", "r" * 2001]),
            ("long source", ["--words", "ok", "--source", "s" * 2001]),
        ):
            with self.subTest(label=label):
                code, out, _ = self.run_cli("overlay", "set", "bad", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                            *extra, "--json")
                self.assertEqual(code, 2, out)
                self.assertEqual(json.loads(out)["error"]["code"], "overlay_invalid")
        self.assertEqual(target.read_bytes(), before)

        # Verbatim words (including repeated spaces and quotes) round-trip unchanged; --by is rejected.
        verbatim = "Codex   first until 'normal standards'"
        code, out, err = self.run_cli("overlay", "set", "codex-first", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                      "--words", verbatim, "--json")
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(json.loads(out)["overlay"]["words"], verbatim)
        self.assertEqual(routefile.load().overlays[0].words, verbatim)
        # Undocumented --by option is removed (argparse exits 2).
        with self.assertRaises(SystemExit) as exited:
            self.run_cli("overlay", "set", "other", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                         "--words", "ok", "--by", "spoofed")
        self.assertEqual(exited.exception.code, 2)

    def test_overlay_spec_refuses_role_mcp_and_browser_options(self):
        target = self.write_routes(self.BASE)
        before = target.read_bytes()
        for spec in (
            "build-fast=implement codex/gpt-6.2-sol/medium",
            "build-fast=implement+mcp codex/gpt-6.2-sol/medium",
            "build-fast=implement+mcp:full codex/gpt-6.2-sol/medium",
            "build-fast=+mcp:readonly codex/gpt-6.2-sol/medium",
            "build-fast=full codex/gpt-6.2-sol/medium",
        ):
            with self.subTest(spec=spec):
                code, out, _ = self.run_cli("overlay", "set", "bad", "--profile", spec, "--words", "test", "--json")
                self.assertEqual(code, 2, out)
                err = json.loads(out)["error"]
                self.assertEqual(err["code"], "profile_invalid")
                self.assertIn("base profile controls", err["message"])
        self.assertEqual(target.read_bytes(), before)

    def test_overlay_end_reports_what_actually_applies_now(self):
        self.write_routes(self.BASE)
        self.assertEqual(self.run_cli(
            "overlay", "set", "older", "--profile", "build-fast=codex/gpt-6.2-sol/medium", "--words", "old"
        )[0], 0)
        self.assertEqual(self.run_cli(
            "overlay", "set", "newer", "--profile", "build-fast=codex/gpt-6.2-sol/high", "--words", "new"
        )[0], 0)
        # Ending `newer` exposes `older`, NOT base.
        code, out, err = self.run_cli("overlay", "end", "newer", "--words", "drop newer")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("Overlay older now applies", out)
        self.assertNotIn("Base routes apply", out)
        # Add another overlay on a different profile, then end `ui-ov`: base applies for ui-light while `older` remains active.
        self.assertEqual(self.run_cli(
            "overlay", "set", "ui-ov", "--profile", "ui-light=codex/gpt-6.2-sol/high", "--words", "ui codex"
        )[0], 0)
        code, out, err = self.run_cli("overlay", "end", "ui-ov", "--words", "ui back")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("Base routes apply for ui-light", out)
        self.assertIn("older", out)
        # Ending the last active overlay reports base routes apply.
        code, out, err = self.run_cli("overlay", "end", "older", "--words", "all base")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("Base routes apply.", out)

    def test_profile_edit_under_overlay_changes_base_only_and_prints_masking_notice(self):
        self.write_routes(self.BASE)
        code, out, err = self.run_cli(
            "overlay", "set", "codex-first",
            "--profile", "build-fast=codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium",
            "--words", "Codex first",
        )
        self.assertEqual((code, err), (0, ""), out)
        # Edit base build-fast (including role change on non-default ui-light) under active overlay.
        code, out, err = self.run_cli(
            "--profile", "build-fast=implement antigravity/gemini-4-neon/medium claude/claude-sonnet-5-5/high"
        )
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("Base profile build-fast updated", out)
        self.assertIn("codex-first", out)
        self.assertIn("masks", out)
        # JSON shows effective profiles still masked, while base_profiles holds the new base.
        doc = json.loads(self.run_cli("--json")[1])
        self.assertEqual(doc["profiles"]["build-fast"],
                         "implement codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium")
        self.assertEqual(doc["base_profiles"]["build-fast"],
                         "implement antigravity/gemini-4-neon/medium claude/claude-sonnet-5-5/high")
        self.assertEqual(doc["routing"]["profiles"]["build-fast"]["routes"],
                         ["codex/gpt-6.2-sol/medium", "antigravity/gemini-4-neon/medium"])
        # a2.13: routing does not duplicate base_profiles/overlays/temporary; status.preferences has no overlays.
        for forbidden in ("base_profiles", "overlays", "temporary"):
            self.assertNotIn(forbidden, doc["routing"])
        status_doc = json.loads(self.run_cli("status", "--json")[1])
        self.assertNotIn("overlays", status_doc["status"]["preferences"])
        # Ending the overlay immediately reveals the updated base profile.
        code, out, err = self.run_cli("overlay", "end", "codex-first", "--words", "normal")
        self.assertEqual((code, err), (0, ""), out)
        doc_after = json.loads(self.run_cli("--json")[1])
        self.assertEqual(doc_after["profiles"]["build-fast"],
                         "implement antigravity/gemini-4-neon/medium claude/claude-sonnet-5-5/high")
        self.assertEqual(doc_after["overlays"], [])

    def test_overlay_list_and_models_json_unify_all_temporary_settings(self):
        self.write_routes(self.BASE)
        self.assertEqual(self.run_cli("--pause", "agy-gemini", "--owner", "quota-mon", "--reason", "quota_low", "--ttl", "30m")[0], 0)
        self.assertEqual(self.run_cli("--drain", "agy-claude", "--owner", "quota-mon", "--reason", "keep_bonus_pool", "--ttl", "1h")[0], 0)
        self.assertEqual(self.run_cli("--hold-role", "review", "--owner", "alice", "--reason", "deploying")[0], 0)
        self.assertEqual(self.run_cli("--max-workers", "3", "--max-workers-role", "implement=2")[0], 0)
        self.assertEqual(self.run_cli(
            "overlay", "set", "codex-first",
            "--profile", "build-fast=codex/gpt-6.2-sol/medium",
            "--words", "Codex first",
            "--reason", "quota switch",
        )[0], 0)

        code, text, err = self.run_cli("overlay", "list")
        self.assertEqual((code, err), (0, ""), text)
        for expected in ("Active overlays:", "codex-first", "quota switch (Codex first)", "Other temporary settings:",
                         "pause agy-gemini", "drain agy-claude", "ttl 1800s", "ttl 3600s",
                         "role hold review", "deploying", "worker cap 3", "worker cap implement=2"):
            self.assertIn(expected, text)

        listed = json.loads(self.run_cli("overlay", "list", "--json")[1])
        models_doc = json.loads(self.run_cli("--json")[1])
        self.assertEqual(listed["overlays"], models_doc["overlays"])
        self.assertEqual(listed["temporary"], models_doc["temporary"])
        self.assertEqual([item["kind"] for item in listed["temporary"]],
                         ["overlay", "pause", "drain", "role_hold", "worker_cap", "worker_cap"])
        # Pause and drain with both until and ttl derive non-null `since`.
        self.assertIsNotNone(listed["temporary"][1]["since"])
        self.assertIsNotNone(listed["temporary"][2]["since"])

        from pod import overlays
        due_cfg = self.BASE + (
            "overlays:\n  - name: expired-ro\n    kind: profile\n    scope: host\n"
            "    until: time:2000-01-01T00:00:00Z\n"
            '    words: "temporary"\n    set_by: alice\n    set_at: 2000-01-01T00:00:00Z\n'
            "    change:\n      build-fast: codex/gpt-6.2-sol/medium\n"
        )
        self.write_routes(due_cfg)
        with patch.object(overlays, "_end_due_locked", side_effect=PermissionError("read-only")):
            rc_noted, out_noted, err_noted = self.run_cli("overlay", "list", "--json")
        self.assertEqual((rc_noted, err_noted), (0, ""))
        noted = json.loads(out_noted)
        temp_keys = {
            "overlay": {"kind", "name", "what", "scope", "why", "who", "since", "until"},
            "pause": {"kind", "what", "scope", "why", "who", "since", "until", "ttl"},
            "drain": {"kind", "what", "scope", "why", "who", "since", "until", "ttl"},
            "role_hold": {"kind", "what", "scope", "why", "who", "since", "until"},
            "worker_cap": {"kind", "what", "scope", "why", "who", "since", "until"},
        }
        for label, doc, expected_keys in (
            ("active without notes", listed, {"schema", "overlays", "temporary"}),
            ("due read-only with notes", noted, {"schema", "overlays", "temporary", "notes"}),
        ):
            with self.subTest(case=label):
                self.assertEqual(set(doc), expected_keys)
                self.assertEqual(doc["schema"], "pod-models/v1")
        self.assertEqual(set(listed["overlays"][0]), {
            "name", "kind", "change", "scope", "until", "reason", "words", "source",
            "set_by", "set_at", "set_run", "set_handle",
        })
        for item in listed["temporary"]:
            with self.subTest(temporary_kind=item["kind"]):
                self.assertEqual(set(item), temp_keys[item["kind"]])
        self.assertTrue(noted["notes"])

    def test_allow_same_family_flag_and_review_family_kind_are_refused(self):
        target = self.write_routes(self.BASE)
        before = target.read_bytes()
        with self.assertRaises(SystemExit) as caught:
            self.run_cli("overlay", "set", "bad", "--allow-same-family", "codex", "--words", "nope")
        self.assertEqual(caught.exception.code, 2)
        code, out, _ = self.run_cli(
            "overlay", "set", "bad", "--kind", "review-family",
            "--profile", "build-fast=codex/gpt-6.2-sol/medium", "--words", "nope", "--json",
        )
        self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "overlay_invalid"))
        self.assertEqual(target.read_bytes(), before)

    def _write_objective_log(self, repo: str, obj_id: str, *, closed: bool = False) -> None:
        from pod import log
        target = log.path(repo, obj_id)
        with log.writer(target, create=True) as writer:
            writer.append(
                {"kind": "objective", "id": obj_id, "source": {"kind": "text", "text": obj_id},
                 "repository": repo, "target": "main", "worktree": "/tmp/wt", "branch": "work",
                 "delivery": "none"},
                {"kind": "criterion", "id": "c1", "text": "done", "state": "met" if closed else "open"},
            )

    def test_objective_scope_defaults_validation_and_host_effective_views(self):
        target = self.write_routes(self.BASE)
        self._write_objective_log("acme--widgets", "issue-42", closed=False)
        self._write_objective_log("acme--widgets", "issue-closed", closed=True)

        # Missing, closed and malformed objectives are refused cleanly without touching config.yaml.
        before = target.read_bytes()
        for expected_code, argv in (
            ("objective_unknown", ("overlay", "set", "missing", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                   "--scope", "objective:issue-999", "--words", "missing", "--json")),
            ("objective_closed", ("overlay", "set", "closed-obj", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                  "--scope", "objective:issue-closed", "--words", "closed", "--json")),
            ("objective_closed", ("overlay", "set", "closed-until", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                  "--until", "closed:objective:issue-closed", "--words", "closed", "--json")),
            ("overlay_invalid", ("overlay", "set", "bad-scope", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                 "--scope", "objective:BAD", "--words", "bad", "--json")),
            ("overlay_invalid", ("overlay", "set", "bad-until", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                 "--until", "closed:issue-42", "--words", "bad", "--json")),
        ):
            with self.subTest(expected_code=expected_code, argv=argv):
                code, out, _ = self.run_cli(*argv)
                self.assertEqual(code, 2, out)
                self.assertEqual(json.loads(out)["error"]["code"], expected_code)
        self.assertEqual(target.read_bytes(), before)

        # Ambiguous open objective id across two repositories is refused clearly.
        self._write_objective_log("other--repo", "issue-dup", closed=False)
        self._write_objective_log("acme--widgets", "issue-dup", closed=False)
        code, out, _ = self.run_cli("overlay", "set", "dup", "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                                    "--scope", "objective:issue-dup", "--words", "dup", "--json")
        self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "objective_unclear"))

        # --scope objective:issue-42 defaults --until to closed:objective:issue-42.
        code, out, err = self.run_cli(
            "overlay", "set", "fix-42",
            "--profile", "build-fast=claude/claude-sonnet-5-5/high",
            "--scope", "objective:issue-42",
            "--words", "42 builders on sonnet",
            "--json",
        )
        self.assertEqual((code, err), (0, ""), out)
        ov_doc = json.loads(out)["overlay"]
        self.assertEqual((ov_doc["scope"], ov_doc["until"]), ("objective:issue-42", "closed:objective:issue-42"))

        # pod models --json keeps profiles/routing.profiles host-effective while showing objective overlays with scope.
        models_doc = json.loads(self.run_cli("--json")[1])
        self.assertEqual(models_doc["profiles"]["build-fast"], models_doc["base_profiles"]["build-fast"])
        self.assertEqual(models_doc["routing"]["profiles"]["build-fast"]["routes"][0], "antigravity/gemini-4-neon/medium")
        self.assertEqual(
            [(ov["name"], ov["scope"], ov["until"]) for ov in models_doc["overlays"]],
            [("fix-42", "objective:issue-42", "closed:objective:issue-42")],
        )
        self.assertEqual(
            [(item["name"], item["scope"], item["until"]) for item in models_doc["temporary"]],
            [("fix-42", "objective:issue-42", "closed:objective:issue-42")],
        )

        # overlay list text shows the objective scope; status counts the active overlay.
        code, list_text, err = self.run_cli("overlay", "list")
        self.assertEqual((code, err), (0, ""), list_text)
        self.assertIn("[scope: objective:issue-42]", list_text)
        self.assertIn("until: closed:objective:issue-42", list_text)
        code, status_text, err = self.run_cli("status")
        self.assertEqual((code, err), (0, ""), status_text)
        self.assertIn("Overlays 1", status_text)

        # Closing issue-42 causes the next `pod models overlay list` to auto-end the overlay with ended_by="pod".
        from pod import log
        with log.writer(log.path("acme--widgets", "issue-42")) as writer:
            writer.append({"kind": "criterion", "id": "c1", "state": "met", "facts": []})
        listed_after = json.loads(self.run_cli("overlay", "list", "--json")[1])
        self.assertEqual(listed_after["overlays"], [])
        self.assertEqual(listed_after["temporary"], [])
        reloaded = routefile.load(target)
        self.assertEqual(reloaded.overlays, [])
        self.assertEqual(
            [(ov.name, ov.ended_by, ov.ended_reason, ov.ended_words) for ov in reloaded.ended_overlays],
            [("fix-42", "pod", "objective issue-42 closed", "auto: closed:objective:issue-42")],
        )


if __name__ == "__main__":
    import unittest
    unittest.main()
