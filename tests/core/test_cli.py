import contextlib
import io
import json
import os
import re
from unittest.mock import patch

from pod import cli, commands, log
from tests.core.support import CoreCase
from tests.support import ROOT


class CliTests(CoreCase):
    def run_pod(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        here = os.getcwd()
        os.chdir(self.repo)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(list(argv))
        finally:
            os.chdir(here)
        return code, out.getvalue(), err.getvalue()

    def test_the_whole_path_from_the_command_line(self):
        code, out, _ = self.run_pod("open", "--text", "Make the widget", "--objective", "widget", "--criterion", "it works")
        self.assertEqual(code, 0)
        self.assertIn("- c1 open: it works", out)
        code, out, _ = self.run_pod("dispatch", "--role", "implement", "--title", "write", "--spec", "Do it.", "--paths", "src, docs")
        self.assertEqual((code, "assignment: a1" in out), (0, True))
        commit = self.commit({"src/a.py": "a\n"})
        self.finish("task_1", {"outcome": "succeeded", "commit": commit})
        self.assertEqual(self.run_pod("accept", "a1", "--integrated", commit)[0], 0)
        self.assertEqual(self.run_pod("record", "--met", "c1", "--facts", "5", "--note", "ready to deliver")[0], 0)
        self.pull_request()
        code, out, _ = self.run_pod("deliver", "--check", "--json")
        self.assertEqual((code, json.loads(out)["pass"], json.loads(out)["authorized"]), (0, True, False))
        code, _, err = self.run_pod("deliver")
        self.assertEqual(code, 2)
        self.assertIn("refused (authorization_required)", err)
        self.assertIn("fix: ask the person", err)
        self.assertEqual(self.run_pod("record", "--authorize", "--words", "go ahead")[0], 0)
        code, out, _ = self.run_pod("deliver")
        self.assertEqual((code, "state: closed" in out), (0, True))
        code, out, _ = self.run_pod("status")
        self.assertIn("state: closed", out)

    def test_only_status_json_carries_the_typed_records_and_both_list_keys(self):
        self.opened()
        code, out, _ = self.run_pod("status", "--local", "--json")
        data = json.loads(out)
        self.assertEqual((code, data["assignment_records"], data["events"], data["coordinator_refusals"], data["waits"]),
                         (0, [], [], [], []))
        commands.dispatch(self.repo, None, role="implement", title="typed gate", spec="Do.", paths_=["a/"])
        code, out, _ = self.run_pod("status", "--local")
        self.assertIn("a1 implement", out)
        self.assertNotIn("assignment_records", out)                 # a logged assignment would render if ungated
        self.assertEqual(len(json.loads(self.run_pod("status", "--local", "--json")[1])["assignment_records"]), 1)

    def test_a_refusal_says_what_to_change_and_json_carries_the_same(self):
        code, out, _ = self.run_pod("status", "--json")
        refused = json.loads(out)["refused"]
        self.assertEqual((code, refused["code"]), (2, "objective_unclear"))
        self.assertIn("pod open", refused["fix"])
        self.opened()
        code, _, err = self.run_pod("deliver")
        self.assertEqual(code, 2)
        self.assertIn("needs: criterion c1 met or dropped", err)

    def test_a_failing_check_only_verdict_exits_nonzero_without_being_a_refusal(self):
        self.opened()
        code, out, _ = self.run_pod("deliver", "--check", "--json")
        self.assertEqual((code, json.loads(out)["pass"]), (1, False))

    def test_the_list_read_for_other_tools(self):
        objective = self.opened()
        accepted = commands.dispatch(self.repo, objective, role="investigate", title="check", spec="Check.")
        self.finish(accepted["task"], {"outcome": "succeeded"})
        commands.accept(self.repo, objective, accepted["assignment"])
        started = commands.dispatch(self.repo, objective, role="investigate", title="look", spec="Look.")
        # A recorded merge with an open criterion keeps the objective in the batch.
        with log.writer(log.path("acme--widgets", objective)) as writer:
            merge = {"kind": "effect", "effect": "merge", "id": "m1"}
            writer.append({**merge, "phase": "intent", "head": self.git(self.repo, "rev-parse", "HEAD")},
                          {**merge, "phase": "outcome", "merged": True, "observed": "merged"})
        code, out, _ = self.run_pod("status", "--objective", objective, "--json")
        self.assertEqual(code, 0)
        status = json.loads(out)
        self.assertEqual([row["assignment"] for row in status["assignment_records"]],
                         [accepted["assignment"], started["assignment"]])
        self.assertEqual([event["kind"] for event in status["events"]], ["merged"])

        row = {"objective": objective, "repository": "acme/widgets", "worktree": str(self.repo),
               "branch": "work", "run": "run_1", "pr": None, "target": "main", "opened": self.entries(objective)[0]["at"],
               "unaccepted": [{"assignment": started["assignment"], "task": started["task"], "dispatch": started["dispatch"],
                               "browser_scope": "none"}]}
        plain = {"schema": "pod-objectives/v1", "objectives": [row]}
        typed = {**plain, "objectives": [{**row, "assignment_records": status["assignment_records"], "events": status["events"]}],
                 "coordinator_refusals": []}
        with patch("subprocess.run", side_effect=AssertionError("the list read only uses local log files")):
            for flags in ((), ("--local",)):
                with self.subTest(flags=flags):
                    code, out, err = self.run_pod("status", "--all", *flags, "--json")
                    self.assertEqual((code, json.loads(out), err), (0, typed, ""))
            self.assertEqual(self.run_pod("status", "--all"), (0, cli.render(plain) + "\n", ""))

    def test_the_list_read_omits_closed_objectives_and_keeps_problem_rows_bare(self):
        self.opened()
        commands.open_(self.repo, text="Find out why", objective="closed", delivery=False)
        commands.record(self.repo, "closed", met=["c1"], why="found")
        log.path("acme--widgets", "broken").write_text("malformed JSON\n")

        code, out, _ = self.run_pod("status", "--all", "--json")
        self.assertEqual(code, 0)
        rows = json.loads(out)["objectives"]
        self.assertEqual([row["objective"] for row in rows], ["broken", "widget"])
        broken, widget = rows
        self.assertEqual(broken, {"objective": "broken", "repository": "acme--widgets", "problem": "log_damaged"})
        self.assertEqual((widget["assignment_records"], widget["events"]), ([], []))

    def test_config_shows_the_preferences_and_changes_nothing(self):
        from pod import paths
        before = paths.route_file().read_bytes()
        code, out, _ = self.run_pod("config", "--json")
        shown = json.loads(out)
        self.assertEqual((code, shown["status"], shown["enabled"], shown["merge_authorization"]),
                         (0, "ok", ["claude/opus/high", "codex/sol/high"], "person"))
        self.assertEqual(paths.route_file().read_bytes(), before)

    def test_config_json_shows_configured_and_absent_review_agents(self):
        from pod import paths
        original = paths.route_file().read_text()
        for suffix, expected in (("", []), ("review_agents: [codex]\n", ["codex"])):
            with self.subTest(expected=expected):
                self.write_routes(original + suffix)
                code, out, _ = self.run_pod("config", "--json")
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["review_agents"], expected)

    def test_the_coordinator_facing_surface_is_the_eight_commands(self):
        choices = cli.parser()._subparsers._group_actions[0].choices
        self.assertEqual(sorted(choices), sorted(["open", "dispatch", "accept", "record", "status", "deliver", "resume", "drop",
                                                  "config", "models", "doctor", "update"]))
        self.assertEqual(self.run_pod("status", "--local")[0], 2)

    def test_output_is_compact_text(self):
        text = cli.render({"objective": "x", "empty": [], "none": None, "criteria": ["c1 open: a"], "gate": {"needs": ["one"]}})
        self.assertEqual(text, "objective: x\ncriteria:\n  - c1 open: a\ngate:\n  needs:\n    - one")

    def test_cli_flags_for_seat_tab_role_and_drop_words(self):
        code, out, _ = self.run_pod("open", "--text", "Seat", "--objective", "seat-bad", "--seat", "--json")
        self.assertEqual((code, json.loads(out)["refused"]["code"]), (2, "seat_requires_no_delivery"))
        code, out, _ = self.run_pod("open", "--text", "Seat", "--objective", "seat-cli", "--no-delivery", "--seat",
                                    "--criterion", "stay open")
        self.assertEqual(code, 0)
        code, out, _ = self.run_pod("status", "--objective", "seat-cli", "--local")
        self.assertEqual(code, 0)
        self.assertIn("seat: True", out)
        code, out, _ = self.run_pod("status", "--objective", "seat-cli", "--local", "--json")
        self.assertEqual(code, 0)
        self.assertNotIn("seat", json.loads(out))
        code, out, _ = self.run_pod("dispatch", "--objective", "seat-cli", "--role", "investigate",
                                    "--title", "challenge", "--spec", "Check.", "--tab-role", "Challenger")
        self.assertEqual(code, 0)
        self.assertEqual(self.orca()["titles"]["term_ctx_1"], "Challenger │ opus/high │ challenge")
        code, out, _ = self.run_pod("drop", "--objective", "seat-cli", "--why", "retire", "--json")
        self.assertEqual((code, json.loads(out)["refused"]["code"]), (2, "seat_words_required"))
        code, out, _ = self.run_pod("drop", "--objective", "seat-cli", "--why", "retire", "--words", "j3w1: retire")
        self.assertEqual(code, 0)
        self.assertIn("state: dropped", out)

    def test_cli_seat_record_attaches_words_only_to_closing_transition(self):
        code, _, _ = self.run_pod("open", "--text", "Two-criterion seat", "--objective", "seat-close-cli",
                                  "--no-delivery", "--seat", "--criterion", "first", "--criterion", "second")
        self.assertEqual(code, 0)
        code, _, _ = self.run_pod("record", "--objective", "seat-close-cli",
                                  "--met", "c1", "--drop-criterion", "c2", "--drop-criterion", "c1",
                                  "--why", "done", "--words", "authorized")
        self.assertEqual(code, 0)
        written = self.entries("seat-close-cli")[-3:]
        self.assertEqual([(row["id"], row["state"]) for row in written],
                         [("c1", "met"), ("c2", "dropped"), ("c1", "dropped")])
        self.assertNotIn("words", written[0])
        self.assertEqual(written[1]["words"], "authorized")
        self.assertNotIn("words", written[2])

    def test_single_occurrence_list_options_with_duplicates_match_main(self):
        for argv, attr, raw in (
            (["dispatch", "--paths", "a,a,b"], "paths", "a,a,b"),
            (["dispatch", "--context", "x,x,y"], "context", "x,x,y"),
            (["record", "--facts", "1,1,2"], "facts", "1,1,2"),
            (["record", "--paths", "a,a,b"], "paths", "a,a,b"),
        ):
            with self.subTest(argv=argv):
                parsed = cli.parser().parse_args(argv)
                self.assertEqual(getattr(parsed, attr), cli._list(raw))

    def test_repeated_dispatch_list_options_concatenate_in_order(self):
        parsed_single = cli.parser().parse_args(["dispatch", "--paths", "A,A,B", "--context", "X,Y,X"])
        parsed_repeat = cli.parser().parse_args(["dispatch", "--paths", "A,A", "--paths", "B",
                                                 "--context", "X", "--context", "Y,X"])
        self.assertEqual(parsed_repeat.paths, parsed_single.paths)
        self.assertEqual(parsed_repeat.paths, ["A", "A", "B"])
        self.assertEqual(parsed_repeat.context, ["X", "Y", "X"])

        omitted = cli.parser().parse_args(["dispatch"])
        self.assertIsNone(omitted.paths)
        self.assertIsNone(omitted.context)
        empty = cli.parser().parse_args(["dispatch", "--paths", "", "--context", ",,"])
        self.assertEqual((empty.paths, empty.context), ([], []))

        self.opened()
        self.commit({"c.py": "c\n", "a.py": "a\n", "b.py": "b\n", "d.py": "d\n"})
        code, _, err = self.run_pod("dispatch", "--role", "implement", "--title", "impl", "--spec", "Do it.",
                                    "--paths", "b.py,a.py", "--paths", "a.py", "--paths", "c.py")
        self.assertEqual((code, err), (0, ""))
        impl_row = next(row for row in self.entries("widget") if row.get("kind") == "assignment" and row.get("id") == "a1")
        self.assertEqual(impl_row["paths"], ["b.py", "a.py", "a.py", "c.py"])

        code, _, err = self.run_pod("dispatch", "--role", "review", "--title", "rev", "--spec", "Review it.",
                                    "--route", "codex/sol/high", "--reason", "review",
                                    "--paths", "c.py", "--paths", "a.py,c.py", "--paths", "b.py",
                                    "--context", "docs/two.md", "--context", "docs/one.md,docs/two.md")
        self.assertEqual((code, err), (0, ""))
        rev_row = next(row for row in self.entries("widget") if row.get("kind") == "assignment" and row.get("id") == "a2")
        self.assertEqual(rev_row["paths"], ["a.py", "b.py", "c.py"])
        self.assertEqual(rev_row["context"], ["docs/two.md", "docs/one.md", "docs/two.md"])

    def test_files_are_separated_by_commas_spaces_or_both(self):
        for command, option in (("dispatch", "--paths"), ("dispatch", "--context"), ("record", "--paths")):
            for given in (
                [option, "c.py,a.py,b.py"],
                [option, "c.py", "a.py", "b.py"],
                [option, "c.py,", "a.py", ",", "b.py"],
                [option, "c.py,a.py", "b.py"],
                [option, "c.py", "a.py", option, "b.py"],
                [option, "c.py", option, "a.py,b.py"],
            ):
                with self.subTest(command=command, given=given):
                    parsed = cli.parser().parse_args([command, "--objective", "widget", *given, "--commit", "HEAD"])
                    self.assertEqual(getattr(parsed, option[2:]), ["c.py", "a.py", "b.py"])
                    self.assertEqual((parsed.objective, parsed.commit), ("widget", "HEAD"))

        self.opened()
        self.commit({"c.py": "c\n", "a.py": "a\n", "b.py": "b\n"})
        code, _, err = self.run_pod("dispatch", "-o", "widget", "--role", "review", "--title", "rev", "--spec", "Review it.",
                                    "--route", "codex/sol/high", "--reason", "review",
                                    "--context", "docs/two.md", "docs/one.md,docs/three.md", "--paths", "c.py", "a.py,", "b.py")
        self.assertEqual((code, err), (0, ""))
        row = next(row for row in self.entries("widget") if row.get("kind") == "assignment")
        self.assertEqual(row["paths"], ["a.py", "b.py", "c.py"])
        self.assertEqual(row["context"], ["docs/two.md", "docs/one.md", "docs/three.md"])

    def test_repeated_record_list_options_concatenate_and_preserve_exclusivity(self):
        omitted = cli.parser().parse_args(["record"])
        self.assertIsNone(omitted.facts)
        self.assertIsNone(omitted.paths)
        empty = cli.parser().parse_args(["record", "--facts", "", "--paths", ",,"])
        self.assertEqual((empty.facts, empty.paths), ([], []))

        self.opened()
        commit = self.commit({"c.py": "c\n", "a.py": "a\n", "b.py": "b\n"})
        code, out, _ = self.run_pod("record", "--check", "true", "--json")
        self.assertEqual(code, 0)
        f1 = json.loads(out)["entries"][0]
        code, out, _ = self.run_pod("record", "--check", "true", "--json")
        self.assertEqual(code, 0)
        f2 = json.loads(out)["entries"][0]

        code, _, err = self.run_pod("record", "--met", "c1", "--facts", str(f2), "--facts", f"{f1},{f2}")
        self.assertEqual((code, err), (0, ""))
        met_row = next(row for row in reversed(self.entries("widget")) if row.get("kind") == "criterion" and row.get("state") == "met")
        self.assertEqual(met_row["facts"], [f2, f1, f2])

        code, _, err = self.run_pod("record", "--carried", "pr#1", "--commit", commit,
                                    "--paths", "c.py", "--paths", "a.py,c.py", "--paths", "b.py", "--verdict", "pass")
        self.assertEqual((code, err), (0, ""))
        carried_row = next(row for row in reversed(self.entries("widget")) if row.get("fact") == "review")
        self.assertEqual(carried_row["paths"], ["c.py", "a.py", "c.py", "b.py"])

        # Open a second objective to verify single-occurrence and record exclusivity refusals (including empty list options).
        commands.open_(self.repo, text="Exclusivity check", objective="excl", criteria=["it works"])
        for argv, expected_code in (
            (("record", "--objective", "excl", "--wait", "owner:oq-1", "--facts", "", "--json"), "wait_exclusive"),
            (("record", "--objective", "excl", "--wait", "owner:oq-1", "--paths", "", "--json"), "wait_exclusive"),
            (("record", "--objective", "excl", "--coordinator-refused", "--run", "run_1", "--terminal", "term_1",
              "--why", "refused", "--facts", "", "--json"), "coordinator_refused_exclusive"),
            (("record", "--objective", "excl", "--coordinator-refused", "--run", "run_1", "--terminal", "term_1",
              "--why", "refused", "--paths", "", "--json"), "coordinator_refused_exclusive"),
            (("record", "--objective", "excl", "--auto-round", "--why", "narrow", "--facts", "1", "--json"), "auto_round_exclusive"),
            (("record", "--objective", "excl", "--auto-round", "--why", "narrow", "--paths", "a.py", "--json"), "auto_round_exclusive"),
        ):
            with self.subTest(argv=argv):
                code, out, _ = self.run_pod(*argv)
                self.assertEqual((code, json.loads(out)["refused"]["code"]), (2, expected_code))


class GuideTests(CoreCase):
    def test_the_guide_says_where_open_findings_are_shown(self):
        guide = (ROOT / "skills/pod/SKILL.md").read_text(encoding="utf-8")
        row = next(line for line in guide.splitlines() if line.startswith("| `pod status` |"))
        self.assertIn("open findings", row)

    def test_every_command_and_flag_the_guide_names_exists(self):
        """The guide leaves the rare cases to `--help`, so what it does name has to be there."""
        guide = (ROOT / "skills/pod/SKILL.md").read_text(encoding="utf-8")
        subs = next(item for item in cli.parser()._actions if item.choices and "open" in item.choices).choices
        named = [(name, flag) for span in re.findall(r"`pod ([^`]+)`", guide) if (name := span.split()[0]) in subs
                 for flag in re.findall(r"--[a-z-]+", span)]
        self.assertGreater(len(named), 10)
        for name, flag in named:
            with self.subTest(command=name, flag=flag):
                self.assertIn(flag, subs[name].format_help())
        for name, moved in (("record", "--coordinator-refused --run"), ("record", "one-more-round"),
                            ("drop", "whose workspace Orca no longer lists"), ("accept", "read its pane"),
                            ("dispatch", "Anthropic routes come last"), ("open", "line of work")):
            with self.subTest(command=name, moved=moved):
                self.assertIn(moved, " ".join(subs[name].format_help().split()))


class ArchitectureTests(CoreCase):
    GONE = ("obligations", "ledger", "governor", "governor_effects", "governance", "handoff", "succession", "window",
            "evidence_closure", "retirement", "abandoned", "readiness", "admission", "admission_view", "process_exit",
            "listing", "placement", "cleanup_observations", "cleanup_archives", "cleanup_stashes", "history", "history_tree", "internal", "contracts", "records", "assurance",
            "lineage", "local_append", "display", "worker_tabs", "wake", "standing", "relay", "policy", "tool_permissions",
            "pod_ticks", "pod_mapping", "issue_revision", "tui", "tui_state", "tui_render", "observations", "sources", "export")

    def test_the_replaced_modules_and_the_inventory_are_gone(self):
        for name in self.GONE:
            self.assertFalse((ROOT / "skills" / "pod" / f"{name}.py").exists(), name)
        for name in ("docs/spec", "docs/pod-spec.md", "docs/pod-coverage.json", "docs/validation.md", "tools/suite_lanes.py",
                     "tools/isolate.py", "tests/suite_lanes.json"):
            self.assertFalse((ROOT / name).exists(), name)

    def test_the_core_never_reads_records_written_by_0_21(self):
        import re
        users = [module.name for module in (ROOT / "skills" / "pod").glob("*.py")
                 if re.search(r"from \. import .*\bexport\b|from \.export\b|import pod\.export", module.read_text())]
        self.assertEqual(users, [])

    def test_the_writer_is_never_a_terminal_handle(self):
        self.opened()
        commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        text = json.dumps(self.entries("widget"))
        self.assertNotIn("term_", text)
        self.assertNotIn("handle", text)

    def test_pod_stores_identifiers_and_never_copies_of_provider_state(self):
        self.issue(5, "Make it", "- [ ] works\n")
        commands.open_(self.repo, source="5", objective="five")
        started = commands.dispatch(self.repo, "five", role="investigate", title="look", spec="A long task text. " * 50)
        self.finish(started["task"], {"outcome": "succeeded", "summary": "s"}, text="A long report. " * 500)
        commands.accept(self.repo, "five", "a1")
        size = len(json.dumps(self.entries("five")))
        self.assertLess(size, 2500, "task text, issue body and report text stay with their owners")
