import errno
import os
from unittest import mock

from pod import cli, commands, gate, log, orca, results
from pod.errors import PodError
from tests.core.support import CoreCase, ROUTES

PROJECT = "11111111-2222-3333-4444-555555555555"
PROFILES = ("profiles:\n  ui-design: implement claude/opus/high\n  scout: investigate codex/sol/high\n"
            "  review-deep: review codex/sol/high\n")


class FolderWorkspaceTests(CoreCase):
    """An Orca folder workspace: objectives without Git that never deliver."""

    def setUp(self):
        super().setUp()
        self.write_routes(ROUTES + PROFILES)
        self.folder = (self.tmp / "analysts").resolve()          # every workspace of the project has this one path
        self.folder.mkdir(parents=True)
        self.address = "folder:f-1"
        self.set_orca(folders=[self.row("f-1", "i-1"), self.row("f-2", "i-2")], repos={PROJECT: "folder"},
                      terminals={"term_a": "folder:f-1", "term_b": "folder:f-2"})
        self.terminal("term_a")

    def row(self, ident, instance):
        return {"id": f"folder:{ident}", "repoId": PROJECT, "path": str(self.folder), "address": f"folder:{ident}",
                "instanceId": instance}

    def terminal(self, handle):
        patched = mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": handle})
        patched.start()
        self.addCleanup(patched.stop)

    def opened(self, **options):
        return commands.open_(self.folder, text="Lay out the agent map", objective="layout", criteria=["a layout"],
                              delivery=False, **options)

    def folder_entries(self):
        return log.read(log.path(f"folder-{PROJECT}", "layout"))

    def test_open_binds_the_folder_and_its_workspace_with_no_branch_pr_or_delivery(self):
        view = self.opened()
        self.assertEqual({key: view[key] for key in ("objective", "state", "worktree", "workspace_id", "workspace_instance_id",
                                                     "workspace_kind", "delivery", "branch", "pr", "target")},
                         {"objective": "layout", "state": "open", "worktree": str(self.folder), "workspace_id": self.address,
                          "workspace_instance_id": "i-1", "workspace_kind": "folder", "delivery": "none", "branch": None,
                          "pr": None, "target": None})
        self.assertEqual(self.folder_entries()[0]["repository"], f"folder-{PROJECT}")
        self.assertEqual(commands.open_(self.folder, text="Lay out the agent map", objective="layout", delivery=False,
                                        criteria=["a layout"])["workspace_id"], self.address)      # the same open again
        root = f"{PROJECT}::{self.folder}"                          # the project root: terminal show names it bare
        self.set_orca(folders=self.orca()["folders"] + [{**self.row("r", "i-r"), "id": root, "address": f"id:{root}"}],
                      terminals={"term_root": root})
        self.terminal("term_root")
        self.assertEqual(commands.open_(self.folder, text="Root work", objective="root", criteria=["x"],
                                        delivery=False)["workspace_id"], f"id:{root}")

    def test_a_folder_refuses_every_delivery_and_an_unregistered_folder_is_no_repository(self):
        for check in (False, True):                                 # placement decides, before any objective lookup
            self.refused("folder_no_delivery", gate.deliver, self.folder, None, check=check)
        self.refused("folder_no_delivery", commands.open_, self.folder, text="Deliver it", objective="d")
        self.refused("folder_no_delivery", commands.open_, self.folder, text="Deliver it", objective="d",
                     delivery=False, branch="work")
        stray = self.tmp / "stray"
        stray.mkdir()
        self.refused("not_a_repository", commands.open_, stray, text="Nowhere", delivery=False)   # not this terminal's path
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": ""}):
            self.refused("not_a_repository", commands.open_, self.folder, text="No terminal", delivery=False)
        self.set_orca(repos={PROJECT: "git"})                       # a Git project's row is never a folder workspace
        self.refused("not_a_repository", commands.open_, self.folder, text="Not a folder", delivery=False)
        self.set_orca(repos={PROJECT: "folder"})
        self.opened()
        for flag in ({"authorize": True, "why": "x"}, {"check": "true"}, {"pr": 7}, {"branch": "b"}, {"pr": 0},
                     {"branch": ""}, {"after_merge": ["c1"]},
                     {"carried": "x", "commit": "HEAD", "paths": ["a"], "verdict": "pass"}, {"waive": "a1.1", "why": "x"}):
            with self.subTest(flag=flag):
                self.refused("folder_no_delivery", commands.record, self.folder, None, **flag)
        self.refused("folder_no_delivery", gate.deliver, self.folder, None)
        self.refused("folder_no_delivery", gate.deliver, self.folder, None, check=True)
        self.refused("folder_no_delivery", gate.deliver, self.folder, "opened-later", check=True)   # whatever the log holds
        self.assertIsNone(self.folder_entries()[0]["pr"])

    def test_profiles_start_in_the_objectives_folder_and_accept_without_git(self):
        self.opened()
        scout = commands.dispatch(self.folder, "layout", profile="scout", title="read the map", spec="Read it.")
        designer = commands.dispatch(self.folder, "layout", profile="ui-design", title="draw the map", spec="Draw it.",
                                     worktree=self.address)
        tasks = self.orca()["tasks"]
        self.assertEqual([tasks[row["task"]]["worktree"] for row in (scout, designer)], [self.address, self.address])
        self.assertEqual([tasks[row["task"]]["repo"] for row in (scout, designer)], [None, None])    # Pod makes no worktree
        self.assertEqual(self.orca()["titles"][f"term_{designer['dispatch']}"], "Designer │ opus/high │ draw the map")
        packet = tasks[designer["task"]]["spec"]
        self.assertIn(f"Folder: {self.folder}", packet)
        self.assertIn("do not create a repository or a commit", packet)
        self.assertIn("worker_done with what you changed", packet)        # no commit or checks are recorded here
        self.assertNotIn("Base commit", packet)
        self.refused("folder_no_worktree", commands.dispatch, self.folder, "layout", profile="ui-design", title="t",
                     spec="s", worktree="new-child")
        self.refused("folder_binding_mismatch", commands.dispatch, self.folder, "layout", profile="scout", title="t",
                     spec="s", worktree="path:/elsewhere")
        self.refused("folder_no_commit", commands.dispatch, self.folder, "layout", profile="scout", title="t", spec="s",
                     commit="HEAD")
        self.finish(designer["task"], {"outcome": "succeeded", "commit": None, "summary": "drew it"})
        self.refused("folder_no_commit", commands.accept, self.folder, "layout", designer["assignment"], integrated="HEAD")
        accepted = commands.accept(self.folder, "layout", designer["assignment"])
        self.assertEqual(accepted["decision"], "integrated")       # its work stays in the folder
        self.finish(scout["task"], {"outcome": "succeeded", "commit": None, "summary": "read"})
        self.assertEqual(commands.accept(self.folder, None, scout["assignment"])["decision"], "read")

    def test_closed_tab_discarded_in_folder_wakes_waiter(self):
        self.write_routes(ROUTES + PROFILES + "max_active_workers: 1\n")
        self.opened()
        started = commands.dispatch(self.folder, "layout", profile="ui-design", title="draw", spec="Draw.")
        waiter = self.enqueue_waiter("waiter")
        handle = self.close_worker_tab(started)
        output = commands.accept(self.folder, "layout", started["assignment"], discarded=True)
        self.assertEqual((output["decision"], output["outcome"]), ("discarded", "unknown"))
        result = self.folder_entries()[output["facts"][0]]
        self.assertEqual(result["runtime_ended"], {"proof": "terminal_closed", "handle": handle,
                                                   "exit_cause": "operator_close", "worker_stage": "process_exited"})
        self.assertEqual([row["to"] for row in self.orca()["run_mail"]], [f"run:{waiter}"])

    def test_idle_unreported_worker_in_folder_shown_and_settled(self):
        self.write_routes(ROUTES + PROFILES + "max_active_workers: 1\n")
        self.opened()
        started = commands.dispatch(self.folder, "layout", profile="ui-design", title="draw", spec="Draw.")
        waiter = self.enqueue_waiter("waiter")
        handle = self.idle_worker(started, activity="done")
        shown = commands.status(self.folder, "layout", remote=True)
        self.assertIn("a1 implement idle, no report (next: pod accept a1 --refused|--discarded): draw",
                      shown["assignments"])
        output = commands.accept(self.folder, "layout", started["assignment"], discarded=True)
        self.assertEqual((output["decision"], output["outcome"]), ("discarded", "unknown"))
        result = self.folder_entries()[output["facts"][0]]
        self.assertEqual(result["runtime_ended"], {"proof": "worker_stopped", "worker_state": "stopped",
                                                   "handle": handle, "activity": "done"})
        self.assertEqual([row["to"] for row in self.orca()["run_mail"]], [f"run:{waiter}"])

    def test_a_folder_follow_up_refuses_an_active_drain(self):
        self.opened()
        scout = commands.dispatch(self.folder, "layout", profile="scout", title="read the map", spec="Read it.")
        self.finish(scout["task"], {"outcome": "succeeded"})
        self.write_routes(ROUTES + PROFILES + "soft_drained_agents:\n  codex: maintenance\n")
        self.set_orca(fail="task-list")
        entries = self.folder_entries()
        self.refused("follow_up_held", commands.dispatch, self.folder, "layout",
                     follow_up=scout["assignment"], spec="Read the next part.")
        self.assertEqual(self.folder_entries(), entries)
        self.assertEqual(self.orca()["fail"], "task-list")
        self.assertNotIn("sends", self.orca())

    def test_a_plan_review_needs_no_commit_and_the_last_criterion_closes_the_objective(self):
        self.opened()
        review = commands.dispatch(self.folder, "layout", profile="review-deep", title="challenge the plan",
                                   spec="Challenge this plan.")
        packet = self.orca()["tasks"][review["task"]]["spec"]
        self.assertIn("Review the plan in the task text above. There is no commit.", packet)
        self.assertNotIn("a file of the commit", packet)
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "pass", "findings": [], "summary": "sound"})
        accepted = commands.accept(self.folder, "layout", review["assignment"])
        self.assertEqual(accepted["verdict"], "pass")
        fact = self.folder_entries()[accepted["facts"][-1]]
        self.assertEqual((fact["commit"], fact["tree"]), (None, None))
        status = commands.status(self.folder, "layout", typed=True)
        self.assertEqual((status["workspace_id"], status["target"], status["assignment_records"][0]["assignment"]),
                         (self.address, None, review["assignment"]))
        self.assertIn("nothing to deliver", status["gate"])
        row = commands.listing()["objectives"][0]
        self.assertEqual({key: row[key] for key in ("repository", "worktree", "branch", "pr", "target")},
                         {"repository": f"folder-{PROJECT}", "worktree": str(self.folder), "branch": None, "pr": None,
                          "target": "none"})
        commands.record(self.folder, None, met=["c1"], facts=[str(accepted["facts"][-1])])
        self.assertEqual(commands.status(self.folder, "layout")["state"], "closed")
        self.assertEqual(commands.listing()["objectives"], [])

    def test_status_and_resume_show_recorded_plan_findings_without_git_proof(self):
        self.opened()
        review = commands.dispatch(self.folder, "layout", profile="review-deep", title="challenge the plan",
                                   spec="Challenge this plan.")
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "fail", "findings": [
            {"path": "Rollout", "required": True, "text": "Specify a rollback."},
            {"path": "Rollout", "required": False, "text": "Add an example."},
        ]})
        accepted = commands.accept(self.folder, "layout", review["assignment"])
        expected = [f"{review['assignment']}.1 required (basis: none) Rollout: Specify a rollback.",
                    f"{review['assignment']}.2 advisory Rollout: Add an example."]
        with mock.patch.object(commands.gitio, "commit", side_effect=AssertionError("a plan has no Git commit")):
            for result in (commands.status(self.folder, None, remote=False), commands.resume(self.folder, None)):
                self.assertEqual(result.get("plan_review_findings"), expected)
            commands.record(self.folder, None, met=["c1"], facts=[str(accepted["facts"][-1])])
            self.assertEqual(commands.status(self.folder, None, remote=False).get("plan_review_findings"), expected)

    def test_plan_review_findings_show_basis_when_present_and_none_for_required_without_basis(self):
        self.opened()
        review = commands.dispatch(self.folder, "layout", profile="review-deep", title="challenge the plan",
                                   spec="Challenge this plan.")
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "fail", "findings": [
            {"path": "Rollout", "required": True, "basis": "a", "text": "Specify a rollback."},
            {"path": "Rollout", "required": True, "text": "Missing guard."},
            {"path": "Rollout", "required": False, "basis": "advisory", "text": "Clarify terms."},
            {"path": "Rollout", "required": False, "text": "Add an example."},
        ]})
        commands.accept(self.folder, "layout", review["assignment"])
        expected = [
            f"{review['assignment']}.1 required (basis: a) Rollout: Specify a rollback.",
            f"{review['assignment']}.2 required (basis: none) Rollout: Missing guard.",
            f"{review['assignment']}.3 advisory (basis: advisory) Rollout: Clarify terms.",
            f"{review['assignment']}.4 advisory Rollout: Add an example.",
        ]
        for result in (commands.status(self.folder, None, remote=False),
                       commands.status(self.folder, None, remote=False, typed=True),
                       commands.resume(self.folder, None)):
            self.assertEqual(result.get("plan_review_findings"), expected)

    def test_sibling_workspaces_in_one_path_keep_their_own_objectives(self):
        self.opened()
        self.terminal("term_b")                                     # a sibling workspace in the same path
        self.refused("folder_binding_mismatch", commands.status, self.folder, "layout")
        self.refused("folder_binding_mismatch", commands.dispatch, self.folder, "layout", profile="scout", title="t", spec="s")
        self.refused("objective_unclear", commands.resume, self.folder, None)      # the path alone chooses nothing
        commands.open_(self.folder, text="Its own work", objective="sibling", criteria=["x"], delivery=False)
        self.assertEqual(commands.status(self.folder, None)["objective"], "sibling")
        rows = commands.listing()["objectives"]
        self.assertEqual(sorted(row["objective"] for row in rows), ["layout", "sibling"])
        self.assertEqual({row["worktree"] for row in rows}, {str(self.folder)})    # repeated paths are listed
        self.terminal("term_a")
        self.assertEqual(commands.status(self.folder, None)["objective"], "layout")
        self.refused("folder_binding_mismatch", commands.dispatch, self.folder, "layout", profile="scout", title="t",
                     spec="s", worktree="folder:f-2")                # a selector never crosses into a sibling
        self.terminal("term_b")
        self.refused("folder_binding_mismatch", commands.open_, self.folder, text="Lay out the agent map",
                     objective="layout", criteria=["a layout"], delivery=False)    # the same id and source from a sibling
        self.terminal("term_a")
        state = self.orca()
        state["folders"].append(self.row("f-1", "i-3"))              # Orca names two workspaces by this terminal's id
        self.set_orca(folders=state["folders"])
        self.refused("folder_workspace_ambiguous", commands.status, self.folder, "layout")

    def test_an_implicit_preview_and_a_missing_selector_report_what_orca_said(self):
        self.opened()
        state = self.orca()
        state["folders"].append(self.row("f-1", "i-3"))
        self.set_orca(folders=state["folders"])
        self.refused("folder_workspace_ambiguous", commands.dispatch, self.folder, None, profile="scout", dry_run=True)
        self.set_orca(terminals={"term_m": "folder:several workspaces"})     # a missing selector is not ambiguous
        self.terminal("term_m")
        self.refused("not_a_repository", commands.status, self.folder, None)

    def test_implicit_dispatch_preview_reports_an_unknown_orca_workspace(self):
        self.set_orca(terminal_show_unavailable=True)
        self.refused("orca_unknown", commands.dispatch, self.folder, None, profile="scout", dry_run=True)
        self.assertEqual(self.orca()["starts"], 0)

    def test_a_workspace_needs_a_native_instance_and_a_non_root_id_is_its_own_address(self):
        ident = f"{PROJECT}::{self.folder}::workspace:u-9"
        self.set_orca(folders=[{"id": ident, "repoId": PROJECT, "path": str(self.folder), "address": f"id:{ident}",
                                "instanceId": "u-9"}, {**self.row("f-3", None)}],
                      terminals={"term_n": ident, "term_x": "folder:f-3"})
        self.terminal("term_n")
        view = commands.open_(self.folder, text="Non-root", objective="nonroot", criteria=["x"], delivery=False)
        self.assertEqual((view["workspace_id"], view["workspace_instance_id"]), (f"id:{ident}", "u-9"))
        self.terminal("term_x")                                     # Orca gave no instance: nothing can be bound
        self.refused("not_a_repository", commands.open_, self.folder, text="No instance", objective="n2", delivery=False)

    def test_a_lost_start_is_recovered_only_from_orcas_own_receipt(self):
        self.opened()
        first = commands.dispatch(self.folder, "layout", profile="scout", title="read", spec="Read.")
        from pod import orca
        self.assertTrue(orca._says_several("Multiple worktrees found for 'worktrees'.", "worktrees"))
        self.assertFalse(orca._says_several("no workspace folder:several workspaces", "folder:several workspaces"))
        state = self.orca()
        run = state["tasks"][first["task"]]["run_id"]
        state["tasks"]["task_sibling"] = {"id": "task_sibling", "run_id": run, "task_title": "Follow up [layout:a2]",
                                          "status": "dispatched", "result": None, "spec": "", "worktree": "folder:f-2"}
        state["lose_reply"] = True
        self.set_orca(**state)
        self.refused("orca_unknown", commands.dispatch, self.folder, "layout", profile="ui-design", title="again",
                     spec="Again.", paths_=["map"])
        state = self.orca()
        state["requests"] = {key: value for key, value in state["requests"].items()
                             if value["receipt"]["taskId"] == first["task"]}            # Orca kept no receipt for a2
        self.set_orca(**state)
        self.refused("start_unknown", commands.dispatch, self.folder, "layout", retry="a2")   # unknown stays unknown
        rows = [row for row in self.folder_entries() if row.get("id") == "a2"]
        self.assertFalse(any(row.get("void") for row in rows))      # its paths stay held; nothing is started again
        self.assertNotIn("task_sibling", [row.get("task") for row in rows])   # the sibling's marked Task is never a2
        self.refused("paths_overlap", commands.dispatch, self.folder, "layout", profile="ui-design", title="more",
                     spec="More.", paths_=["map"])

    def test_a_recovered_designer_start_is_titled_designer(self):
        self.opened()
        state = self.orca()
        state["lose_reply"] = True
        self.set_orca(**state)
        self.refused("orca_unknown", commands.dispatch, self.folder, "layout", profile="ui-design", title="draw it",
                     spec="Draw.")
        recovered = commands.dispatch(self.folder, "layout", retry="a1")      # read back from Orca's own receipt
        self.assertEqual(self.orca()["titles"][f"term_{recovered['dispatch']}"], "Designer │ opus/high │ draw it")

    def test_unknown_folder_start_fix_names_path_and_workspace_holds_only_for_implementers(self):
        self.opened()
        for index, profile in enumerate(("ui-design", "scout", "review-deep"), 1):
            with self.subTest(profile=profile):
                self.set_orca(lose_reply=True)
                self.refused("orca_unknown", commands.dispatch, self.folder, None, profile=profile, title="work",
                             spec="Do the work.")
                self.set_orca(requests={})
                ident = f"a{index}"
                refusal = self.refused("start_unknown", commands.dispatch, self.folder, None, retry=ident)
                expected = f"run `pod dispatch --retry {ident}` once Orca records it"
                if profile == "ui-design":
                    expected += "; until then it holds its paths and this workspace"
                self.assertEqual(refusal.fix, expected)

    def test_delivery_uses_one_placement_for_its_refusal_and_lookup(self):
        self.opened()
        placements = [commands.place(self.repo), commands.place(self.folder)]   # Git first, then a folder, if read twice
        with mock.patch.object(commands, "place", side_effect=lambda cwd: placements.pop(0)):
            self.refused("objective_unknown", gate.deliver, self.folder, "layout", check=True)
        self.assertEqual(len(placements), 1)                        # read once; the folder objective is never reached

    def test_a_plan_review_needs_no_ready_check(self):
        (self.folder / ".pod").mkdir()
        (self.folder / ".pod/config.yaml").write_text("schema: pod-project/v1\nready_check: 'false'\n")
        self.opened()
        ask = dict(role="review", title="plan", spec="Review the plan.", route="codex/sol/high", reason="r")
        self.assertTrue(commands.dispatch(self.folder, "layout", dry_run=True, **ask)["ok"])
        self.assertEqual(commands.dispatch(self.folder, "layout", **ask)["assignment"], "a1")

    def test_a_plan_is_one_review_round_however_often_it_fails(self):
        self.write_routes(ROUTES + PROFILES + "review_agents: [codex]\n")
        self.opened()

        def review(plan):
            started = commands.dispatch(self.folder, "layout", role="review", title="plan", spec=plan,
                                        route="codex/sol/high", reason="r")
            self.finish(started["task"], {"outcome": "succeeded", "verdict": "fail", "findings": []})
            commands.accept(self.folder, "layout", started["assignment"])
        review("Review plan A.")
        review("Review plan A.\n")                                  # the reviewer receives the same text
        self.assertEqual(commands.status(self.folder, "layout", remote=False)["review_rounds"]["failed"], 1)
        self.assertEqual(results.per_model(typed=True)["wrote"][0]["rounds"], 1)
        review("Review plan B.")
        self.refused("review_cap", commands.dispatch, self.folder, "layout", role="review", title="plan",
                     spec="Review plan C.", route="codex/sol/high", reason="r")

    def test_folder_objective_gets_one_automatic_extra_round_at_cap(self):
        self.write_routes(ROUTES + PROFILES + "review_agents: [codex]\nreview_auto_round: true\n")
        self.opened()

        def review(plan, verdict="fail"):
            started = commands.dispatch(self.folder, "layout", role="review", title="plan", spec=plan,
                                        route="codex/sol/high", reason="r")
            self.finish(started["task"], {"outcome": "succeeded", "verdict": verdict, "findings": []})
            commands.accept(self.folder, "layout", started["assignment"])

        review("Review plan A.")
        review("Review plan B.")
        self.assertEqual(commands.status(self.folder, "layout", remote=False)["review_rounds"],
                         {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 1})
        self.refused("review_cap", commands.dispatch, self.folder, "layout", role="review", title="plan",
                     spec="Review plan C.", route="codex/sol/high", reason="r")
        commands.record(self.folder, "layout", auto_round=True, why="Corrected plan C.")
        self.assertEqual(commands.status(self.folder, "layout", remote=False)["review_rounds"]["auto_round_left"], 0)
        review("Review plan C.")
        self.refused("auto_round_unavailable", commands.record, self.folder, "layout",
                     auto_round=True, why="Second try.")
        self.refused("review_cap", commands.dispatch, self.folder, "layout", role="review", title="plan",
                     spec="Review plan D.", route="codex/sol/high", reason="r")

    def test_folder_plan_review_refusal_matches_exact_plan_digest_only(self):
        import json
        cfg = (
            "schema: pod/v2\nroutes:\n"
            "  codex/gpt-6.2-sol/high: enabled\n"
            "  claude/claude-opus-5-5/high: enabled\n"
            "  antigravity/gemini-4-neon/high: enabled\n"
            "preferred: null\npinned: null\n"
            "review_agents: [codex, antigravity]\n"
            "profiles:\n"
            "  review-deep: review codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high "
            "on-refusal claude/claude-opus-5-5/high antigravity/gemini-4-neon/high\n"
        )
        self.write_routes(cfg)
        self.opened()
        plan_a = commands.dispatch(self.folder, "layout", profile="review-deep", title="plan A", spec="Review Plan A.")
        self.assertEqual(plan_a["route"], "codex/gpt-6.2-sol/high")
        native = self.orca()
        native["tasks"][plan_a["task"]]["status"] = "blocked"
        native["workers"][plan_a["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(json.dumps(native))
        commands.accept(self.folder, "layout", plan_a["assignment"], refused=True, why="Codex refused Plan A")

        # Plan B (different spec digest) must NOT inherit Plan A's refusal or open Claude.
        dry_b = commands.dispatch(self.folder, "layout", profile="review-deep", spec="Review Plan B.", dry_run=True)
        self.assertEqual((dry_b["ok"], dry_b["route"]), (True, "codex/gpt-6.2-sol/high"))
        self.assertNotIn("refusal_of", dry_b)
        dry_none = commands.dispatch(self.folder, "layout", profile="review-deep", dry_run=True)
        self.assertEqual((dry_none["ok"], dry_none["route"]), (True, "codex/gpt-6.2-sol/high"))
        self.assertNotIn("refusal_of", dry_none)
        plan_b = commands.dispatch(self.folder, "layout", profile="review-deep", title="plan B", spec="Review Plan B.")
        self.assertEqual(plan_b["route"], "codex/gpt-6.2-sol/high")
        self.assertNotIn("refusal_of", plan_b)

        # Plan A (matching stripped spec digest) hops to Claude Opus high with refusal_of.
        dry_a = commands.dispatch(self.folder, "layout", profile="review-deep", spec="  Review Plan A.\n", dry_run=True)
        self.assertEqual((dry_a["ok"], dry_a["route"]), (True, "claude/claude-opus-5-5/high"))
        self.assertEqual(dry_a["refusal_of"]["assignment"], plan_a["assignment"])
        hop_a = commands.dispatch(self.folder, "layout", profile="review-deep", title="plan A retry", spec="  Review Plan A.\n")
        self.assertEqual(hop_a["route"], "claude/claude-opus-5-5/high")
        self.assertEqual(hop_a["refusal_of"], {
            "assignment": plan_a["assignment"], "task": plan_a["task"], "dispatch": plan_a["dispatch"],
        })

    def test_a_folder_objective_counts_alone_even_when_it_names_one_it_continues(self):
        self.write_routes(ROUTES + PROFILES + "review_agents: [codex]\n")
        self.opened()
        for plan in ("Review plan A.", "Review plan B."):
            started = commands.dispatch(self.folder, "layout", role="review", title="plan", spec=plan,
                                        route="codex/sol/high", reason="r")
            self.finish(started["task"], {"outcome": "succeeded", "verdict": "fail", "findings": []})
            commands.accept(self.folder, "layout", started["assignment"])
        commands.drop(self.folder, "layout", why="start again")
        commands.open_(self.folder, text="Again", objective="again", criteria=["x"], delivery=False, continues="layout")
        self.assertEqual(commands.status(self.folder, "again", remote=False)["review_rounds"]["failed"], 0)

    def test_a_folder_objective_on_an_issue_counts_alone(self):
        self.issue(8, "Make the widget", "## Done when\n- it works\n")
        commands.open_(self.repo, source="8", objective="git-side")
        self.commit({"a.py": "a\n"})
        self.review("fail", [{"path": "a.py", "required": True, "text": "no"}])
        commands.drop(self.repo, "git-side", why="moved to the folder")
        commands.open_(self.folder, source="acme/widgets#8", objective="from-issue", delivery=False)
        self.assertEqual(commands.status(self.folder, "from-issue", remote=False)["review_rounds"]["failed"], 0)

    def test_git_repositories_never_ask_orca_for_a_folder_and_config_states_the_capability(self):
        commands.open_(self.repo, text="Make the widget", objective="widget", criteria=["it works"])
        commands.dispatch(self.repo, None, role="implement", title="write", spec="Do it.", paths_=["src"])
        self.assertEqual(self.orca().get("shows", 0), 0)
        self.assertEqual(cli._config(False)["capabilities"], {"folder_no_delivery": True})

    def test_an_objective_whose_workspace_orca_no_longer_lists_is_dropped_by_id_from_anywhere(self):
        self.opened()
        worker = commands.dispatch(self.folder, "layout", profile="scout", title="look", spec="Look.")
        self.finish(worker["task"], {"outcome": "succeeded"})
        self.set_orca(terminals={**self.orca()["terminals"], "term_twin": self.address})
        self.terminal("term_twin")
        before = self.folder_entries()
        self.refused("not_current_owner", commands.drop, self.folder, "layout", why="x")
        self.assertEqual(self.folder_entries(), before)
        self.assertEqual(self.orca().get("releases", 0), 0)
        self.terminal("term_b")                                     # a sibling workspace of the same project
        self.refused("folder_binding_mismatch", commands.drop, self.folder, "layout", why="x")
        stray = self.tmp / "stray"
        stray.mkdir()
        self.refused("folder_binding_mismatch", commands.drop, stray, "layout", why="x")       # still listed: not gone
        self.refused("folder_binding_mismatch", commands.drop, self.repo, "layout", why="x")
        self.refused("objective_unknown", commands.drop, stray, "nothing", why="x")
        self.set_orca(folders=[self.row("f-2", "i-2")])             # the bound workspace was removed
        for cwd in (self.repo, stray):
            with self.subTest(cwd=cwd):
                done = commands.drop(cwd, "layout", why="its workspace was removed")
                self.assertEqual(done["state"], "dropped")
        gone = [entry for entry in self.folder_entries() if entry.get("dropped")]
        self.assertEqual([entry["workspace_gone"] for entry in gone],
                         [{"workspace_id": self.address, "instance_id": "i-1", "orca": "selector_not_found"}])     # a second drop adds nothing
        self.assertNotIn("layout", [row["objective"] for row in commands.listing()["objectives"]])

    def test_a_reused_workspace_address_with_another_instance_is_gone_and_unknown_orca_proves_nothing(self):
        self.opened()
        self.terminal("term_b")
        self.set_orca(folders=[self.row("f-1", "i-9"), self.row("f-2", "i-2")])
        real = orca.call

        def silent(*args, **options):                               # Orca does not answer for the bound workspace
            if args[:4] == ("worktree", "show", "--worktree", self.address):
                raise PodError("orca_unknown", "no answer", fix="repeat")
            return real(*args, **options)
        with mock.patch("pod.orca.call", side_effect=silent):
            self.refused("orca_unknown", commands.drop, self.folder, "layout", why="x")
        self.assertFalse(any(entry.get("dropped") for entry in self.folder_entries()))
        commands.drop(self.folder, "layout", why="re-created")
        self.assertEqual(self.folder_entries()[-1]["workspace_gone"]["orca"], "instance i-9")

    def git_log(self, repository, objective, worktree):
        with log.writer(log.path(repository, objective), create=True) as writer:
            writer.append({"kind": "objective", "id": objective, "repository": repository, "worktree": worktree,
                           "target": "main", "branch": "work", "pr": None})

    def test_a_drop_by_id_never_picks_a_git_log_an_empty_file_or_one_of_two_same_id_objectives(self):
        self.opened()
        self.set_orca(folders=[self.row("f-2", "i-2")])            # its workspace is gone
        self.terminal("term_b")
        stray = self.tmp / "stray"
        stray.mkdir()
        self.git_log("folder-acct--repo", "layout", "/elsewhere")  # a Git account whose name starts folder-
        log.path("folder-other", "layout").parent.mkdir(parents=True, exist_ok=True)
        log.path("folder-other", "layout").write_bytes(b"")        # left by a refused open: no objective
        self.assertEqual(commands.drop(stray, "layout", why="gone")["state"], "dropped")
        self.assertFalse(any(entry.get("dropped") for entry in log.read(log.path("folder-acct--repo", "layout"))))
        commands.open_(self.folder, text="Again", objective="again", criteria=["x"], delivery=False)
        self.set_orca(folders=[self.row("f-9", "i-9")], terminals={"term_c": "folder:f-9"})
        self.terminal("term_c")
        repository, _ = commands.gitio.repository(self.repo)
        self.git_log(repository, "again", "/another/worktree")      # the same id in the caller's Git repository
        self.refused("objective_unclear", commands.drop, self.repo, "again", why="x")
        self.git_log(repository, "again-here", str(self.repo))      # at its own worktree a Git drop is as before
        self.assertEqual(commands.drop(self.repo, "again-here", why="x")["state"], "dropped")
        with log.writer(log.path("folder-second", "again"), create=True) as writer:   # a second folder project
            writer.append({"kind": "objective", "id": "again", "repository": "folder-second", "worktree": "/w",
                           "workspace_kind": "folder", "workspace_id": "folder:z", "workspace_instance_id": "i-z",
                           "delivery": "none"})
        self.refused("objective_unclear", commands.drop, stray, "again", why="x")
        self.assertFalse(any(entry.get("dropped") for entry in log.read(log.path(f"folder-{PROJECT}", "again"))))

    def test_an_empty_local_log_falls_through_and_the_callers_own_objective_wins_over_a_same_id_folder(self):
        def elsewhere(objective):                                   # a folder objective of another project, same id
            with log.writer(log.path("folder-second", objective), create=True) as writer:
                writer.append({"kind": "objective", "id": objective, "repository": "folder-second", "worktree": "/w",
                               "workspace_kind": "folder", "workspace_id": "folder:z", "workspace_instance_id": "i-z",
                               "delivery": "none"})
        repository, _ = commands.gitio.repository(self.repo)
        empty = log.path(repository, "gone-one")
        empty.parent.mkdir(parents=True, exist_ok=True)
        empty.write_bytes(b"")                                      # an empty log here does not hide the folder one
        elsewhere("gone-one")
        self.assertEqual(commands.drop(self.repo, "gone-one", why="gone")["state"], "dropped")
        self.assertTrue(log.read(log.path("folder-second", "gone-one"))[-1].get("workspace_gone"))
        self.git_log(repository, "mine", str(self.repo))            # the caller's own Git objective
        elsewhere("mine")
        commands.drop(self.repo, "mine", why="x")
        self.assertTrue(log.read(log.path(repository, "mine"))[-1].get("dropped"))
        self.assertFalse(any(entry.get("dropped") for entry in log.read(log.path("folder-second", "mine"))))
        self.opened()                                               # the caller's own folder workspace
        elsewhere("layout")
        commands.drop(self.folder, "layout", why="x")
        self.assertTrue(self.folder_entries()[-1].get("dropped"))
        self.assertNotIn("workspace_gone", self.folder_entries()[-1])
        self.assertFalse(any(entry.get("dropped") for entry in log.read(log.path("folder-second", "layout"))))

    def test_seat_objective_requires_words_to_close_last_criterion_or_drop(self):
        # --seat requires --no-delivery.
        self.refused("seat_requires_no_delivery", commands.open_, self.folder, text="Seat", objective="bad-seat", seat=True)

        # Open a standing seat with two criteria.
        commands.open_(self.folder, text="Analyst seat", objective="seat-met",
                       criteria=["first check", "stay open"], delivery=False, seat=True)
        entries = log.read(log.path(f"folder-{PROJECT}", "seat-met"))
        self.assertTrue(entries[0]["seat"])

        # Text status may show seat; JSON status and --all JSON must not carry seat.
        self.assertTrue(commands.status(self.folder, "seat-met", remote=False).get("seat"))
        status_json = commands.status(self.folder, "seat-met", remote=False, typed=True)
        self.assertNotIn("seat", status_json)
        listed = commands.listing(typed=True)["objectives"]
        seat_row = next(row for row in listed if row["objective"] == "seat-met")
        self.assertNotIn("seat", seat_row)

        # Meeting a non-last criterion needs no --words.
        commands.record(self.folder, "seat-met", met=["c1"], why="first done")
        self.assertEqual(commands.status(self.folder, "seat-met", remote=False)["state"], "open")

        # Meeting the last open criterion without --words (or blank --words) is refused.
        before = log.read(log.path(f"folder-{PROJECT}", "seat-met"))
        for bad_words in (None, "", "   "):
            with self.subTest(bad_words=bad_words):
                refusal = self.refused("seat_words_required", commands.record, self.folder, "seat-met",
                                       met=["c2"], why="all done", words=bad_words)
                self.assertIn("seat-met", str(refusal))
                self.assertIn("--words", refusal.fix)
        self.assertEqual(log.read(log.path(f"folder-{PROJECT}", "seat-met")), before)
        self.assertEqual(commands.status(self.folder, "seat-met", remote=False)["state"], "open")

        # With --words, closing succeeds and the ledger entry carries the words.
        commands.record(self.folder, "seat-met", met=["c2"], why="all done", words="j3w1: close this seat")
        after = log.read(log.path(f"folder-{PROJECT}", "seat-met"))
        self.assertEqual(after[-1]["words"], "j3w1: close this seat")
        self.assertEqual(commands.status(self.folder, "seat-met", remote=False)["state"], "closed")

        # Dropping the last open criterion refuses without --words and succeeds with --words.
        commands.open_(self.folder, text="Seat drop criterion", objective="seat-dc",
                       criteria=["only one"], delivery=False, seat=True)
        before_dc = log.read(log.path(f"folder-{PROJECT}", "seat-dc"))
        refusal = self.refused("seat_words_required", commands.record, self.folder, "seat-dc",
                               drop_criterion=["c1"], why="done")
        self.assertIn("seat-dc", str(refusal))
        self.assertIn("--words", refusal.fix)
        self.assertEqual(log.read(log.path(f"folder-{PROJECT}", "seat-dc")), before_dc)
        commands.record(self.folder, "seat-dc", drop_criterion=["c1"], why="done", words="Director: close seat")
        self.assertEqual(log.read(log.path(f"folder-{PROJECT}", "seat-dc"))[-1]["words"], "Director: close seat")
        self.assertEqual(commands.status(self.folder, "seat-dc", remote=False)["state"], "closed")

        # Dropping a seat objective in its own workspace refuses without --words and succeeds with --words.
        commands.open_(self.folder, text="Seat drop", objective="seat-drop",
                       criteria=["keep alive"], delivery=False, seat=True)
        before_drop = log.read(log.path(f"folder-{PROJECT}", "seat-drop"))
        refusal = self.refused("seat_words_required", commands.drop, self.folder, "seat-drop", why="retire")
        self.assertIn("seat-drop", str(refusal))
        self.assertIn("--words", refusal.fix)
        self.assertEqual(log.read(log.path(f"folder-{PROJECT}", "seat-drop")), before_drop)
        commands.drop(self.folder, "seat-drop", why="retire", words="j3w1: drop seat")
        drop_entry = log.read(log.path(f"folder-{PROJECT}", "seat-drop"))[-1]
        self.assertTrue(drop_entry["dropped"])
        self.assertEqual(drop_entry["words"], "j3w1: drop seat")

        # Orphaned-workspace drop on a seat objective also refuses without --words and records both proof and words.
        commands.open_(self.folder, text="Orphan seat", objective="seat-orphan",
                       criteria=["keep alive"], delivery=False, seat=True)
        self.set_orca(folders=[self.row("f-2", "i-2")])
        stray = self.tmp / "stray"
        stray.mkdir()
        before_orphan = log.read(log.path(f"folder-{PROJECT}", "seat-orphan"))
        refusal = self.refused("seat_words_required", commands.drop, stray, "seat-orphan", why="workspace gone")
        self.assertIn("seat-orphan", str(refusal))
        self.assertIn("--words", refusal.fix)
        self.assertEqual(log.read(log.path(f"folder-{PROJECT}", "seat-orphan")), before_orphan)
        done = commands.drop(self.repo, "seat-orphan", why="workspace gone", words="Director: drop orphan")
        self.assertEqual(done["state"], "dropped")
        orphan_entry = log.read(log.path(f"folder-{PROJECT}", "seat-orphan"))[-1]
        self.assertEqual(orphan_entry["words"], "Director: drop orphan")
        self.assertEqual(orphan_entry["workspace_gone"]["orca"], "selector_not_found")
        # Repeating drop on an already-dropped seat objective (cleanup retry) does not refuse.
        self.assertEqual(commands.drop(self.repo, "seat-orphan", why="retry cleanup")["state"], "dropped")

        # Non-seat folder objectives behave unchanged: no --words needed, and passing --words is harmless.
        self.set_orca(folders=[self.row("f-1", "i-1"), self.row("f-2", "i-2")])
        commands.open_(self.folder, text="Regular", objective="reg-met", criteria=["one"], delivery=False)
        commands.record(self.folder, "reg-met", met=["c1"], why="done")
        self.assertEqual(commands.status(self.folder, "reg-met", remote=False)["state"], "closed")
        commands.open_(self.folder, text="Regular drop crit", objective="reg-dc", criteria=["one"], delivery=False)
        commands.record(self.folder, "reg-dc", drop_criterion=["c1"], why="done", words="harmless")
        self.assertEqual(commands.status(self.folder, "reg-dc", remote=False)["state"], "closed")
        commands.open_(self.folder, text="Regular drop", objective="reg-drop", criteria=["one"], delivery=False)
        commands.drop(self.folder, "reg-drop", why="done")
        self.assertEqual(commands.status(self.folder, "reg-drop", remote=False)["state"], "dropped")

    def test_explicit_tab_role_in_folder_workspace_and_on_retry_and_follow_up(self):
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
        self.opened()

        challenger = commands.dispatch(self.folder, "layout", profile="scout-deep", title="challenge plan",
                                       spec="Challenge it.", tab_role="Challenger")
        self.assertEqual(self.orca()["titles"][f"term_{challenger['dispatch']}"],
                         "Challenger │ neon/med │ challenge plan")

        default_scout = commands.dispatch(self.folder, "layout", profile="scout-deep", title="read notes", spec="Read.")
        self.assertEqual(self.orca()["titles"][f"term_{default_scout['dispatch']}"],
                         "Scout (deep) │ neon/med │ read notes")

        ui_light = commands.dispatch(self.folder, "layout", profile="ui-light", title="sketch card",
                                     spec="Sketch it.", tab_role="Designer")
        self.assertEqual(self.orca()["titles"][f"term_{ui_light['dispatch']}"],
                         "Designer │ sonnet/high │ sketch card")
        self.finish(ui_light["task"], {"outcome": "succeeded", "commit": None, "summary": "sketched"})
        commands.accept(self.folder, "layout", ui_light["assignment"])

        ui_design = commands.dispatch(self.folder, "layout", profile="ui-design", title="draw the map",
                                      spec="Draw it.", tab_role="Designer")
        self.assertEqual(self.orca()["titles"][f"term_{ui_design['dispatch']}"],
                         "Designer │ opus/high │ draw the map")

        # Ledger stores tab_role, while status JSON and listing JSON omit it.
        folded = commands.fold(self.folder_entries())
        self.assertEqual(folded.assignments[challenger["assignment"]]["tab_role"], "Challenger")
        status_json = commands.status(self.folder, "layout", remote=False, typed=True)
        for rec in status_json["assignment_records"]:
            self.assertNotIn("tab_role", rec)
        for row in commands.listing(typed=True)["objectives"]:
            for item in row["unaccepted"]:
                self.assertNotIn("tab_role", item)

        # Retry after a lost start reply keeps the stored tab_role.
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", commands.dispatch, self.folder, "layout", profile="scout-deep",
                     title="retry challenge", spec="Retry.", tab_role="Challenger")
        recovered = commands.dispatch(self.folder, "layout", retry="a5")
        self.assertEqual(self.orca()["titles"][f"term_{recovered['dispatch']}"],
                         "Challenger │ neon/med │ retry challenge")

        # Follow-up keeps the parent's tab_role and refuses passing --tab-role.
        self.finish(challenger["task"], {"outcome": "succeeded", "summary": "done"})
        self.refused("follow_up_flags", commands.dispatch, self.folder, "layout",
                     follow_up=challenger["assignment"], spec="Next.", tab_role="Other")
        self.set_orca(delivery="reopened", follow_new_terminal=True,
                      follow_title="Layout a6 scout deep gemini 4 neon",
                      follow_effects=[{"kind": "terminal", "role": "agent", "action": "created", "id": "term_ctx_6"}])
        followed = commands.dispatch(self.folder, "layout", follow_up=challenger["assignment"],
                                     title="second challenge", spec="Check again.")
        follow_handle = self.orca()["workers"][followed["dispatch"]]["agentTerminalHandle"]
        self.assertEqual(self.orca()["titles"][follow_handle], "Challenger │ neon/med │ second challenge")
        self.assertEqual(commands.fold(self.folder_entries()).assignments[followed["assignment"]]["tab_role"], "Challenger")

    def test_seat_wordless_record_writes_add_criterion_before_met_so_every_durable_prefix_stays_open(self):
        commands.open_(self.folder, text="Seat prefix", objective="seat-prefix",
                       criteria=["only one"], delivery=False, seat=True)
        real_pwrite = os.pwrite
        calls = []

        def short_then_fail(fd, data, offset):
            calls.append(bytes(data))
            if len(calls) == 1:
                cut = data.index(b"\n") + 1
                return real_pwrite(fd, data[:cut], offset)
            raise OSError(errno.EIO, "simulated short write I/O error")

        with mock.patch("pod.log.os.pwrite", side_effect=short_then_fail):
            with self.assertRaises(OSError):
                commands.record(self.folder, "seat-prefix", met=["c1"], add_criterion=["keep open"], why="done")

        entries = log.read(log.path(f"folder-{PROJECT}", "seat-prefix"))
        folded = commands.fold(entries)
        self.assertFalse(folded.closed)
        self.assertEqual(folded.criteria["c1"]["state"], "open")
        self.assertEqual(folded.criteria["c2"]["state"], "open")
        self.assertEqual(folded.criteria["c2"]["text"], "keep open")

        # Full write succeeds with add_criterion recorded before met and no words attached.
        commands.open_(self.folder, text="Seat prefix ok", objective="seat-prefix-ok",
                       criteria=["only one"], delivery=False, seat=True)
        commands.record(self.folder, "seat-prefix-ok", met=["c1"], add_criterion=["keep open"], why="done")
        ok_entries = log.read(log.path(f"folder-{PROJECT}", "seat-prefix-ok"))
        self.assertEqual((ok_entries[-2]["id"], ok_entries[-2]["state"]), ("c2", "open"))
        self.assertEqual((ok_entries[-1]["id"], ok_entries[-1]["state"]), ("c1", "met"))
        self.assertNotIn("words", ok_entries[-1])
        self.assertEqual(commands.status(self.folder, "seat-prefix-ok", remote=False)["state"], "open")

    def test_seat_words_strip_before_truncation_and_refuse_whitespace(self):
        commands.open_(self.folder, text="Seat padded record", objective="seat-pad-rec",
                       criteria=["only one"], delivery=False, seat=True)
        for blank in ("", "   ", "\t\n  ", " " * 1005):
            with self.subTest(record_blank=repr(blank)):
                self.refused("seat_words_required", commands.record, self.folder, "seat-pad-rec",
                             met=["c1"], why="done", words=blank)
        commands.record(self.folder, "seat-pad-rec", met=["c1"], why="done",
                        words=(" " * 1000) + "j3w1: close this seat   ")
        rec_entry = log.read(log.path(f"folder-{PROJECT}", "seat-pad-rec"))[-1]
        self.assertEqual(rec_entry["words"], "j3w1: close this seat")

        commands.open_(self.folder, text="Seat padded drop", objective="seat-pad-drop",
                       criteria=["only one"], delivery=False, seat=True)
        for blank in ("", "   ", "\t\n  ", " " * 1005):
            with self.subTest(drop_blank=repr(blank)):
                self.refused("seat_words_required", commands.drop, self.folder, "seat-pad-drop",
                             why="retire", words=blank)
        commands.drop(self.folder, "seat-pad-drop", why="retire",
                      words=(" " * 1000) + "Director: retire seat   ")
        drop_entry = log.read(log.path(f"folder-{PROJECT}", "seat-pad-drop"))[-1]
        self.assertEqual(drop_entry["words"], "Director: retire seat")

        commands.open_(self.folder, text="Seat long words", objective="seat-long",
                       criteria=["only one"], delivery=False, seat=True)
        commands.record(self.folder, "seat-long", met=["c1"], why="done",
                        words="   " + ("x" * 1200) + "   ")
        self.assertEqual(log.read(log.path(f"folder-{PROJECT}", "seat-long"))[-1]["words"], "x" * 1000)

    def test_record_words_attach_only_to_seat_criterion_closing_last_open(self):
        # Non-seat Git objective: words stay on the decision fact only, never on the criterion entry.
        commands.open_(self.repo, text="Git work", objective="git-nonseat", criteria=["done"])
        commands.record(self.repo, "git-nonseat", met=["c1"], decision="ship it",
                        words="j3w1: approved", why="verified")
        git_entries = self.entries("git-nonseat")
        c1_entry = next(row for row in git_entries if row.get("kind") == "criterion" and row.get("state") == "met")
        dec_entry = next(row for row in git_entries if row.get("fact") == "decision")
        self.assertNotIn("words", c1_entry)
        self.assertEqual(dec_entry["words"], "j3w1: approved")

        # Non-seat folder objective: same rule.
        commands.open_(self.folder, text="Folder work", objective="folder-nonseat",
                       criteria=["done"], delivery=False)
        commands.record(self.folder, "folder-nonseat", met=["c1"], decision="finished",
                        words="j3w1: approved", why="verified")
        folder_entries = log.read(log.path(f"folder-{PROJECT}", "folder-nonseat"))
        fc1 = next(row for row in folder_entries if row.get("kind") == "criterion" and row.get("state") == "met")
        fdec = next(row for row in folder_entries if row.get("fact") == "decision")
        self.assertNotIn("words", fc1)
        self.assertEqual(fdec["words"], "j3w1: approved")

        # Seat objective: non-closing criterion gets no words; only the closing criterion gets words.
        commands.open_(self.folder, text="Seat two", objective="seat-two",
                       criteria=["first", "second"], delivery=False, seat=True)
        commands.record(self.folder, "seat-two", met=["c1"], decision="keep going",
                        words="j3w1: keep going", why="part 1")
        two_entries = log.read(log.path(f"folder-{PROJECT}", "seat-two"))
        s_c1 = next(row for row in two_entries if row.get("kind") == "criterion" and row.get("state") == "met")
        s_dec = next(row for row in two_entries if row.get("fact") == "decision")
        self.assertNotIn("words", s_c1)
        self.assertEqual(s_dec["words"], "j3w1: keep going")
        commands.record(self.folder, "seat-two", met=["c2"], why="part 2", words="j3w1: close seat")
        self.assertEqual(log.read(log.path(f"folder-{PROJECT}", "seat-two"))[-1]["words"], "j3w1: close seat")

        # Batched closure on a two-criterion seat attaches words only to the entry closing the last open criterion.
        commands.open_(self.folder, text="Seat batch", objective="seat-batch",
                       criteria=["first", "second"], delivery=False, seat=True)
        commands.record(self.folder, "seat-batch", met=["c1"], drop_criterion=["c2"],
                        why="done", words="j3w1: close batch")
        batch_entries = log.read(log.path(f"folder-{PROJECT}", "seat-batch"))
        self.assertNotIn("words", batch_entries[-2])
        self.assertEqual(batch_entries[-1]["words"], "j3w1: close batch")

        # Trailing mixed or duplicate rows after the 1->0 closing entry carry no words.
        commands.open_(self.folder, text="Seat trailing", objective="seat-trailing",
                       criteria=["first", "second"], delivery=False, seat=True)
        commands.record(self.folder, "seat-trailing", met=["c1"], drop_criterion=["c2", "c1"],
                        why="done", words="authorized")
        trailing_entries = log.read(log.path(f"folder-{PROJECT}", "seat-trailing"))[-3:]
        self.assertEqual([(row["id"], row["state"]) for row in trailing_entries],
                         [("c1", "met"), ("c2", "dropped"), ("c1", "dropped")])
        self.assertNotIn("words", trailing_entries[0])
        self.assertEqual(trailing_entries[1]["words"], "authorized")
        self.assertNotIn("words", trailing_entries[2])

        commands.open_(self.folder, text="Seat dup met", objective="seat-dup-met",
                       criteria=["only"], delivery=False, seat=True)
        commands.record(self.folder, "seat-dup-met", met=["c1", "c1"], why="done", words="authorized")
        dup_entries = log.read(log.path(f"folder-{PROJECT}", "seat-dup-met"))[-2:]
        self.assertEqual(dup_entries[0]["words"], "authorized")
        self.assertNotIn("words", dup_entries[1])

    def test_remet_closing_criterion_on_already_closed_seat_preserves_stored_words(self):
        commands.open_(self.folder, text="Seat closed", objective="seat-closed",
                       criteria=["only"], delivery=False, seat=True)
        commands.record(self.folder, "seat-closed", met=["c1"], why="done", words="j3w1: close seat")
        self.assertEqual(commands.status(self.folder, "seat-closed", remote=False)["state"], "closed")

        # Re-meeting the closing criterion on an already-closed seat needs no words and preserves stored words.
        commands.record(self.folder, "seat-closed", met=["c1"], why="re-verified without words")
        after_wordless = log.read(log.path(f"folder-{PROJECT}", "seat-closed"))
        self.assertNotIn("words", after_wordless[-1])
        self.assertEqual(commands.fold(after_wordless).criteria["c1"]["words"], "j3w1: close seat")

        # Passing different --words on a later re-met does not attach to the criterion or replace its stored words.
        commands.record(self.folder, "seat-closed", met=["c1"], why="re-verified with words",
                        words="replacement words")
        after_words = log.read(log.path(f"folder-{PROJECT}", "seat-closed"))
        self.assertNotIn("words", after_words[-1])
        self.assertEqual(commands.fold(after_words).criteria["c1"]["words"], "j3w1: close seat")

    def test_status_by_id_finds_folder_objective_from_outside_its_workspace(self):
        self.opened()
        worker = commands.dispatch(self.folder, "layout", profile="scout", title="look", spec="Look.")
        stray = self.tmp / "stray"
        stray.mkdir()
        other_project = "22222222-3333-4444-5555-666666666666"
        other_folder = (self.tmp / "other-folder").resolve()
        other_folder.mkdir()
        other_row = {"id": "folder:o-1", "repoId": other_project, "path": str(other_folder),
                     "address": "folder:o-1", "instanceId": "io-1"}
        self.set_orca(
            folders=[self.row("f-1", "i-1"), self.row("f-2", "i-2"), other_row],
            repos={PROJECT: "folder", other_project: "folder"},
            terminals={**self.orca()["terminals"], "term_other": "folder:o-1"},
        )

        # While the folder workspace still exists, status --objective from anywhere outside it refuses
        # with folder_binding_mismatch, under the same rule as drop.
        for label, cwd, handle in (
            ("git", self.repo, "term_a"),
            ("stray", stray, "term_a"),
            ("sibling", self.folder, "term_b"),
            ("other_folder", other_folder, "term_other"),
        ):
            with self.subTest(live_from=label):
                self.terminal(handle)
                refusal = self.refused("folder_binding_mismatch", commands.status, cwd, "layout", remote=False)
                self.assertIn("pod status", refusal.fix)
                self.refused("folder_binding_mismatch", commands.status, cwd, "layout", remote=True)

        # If Orca cannot answer for the bound workspace, status refuses with orca_unknown (never bypasses).
        real = orca.call

        def silent(*args, **options):
            if args[:4] == ("worktree", "show", "--worktree", self.address):
                raise PodError("orca_unknown", "no answer", fix="repeat")
            return real(*args, **options)

        with mock.patch("pod.orca.call", side_effect=silent):
            self.refused("orca_unknown", commands.status, stray, "layout", remote=False)
            self.refused("orca_unknown", commands.status, self.repo, "layout", remote=False)

        # Once Orca no longer lists the folder workspace, status finds it by id from anywhere.
        self.set_orca(folders=[self.row("f-2", "i-2"), other_row])
        for label, cwd, handle in (
            ("git", self.repo, "term_b"),
            ("stray", stray, "term_b"),
            ("sibling", self.folder, "term_b"),
            ("other_folder", other_folder, "term_other"),
        ):
            with self.subTest(orphaned_from=label):
                self.terminal(handle)
                shown = commands.status(cwd, "layout", remote=False, typed=True)
                self.assertEqual(shown["objective"], "layout")
                self.assertEqual(shown["workspace_id"], self.address)
                self.assertEqual(shown["state"], "open")
                self.assertEqual(shown["assignment_records"][0]["assignment"], worker["assignment"])
                live_shown = commands.status(cwd, "layout", remote=True)
                self.assertIn("a1 investigate running", live_shown["assignments"][0])

        # A reused address with a different instance also proves the original workspace gone.
        self.set_orca(folders=[self.row("f-1", "i-9"), self.row("f-2", "i-2"), other_row])
        self.terminal("term_b")
        reused_shown = commands.status(stray, "layout", remote=False)
        self.assertEqual((reused_shown["objective"], reused_shown["workspace_id"], reused_shown["state"]),
                         ("layout", self.address, "open"))

        # Unknown id still refuses with objective_unknown.
        self.refused("objective_unknown", commands.status, stray, "nothing", remote=False)
        self.refused("objective_unknown", commands.status, self.repo, "nothing", remote=False)

        # Ambiguous id across two folder projects refuses with objective_unclear.
        with log.writer(log.path("folder-second", "layout"), create=True) as writer:
            writer.append({"kind": "objective", "id": "layout", "repository": "folder-second", "worktree": "/w",
                           "source": {"kind": "text", "text": "other"}, "workspace_kind": "folder",
                           "workspace_id": "folder:z", "workspace_instance_id": "i-z", "delivery": "none"})
        self.refused("objective_unclear", commands.status, stray, "layout", remote=False)
        self.refused("objective_unclear", commands.status, self.repo, "layout", remote=False)

        # Caller's own Git objective still wins over a same-id folder objective.
        repository, _ = commands.gitio.repository(self.repo)
        with log.writer(log.path(repository, "layout"), create=True) as writer:
            writer.append({"kind": "objective", "id": "layout", "repository": repository, "worktree": str(self.repo),
                           "source": {"kind": "text", "text": "git layout"}, "target": "main", "branch": "work",
                           "pr": None})
        git_shown = commands.status(self.repo, "layout", remote=False)
        self.assertEqual(git_shown["source"], "git layout")
        self.assertNotIn("workspace_id", git_shown)

    def test_two_call_start_recovery_and_refusal_in_folder_workspace(self):
        self.opened()
        # 1. Refused task-create voids assignment with no Task or worker.
        self.set_orca(create_refuses="invalid_argument")
        self.refused("invalid_argument", commands.dispatch, self.folder, "layout",
                     profile="ui-design", title="create refused", spec="Draw.", paths_=["map"])
        self.assertEqual(self.orca()["tasks"], {})
        self.assertEqual(self.orca()["starts"], 0)

        # 2. Refused worker-start voids assignment and sets the unused Task to failed.
        self.set_orca(create_refuses=None, start_refuses="worktree_not_found")
        self.refused("worktree_not_found", commands.dispatch, self.folder, "layout",
                     profile="ui-design", title="start refused", spec="Draw.", paths_=["map"])
        self.assertEqual(self.orca()["tasks"]["task_1"]["status"], "failed")
        self.assertEqual(self.orca()["starts"], 0)

        # 3. Lost reply to task-create -> retry voids as start_not_recorded and fails the unused Task.
        self.set_orca(start_refuses=None, lose_create_reply=True)
        self.refused("orca_unknown", commands.dispatch, self.folder, "layout",
                     profile="ui-design", title="lost create", spec="Draw.", paths_=["map"])
        self.assertEqual(self.orca()["tasks"]["task_2"]["status"], "ready")
        self.refused("paths_overlap", commands.dispatch, self.folder, "layout",
                     profile="ui-design", title="blocked", spec="Draw.", paths_=["map"])
        settled3 = commands.dispatch(self.folder, "layout", retry="a3")
        self.assertTrue(settled3["void"])
        self.assertEqual(self.orca()["tasks"]["task_2"]["status"], "failed")
        self.assertEqual(self.orca()["starts"], 0)

        # 4. Stop between task-create and worker-start -> retry voids as start_not_recorded and fails the unused Task.
        self.set_orca(fail="worker-start")
        self.refused("orca_unknown", commands.dispatch, self.folder, "layout",
                     profile="ui-design", title="stopped between", spec="Draw.", paths_=["map"])
        self.assertEqual(self.orca()["tasks"]["task_3"]["status"], "ready")
        settled4 = commands.dispatch(self.folder, "layout", retry="a4")
        self.assertTrue(settled4["void"])
        self.assertEqual(self.orca()["tasks"]["task_3"]["status"], "failed")
        self.assertEqual(self.orca()["starts"], 0)

        # 5. Lost reply to worker-start -> retry recovers the exact one worker, no rename call, no note.
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", commands.dispatch, self.folder, "layout",
                     profile="ui-design", title="lost start", spec="Draw.", paths_=["map"])
        self.assertEqual(self.orca()["starts"], 1)
        recovered = commands.dispatch(self.folder, "layout", retry="a5")
        self.assertEqual((recovered["task"], recovered["dispatch"]), ("task_4", "ctx_4"))
        self.assertEqual(self.orca()["starts"], 1)
        self.assertEqual(self.orca()["titles"][f"term_{recovered['dispatch']}"], "Designer │ opus/high │ lost start")
        self.assertEqual(self.orca().get("rename_calls", []), [])
        self.assertNotIn("note", recovered)
        self.finish("task_4", {"outcome": "succeeded"})
        commands.accept(self.folder, "layout", "a5", discarded=True)

        # 6. Doubt in folder workspace (Task already dispatched while start request absent) stays start_unknown.
        self.set_orca(lose_create_reply=True)
        self.refused("orca_unknown", commands.dispatch, self.folder, "layout",
                     profile="ui-design", title="doubt", spec="Draw.", paths_=["map"])
        native = self.orca()
        native["tasks"]["task_5"]["status"] = "dispatched"
        self.set_orca(tasks=native["tasks"])
        self.refused("start_unknown", commands.dispatch, self.folder, "layout", retry="a6")
        self.assertEqual(self.orca()["tasks"]["task_5"]["status"], "dispatched")
        # Receipt-bound confirmation accepts missing request (None) only with matching digest;
        # a different request line or a receiptless Git lookup still refuses.
        a6 = commands.fold(self.folder_entries()).assignments["a6"]
        fake_task = {"status": "ready", "report": None, "packet": a6["packet"], "request": None}
        self.assertTrue(commands._unused_task_confirmed("task_5", a6, {"task_5": fake_task}, [], from_receipt=True))
        self.assertFalse(commands._unused_task_confirmed("task_5", a6, {"task_5": fake_task}, [], from_receipt=False))
        wrong_req = {**fake_task, "request": "00000000-0000-0000-0000-000000000000"}
        self.assertFalse(commands._unused_task_confirmed("task_5", a6, {"task_5": wrong_req}, [], from_receipt=True))

