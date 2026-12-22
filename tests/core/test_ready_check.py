import shlex
from unittest.mock import patch

from pod import cli, commands, gitio
from pod.errors import PodError
from tests.core.support import CoreCase

READY = "test ! -e broken"
RULES = f"schema: pod-project/v1\nreview: required\nready_check: {READY}\n"


class ReadyCheckTests(CoreCase):
    """No review starts until the project's own check, run by Pod, passed on the candidate's tree."""

    def ready(self, rules: str = RULES) -> None:
        self.project(rules)
        self.opened()

    def ask(self, **options) -> dict:
        return commands.dispatch(self.repo, None, role="review", title="review", spec="Review it.", route="codex/sol/high",
                                 reason="test review", **options)

    def assert_refused(self, says: str, **options):
        before = len(self.entries("widget"))
        caught = self.refused("ready_check", self.ask, **options)
        self.assertIn(says, str(caught))
        self.assertIn(f"pod record --objective widget --check {shlex.quote(READY)}", caught.fix)
        self.assertEqual(len(self.entries("widget")), before)           # nothing was started or recorded
        preview = self.ask(dry_run=True, **options)
        self.assertEqual((preview["ok"], preview["refused"]["code"]), (False, "ready_check"))

    def test_a_review_waits_for_a_passing_check_on_its_exact_tree(self):
        self.ready()
        first = self.commit({"src/a.py": "a\n"})
        self.assert_refused("has not run")
        commands.record(self.repo, None, check="true")                  # another command proves nothing about this one
        self.assert_refused("has not run")
        commands.record(self.repo, None, check=READY)
        self.assertTrue(self.ask(dry_run=True)["ok"])
        self.assertIn("assignment", self.ask())
        self.commit({"src/a.py": "b\n"})
        self.assert_refused("has not run")                              # the check passed on another tree
        self.assertIn("assignment", self.ask(commit=first))             # and still holds for the one it ran on

    def test_the_latest_run_on_a_tree_decides(self):
        self.ready()
        self.commit({"src/a.py": "a\n", ".gitignore": "broken\n"})
        commands.record(self.repo, None, check=READY)
        (self.repo / "broken").touch()                                  # an ignored file: the same clean tree, another outcome
        commands.record(self.repo, None, check=READY)
        self.assert_refused("exited 1")
        (self.repo / "broken").unlink()
        commands.record(self.repo, None, check=READY)
        self.assertIn("assignment", self.ask())

    def test_a_failed_check_refuses_until_the_corrected_commit_passes(self):
        self.ready()
        self.commit({"src/a.py": "a\n", "broken": "x\n"})
        commands.record(self.repo, None, check=READY)
        self.assert_refused("exited 1")
        self.commit({"broken": None})
        commands.record(self.repo, None, check=READY)
        self.assertIn("assignment", self.ask())
        self.assertEqual(self.entries("widget")[-1]["kind"], "assignment")

    def test_a_check_on_uncommitted_work_does_not_count(self):
        self.ready()
        self.commit({"src/a.py": "a\n"})
        (self.repo / "src/a.py").write_text("b\n")
        commands.record(self.repo, None, check=READY)
        self.assert_refused("has not run")

    def test_a_check_a_worker_reported_does_not_count(self):
        self.ready()
        self.implement({"src/a.py": "a\n"}, checks=[{"command": READY, "exit": 0}])
        self.assertEqual([fact["source"] for fact in self.entries("widget") if fact.get("fact") == "check"], ["reported by a1"])
        self.assert_refused("has not run")

    def test_the_rule_is_the_target_branchs_as_it_is_now(self):
        self.ready("schema: pod-project/v1\nreview: required\n")
        self.commit({"src/a.py": "a\n"})
        self.git(self.repo, "switch", "-q", "main")
        self.commit({".pod/config.yaml": RULES}, "name a ready check")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        self.git(self.repo, "update-ref", "refs/remotes/origin/main", "work~1")     # this clone has not seen it yet
        self.refused("ready_check", self.ask)

    def test_a_remote_that_never_answers_leaves_the_last_known_rule(self):
        self.ready()
        self.commit({"src/a.py": "a\n"})
        with patch.object(gitio, "fetch", side_effect=PodError("git_unavailable", "git fetch did not complete", fix="retry")):
            self.assert_refused("has not run")
            commands.record(self.repo, None, check=READY)
            self.assertIn("assignment", self.ask())

    def test_the_fix_line_records_on_the_objective_that_was_refused(self):
        self.ready("schema: pod-project/v1\nreview: required\nready_check: test $(echo \"it's\" | wc -c) -gt 1 && test ! -e broken\n")
        commands.open_(self.repo, text="Another", objective="another", criteria=["x"])        # two open in one worktree
        self.commit({"src/a.py": "a\n"})
        ask = dict(role="review", title="review", spec="Review it.", route="codex/sol/high", reason="test review")
        words = shlex.split(self.refused("ready_check", commands.dispatch, self.repo, "widget", **ask).fix.split("`")[1])
        args = cli.parser().parse_args(words[1:])
        commands.record(self.repo, args.objective, check=args.check)
        self.assertIn("assignment", commands.dispatch(self.repo, "widget", **ask))

    def test_a_candidate_cannot_drop_the_rule(self):
        self.ready()
        self.commit({"src/a.py": "a\n", ".pod/config.yaml": "schema: pod-project/v1\nreview: none\n"})
        self.assert_refused("has not run")

    def test_a_project_that_names_none_reviews_as_before(self):
        for rules in (None, "schema: pod-project/v1\nreview: required\n"):
            with self.subTest(rules=rules):
                if rules:
                    self.project(rules)
                commands.open_(self.repo, text="Make it", objective="with" if rules else "without", criteria=["x"])
                name = "with" if rules else "without"
                self.commit({"src/a.py": f"{name}\n"})
                started = commands.dispatch(self.repo, name, role="review", title="review", spec="Review it.",
                                            route="codex/sol/high", reason="test review")
                self.assertNotIn("note", started)

    def test_other_roles_need_no_check(self):
        self.ready()
        for role in ("implement", "investigate"):
            commands.dispatch(self.repo, None, role=role, title=role, spec="Do it.")

    def test_a_rule_that_cannot_be_read_is_named_and_does_not_stop_its_own_repair(self):
        for ready in ("", "\n- one\n- two", " " + "x" * 300):
            with self.subTest(ready=ready[:12]):
                self.project(f"schema: pod-project/v1\nreview: required\nready_check:{ready}\n")
                name = f"o{len(ready)}"
                commands.open_(self.repo, text="Repair the rule", objective=name, criteria=["x"])
                self.commit({"src/a.py": f"{name}\n"})
                ask = dict(role="review", title="review", spec="Review it.", route="codex/sol/high", reason="test review")
                self.assertIn("no ready check was applied", commands.dispatch(self.repo, name, dry_run=True, **ask)["note"])
                started = commands.dispatch(self.repo, name, **ask)
                self.assertIn("ready_check must be one command", started["note"])
                self.assertIn("no ready check was applied", started["note"])
