import contextlib
import io
import json
import os
from unittest.mock import patch

from pod import cli, commands, orca
from pod.errors import PodError
from tests.core.support import CoreCase, ROUTES


class NowTests(CoreCase):
    """Five commands end with the objective's state and its next step, as one field that `--json` carries too."""

    def pod(self, *argv) -> dict:
        out, here = io.StringIO(), os.getcwd()
        os.chdir(self.repo)
        try:
            with contextlib.redirect_stdout(out):
                code = cli.main([*argv, "--json"])
        finally:
            os.chdir(here)
        reply = json.loads(out.getvalue())
        self.assertEqual(code, 0, reply)
        return reply

    def now(self, *argv) -> str:
        reply = self.pod(*argv)
        self.assertEqual(list(reply)[-1], "now", "a reply ends with it")
        return reply["now"]

    def test_open(self):
        self.assertEqual(self.now("open", "--text", "Make it", "--criterion", "it works"),
                         "open; next: prove c1 and record each with `pod record --met`, then get the person's merge "
                         "authorization (`pod record --authorize --words`), then push and `pod deliver`")

    def test_dispatch(self):
        self.opened()
        ask = ("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.assertEqual(self.now(*ask), "open; next: end your turn; Orca wakes you when a1 reports")
        self.finish("task_1", {"outcome": "succeeded"})
        self.assertEqual(self.now(*ask), "open; next: `pod accept a1`, then end your turn; Orca wakes you when a2 reports")

    def test_accept(self):
        self.project("schema: pod-project/v1\nreview: required\n")
        self.opened()
        started = commands.dispatch(self.repo, None, role="implement", title="write", spec="Do it.")
        commit = self.commit({"src/a.py": "a\n"})
        self.finish(started["task"], {"outcome": "succeeded", "commit": commit})
        self.assertIn("next: dispatch a review of the changed paths (1 uncovered), then prove c1 ",
                      self.now("accept", "a1", "--integrated", commit))

    def test_accept_of_a_failed_review_names_the_findings_and_at_the_cap_the_ways_on(self):
        self.project("schema: pod-project/v1\nreview: required\n")
        self.opened()
        wrong = [{"path": "src/a.py", "required": True, "text": "wrong", "basis": "a"}]
        for number, says in ((1, "with a1.1 corrected and committed, dispatch a review of the changed paths (1 uncovered)"),
                             (2, "no further review yet (review_cap): split the job")):
            self.commit({"src/a.py": f"{number}\n"})
            started = commands.dispatch(self.repo, None, role="review", title="review", spec="Review it.",
                                        route="codex/sol/high", reason="test")
            self.finish(started["task"], {"outcome": "succeeded", "verdict": "fail", "findings": wrong})
            self.assertIn(says, self.now("accept", started["assignment"]))

    def test_record(self):
        self.opened()
        self.assertTrue(self.now("record", "--wait", "issue:12").startswith("open, waiting for issue:12; next: prove c1"))
        self.assertNotIn("waiting", self.now("record", "--clear-wait", "issue:12"))
        (self.repo / "left.txt").write_text("x\n")
        self.assertTrue(self.now("record", "--note", "n").startswith("open; next: commit or remove 1 uncommitted paths, then prove"))
        (self.repo / "left.txt").unlink()
        self.assertTrue(self.now("record", "--met", "c1", "--why", "seen").startswith("open; next: get the person's"))
        self.assertEqual(self.now("record", "--authorize", "--words", "go"), "open; next: push and `pod deliver`")

    def test_record_that_closes_the_objective(self):
        self.opened(delivery=False)
        self.assertIn("next: prove c1", self.now("record", "--note", "n"))
        self.assertEqual(self.now("record", "--met", "c1", "--why", "seen"), "closed")

    def test_resume(self):
        self.opened()
        commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        self.assertEqual(self.now("resume"), "open; next: end your turn; Orca wakes you when a1 reports")

    def test_after_the_merge_only_the_late_criteria_remain(self):
        from pod import gate
        self.opened("it works", "it runs")
        self.commit({"src/a.py": "a\n"})
        commands.record(self.repo, None, met=["c1"], why="seen", after_merge=["c2"], authorize=True, words="go")
        self.assertEqual(self.now("record", "--note", "n"), "open; next: push and `pod deliver`")
        self.pull_request()
        gate.deliver(self.repo, None)
        self.assertEqual(self.now("record", "--note", "merged"),
                         "open; next: prove c2 and record each with `pod record --met`, then `pod deliver`")

    def test_a_criterion_proved_after_the_merge_still_owes_the_issue_its_update(self):
        from pod import gate
        self.issue(5, "Widget", "- [ ] it works\n- [ ] it runs\n")
        commands.open_(self.repo, source="5", objective="widget")
        self.commit({"src/a.py": "a\n"})
        commands.record(self.repo, None, met=["c1"], why="seen", after_merge=["c2"], authorize=True, words="go")
        self.pull_request()
        gate.deliver(self.repo, None)
        self.assertTrue(self.now("record", "--met", "c2", "--why", "seen").startswith("closed; next: `pod deliver`, which updates"))
        self.assertTrue(self.now("resume").startswith("closed; next: `pod deliver`, which updates"))
        gate.deliver(self.repo, None)
        self.assertNotIn("- [ ]", self.gh()["issues"]["5"]["body"])
        self.assertEqual(self.now("resume"), "closed")

    def test_an_objective_that_ended_shows_only_its_state(self):
        for name, state in (("closed", "closed"), ("dropped", "dropped")):
            with self.subTest(name):
                commands.open_(self.repo, text=name, objective=name, criteria=["x"], delivery=False)
                commands.dispatch(self.repo, name, role="investigate", title="look", spec="Look.")
                if name == "dropped":
                    commands.drop(self.repo, name, why="not needed")
                else:                                      # its worker still runs: the reply lists that, `now` claims nothing
                    reply = self.pod("record", "-o", name, "--met", "c1", "--why", "seen")
                    self.assertIn("still running", reply["cleanup"]["kept"][0])
                    self.assertEqual(reply["now"], state)
                self.assertEqual(self.now("resume", "-o", name), state)

    def test_a_withdrawn_authorization_is_named_whoever_may_authorize(self):
        self.write_routes(ROUTES + "merge_authorization: coordinator\n")
        self.opened()
        self.commit({"src/a.py": "a\n"})
        self.assertEqual(self.now("record", "--met", "c1", "--why", "seen"), "open; next: push and `pod deliver`")
        self.assertEqual(self.now("record", "--withdraw", "--words", "stop"),
                         "open; next: get the person's merge authorization (`pod record --authorize --words`), then push and `pod deliver`")

    def test_a_new_commit_after_a_merge_is_a_new_delivery(self):
        from pod import gate
        self.opened("it works", "it runs")
        self.commit({"src/a.py": "a\n"})
        commands.record(self.repo, None, met=["c1"], why="seen", after_merge=["c2"], authorize=True, words="go")
        self.pull_request()
        gate.deliver(self.repo, None)
        self.commit({"src/b.py": "b\n"})
        self.assertTrue(self.now("record", "--note", "n").endswith(
            "then get the person's merge authorization (`pod record --authorize --words`), then push and `pod deliver`"))

    def test_a_ready_check_that_has_not_run_comes_before_the_review(self):
        self.project("schema: pod-project/v1\nreview: required\nready_check: test ! -e broken\n")
        self.opened()
        self.commit({"src/a.py": "a\n"})
        self.assertTrue(self.now("record", "--note", "n").startswith(
            "open; next: run `pod record --objective widget --check 'test ! -e broken'`"))
        self.assertTrue(self.now("record", "--check", "test ! -e broken").startswith("open; next: dispatch a review"))

    def test_a_worker_orca_does_not_list_is_named(self):
        self.opened()
        commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        self.set_orca(workers={})
        self.assertEqual(self.now("record", "--note", "n"), "open; next: find a1 with `pod status`, Orca does not list it")

    def test_a_task_typed_and_not_submitted_is_not_waited_for(self):
        self.opened()
        self.withheld()
        self.refused("task_not_submitted", commands.dispatch, self.repo, None, role="investigate", title="look", spec="Look.")
        self.assertEqual(self.now("record", "--note", "n"),
                         f"open; next: for a1, typed and not submitted: {commands._not_submitted_step('a1')}")

    def test_a_read_that_fails_never_undoes_a_command_that_acted(self):
        self.opened()
        commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        with patch.object(orca, "workers", side_effect=PodError("orca_unknown", "no answer", fix="retry")):
            self.assertEqual(self.now("record", "--note", "kept"), "open; next: run `pod status`; a read failed (orca_unknown)")
        self.assertEqual(self.entries("widget")[-1]["note"], "kept")

    def test_a_target_that_is_not_here_is_named_and_not_taken_as_reviewed(self):
        self.opened()
        self.git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertTrue(self.now("record", "--note", "n").startswith("open; next: fetch main, which is not in this checkout"))

    def test_a_lost_start_is_read_back_first(self):
        self.opened()
        with patch.object(orca, "start", side_effect=PodError("orca_unknown", "no answer", fix="retry")):
            self.refused("orca_unknown", commands.dispatch, self.repo, None, role="investigate", title="look", spec="Look.")
        self.assertEqual(self.now("record", "--note", "n"), "open; next: `pod dispatch --retry a1`")

    def test_what_ce_dev_reads_keeps_its_fields(self):
        """Pinned key by key: a reader refuses a field it does not know."""
        self.write_routes(ROUTES.replace("preferred: claude/opus/high", "preferred: codex/sol/high"))
        self.opened()
        self.commit({"src/a.py": "a\n"})
        self.assertEqual(set(self.pod("status", "--local")),
                         {"objective", "state", "source", "target", "branch", "run", "pr", "criteria", "review_rounds",
                          "pending_decisions", "decisions", "candidate", "gate", "assignment_records", "events",
                          "coordinator_refusals", "waits"})
        listed = self.pod("status", "--all")
        self.assertEqual(set(listed), {"schema", "objectives", "coordinator_refusals"})
        self.assertEqual(set(listed["objectives"][0]),
                         {"objective", "repository", "worktree", "branch", "run", "pr", "target", "opened", "unaccepted",
                          "assignment_records", "events"})
        self.assertEqual(set(self.pod("config")),
                         {"path", "capabilities", "status", "enabled", "preferred", "pinned", "merge_authorization",
                          "review_cap", "review_auto_round", "review_agents", "paused_agents", "soft_drained_agents",
                          "role_holds", "max_active_workers", "max_active_workers_by_role", "default_profiles", "profiles",
                          "authorization_verifier"})
        for role in ("implement", "review"):
            self.assertEqual(set(self.pod("dispatch", "--dry-run", "--role", role)),
                             {"dry_run", "pass", "ok", "role", "profile", "mcp", "route", "wire", "author_families",
                              "review_independence", "paused_agents", "soft_drained_agents", "role_holds",
                              "excluded_agents", "trace"})
