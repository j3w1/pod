import contextlib
import fcntl
import io
import json
import os
from unittest.mock import patch

from pod import cli, commands, gate, log, orca
from pod.errors import PodError
from tests.core.support import CoreCase, ROUTES


class CoordinatorRefusalTests(CoreCase):
    def run_pod(self, *argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        here = os.getcwd()
        os.chdir(cwd or self.repo)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(list(argv))
        finally:
            os.chdir(here)
        return code, out.getvalue(), err.getvalue()

    def open_with_run(self, objective="widget", *, text="Make the widget"):
        run = orca.run_create(text)
        commands.open_(self.repo, text=text, objective=objective, criteria=["it works"], run=run)
        return run

    def test_pod1_non_owner_records_verified_holder_status_and_idempotent_repeat(self):
        run = self.open_with_run()
        before_json = commands.status(self.repo, "widget", remote=False, typed=True)
        self.assertEqual(before_json["coordinator_refusals"], [])
        self.assertNotIn("coordinator_refusals", commands.status(self.repo, "widget", remote=False, typed=False))

        target = log.path("acme--widgets", "widget")
        real_call = orca.call

        def check_lock(*args, **kwargs):
            with target.open() as opened, self.assertRaises(BlockingIOError):
                fcntl.flock(opened, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return real_call(*args, **kwargs)

        os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
        with patch.object(orca, "call", side_effect=check_lock) as native_call:
            recorded = commands.record(
                self.repo, "widget",
                coordinator_refused=True, run=run, terminal="term_one", why="  provider refused\nwith policy error  ",
            )
        native_call.assert_called_once_with("orchestration", "run-show", "--id", run)
        fact_no = recorded["fact"]
        self.assertEqual(recorded["entries"], [fact_no])
        self.assertNotIn("already", recorded)

        entries = self.entries("widget")
        fact = entries[fact_no]
        self.assertEqual(fact["kind"], "fact")
        self.assertEqual(fact["fact"], "coordinator_refused")
        self.assertEqual(fact["run"], run)
        self.assertEqual(fact["terminal"], "term_one")
        self.assertEqual(fact["why"], "provider refused\nwith policy error")
        self.assertTrue(fact["at"].endswith("Z"))

        # Status JSON has top-level coordinator_refusals with all fields and epoch `at`.
        code, out, err = self.run_pod("status", "--objective", "widget", "--local", "--json")
        self.assertEqual((code, err), (0, ""))
        shown = json.loads(out)
        self.assertEqual(len(shown["coordinator_refusals"]), 1)
        row = shown["coordinator_refusals"][0]
        self.assertEqual(set(row), {"objective", "run", "terminal", "fact", "why", "at"})
        self.assertEqual(row["objective"], "widget")
        self.assertEqual(row["run"], run)
        self.assertEqual(row["terminal"], "term_one")
        self.assertEqual(row["fact"], fact_no)
        self.assertEqual(row["why"], "provider refused\nwith policy error")
        self.assertIsInstance(row["at"], int)

        # Plain-text status prints one line per refusal (newlines collapsed).
        code, text_out, err = self.run_pod("status", "--objective", "widget", "--local")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("coordinator_refusals:\n", text_out)
        refusal_lines = [line for line in text_out.splitlines() if "term_one" in line]
        self.assertEqual(len(refusal_lines), 1)
        self.assertIn(f"#{fact_no} widget {run} term_one: provider refused with policy error", refusal_lines[0])

        # Repeat is idempotent: returns existing fact number and appends nothing.
        repeat = commands.record(
            self.repo, "widget",
            coordinator_refused=True, run=run, terminal="term_one", why="repeated reason",
        )
        self.assertEqual(repeat["fact"], fact_no)
        self.assertEqual(repeat["entries"], [fact_no])
        self.assertTrue(repeat["already"])
        self.assertEqual(self.entries("widget"), entries)

        # After coordinator restarts on a new terminal, old repeat is still idempotent and new holder can be recorded.
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        commands.resume(self.repo, "widget")
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
        old_repeat = commands.record(
            self.repo, "widget",
            coordinator_refused=True, run=run, terminal="term_one", why="still idempotent",
        )
        self.assertEqual(old_repeat["fact"], fact_no)
        self.assertTrue(old_repeat["already"])

        long_why = "  " + ("a" * 599) + "   " + ("b" * 50) + "  "
        code, out, err = self.run_pod(
            "record", "--objective", "widget", "--coordinator-refused",
            "--run", run, "--terminal", "term_two", "--why", long_why, "--json",
        )
        self.assertEqual((code, err), (0, ""))
        second = json.loads(out)
        self.assertGreater(second["fact"], fact_no)
        stored_why = self.entries("widget")[second["fact"]]["why"]
        self.assertLessEqual(len(stored_why), 600)
        self.assertEqual(stored_why, stored_why.strip())
        self.assertEqual(stored_why, "a" * 599)

        shown = commands.status(self.repo, "widget", remote=False, typed=True)
        self.assertEqual([item["terminal"] for item in shown["coordinator_refusals"]], ["term_one", "term_two"])

    def test_pod1_folder_workspace_non_owner_records_coordinator_refusal(self):
        folder = (self.tmp / "desk").resolve()
        folder.mkdir()
        workspace_1 = {"id": "folder:desk-1", "repoId": "proj_desk", "path": str(folder),
                       "address": "folder:desk-1", "instanceId": "inst_1"}
        workspace_2 = {"id": "folder:desk-2", "repoId": "proj_desk", "path": str(folder),
                       "address": "folder:desk-2", "instanceId": "inst_2"}
        self.set_orca(
            repos={"proj_desk": "folder"},
            folders=[workspace_1, workspace_2],
            terminals={"term_one": "folder:desk-1", "term_lead": "folder:desk-1", "term_sibling": "folder:desk-2"},
        )
        run = orca.run_create("Desk analysis")
        commands.open_(folder, text="Desk analysis", objective="desk-1", delivery=False, run=run)
        desk_log = log.path("folder-proj_desk", "desk-1")
        before = log.read(desk_log)

        # Sibling folder workspace (same path, different workspace/instance) is refused and leaves log unchanged.
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_sibling"
        self.refused(
            "folder_binding_mismatch", commands.record, folder, "desk-1",
            coordinator_refused=True, run=run, terminal="term_one", why="from sibling folder",
        )
        self.assertEqual(log.read(desk_log), before)

        # Same address and path with a different instance id is also refused and leaves log unchanged.
        self.set_orca(
            repos={"proj_desk": "folder"},
            folders=[{**workspace_1, "instanceId": "inst_recreated"}],
            terminals={"term_one": "folder:desk-1", "term_lead": "folder:desk-1"},
        )
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
        self.refused(
            "folder_binding_mismatch", commands.record, folder, "desk-1",
            coordinator_refused=True, run=run, terminal="term_one", why="from recreated folder",
        )
        self.assertEqual(log.read(desk_log), before)

        # Restore original workspace instance: non-owner in the objective's own folder workspace succeeds.
        self.set_orca(
            repos={"proj_desk": "folder"},
            folders=[workspace_1, workspace_2],
            terminals={"term_one": "folder:desk-1", "term_lead": "folder:desk-1", "term_sibling": "folder:desk-2"},
        )
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
        recorded = commands.record(
            folder, "desk-1",
            coordinator_refused=True, run=run, terminal="term_one", why="provider refused in folder",
        )
        shown = commands.status(folder, "desk-1", remote=False, typed=True)
        self.assertEqual(len(shown["coordinator_refusals"]), 1)
        self.assertEqual(shown["coordinator_refusals"][0]["fact"], recorded["fact"])
        self.assertEqual(shown["coordinator_refusals"][0]["objective"], "desk-1")

    def test_sibling_git_worktree_refused_with_workspace_mismatch(self):
        run = self.open_with_run()
        sibling = (self.tmp / "sibling-wt").resolve()
        self.git(self.repo, "worktree", "add", "-q", "-b", "sibling-branch", str(sibling), "main")
        before = self.entries("widget")

        os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
        err = self.refused(
            "workspace_mismatch", commands.record, sibling, "widget",
            coordinator_refused=True, run=run, terminal="term_one", why="from sibling worktree",
        )
        self.assertIn(str(self.repo), str(err))
        self.assertEqual(self.entries("widget"), before)

        # Recording from a subdirectory of the objective's own worktree still works.
        subdir = self.repo / "nested"
        subdir.mkdir()
        recorded = commands.record(
            subdir, "widget",
            coordinator_refused=True, run=run, terminal="term_one", why="from own worktree subdir",
        )
        self.assertEqual(recorded["terminal"], "term_one")
        after = self.entries("widget")
        self.assertEqual(len(after), len(before) + 1)

        # Even an idempotent replay from the sibling worktree is refused.
        self.refused(
            "workspace_mismatch", commands.record, sibling, "widget",
            coordinator_refused=True, run=run, terminal="term_one", why="replay from sibling",
        )
        self.assertEqual(self.entries("widget"), after)

    def test_closed_and_dropped_objectives_refuse_new_refusal_preserving_implicit_selection(self):
        ticks = iter(f"2026-01-01T00:00:{second:02d}Z" for second in range(1, 50))
        with patch.object(log, "now", side_effect=lambda: next(ticks)):
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_alpha"
            run_a = orca.run_create("Alpha task")
            commands.open_(self.repo, text="Alpha task", objective="alpha", delivery=False, run=run_a)

            os.environ["ORCA_TERMINAL_HANDLE"] = "term_beta"
            run_b = orca.run_create("Beta task")
            commands.open_(self.repo, text="Beta task", objective="beta", delivery=False, run=run_b)

            # Close alpha first, then beta -> implicit default selection is beta.
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_alpha"
            commands.record(self.repo, "alpha", met=["c1"], why="alpha done")
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_beta"
            commands.record(self.repo, "beta", met=["c1"], why="beta done")
            self.assertEqual(commands.locate(self.repo, None)[0].stem, "beta")
            self.assertEqual(commands.status(self.repo, None, remote=False)["objective"], "beta")

            alpha_before = self.entries("alpha")
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
            self.refused(
                "objective_closed", commands.record, self.repo, "alpha",
                coordinator_refused=True, run=run_a, terminal="term_alpha", why="late refusal after close",
            )
            self.assertEqual(self.entries("alpha"), alpha_before)
            self.assertEqual(commands.locate(self.repo, None)[0].stem, "beta")
            self.assertEqual(commands.status(self.repo, None, remote=False)["objective"], "beta")

            # A dropped objective also refuses a new coordinator refusal.
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_gamma"
            run_g = orca.run_create("Gamma task")
            commands.open_(self.repo, text="Gamma task", objective="gamma", criteria=["x"], run=run_g)
            commands.drop(self.repo, "gamma", why="no longer needed")
            gamma_before = self.entries("gamma")
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
            self.refused(
                "objective_closed", commands.record, self.repo, "gamma",
                coordinator_refused=True, run=run_g, terminal="term_gamma", why="late refusal after drop",
            )
            self.assertEqual(self.entries("gamma"), gamma_before)

            # An already-recorded refusal on a now-closed objective still replays idempotently without appending.
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_delta"
            run_d = orca.run_create("Delta task")
            commands.open_(self.repo, text="Delta task", objective="delta", delivery=False, run=run_d)
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
            first = commands.record(
                self.repo, "delta",
                coordinator_refused=True, run=run_d, terminal="term_delta", why="refused while open",
            )
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_delta"
            commands.record(self.repo, "delta", met=["c1"], why="delta done")
            delta_before = self.entries("delta")

            os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
            replay = commands.record(
                self.repo, "delta",
                coordinator_refused=True, run=run_d, terminal="term_delta", why="idempotent replay",
            )
            self.assertTrue(replay["already"])
            self.assertEqual(replay["fact"], first["fact"])
            self.assertEqual(self.entries("delta"), delta_before)

            # A new terminal on the closed objective is still refused.
            self.refused(
                "objective_closed", commands.record, self.repo, "delta",
                coordinator_refused=True, run=run_d, terminal="term_delta_2", why="new terminal after close",
            )
            self.assertEqual(self.entries("delta"), delta_before)

    def test_pod2_wrong_terminal_wrong_run_unreadable_orca_and_other_record_kinds(self):
        # Objective with no Run refuses with coordinator_not_holder naming run and terminal.
        commands.open_(self.repo, text="No run task", objective="norun", criteria=["it works"])
        before_norun = self.entries("norun")
        err = self.refused(
            "coordinator_not_holder", commands.record, self.repo, "norun",
            coordinator_refused=True, run="run_99", terminal="term_x", why="refused",
        )
        self.assertIn("run_99", str(err))
        self.assertIn("term_x", str(err))
        self.assertEqual(self.entries("norun"), before_norun)

        run = self.open_with_run()
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_other"
        other_run = orca.run_create("Other")
        entries = self.entries("widget")
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"

        # Wrong terminal for this Run.
        err = self.refused(
            "coordinator_not_holder", commands.record, self.repo, "widget",
            coordinator_refused=True, run=run, terminal="term_wrong", why="refused",
        )
        self.assertIn(run, str(err))
        self.assertIn("term_wrong", str(err))
        self.assertEqual(self.entries("widget"), entries)

        # Wrong Run (belongs to another objective / not this objective's Run).
        err = self.refused(
            "coordinator_not_holder", commands.record, self.repo, "widget",
            coordinator_refused=True, run=other_run, terminal="term_one", why="refused",
        )
        self.assertIn(other_run, str(err))
        self.assertIn("term_one", str(err))
        self.assertEqual(self.entries("widget"), entries)

        # Unbound Run (coordinator_handle is None) is not held by any terminal.
        runs = self.orca()["runs"]
        runs[run]["coordinator_handle"] = None
        self.set_orca(runs=runs)
        err = self.refused(
            "coordinator_not_holder", commands.record, self.repo, "widget",
            coordinator_refused=True, run=run, terminal="term_one", why="refused",
        )
        self.assertIn(run, str(err))
        self.assertIn("term_one", str(err))
        self.assertEqual(self.entries("widget"), entries)

        # Run missing in Orca (`run_not_found`) refuses with coordinator_not_holder.
        runs_without = {k: v for k, v in runs.items() if k != run}
        self.set_orca(runs=runs_without)
        err = self.refused(
            "coordinator_not_holder", commands.record, self.repo, "widget",
            coordinator_refused=True, run=run, terminal="term_one", why="refused",
        )
        self.assertIn(run, str(err))
        self.assertIn("term_one", str(err))
        self.assertEqual(self.entries("widget"), entries)

        # Restore valid Run, then test unreadable Orca cases -> orca_unknown.
        runs[run]["coordinator_handle"] = "term_one"
        self.set_orca(runs=runs)
        self.set_orca(fail="run-show")
        self.refused(
            "orca_unknown", commands.record, self.repo, "widget",
            coordinator_refused=True, run=run, terminal="term_one", why="refused",
        )
        self.assertEqual(self.entries("widget"), entries)

        for partial in ({}, {"run": None}, {"run": {"id": run, "consumer_generation": 1}},
                        {"run": {"id": run, "coordinator_handle": "term_one"}}):
            with self.subTest(partial=partial):
                self.set_orca(run_show_reply=partial)
                self.refused(
                    "orca_unknown", commands.record, self.repo, "widget",
                    coordinator_refused=True, run=run, terminal="term_one", why="refused",
                )
                self.assertEqual(self.entries("widget"), entries)
        state = self.orca()
        state.pop("run_show_reply", None)
        self.set_orca(**state)

        with patch.object(orca, "run_show", side_effect=PodError("orca_unavailable", "no orca")):
            self.refused(
                "orca_unknown", commands.record, self.repo, "widget",
                coordinator_refused=True, run=run, terminal="term_one", why="refused",
            )
            self.assertEqual(self.entries("widget"), entries)

        # Missing/blank required flags refused.
        for bad in (
            {"run": "", "terminal": "term_one", "why": "x"},
            {"run": run, "terminal": "  ", "why": "x"},
            {"run": run, "terminal": "term_one", "why": "   \n  "},
        ):
            with self.subTest(bad=bad):
                self.refused(
                    "coordinator_refused_incomplete", commands.record, self.repo, "widget",
                    coordinator_refused=True, **bad,
                )
                self.assertEqual(self.entries("widget"), entries)

        # Cannot be combined with other record actions in one call.
        for extra in (
            {"note": "sneaky"},
            {"met": ["c1"]},
            {"authorize": True},
            {"scope": "cut"},
            {"decision": "yes"},
            {"pr": 0},
            {"branch": ""},
            {"words": "approved"},
        ):
            with self.subTest(extra=extra):
                self.refused(
                    "coordinator_refused_exclusive", commands.record, self.repo, "widget",
                    coordinator_refused=True, run=run, terminal="term_one", why="refused", **extra,
                )
                self.assertEqual(self.entries("widget"), entries)

        # Every other record kind still requires the current owner.
        other_record_calls = [
            {"note": "nope"},
            {"met": ["c1"], "why": "nope"},
            {"drop_criterion": ["c1"], "why": "nope"},
            {"add_criterion": ["extra"]},
            {"after_merge": ["c1"]},
            {"check": "true"},
            {"waive": "a1.1", "why": "nope", "words": "go"},
            {"authorize": True, "words": "go"},
            {"withdraw": True},
            {"carried": "pr-1", "commit": "HEAD", "paths": ["README.md"], "verdict": "pass"},
            {"scope": "narrow"},
            {"decision": "keep", "words": "go"},
            {"pr": 5},
            {"branch": "work"},
            {"run": run, "terminal": "term_one", "why": "missing flag"},
        ]
        for kwargs in other_record_calls:
            with self.subTest(record_kwargs=kwargs):
                self.refused("not_current_owner", commands.record, self.repo, "widget", **kwargs)
                self.assertEqual(self.entries("widget"), entries)

        # Even the owner gets refused when passing --run/--terminal without --coordinator-refused.
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"
        self.refused(
            "coordinator_refused_required", commands.record, self.repo, "widget",
            run=run, terminal="term_one", why="missing flag",
        )
        self.assertEqual(self.entries("widget"), entries)

    def test_pod3_status_keys_unchanged_multi_objective_listing_and_no_effect_on_routing_cap_gate(self):
        self.project("schema: pod-project/v1\nreview: required\n")
        self.write_routes(
            ROUTES
            + "merge_authorization: coordinator\n"
            + "review_agents: [codex]\n"
            + "profiles:\n"
            + "  build-fast: implement claude/opus/high codex/sol/high\n"
            + "  review-fast: review codex/sol/high on-refusal claude/opus/high\n"
            + "  scout: investigate claude/opus/high codex/sol/high\n"
        )
        run_a = self.open_with_run("alpha", text="Alpha task")
        started = commands.dispatch(self.repo, "alpha", role="implement", title="write", spec="Write.", paths_=["a.py"])
        commit = self.commit({"a.py": "x = 1\n"})
        self.pull_request()

        # Second objective with its own Run (and a third closed objective whose refusal is omitted from --all).
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_beta"
        run_b = self.open_with_run("beta", text="Beta task")
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_closed"
        run_c = orca.run_create("Closed task")
        commands.open_(self.repo, text="Closed task", objective="gamma", delivery=False, run=run_c)

        before_all = commands.listing(typed=True)
        before_alpha_row = next(row for row in before_all["objectives"] if row["objective"] == "alpha")
        before_row_keys = set(before_alpha_row)
        before_unaccepted_keys = set(before_alpha_row["unaccepted"][0])
        before_assignment_records = before_alpha_row["assignment_records"]
        before_events = before_alpha_row["events"]
        before_rounds = commands.status(self.repo, "alpha", remote=False, typed=True)["review_rounds"]
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"
        before_dry_run = commands.dispatch(
            self.repo, "alpha", role="investigate", title="check", spec="Check.", dry_run=True,
        )

        # Non-owner records coordinator refusals across alpha, beta, and gamma (then gamma closes).
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_lead"
        rec_a = commands.record(
            self.repo, "alpha", coordinator_refused=True, run=run_a, terminal="term_one", why="alpha refusal",
        )
        rec_b = commands.record(
            self.repo, "beta", coordinator_refused=True, run=run_b, terminal="term_beta", why="beta refusal",
        )
        commands.record(
            self.repo, "gamma", coordinator_refused=True, run=run_c, terminal="term_closed", why="gamma refusal",
        )
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_closed"
        commands.record(self.repo, "gamma", met=["c1"], why="done")

        # --all --json includes refusals across open objectives, leaves objective row & unaccepted keys untouched.
        code, out, err = self.run_pod("status", "--all", "--json")
        self.assertEqual((code, err), (0, ""))
        after_all = json.loads(out)
        after_alpha_row = next(row for row in after_all["objectives"] if row["objective"] == "alpha")
        self.assertEqual(set(after_alpha_row), before_row_keys)
        self.assertEqual(set(after_alpha_row["unaccepted"][0]), before_unaccepted_keys)
        self.assertEqual(after_alpha_row["assignment_records"], before_assignment_records)
        self.assertEqual(after_alpha_row["events"], before_events)
        self.assertEqual(
            [(item["objective"], item["run"], item["terminal"], item["fact"], item["why"])
             for item in after_all["coordinator_refusals"]],
            [
                ("alpha", run_a, "term_one", rec_a["fact"], "alpha refusal"),
                ("beta", run_b, "term_beta", rec_b["fact"], "beta refusal"),
            ],
        )
        self.assertTrue(all(isinstance(item["at"], int) for item in after_all["coordinator_refusals"]))

        # Plain-text --all prints one line per refusal across open objectives.
        code, text_all, err = self.run_pod("status", "--all")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"#{rec_a['fact']} alpha {run_a} term_one: alpha refusal", text_all)
        self.assertIn(f"#{rec_b['fact']} beta {run_b} term_beta: beta refusal", text_all)
        self.assertNotIn("gamma refusal", text_all)
        closed_gamma = commands.status(self.repo, "gamma", remote=False, typed=True)
        self.assertEqual([item["why"] for item in closed_gamma["coordinator_refusals"]], ["gamma refusal"])

        # Routing, review_rounds/review_cap and gate are unaffected.
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"
        after_status = commands.status(self.repo, "alpha", remote=False, typed=True)
        self.assertEqual(after_status["review_rounds"], before_rounds)
        after_dry_run = commands.dispatch(
            self.repo, "alpha", role="investigate", title="check", spec="Check.", dry_run=True,
        )
        self.assertEqual(after_dry_run["route"], before_dry_run["route"])

        # Complete alpha (accept implement, review pass, meet criterion) -> gate passes normally.
        # Also proves coordinator_refused does not trigger worker on-refusal routing.
        self.finish(started["task"], {"outcome": "succeeded", "commit": commit})
        commands.accept(self.repo, "alpha", started["assignment"], integrated=commit)
        rev = commands.dispatch(self.repo, "alpha", role="review", title="review", spec="Review.", commit=commit)
        self.assertEqual(rev["route"], "codex/sol/high")
        self.finish(rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, "alpha", rev["assignment"])
        commands.record(self.repo, "alpha", met=["c1"], why="verified")
        verdict = gate.deliver(self.repo, "alpha", check=True)
        self.assertTrue(verdict["pass"])
        self.assertEqual(verdict["needs"], [])
