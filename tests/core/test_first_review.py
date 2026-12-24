from unittest.mock import patch

from pod import commands, gitio
from tests.core.support import CoreCase, ROUTES
from tests.support import ROOT

PROFILES = ("profiles:\n  review-fast: review claude/opus/high\n  review-deep: review codex/sol/high\n"
            "default_profiles:\n  review: review-fast\nreview_agents: [codex, claude]\n")


class FirstReviewTests(CoreCase):
    """What Pod asks and decides when a review is dispatched: the size of the job and the depth of the review."""

    def setUp(self):
        super().setUp()
        self.write_routes(ROUTES + PROFILES)

    def ask(self, **options) -> dict:
        return commands.dispatch(self.repo, None, role="review", title="review", spec="Review it.", **options)

    def files(self, count: int, text: str = "a\n") -> str:
        return self.commit({f"src/f{index}.py": text for index in range(count)})

    def finish_review(self, started: dict, verdict: str = "pass", findings: tuple = ()) -> dict:
        self.finish(started["task"], {"outcome": "succeeded", "verdict": verdict, "findings": list(findings)})
        return commands.accept(self.repo, None, started["assignment"])


class JobSizeTests(FirstReviewTests):
    def test_five_files_pass_without_a_reason_and_the_reply_names_the_count(self):
        self.opened()
        self.files(5)
        self.assertEqual(self.ask()["changed_files"], 5)

    def test_six_files_are_refused_and_nothing_is_recorded(self):
        self.opened()
        self.files(6)
        before = len(self.entries("widget"))
        for reason in (None, "  "):
            caught = self.refused("many_files", self.ask, reason=reason)
            self.assertIn("changes 6 files", str(caught))
            self.assertIn("split the job", caught.fix)
            self.assertIn("--reason", caught.fix)
        self.refused("many_files", self.ask, paths_=["src/f0.py"])       # limiting the review does not make the job smaller
        self.assertEqual(len(self.entries("widget")), before)

    def test_six_files_with_a_reason_pass_and_the_reason_is_recorded_with_that_dispatch(self):
        self.opened()
        self.files(6)
        started = self.ask(reason="one rename across its callers")
        self.assertEqual(started["changed_files"], 6)
        row = self.entries("widget")[-2]
        self.assertEqual((row["id"], row["size_reason"]), (started["assignment"], "one rename across its callers"))
        self.assertNotIn("reason", row)

    def assert_reasons(self, expected: dict, **options) -> None:
        """The preview, the reply and the recorded assignment name the same fields."""
        preview, started = self.ask(dry_run=True, **options), self.ask(**options)
        row = next(entry for entry in self.entries("widget") if entry.get("id") == started["assignment"])
        for shown in (preview, started, row):
            self.assertEqual({key: shown[key] for key in ("reason", "size_reason") if key in shown}, expected)

    def test_many_files_on_a_route_of_the_profile_record_only_a_size_reason(self):
        self.opened()
        self.files(6)
        self.assert_reasons({"size_reason": "one rename"}, profile="review-fast", reason="one rename")

    def test_many_files_on_a_route_of_another_profile_record_only_a_size_reason(self):
        self.opened()
        self.files(6)
        self.assert_reasons({"size_reason": "one rename"}, profile="review-fast", route="codex/sol/high", reason="one rename")

    def test_many_files_on_a_route_outside_every_profile_record_both_reasons(self):
        self.write_routes(ROUTES + PROFILES.replace("codex/sol/high", "claude/opus/high"))
        self.opened()
        self.files(6)
        self.assert_reasons({"size_reason": "one rename", "reason": "one rename"},
                            profile="review-fast", route="codex/sol/high", reason="one rename")

    def test_few_files_with_a_reason_record_it_as_before(self):
        self.opened()
        self.files(5)
        self.assert_reasons({"reason": "a second look"}, profile="review-fast", route="codex/sol/high", reason="a second look")

    def test_a_correction_review_is_never_asked(self):
        self.opened()
        self.files(6)
        self.finish_review(self.ask(reason="belongs together"), "fail",
                           [{"path": "src/f0.py", "required": True, "text": "wrong"}])
        self.files(9, "b\n")
        started = self.ask()
        self.assertNotIn("changed_files", started)
        self.assertEqual(self.entries("widget")[-2]["corrects"], ["a1.1"])

    def test_a_later_review_that_corrects_nothing_is_not_asked_either(self):
        self.opened()
        self.files(2)
        self.finish_review(self.ask())
        self.files(9, "b\n")
        self.assertNotIn("changed_files", self.ask())

    def test_an_attempt_that_reviewed_nothing_leaves_the_next_one_the_first(self):
        for name, settle in (("refused", {"refused": True}), ("discarded", {"discarded": True})):
            with self.subTest(name):
                commands.open_(self.repo, text=name, objective=name, criteria=["x"])
                self.commit({f"src/{name}{index}.py": "a\n" for index in range(2)})
                asked = dict(role="review", title="review", spec="Review it.", reason="small")
                started = commands.dispatch(self.repo, name, **asked)
                state = self.orca()
                state["workers"][started["dispatch"]]["workerState"] = "stopped"
                self.set_orca(workers=state["workers"])
                commands.accept(self.repo, name, started["assignment"], **settle)
                self.files(6, name)
                self.refused("many_files", commands.dispatch, self.repo, name, **{**asked, "reason": None})
                self.git(self.repo, "reset", "-q", "--hard", "main")

    def test_a_review_without_a_verdict_leaves_the_next_one_the_first(self):
        self.opened()
        self.files(1)
        started = self.ask()
        self.finish(started["task"], None)
        commands.accept(self.repo, None, started["assignment"])
        self.files(9, "b\n")
        self.refused("many_files", self.ask)

    def test_a_running_review_makes_the_next_one_a_later_one(self):
        self.opened()
        self.files(6)
        self.ask(reason="belongs together", paths_=["src/f0.py"])
        self.assertNotIn("changed_files", self.ask(paths_=["src/f1.py"]))

    def test_the_preview_shows_the_refusal_with_its_usual_keys(self):
        self.opened()
        self.files(5)
        small = self.ask(dry_run=True)
        self.assertTrue(small["ok"])
        self.files(6, "b\n")
        large = self.ask(dry_run=True)
        self.assertEqual((large["ok"], large["pass"], large["refused"]["code"]), (False, False, "many_files"))
        self.assertLessEqual(set(large) - set(small), {"refused"})
        self.assertNotIn("changed_files", small)
        self.assertTrue(self.ask(dry_run=True, reason="belongs together")["ok"])


class ReviewDepthTests(FirstReviewTests):
    def rule(self, command: str | None) -> None:
        self.project("schema: pod-project/v1\nreview: required\n" + (f"review_risk: {command}\n" if command else ""))
        self.opened()
        self.commit({"src/a.py": "a\n"})

    def assert_depth(self, profile: str, says: str | None = None, **options) -> None:
        preview, started = self.ask(dry_run=True, **options), self.ask(**options)
        for reply in (preview, started):
            self.assertEqual(reply["profile"], profile)
            if says is None:
                self.assertNotIn("note", reply)
            else:
                self.assertIn("review-deep is used", reply["note"])
                self.assertIn(says, reply["note"])

    def test_the_answer_deep_or_fast_picks_the_profile(self):
        for answer in ("review-deep", "review-fast"):
            with self.subTest(answer):
                self.git(self.repo, "switch", "-q", "-C", "work", "main")
                self.project(f"schema: pod-project/v1\nreview: required\nreview_risk: echo {answer}\n")
                commands.open_(self.repo, text=answer, objective=answer, criteria=["x"])
                self.commit({"src/a.py": f"{answer}\n"})
                started = commands.dispatch(self.repo, answer, role="review", title="review", spec="Review it.")
                self.assertEqual(started["profile"], answer)
                self.assertNotIn("note", started)

    def test_a_project_that_names_no_command_uses_the_default_profile(self):
        self.rule(None)
        self.assert_depth("review-fast")

    def test_a_command_that_fails_means_deep_and_the_reply_says_why(self):
        self.rule("echo review-fast; exit 3")
        self.assert_depth("review-deep", "exited 3")

    def test_an_unknown_answer_means_deep_and_the_reply_says_why(self):
        self.rule("echo fast")
        self.assert_depth("review-deep", "answered 'fast'")

    def test_a_command_that_hangs_means_deep(self):
        self.rule("sleep 600")
        real, limits = commands.subprocess.run, []

        def cut(*args, **options):
            if args[0] == "sleep 600":
                limits.append(options["timeout"])
                raise commands.subprocess.TimeoutExpired(args[0], options["timeout"])
            return real(*args, **options)

        with patch.object(commands.subprocess, "run", side_effect=cut):
            self.assertIn("did not finish", self.ask()["note"])
        self.assertEqual(limits, [60])

    def test_an_explicit_profile_or_route_wins_and_the_command_does_not_run(self):
        self.rule("touch ran; echo review-fast")
        self.assertEqual(self.ask(profile="review-deep", dry_run=True)["profile"], "review-deep")
        self.assertEqual(self.ask(profile="review-deep")["profile"], "review-deep")
        self.ask(route="codex/sol/high")
        self.assertFalse((self.repo / "ran").exists())

    def test_a_profile_the_person_does_not_have_is_refused_with_the_way_on(self):
        for rule, why in (("echo review-deep", "do not have."), ("x" * 300, "could not be read)")):
            with self.subTest(rule[:20]):
                self.git(self.repo, "switch", "-q", "-C", "work", "main")
                self.project(f"schema: pod-project/v1\nreview: required\nreview_risk: {rule}\n")
                self.write_routes(ROUTES)
                name = f"o{len(rule)}"
                commands.open_(self.repo, text=name, objective=name, criteria=["x"])
                self.commit({"src/a.py": name})
                ask = dict(role="review", title="review", spec="Review it.")
                caught = self.refused("profile_unknown", commands.dispatch, self.repo, name, **ask)
                self.assertIn(why, str(caught))
                self.assertIn("--profile, or a route with --route and --reason", caught.fix)
                preview = commands.dispatch(self.repo, name, dry_run=True, **ask)
                self.assertEqual(preview["refused"]["message"], str(caught))
                self.assertIn("assignment", commands.dispatch(self.repo, name, route="codex/sol/high", reason="repair", **ask))

    def test_a_refused_review_is_dispatched_again_past_the_route_that_refused(self):
        self.write_routes(ROUTES + PROFILES.replace("review-deep: review codex/sol/high", "review-deep: review codex/sol/high on-refusal claude/opus/high"))
        self.project("schema: pod-project/v1\nreview: required\nreview_risk: echo review-deep\n")
        self.opened()
        self.commit({"src/a.py": "a\n"})
        started = self.ask()
        state = self.orca()
        state["workers"][started["dispatch"]]["workerState"] = "stopped"
        self.set_orca(workers=state["workers"])
        commands.accept(self.repo, None, started["assignment"], refused=True)
        preview, again = self.ask(dry_run=True), self.ask()
        self.assertEqual([(row["profile"], row["route"], row["refusal_of"]["assignment"]) for row in (preview, again)],
                         [("review-deep", "claude/opus/high", "a1")] * 2)

    def test_the_preview_reads_the_rule_already_here_and_does_not_fetch(self):
        self.rule("echo review-fast")
        with patch.object(gitio, "fetch", side_effect=AssertionError("a preview fetched")):
            self.assertEqual(self.ask(dry_run=True)["profile"], "review-fast")

    def test_other_roles_do_not_run_the_command(self):
        self.rule("touch ran; echo review-fast")
        commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        self.assertFalse((self.repo / "ran").exists())

    def test_the_command_compares_the_exact_commit_with_where_it_left_the_target(self):
        self.rule('git diff --quiet "$POD_BASE" "$POD_COMMIT" -- . ":!docs" && echo review-fast || echo review-deep')
        self.commit({"src/a.py": None, "docs/a.md": "a\n"})
        light = self.git(self.repo, "rev-parse", "HEAD")
        self.commit({"src/b.py": "b\n"})                                 # checked out, but not the commit under review
        self.assertEqual(self.ask(commit=light, dry_run=True)["profile"], "review-fast")
        self.assertEqual(self.ask(dry_run=True)["profile"], "review-deep")

    def test_the_command_is_the_target_branchs_and_a_candidate_cannot_change_it(self):
        self.rule("echo review-deep")
        self.commit({".pod/config.yaml": "schema: pod-project/v1\nreview: required\nreview_risk: echo review-fast\n"})
        self.assertEqual(self.ask()["profile"], "review-deep")

    def test_rules_that_cannot_be_read_never_pick_the_lighter_review(self):
        self.rule("x" * 300)
        started = self.ask()
        self.assertEqual(started["profile"], "review-deep")
        self.assertIn("review-deep is used because", started["note"])
        self.assertIn("review_risk must be one command", started["note"])

    def test_the_repositorys_own_command_is_light_only_for_its_text(self):
        rules = (ROOT / ".pod/config.yaml").read_text()
        self.rule(next(line.partition(": ")[2] for line in rules.splitlines() if line.startswith("review_risk: ")))
        self.commit({"src/a.py": None, "docs/a.md": "a\n", "README.md": "two\n", "VERSION": "1\n"})
        self.assertEqual(self.ask(dry_run=True)["profile"], "review-fast")
        for name in ("skills/pod/proof.py", "skills/pod/gate.py", "skills/pod/state.py", "skills/pod/github.py",
                     "skills/pod/commands.py", ".pod/config.yaml", ".github/workflows/ci.yml", "tests/core/test_gate.py",
                     "AGENTS.md", "new.py"):
            with self.subTest(name):
                self.commit({name: "schema: pod-project/v1\n"})
                self.assertEqual(self.ask(dry_run=True)["profile"], "review-deep")
                self.git(self.repo, "reset", "-q", "--hard", "HEAD~1")
