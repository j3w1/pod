import subprocess
from unittest.mock import patch

from pod import commands, gate, gitio, log, proof
from pod.state import fold
from tests.core.support import CoreCase, ROUTES

REQUIRED = "schema: pod-project/v1\nreview: required\n"


class ProofTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.project(REQUIRED)
        self.opened()

    def uncovered(self, **rules):
        state = fold(self.entries("widget"))
        head = self.git(self.repo, "rev-parse", "HEAD")
        base = self.git(self.repo, "merge-base", "HEAD", "origin/main")
        return proof.coverage(self.repo, state, head, base, **rules)["uncovered"]

    def test_a_candidate_is_reviewed_when_every_changed_path_has_an_applicable_passing_review(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.assertEqual(self.uncovered(), ["src/a.py", "src/b.py"])
        self.review("pass", paths_=["src/a.py"])
        self.assertEqual(self.uncovered(), ["src/b.py"])
        self.review("fail", paths_=["src/b.py"])
        self.assertEqual(self.uncovered(), ["src/b.py"])
        self.review("pass", paths_=["src/b.py"])
        self.assertEqual(self.uncovered(), [])

    def test_a_delta_review_composes_with_an_earlier_full_review_without_any_declaration(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n", "docs/c.md": "c\n"})
        self.review("pass")
        self.implement({"src/b.py": "b corrected\n"})
        self.assertEqual(self.uncovered(), ["src/b.py"])                   # only the path whose content changed
        self.review("pass", paths_=["src/b.py"])
        self.assertEqual(self.uncovered(), [])
        self.assertEqual({entry["kind"] for entry in self.entries("widget")},
                         {"objective", "criterion", "assignment", "fact", "effect"})

    def test_evidence_never_qualifies_different_content(self):
        self.implement({"src/a.py": "a\n"})
        self.review("pass")
        self.commit({"src/a.py": "changed after the review\n"})
        self.assertEqual(self.uncovered(), ["src/a.py"])
        self.commit({"src/a.py": "a\n"})                                    # the reviewed content again
        self.assertEqual(self.uncovered(), [])

    def test_merging_the_target_reopens_only_paths_whose_content_changed_in_the_candidate(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("pass")
        self.git(self.repo, "switch", "-q", "main")
        self.commit({"README.md": "the target moved\n", "other.txt": "new\n"})
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        self.git(self.repo, "merge", "-q", "--no-edit", "main")
        self.assertEqual(self.uncovered(), [])
        self.assertEqual(self.uncovered(final_tree=True), ["src/a.py", "src/b.py"])   # a project may ask for the final tree
        self.review("pass")
        self.assertEqual(self.uncovered(final_tree=True), [])

    def test_a_review_lapses_when_a_context_path_it_named_changes(self):
        self.implement({"src/a.py": "a\n", "schema.json": "{}\n"})
        self.review("pass", paths_=["src/a.py"], context=["schema.json"])
        self.assertEqual(self.uncovered(), ["schema.json"])
        self.commit({"schema.json": '{"changed": true}\n'})
        self.assertEqual(self.uncovered(), ["schema.json", "src/a.py"])

    def test_a_deleted_path_is_a_changed_path_and_can_be_reviewed(self):
        self.implement({"README.md": None})
        self.assertEqual(self.uncovered(), ["README.md"])
        self.review("pass")
        self.assertEqual(self.uncovered(), [])

    def test_a_reviewer_who_wrote_and_a_review_of_a_commit_that_is_gone_cover_nothing(self):
        self.implement({"src/a.py": "a\n"})
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.",
                                    route="codex/sol/high", reason="test review")
        edited = self.commit({"src/b.py": "added by the reviewer\n"})      # the reviewed file itself is untouched
        self.finish(started["task"], {"outcome": "succeeded", "verdict": "pass", "commit": edited})
        commands.accept(self.repo, None, "a2")
        self.assertEqual(self.uncovered(), ["src/a.py", "src/b.py"])
        commands.record(self.repo, None, carried="an earlier record", commit="HEAD", paths=["src/a.py", "src/b.py"],
                        verdict="pass")
        self.assertEqual(self.uncovered(), [])
        state = fold(self.entries("widget"))
        state.of("review")[-1]["commit"] = "0" * 40
        head, base = self.git(self.repo, "rev-parse", "HEAD"), self.git(self.repo, "merge-base", "HEAD", "origin/main")
        self.assertEqual(proof.coverage(self.repo, state, head, base)["uncovered"], ["src/a.py", "src/b.py"])

    def test_a_required_finding_stays_open_until_a_later_review_of_its_path_passes_or_it_is_waived(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "wrong"},
                             {"path": "src/b.py", "required": True, "text": "also wrong"},
                             {"path": "src/b.py", "required": False, "text": "style"}])
        opened = lambda: [row["id"] for row in proof.open_required(self.repo, fold(self.entries("widget")), self.git(self.repo, "rev-parse", "HEAD"))]
        self.assertEqual(opened(), ["a2.1", "a2.2"])
        self.implement({"src/a.py": "a fixed\n"})
        self.assertEqual(opened(), ["a2.1", "a2.2"])                        # a correction alone closes nothing
        self.review("pass", paths_=["src/a.py"])
        self.assertEqual(opened(), ["a2.2"])
        self.refused("person_decides", commands.record, self.repo, None, waive="a2.2", why="accepted risk")
        self.refused("waiver_invalid", commands.record, self.repo, None, waive="a9.9", why="x", words="ok")
        commands.record(self.repo, None, waive="a2.2", why="accepted for this release", words="waive it")
        self.assertEqual(opened(), [])

    # --- a correction reviewer's marks on earlier findings
    def opened_ids(self) -> list[str]:
        return [row["id"] for row in proof.open_required(self.repo, fold(self.entries("widget")), self.git(self.repo, "rev-parse", "HEAD"))]

    def raised(self, path: str | None = "src/a.py") -> None:
        """A finding on one file, a2.1, whose right fix is in another."""
        self.write_routes(ROUTES + "review_cap: 20\n")
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n", "src/c.py": "c\n"})
        self.review("fail", [{"path": path, "required": True, "text": "a breaks b"}])

    def fixed(self, *files: str) -> list[dict]:
        return [{"finding": "a2.1", "fixed": True, "files": list(files)}]

    def test_a_finding_fixed_in_another_file_closes_when_the_reviewer_names_that_file(self):
        self.raised()
        self.commit({"src/b.py": "b fixed\n"})
        self.review("pass", paths_=["src/b.py"])
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # without a mark, today's rule: a.py never changed
        output = self.review("pass", paths_=["src/b.py"], marks=self.fixed("src/b.py:3"))
        entry = fold(self.entries("widget")).of("review")[-1]["n"]
        self.assertEqual(output["earlier_findings"], [f"a2.1 fixed by src/b.py:3: closed (fixed in entry {entry})"])
        self.assertEqual(self.opened_ids(), [])
        state, head = fold(self.entries("widget")), self.git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(proof.finding_closed(self.repo, state, "a2.1", head), f"fixed in entry {entry}")
        self.assertIsNone(proof.finding_closed(self.repo, state, "a2.1", f"{head}~1"))
        self.assertIsNone(proof.finding_closed(self.repo, state, "a9.9", head))
        self.commit({"src/c.py": "later work\n"})
        self.assertEqual(self.opened_ids(), [])                             # another file does not disturb it
        self.commit({"src/b.py": "b again\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # the candidate no longer holds the reviewed fix

    def test_a_failed_review_still_closes_what_it_marks_fixed_unless_the_failure_touches_the_fix(self):
        self.raised(None)                                                   # a finding with no file closes the same way
        self.commit({"src/b.py": "b fixed\n", "src/c.py": "c changed\n"})
        for finding in ({"path": "src/b.py", "required": True, "basis": "a", "text": "the fix is wrong"},
                        {"path": None, "required": True, "basis": "a", "text": "the approach is wrong"},
                        {"path": "src/c.py", "required": False, "text": "style"}):     # a failure it does not explain
            with self.subTest(finding=finding):
                self.review("fail", [finding], marks=self.fixed("src/b.py"))
                self.assertIn("a2.1", self.opened_ids())
        self.review("fail", [{"path": "src/c.py", "required": True, "basis": "a", "text": "unrelated"}], marks=self.fixed("src/b.py"))
        self.assertNotIn("a2.1", self.opened_ids())

    def test_a_fixed_mark_closes_nothing_without_a_changed_file_the_review_covered(self):
        self.raised()
        self.commit({"src/b.py": "b fixed\n"})                              # the finding's own file did not change
        for files, scope in (([], None), (["src/c.py"], None), (["src/b.py", "src/c.py"], None), (["missing.py"], None),
                             (["src/b.py"], ["src/a.py"])):
            with self.subTest(files=files, scope=scope):
                output = self.review("pass", paths_=scope, marks=self.fixed(*files))
                self.assertIn("stays open", output["earlier_findings"][0])
                self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_a_fixed_mark_that_does_not_hold_leaves_the_pass_on_the_findings_own_file_to_close_it(self):
        self.raised()
        self.commit({"src/a.py": "a fixed\n", "src/b.py": "b fixed\n"})
        output = self.review("pass", paths_=["src/a.py"], marks=self.fixed("src/b.py"))
        entry = fold(self.entries("widget")).of("review")[-1]["n"]
        self.assertEqual(output["earlier_findings"], [f"a2.1 fixed by src/b.py: closed (passed in entry {entry})"])
        self.assertEqual(self.opened_ids(), [])
        head = self.git(self.repo, "rev-parse", "HEAD")
        for files in ([], ["src/b.py"], ["src/a.py", "src/b.py"], ["missing.py"]):
            with self.subTest(files=files):
                state = fold(self.entries("widget"))
                state.of("review")[-1]["marks"][0]["files"] = files
                self.assertEqual(proof.finding_closed(self.repo, state, "a2.1", head), f"passed in entry {entry}")
        for changes in ({"wrote": True}, {"same_session": True}, {"completed": False}, {"carried": "an earlier record"}):
            with self.subTest(changes=changes):
                state = fold(self.entries("widget"))
                state.of("review")[-1].update(changes)
                self.assertIsNone(proof.finding_closed(self.repo, state, "a2.1", head))
        self.commit({"src/b.py": "b again\n"})
        self.assertEqual(self.opened_ids(), [])                             # the mark never held, so the file it named does not matter
        self.commit({"src/a.py": "a\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # the candidate no longer holds what passed

    def test_a_fixed_mark_that_does_not_hold_closes_nothing_when_the_pass_does_not_speak_for_the_findings_file(self):
        self.raised()
        self.commit({"src/a.py": "a fixed\n", "src/b.py": "b fixed\n"})
        output = self.review("pass", paths_=["src/b.py"], marks=self.fixed("src/a.py"))      # its file was not reviewed
        self.assertIn("stays open, because a mark counts only", output["earlier_findings"][0])
        self.assertEqual(self.opened_ids(), ["a2.1"])
        for verdict, finding in (("fail", {"path": "src/a.py", "required": True, "basis": "a", "text": "still wrong"}),
                                 ("pass", {"path": "src/a.py", "required": True, "text": "no basis, so advisory"})):
            with self.subTest(finding=finding):
                self.review(verdict, [finding], paths_=["src/a.py"], marks=self.fixed("src/b.py"))
                self.assertIn("a2.1", self.opened_ids())

    def test_a_fixed_mark_that_does_not_hold_closes_nothing_on_content_marked_still_open(self):
        self.raised()
        self.commit({"src/a.py": "a, half fixed\n"})
        self.review("pass", marks=[{"finding": "a2.1", "fixed": False}])
        output = self.review("pass", paths_=["src/a.py"], marks=self.fixed("src/b.py"))
        self.assertIn("stays open", output["earlier_findings"][0])
        self.assertEqual(self.opened_ids(), ["a2.1"])
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass", paths_=["src/a.py"], marks=self.fixed("src/b.py"))
        self.assertEqual(self.opened_ids(), [])

    def test_a_fixed_mark_that_does_not_hold_counts_like_no_mark_for_a_file_that_stays_deleted(self):
        self.write_routes(ROUTES + "review_cap: 20\n")
        self.implement({"README.md": None, "src/b.py": "b\n"})
        self.review("fail", [{"path": "README.md", "required": True, "text": "b still names it"}])
        self.review("pass", marks=self.fixed("missing.py"))
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # nothing changed at all
        self.commit({"src/b.py": "b fixed\n"})
        self.review("pass", marks=self.fixed("missing.py"))
        self.assertEqual(self.opened_ids(), [])

    def test_a_finding_reopens_when_the_file_a_mark_that_held_named_changes_again(self):
        self.raised()
        self.commit({"src/a.py": "a fixed\n", "src/b.py": "b fixed\n"})
        self.review("pass", marks=self.fixed("src/b.py"))
        self.assertEqual(self.opened_ids(), [])
        for content in ("b\n", "b again\n"):
            with self.subTest(content=content):
                self.commit({"src/b.py": content})                          # a.py is still as it passed
                self.assertEqual(self.opened_ids(), ["a2.1"])
        self.commit({"src/b.py": "b fixed\n"})
        self.assertEqual(self.opened_ids(), [])

    def test_a_late_still_open_mark_does_not_turn_a_mark_that_held_into_one_that_never_did(self):
        self.raised()
        self.commit({"src/a.py": "a, half fixed\n", "src/b.py": "b fixed\n"})
        slow = commands.dispatch(self.repo, None, role="review", title="slow", spec="Review it.", route="codex/sol/high", reason="t")
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass", marks=self.fixed("src/b.py"))
        self.assertEqual(self.opened_ids(), [])
        self.finish(slow["task"], {"outcome": "succeeded", "verdict": "pass", "findings": [], "marks": self.still_open()})
        commands.accept(self.repo, None, slow["assignment"])
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # b.py, the named fix, was there when it was still open

    def test_a_fixed_mark_that_does_not_hold_closes_a_finding_with_no_file_only_when_the_pass_covers_all_its_paths(self):
        self.raised(None)
        self.commit({"src/b.py": "b fixed\n"})
        self.review("pass", paths_=["src/b.py"], marks=self.fixed("missing.py"))
        self.assertEqual(self.opened_ids(), ["a2.1"])
        self.review("pass", paths_=["src/a.py", "src/b.py", "src/c.py"], marks=self.fixed("missing.py"))
        self.assertEqual(self.opened_ids(), [])

    def test_a_fixed_mark_from_a_review_that_does_not_count_closes_nothing(self):
        self.raised()
        self.commit({"src/b.py": "b fixed\n"})
        self.review("pass", marks=self.fixed("src/b.py"), outcome="failed")
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # not completed
        self.review("pass", marks=self.fixed("src/b.py"))
        self.assertEqual(self.opened_ids(), [])
        head = self.git(self.repo, "rev-parse", "HEAD")
        for changes in ({"wrote": True}, {"same_session": True}, {"completed": False}, {"carried": "an earlier record"}):
            with self.subTest(changes=changes):
                state = fold(self.entries("widget"))
                state.of("review")[-1].update(changes)
                self.assertIsNone(proof.finding_closed(self.repo, state, "a2.1", head))

    def test_a_finding_marked_still_open_stays_open_until_its_content_changes_again(self):
        self.raised()
        self.commit({"src/a.py": "a, half fixed\n"})
        output = self.review("pass", marks=[{"finding": "a2.1", "fixed": False}])
        self.assertEqual(output["earlier_findings"], ["a2.1 still open"])
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # its file changed and passed, and it stays open
        self.review("pass")
        self.review("pass", marks=self.fixed("src/a.py"))
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # a second opinion on the same content
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass")
        self.assertEqual(self.opened_ids(), [])
        self.assertEqual(self.uncovered(), [])

    def still_open(self) -> list[dict]:
        return [{"finding": "a2.1", "fixed": False}]

    def test_putting_back_the_content_a_finding_was_raised_on_never_closes_it_after_a_still_open_mark(self):
        self.raised()
        self.commit({"src/a.py": "a, half fixed\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "half"}], marks=self.still_open())
        self.commit({"src/a.py": "a\n"})                                    # exactly what a2.1 was raised on
        self.review("pass")
        self.assertIn("a2.1", self.opened_ids())
        self.review("pass", marks=self.fixed("src/a.py"))
        self.assertIn("a2.1", self.opened_ids())
        self.commit({"src/a.py": "a, half fixed\n"})                        # nor what it was marked still open on
        self.review("pass", marks=self.fixed("src/a.py"))
        self.assertIn("a2.1", self.opened_ids())
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass", marks=self.fixed("src/a.py"))
        self.assertNotIn("a2.1", self.opened_ids())

    def test_a_still_open_mark_on_older_content_neither_closes_nor_reopens_anything(self):
        self.raised()
        raised_on = self.git(self.repo, "rev-parse", "HEAD")
        self.review("pass", commit=raised_on, marks=self.still_open())
        self.review("pass")
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # no correction happened at all
        self.commit({"src/a.py": "a, half fixed\n"})
        slow = commands.dispatch(self.repo, None, role="review", title="slow", spec="Review it.", route="codex/sol/high", reason="t")
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass")
        self.assertEqual(self.opened_ids(), [])
        self.finish(slow["task"], {"outcome": "succeeded", "verdict": "pass", "findings": [], "marks": self.still_open()})
        commands.accept(self.repo, None, slow["assignment"])
        self.assertEqual(self.opened_ids(), [])                             # it read content the fix has replaced since

    def test_a_fix_in_two_files_closes_when_the_second_follows_a_still_open_mark(self):
        self.raised()
        self.commit({"src/b.py": "b fixed\n"})
        self.review("pass", marks=self.still_open())
        self.review("pass", marks=self.fixed("src/b.py"))
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # nothing changed since the mark
        self.commit({"src/c.py": "c fixed\n"})
        self.review("pass", marks=self.fixed("src/b.py"))
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # what it names did not change since the mark
        self.review("pass", marks=self.fixed("src/b.py", "src/c.py"))
        self.assertEqual(self.opened_ids(), [])

    def test_a_still_open_mark_on_a_deleted_file_holds_until_a_review_marks_the_finding_fixed(self):
        self.raised()
        self.commit({"src/a.py": None})
        self.review("pass", marks=self.still_open())
        self.commit({"src/c.py": "unrelated\n"})
        self.review("pass")
        self.assertEqual(self.opened_ids(), ["a2.1"])                       # another file changed; nothing was corrected
        self.review("pass", marks=self.fixed("src/c.py"))
        self.assertEqual(self.opened_ids(), [])

    def test_accept_says_when_a_fixed_mark_names_files_unchanged_since_a_still_open_mark(self):
        self.raised()
        self.commit({"src/b.py": "b fixed\n"})
        self.review("pass", marks=self.still_open())
        same = "a2.1 fixed by src/b.py: stays open, because the named files are the same as when a review marked the finding still open"
        self.assertEqual(self.review("pass", marks=self.fixed("src/b.py"))["earlier_findings"], [same])
        never = self.review("pass", marks=self.fixed("src/c.py"))["earlier_findings"][0]
        self.assertIn("every named file changed since the finding", never)   # the general reason, where that is the reason

    def test_a_fix_that_puts_another_file_back_as_the_target_has_it_can_be_reviewed_and_named(self):
        self.write_routes(ROUTES + "review_cap: 20\n")
        self.implement({"src/a.py": "a\n", "README.md": "changed\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "README contradicts it"}])
        self.commit({"README.md": "one\n"})
        self.assertEqual(self.uncovered(), ["src/a.py"])                    # README has no difference from the target left
        self.review("pass", paths_=["README.md"], marks=self.fixed("README.md"))
        self.assertEqual(self.opened_ids(), [])
        self.review("pass")
        self.assertEqual(self.entries("widget")[-1]["paths"], ["src/a.py"])  # once settled, it is no longer in scope
        self.assertEqual(self.uncovered(), [])

    def test_only_the_persons_words_waive_a_finding_and_a_waiver_recorded_before_that_still_counts(self):
        self.raised()
        for setting in ("", "merge_authorization: person\n", "merge_authorization: coordinator\n"):
            self.write_routes(ROUTES + setting)
            for words in (None, "", "  "):
                with self.subTest(setting=setting, words=words):
                    problem = self.refused("person_decides", commands.record, self.repo, None, waive="a2.1", why="accepted", words=words)
                    self.assertIn("passing review", problem.fix)
                    self.assertIn("--words", problem.fix)
                    self.assertNotIn("merge_authorization", problem.fix)
        self.assertEqual(self.opened_ids(), ["a2.1"])
        earlier = fold([*self.entries("widget"), {"kind": "fact", "fact": "waiver", "finding": "a2.1", "why": "accepted",
                                                  "by": "coordinator", "n": 99, "at": "2026-12-01T00:00:00Z"}])
        self.assertEqual(proof.open_required(self.repo, earlier, self.git(self.repo, "rev-parse", "HEAD")), [])
        commands.record(self.repo, None, waive="a2.1", why="accepted", words="leave it")     # still under coordinator
        self.assertEqual((self.entries("widget")[-1]["by"], self.entries("widget")[-1]["words"]), ("person", "leave it"))
        self.assertEqual(self.opened_ids(), [])

    def test_a_check_applies_only_to_the_same_tree(self):
        commands.record(self.repo, None, check="true")
        tree = self.git(self.repo, "rev-parse", "HEAD^{tree}")
        state = fold(self.entries("widget"))
        self.assertEqual([fact["exit"] for fact in proof.checks(state, tree)], [0])
        self.commit({"x": "x\n"})
        self.assertEqual(proof.checks(state, self.git(self.repo, "rev-parse", "HEAD^{tree}")), [])

    def test_existing_line_and_column_findings_close_without_rewriting_evidence(self):
        self.implement({"f.mjs": "bad\n", "colon:name.mjs": "bad\n"})
        self.review("fail", [{"path": p, "required": True, "text": "wrong"}
                             for p in ("f.mjs:111", "f.mjs:111:2", "colon:name.mjs:2:3")])
        self.implement({"f.mjs": "fixed\n", "colon:name.mjs": "fixed\n"})
        self.review("pass", paths_=["f.mjs", "colon:name.mjs"])
        before = self.entries("widget")
        self.assertEqual(proof.open_required(self.repo, fold(before), self.git(self.repo, "rev-parse", "HEAD")), [])
        self.assertEqual(self.entries("widget"), before)

    def test_a_finding_on_a_range_or_list_of_lines_closes_once_the_corrected_file_passes(self):
        self.implement({"src/a.py": "bad\n", "src/b.py": "b\n"})
        locations = ["src/a.py:165-169", "src/a.py:120,223", "src/a.py:12-18, 40", "src/a.py:182–203"]
        self.review("fail", [{"path": p, "required": True, "text": "wrong"} for p in locations])
        opened = lambda: [row["path"] for row in proof.open_required(
            self.repo, fold(self.entries("widget")), self.git(self.repo, "rev-parse", "HEAD"))]
        self.assertEqual(self.uncovered(), ["src/a.py"])      # the other file was examined and is clean
        self.implement({"src/a.py": "fixed\n"})
        self.review("pass", paths_=["src/b.py"])
        self.assertEqual(opened(), locations)
        self.review("pass", paths_=["src/a.py"])
        self.assertEqual(opened(), [])

    def test_recorded_locations_resolve_only_after_reviewing_current_corrected_content(self):
        self.write_routes(ROUTES + "review_cap: 20\n")      # many failed rounds, never capped
        self.implement({"src/a.py": "bad\n", "src/b.py": "b\n"})
        locations = ["src/a.py", "src/a.py:111", "src/a.py:111:2"]
        self.review("fail", [{"path": p, "required": True, "text": "wrong"} for p in locations])
        recorded = self.entries("widget")
        rows = lambda: proof.findings(self.repo, fold(self.entries("widget")), self.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(self.uncovered(), ["src/a.py"])
        self.review("pass", paths_=["src/a.py"])
        self.assertTrue(all(row["open"] for row in rows()))  # a second opinion is no correction
        self.implement({"src/a.py": "fixed\n"})
        self.review("pass", paths_=["src/b.py"])
        self.assertTrue(all(row["open"] for row in rows()))
        self.review("fail", [{"path": "src/a.py:112:3", "required": True, "text": "still wrong"}])
        self.assertTrue(all(row["open"] for row in rows()))
        self.assertEqual(self.uncovered(), ["src/a.py"])
        self.implement({"src/a.py": "really fixed\n"})
        self.review("pass", paths_=["src/a.py"])
        self.assertTrue(all(not row["open"] for row in rows()))
        self.assertEqual([row["path"] for row in rows()][:3], locations)
        self.assertEqual(self.entries("widget")[:len(recorded)], recorded)  # old facts stay untouched
        self.assertFalse(any("finding " in need for need in gate.evaluate(
            self.repo, fold(self.entries("widget")), remote=False)["needs"]))
        self.commit({"src/a.py": "bad\n"})
        self.assertTrue(all(row["open"] for row in rows()))

    def test_unknown_malformed_and_ambiguous_locations_do_not_resolve(self):
        self.implement({"src/a.py": "bad\n", "src/a.py:111": "literal\n"})
        locations = [":5", "missing:1", "src/a.py:0", "src/a.py:-1", "src/a.py:1:x",
                     "src/a.py:1:2:3", "src/a.py:0-4", "src/a.py:4-", "src/a.py:4,", "src/a.py:4-5-6",
                     "the PR body", "src/a.py:111:2"]  # last could name either tracked file
        self.review("fail", [{"path": p, "required": True, "text": "wrong"} for p in locations])
        review = fold(self.entries("widget")).of("review")[0]
        self.assertEqual(proof.finding_paths(self.repo, review), dict.fromkeys(locations))
        self.implement({"src/a.py": "fixed\n", "src/a.py:111": "literal fixed\n"})
        opened = lambda: [row["path"] for row in proof.open_required(
            self.repo, fold(self.entries("widget")), self.git(self.repo, "rev-parse", "HEAD"))]
        self.review("pass", paths_=["src/a.py"])
        self.assertEqual(opened(), locations)
        self.review("pass")
        self.assertEqual(opened(), [])

    def test_a_location_with_no_file_keeps_its_review_from_covering_anything(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", [{"path": ":5", "required": True, "text": "wrong somewhere"}])
        self.assertEqual(proof.finding_paths(self.repo, fold(self.entries("widget")).of("review")[0]), {":5": None})
        self.assertEqual(self.uncovered(), ["src/a.py", "src/b.py"])

    def test_a_required_finding_whose_location_names_no_file_counts_against_every_path_of_its_review(self):
        self.raised()
        self.commit({"src/a.py": "a fixed\n", "src/b.py": "b2\n", "src/c.py": "c2\n"})
        for path in ("src/a.py: pay()", "src/", "src", "src/a.py#L3", "./src/a.py", "src/a.py@12", "src/a.py[12]",
                     "src/a.py(pay)", "src/gone.py(pay)", "src/a.py|src/b.py", "src/a.py,src/b.py", "`src/a.py`", "src/*.py"):
            with self.subTest(path=path):
                self.review("fail", [{"path": path, "required": True, "basis": "a", "text": "still wrong"}])
                review = fold(self.entries("widget")).of("review")[-1]
                self.assertEqual(proof.finding_paths(self.repo, review), {path: None})
                self.assertEqual(self.uncovered(), ["src/a.py", "src/b.py", "src/c.py"])
                self.assertIn("a2.1", self.opened_ids())

    def test_a_finding_whose_location_names_no_file_closes_as_one_without_a_location_does(self):
        for index, path in enumerate(("src/a.py: pay()", None)):
            with self.subTest(path=path):
                if index:
                    commands.drop(self.repo, None, why="next case")
                    commands.open_(self.repo, text="Next", objective="next", criteria=["it works"])
                self.implement({"src/a.py": f"a {index}\n", "src/b.py": f"b {index}\n"})
                self.review("fail", [{"path": path, "required": True, "text": "wrong"}])
                ident = self.opened_ids_in(index)[0]
                self.review("pass")
                self.assertEqual(self.opened_ids_in(index), [ident])        # a second opinion on the same content
                self.commit({"src/a.py": f"a {index} fixed\n"})
                self.review("pass", paths_=["src/a.py"])
                self.assertEqual(self.opened_ids_in(index), [ident])        # it did not cover every path
                self.review("pass", paths_=["src/a.py", "src/b.py"])
                self.assertEqual(self.opened_ids_in(index), [])

    def opened_ids_in(self, index: int) -> list[str]:
        state = fold(self.entries("next" if index else "widget"))
        return [row["id"] for row in proof.open_required(self.repo, state, self.git(self.repo, "rev-parse", "HEAD"))]

    def test_a_finding_that_asks_for_a_missing_file_stays_open_until_that_file_is_added_and_reviewed(self):
        self.write_routes(ROUTES + "review_cap: 20\n")
        missing = ["app/(auth)/page.test.tsx", "app/[id]/[slug].tsx", "docs/C#/intro.md", "src/a.pyi", "src/a.py-notes.md", "Makefile"]
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", [{"path": path, "required": True, "text": "missing; add it"} for path in missing])
        self.assertEqual(self.uncovered(), [])                              # the files that are there were examined
        opened = lambda: [row["path"] for row in proof.open_required(
            self.repo, fold(self.entries("widget")), self.git(self.repo, "rev-parse", "HEAD"))]
        self.commit({"src/a.py": "a, unrelated\n"})
        self.review("pass")
        self.assertEqual(opened(), missing)
        self.commit(dict.fromkeys(missing, "added\n"))
        self.review("pass")
        self.assertEqual(opened(), [])

    def test_a_missing_file_with_a_rare_name_stays_open_until_it_is_added_and_reviewed(self):
        self.write_routes(ROUTES + "review_cap: 20\n")
        missing = ["units/app@.service", "units/app@host", "units/app-12", "docs/C#.md", "docs/C#", "(auth)/page.tsx",
                   "app.log-20261223"]
        self.implement({"src/a.py": "a\n", "units/app": "app\n", "app.log": "log\n"})
        self.review("fail", [{"path": path, "required": True, "text": "missing; add it"} for path in missing])
        opened = lambda: [row["path"] for row in proof.open_required(
            self.repo, fold(self.entries("widget")), self.git(self.repo, "rev-parse", "HEAD"))]
        self.commit({"src/a.py": "a, unrelated\n", "units/app": "app, unrelated\n", "app.log": "log, unrelated\n"})
        self.review("pass")
        self.assertEqual(opened(), missing)
        self.assertEqual(self.uncovered(), [])
        self.commit(dict.fromkeys(missing, "added\n"))
        self.review("pass")
        self.assertEqual(opened(), [])

    def test_a_tracked_file_with_text_around_its_name_is_no_missing_file(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n", "Makefile": "all:\n"})
        commit = self.git(self.repo, "rev-parse", "HEAD")
        for path in ("HEAD:src/a.py", f"{commit[:8]}:src/a.py", "(src/a.py", "src/a.py-12", "src/a.py-12-18", "src/a.py/pay",
                     "src/a.py.", "src/gone.py#L3", "src/gone.md#usage", "Makefile#L3-L5",
                     "src/a.py#Class.method", "src/a.py#self.x", "src/a.py@Foo.Bar"):
            with self.subTest(path=path):
                review = {"commit": commit, "paths": ["src/a.py", "src/b.py"], "findings": [{"path": path}]}
                self.assertEqual(proof.finding_paths(self.repo, review), {path: None})

    def test_a_deleted_file_whose_name_is_not_plain_still_names_itself(self):
        self.git(self.repo, "switch", "-q", "main")
        self.commit({"old notes (1), draft": "old\n"})
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        self.git(self.repo, "reset", "-q", "--hard", "main")
        self.commit({"old notes (1), draft": None, "src/a.py": "a\n"})
        self.review("fail", [{"path": "old notes (1), draft", "required": True, "text": "still needed"}])
        self.assertEqual(self.uncovered(), ["old notes (1), draft"])

    def test_a_mistyped_plain_path_stays_open_and_blocks_until_a_mark_names_the_fix(self):
        self.raised("a.py")                                                 # meant src/a.py; it reads as a file to add
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass")
        self.assertEqual((self.uncovered(), self.opened_ids()), ([], ["a2.1"]))
        needs = gate.evaluate(self.repo, fold(self.entries("widget")), remote=False)["needs"]
        self.assertTrue(any("finding a2.1" in need for need in needs), needs)
        self.review("pass", marks=self.fixed("src/a.py"))
        self.assertEqual(self.opened_ids(), [])

    def test_a_fixed_mark_closes_a_finding_whose_location_names_no_file(self):
        self.raised("src/a.py: pay()")
        self.commit({"src/b.py": "b fixed\n"})
        self.review("pass", paths_=["src/b.py"], marks=self.fixed("src/b.py"))
        self.assertEqual(self.opened_ids(), [])

    def test_a_recorded_location_over_two_lines_closes_after_a_passing_review_of_its_file(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", [{"path": "src/a.py:970", "required": True, "text": "wrong"}])
        entries = self.entries("widget")                                    # as an earlier Pod recorded it
        written = "src/a.py:970\n1221"
        entries[-1]["findings"][0]["path"] = written
        self.assertEqual(proof.finding_paths(self.repo, entries[-1]), {written: "src/a.py"})
        opened = lambda: [row["path"] for row in proof.open_required(
            self.repo, fold([*entries, *self.entries("widget")[len(entries):]]), self.git(self.repo, "rev-parse", "HEAD"))]
        self.commit({"src/a.py": "a fixed\n", "src/b.py": "b changed\n"})
        self.review("pass", paths_=["src/b.py"])
        self.assertEqual(opened(), [written])
        self.review("pass", paths_=["src/a.py"])
        self.assertEqual(opened(), [])

    def test_a_tracked_colon_filename_keeps_its_identity(self):
        self.implement({"src/a.py": "bad\n", "src/a.py:111": "literal bad\n"})
        self.review("fail", [{"path": "src/a.py:111", "required": True, "text": "wrong literal"}])
        self.assertEqual(self.uncovered(), ["src/a.py:111"])
        self.implement({"src/a.py": "fixed\n"})
        self.review("pass", paths_=["src/a.py"])
        state = lambda: fold(self.entries("widget"))
        head = lambda: self.git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(len(proof.open_required(self.repo, state(), head())), 1)
        self.implement({"src/a.py:111": "literal fixed\n"})
        self.review("pass", paths_=["src/a.py:111"])
        self.assertEqual(proof.open_required(self.repo, state(), head()), [])
        self.commit({"src/a.py:111": None})
        self.review("pass", paths_=["src/a.py"])
        self.assertEqual(len(proof.open_required(self.repo, state(), head())), 1)

    def test_findings_can_be_corrected_by_deleting_a_file_and_adding_a_missing_plain_path(self):
        self.implement({"README.md": "bad\n", "keep.py": "keep\n"})
        self.review("fail", [{"path": p, "required": True, "text": "remove this"}
                             for p in ("README.md", "README.md:12", "README.md:12:2", "tests/test_a.py")])
        self.implement({"README.md": None, "tests/test_a.py": "test\n"})
        self.assertEqual(self.uncovered(), ["README.md", "tests/test_a.py"])
        self.review("pass", paths_=["README.md", "tests/test_a.py"])
        self.assertEqual(proof.open_required(self.repo, fold(self.entries("widget")),
                                             self.git(self.repo, "rev-parse", "HEAD")), [])
        self.assertEqual(self.uncovered(), [])

    def test_a_later_literal_filename_does_not_change_an_earlier_locations_identity(self):
        self.write_routes(ROUTES + "review_cap: 20\n")      # many failed rounds, never capped
        self.implement({"a": "bad\n"})
        self.review("fail", [{"path": "a:1", "required": True, "text": "wrong a"}])
        self.implement({"a:1": "literal bad\n"})
        self.review("fail", [{"path": "a:1", "required": True, "text": "wrong literal"}], paths_=["a:1"])
        self.implement({"a:1": "literal fixed\n"})
        self.review("pass", paths_=["a:1"])
        opened = proof.open_required(self.repo, fold(self.entries("widget")), self.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual([(row["id"], row["text"]) for row in opened], [("a2.1", "wrong a")])

    def test_a_check_run_on_uncommitted_changes_binds_to_no_commit_and_a_failure_is_recorded_as_one(self):
        (self.repo / "scratch.txt").write_text("not committed\n")
        output = commands.record(self.repo, None, check="exit 3")
        self.assertIn("binds to no commit", output["recorded"][0])
        fact = self.entries("widget")[-1]
        self.assertEqual((fact["exit"], fact["source"]), (3, "run by pod"))
        self.assertNotIn("tree", fact)

    def test_a_criterion_can_rest_on_the_check_the_same_call_ran_and_never_on_a_failed_one(self):
        output = commands.record(self.repo, None, check="true", met=["c1"])
        check, criterion = self.entries("widget")[-2:]
        self.assertEqual((check["fact"], check["exit"], criterion["state"], criterion["facts"]), ("check", 0, "met", [check["n"]]))
        self.assertEqual(output["recorded"], ["check exit 0", "c1 met"])
        commands.record(self.repo, None, add_criterion=["second"])
        self.refused("check_failed", commands.record, self.repo, None, check="exit 4", met=["c2"])
        failed = self.entries("widget")[-1]
        self.assertEqual((failed["fact"], failed["exit"]), ("check", 4))
        self.assertEqual(fold(self.entries("widget")).criteria["c2"]["state"], "open")
        (self.repo / "stray.txt").write_text("not committed\n")
        self.refused("check_unbound", commands.record, self.repo, None, check="true", met=["c2"])
        self.assertEqual(fold(self.entries("widget")).criteria["c2"]["state"], "open")

    def test_files_a_check_leaves_behind_do_not_unbind_it_and_a_changed_tracked_file_does(self):
        commands.record(self.repo, None, check="mkdir -p cache && echo x > cache/left")
        self.assertEqual(self.entries("widget")[-1]["commit"], self.git(self.repo, "rev-parse", "HEAD"))
        self.git(self.repo, "clean", "-qfd")
        commands.record(self.repo, None, check="echo changed > README.md")
        self.assertNotIn("commit", self.entries("widget")[-1])

    def test_the_gate_names_uncovered_paths_and_open_findings(self):
        self.implement({"src/a.py": "a\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "wrong"}])
        needs = gate.evaluate(self.repo, fold(self.entries("widget")), remote=False)["needs"]
        self.assertTrue(any("independent passing review of 1 changed paths: src/a.py" in need for need in needs), needs)
        self.assertTrue(any("finding a2.1" in need for need in needs), needs)

    def _move_submodule_gitlink(self, *, gitmodules_ignore: bool = False, diff_config_ignore: bool = False) -> tuple[str, str]:
        sub_origin = self.tmp / "sub-origin"
        self.git(self.tmp, "init", "-q", "-b", "main", str(sub_origin))
        (sub_origin / "a.txt").write_text("v1\n")
        self.git(sub_origin, "add", "-A")
        self.git(sub_origin, "commit", "-q", "-m", "v1")

        self.git(self.repo, "switch", "-q", "main")
        self.git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "vendor/sub")
        if gitmodules_ignore:
            self.git(self.repo, "config", "-f", ".gitmodules", "submodule.vendor/sub.ignore", "all")
            self.git(self.repo, "add", ".gitmodules")
        self.git(self.repo, "commit", "-q", "-m", "add submodule")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        self.git(self.repo, "reset", "-q", "--hard", "main")
        if diff_config_ignore:
            self.git(self.repo, "config", "diff.ignoreSubmodules", "all")

        sub = self.repo / "vendor/sub"
        (sub / "a.txt").write_text("v2\n")
        self.git(sub, "add", "-A")
        self.git(sub, "commit", "-q", "-m", "v2")
        self.git(self.repo, "add", "-f", "vendor/sub")
        self.git(self.repo, "commit", "-q", "-m", "bump submodule")
        return self.git(self.repo, "merge-base", "HEAD", "origin/main"), self.git(self.repo, "rev-parse", "HEAD")

    def test_changed_gitlink_is_included_when_gitmodules_sets_ignore_all(self):
        base, head = self._move_submodule_gitlink(gitmodules_ignore=True)
        self.assertEqual(gitio.changed(self.repo, base, head), ["vendor/sub"])
        self.assertEqual(self.uncovered(), ["vendor/sub"])
        self.review("pass")
        self.assertEqual(self.uncovered(), [])

    def test_changed_gitlink_is_included_when_diff_ignore_submodules_is_all(self):
        base, head = self._move_submodule_gitlink(diff_config_ignore=True)
        self.assertEqual(gitio.changed(self.repo, base, head), ["vendor/sub"])
        self.assertEqual(self.uncovered(), ["vendor/sub"])
        self.review("pass")
        self.assertEqual(self.uncovered(), [])


class DeliveredFixTests(CoreCase):
    """A finding whose fix reached the target stays closed when other jobs change the file after it."""

    def setUp(self):
        super().setUp()
        self.project(REQUIRED)
        self.write_routes(ROUTES + "review_auto_round: true\nreview_cap: 20\n")
        self.opened()

    def head(self) -> str:
        return self.git(self.repo, "rev-parse", "HEAD")

    def opened_ids(self) -> list[str]:
        return [row["id"] for row in proof.open_required(self.repo, fold(self.entries("widget")), self.head())]

    def closing(self, finding: str = "a2.1") -> str | None:
        return proof.finding_closed(self.repo, fold(self.entries("widget")), finding, self.head())

    def last_review(self) -> int:
        return fold(self.entries("widget")).of("review")[-1]["n"]

    def on_target(self, act) -> None:
        self.git(self.repo, "switch", "-q", "main")
        act()
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")

    def deliver(self) -> str:
        """The target takes this job's head in a merge commit, as GitHub does."""
        head = self.head()
        self.on_target(lambda: self.git(self.repo, "merge", "-q", "--no-ff", "--no-edit", "work"))
        return head

    def other_job(self, files: dict, *, mode: int | None = None, take: str = "") -> None:
        """Another job changes files on the target, and this job merges the target."""
        def change():
            if mode is not None:
                for name in files:
                    (self.repo / name).chmod(mode)
            self.commit(files)
        self.on_target(change)
        self.git(self.repo, "merge", "-q", "--no-edit", *([f"-X{take}"] if take else []), "main")

    def raised(self) -> None:
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n", "src/c.py": "c\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "a is wrong"}])

    def fixed(self) -> None:
        self.raised()
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass", paths_=["src/a.py"])
        self.assertEqual(self.opened_ids(), [])

    def test_findings_on_two_delivered_files_stay_closed_after_other_jobs_change_them_and_only_the_real_one_counts(self):
        self.write_routes(ROUTES + "review_auto_round: true\nreview_cap: 2\n")
        files = ("kit/controller.py", "kit/store.py")
        self.implement({**{name: "wrong\n" for name in files}, "src/c.py": "c\n"})
        self.review("fail", [{"path": f"{files[number % 2]}:{number + 1}", "required": True, "text": f"problem {number}"}
                             for number in range(22)])
        self.commit({name: "right\n" for name in files})
        self.review("pass", paths_=list(files))
        passed, fix = self.last_review(), self.deliver()
        for release in ("one", "two"):                          # later releases of other jobs
            self.other_job({name: f"right, and {release}\n" for name in files})
        self.assertEqual(self.opened_ids(), [])
        self.commit({"src/c.py": "c, changed by this job\n"})
        self.review("fail", [{"path": "src/c.py", "required": True, "text": "the real one"}])
        again = fold(self.entries("widget")).of("review")[-1]
        self.assertEqual(again["paths"], ["src/c.py"])          # other jobs' files are not this job's to review
        self.assertFalse(again["findings"][0].get("lowered"))   # and it was no correction review
        self.assertEqual(self.opened_ids(), ["a4.1"])
        self.assertEqual(self.closing("a2.22"), f"passed in entry {passed}")
        for typed in (True, False):
            status = commands.status(self.repo, None, remote=False, typed=typed)
            self.assertEqual([row.split()[0] for row in status["open_required_findings"]], ["a4.1"])
            earlier = status["findings_closed_earlier"]
            self.assertEqual(len(earlier), 22)
            self.assertTrue(earlier[0].startswith("a2.1 "), earlier[0])
            self.assertTrue(earlier[0].endswith(f"[passed in entry {passed} by review a3, delivered with {fix[:12]}]"), earlier[0])
            self.assertEqual(status["review_rounds"], {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 1})
        self.assertEqual([need for need in status["gate"] if need.startswith("finding ")],
                         [need for need in status["gate"] if need.startswith("finding a4.1 ")])
        commands.record(self.repo, None, auto_round=True, why="One narrow problem is left.")

    def test_the_list_of_all_objectives_has_no_field_for_findings_closed_earlier(self):
        self.fixed()
        self.assertNotIn("findings_closed_earlier", commands.status(self.repo, None, remote=False, typed=True))
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        status = commands.status(self.repo, None, remote=False, typed=True)
        self.assertEqual(len(status["findings_closed_earlier"]), 1)
        self.assertNotIn("findings_closed_earlier", str(status.get("decisions")) + str(status.get("pending_decisions")))
        listed = commands.listing(typed=True)
        self.assertEqual(set(listed) - {"waits"}, {"schema", "objectives", "coordinator_refusals"})
        self.assertEqual([set(row) for row in listed["objectives"]], [
            {"objective", "repository", "worktree", "branch", "run", "pr", "target", "opened", "unaccepted",
             "assignment_records", "events"}])

    def test_a_finding_fixed_in_another_file_stays_closed_while_the_candidate_leaves_that_file_alone(self):
        self.raised()
        self.commit({"src/b.py": "b fixed\n"})
        self.review("pass", paths_=["src/b.py"], marks=[{"finding": "a2.1", "fixed": True, "files": ["src/b.py"]}])
        fixed = self.last_review()
        self.deliver()
        self.other_job({"src/b.py": "b fixed, and more\n"})
        self.commit({"src/c.py": "later work\n"})
        self.assertEqual(self.closing(), f"fixed in entry {fixed}")
        self.commit({"src/b.py": "b changed by this job\n"})
        self.assertIsNone(self.closing())
        self.commit({"src/b.py": "b fixed, and more\n"})
        self.assertEqual(self.closing(), f"fixed in entry {fixed}")
        self.other_job({"src/b.py": "b\n"})
        self.assertIsNone(self.closing())                       # the fix is undone, though a.py never changed

    def test_it_is_open_when_the_candidate_changes_the_file_itself(self):
        self.fixed()
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        self.commit({"src/a.py": "a changed by this job\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_it_is_open_when_the_fix_was_not_delivered(self):
        self.fixed()
        self.other_job({"src/a.py": "a from another job\n"}, take="theirs")
        self.assertEqual((self.repo / "src/a.py").read_text(), "a from another job\n")
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_it_is_open_while_the_candidate_has_not_taken_the_delivered_fix_from_the_target(self):
        self.fixed()
        self.deliver()
        self.git(self.repo, "switch", "-q", "-c", "older", "origin/main^1")     # the target before the fix reached it
        self.commit({"src/c.py": "c on the older base\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])
        self.git(self.repo, "rm", "-q", "src/c.py")
        self.git(self.repo, "commit", "-q", "-m", "leave c.py to the target")
        self.git(self.repo, "merge", "-q", "--no-edit", "main")
        self.assertEqual(self.opened_ids(), [])

    def test_it_is_open_when_the_candidate_changes_only_the_mode_of_the_file(self):
        self.fixed()
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        (self.repo / "src/a.py").chmod(0o755)
        self.commit({})
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_it_is_open_when_no_review_ever_closed_it(self):
        self.raised()
        self.commit({"src/a.py": "a, said to be fixed\n"})
        self.review("pass", paths_=["src/b.py"])
        self.review("pass", paths_=["src/a.py"], outcome="failed")      # not completed, so it closes nothing
        self.deliver()
        self.other_job({"src/a.py": "a, changed again\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_it_is_open_when_the_faulty_content_is_back(self):
        self.fixed()
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        self.other_job({"src/a.py": "a\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])
        self.other_job({"src/a.py": "a\n"}, mode=0o755)         # the same content under another file mode
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_it_is_open_when_the_content_a_review_marked_still_open_is_back(self):
        self.raised()
        self.commit({"src/a.py": "a, half fixed\n"})
        self.review("pass", paths_=["src/a.py"], marks=[{"finding": "a2.1", "fixed": False}])
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass", paths_=["src/a.py"])
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        self.other_job({"src/a.py": "a, half fixed\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_it_is_open_when_a_review_recorded_later_says_so(self):
        self.raised()
        slow = commands.dispatch(self.repo, None, role="review", title="slow", spec="Review it.", route="codex/sol/high", reason="t")
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass", paths_=["src/a.py"])
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        self.finish(slow["task"], {"outcome": "succeeded", "verdict": "pass", "findings": [],
                                   "marks": [{"finding": "a2.1", "fixed": False}]})
        commands.accept(self.repo, None, slow["assignment"])
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_a_late_review_of_a_commit_older_than_the_fault_shows_no_fix(self):
        self.implement({"src/a.py": "a, still right\n"})
        slow = commands.dispatch(self.repo, None, role="review", title="slow", spec="Review it.", route="codex/sol/high", reason="t")
        self.commit({"src/a.py": "a, now wrong\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "a is wrong"}])
        self.finish(slow["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, slow["assignment"])
        self.deliver()
        self.other_job({"src/a.py": "a, now wrong, and more\n"})
        self.assertEqual(self.opened_ids(), ["a3.1"])

    def test_a_late_review_of_a_commit_beside_the_fault_shows_no_fix(self):
        """Neither commit has the other: the one that passed never held the fault, so it fixed nothing."""
        base, _ = self.implement({"src/a.py": "a\n"})
        beside = self.commit({"src/a.py": "a, version x\n"})
        slow = [commands.dispatch(self.repo, None, role="review", title="x", spec="Review it.", route="codex/sol/high", reason="t")]
        self.git(self.repo, "reset", "-q", "--hard", base)
        self.commit({"src/a.py": "a, version y, wrong\n"})
        slow.append(commands.dispatch(self.repo, None, role="review", title="y", spec="Review it.", route="codex/sol/high", reason="t"))
        self.git(self.repo, "merge", "-q", "--no-edit", "-Xours", beside)
        self.assertEqual((self.repo / "src/a.py").read_text(), "a, version y, wrong\n")
        for started, verdict, findings in ((slow[1], "fail", [{"path": "src/a.py", "required": True, "text": "y is wrong"}]),
                                           (slow[0], "pass", [])):
            self.finish(started["task"], {"outcome": "succeeded", "verdict": verdict, "findings": findings})
            commands.accept(self.repo, None, started["assignment"])
        self.assertEqual(self.opened_ids(), ["a3.1"])
        self.deliver()
        self.other_job({"src/a.py": "a, version y, wrong, and more\n"})
        self.assertEqual(self.opened_ids(), ["a3.1"])

    def test_it_is_open_when_this_job_itself_delivered_the_faulty_content_again(self):
        self.fixed()
        self.commit({"src/a.py": "a\n"})
        self.review("pass", paths_=["src/a.py"])
        self.assertEqual(self.opened_ids(), ["a2.1"])
        self.deliver()
        self.other_job({"src/a.py": "a, and more\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_only_a_commit_that_a_counting_review_read_shows_the_delivered_fix(self):
        self.fixed()
        self.git(self.repo, "commit", "-q", "--amend", "-m", "the same fix under another commit")
        self.review("pass", paths_=["src/b.py"], outcome="failed")
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_it_is_open_when_git_fails_on_one_question_about_the_history(self):
        self.raised()
        fault = self.head()
        still_faulty = self.commit({"src/c.py": "c, other work\n"})
        self.review("pass", paths_=["src/c.py"])
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass", paths_=["src/a.py"])
        newest = self.commit({"src/b.py": "b, other work\n"})
        self.review("pass", paths_=["src/b.py"])
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        base, real = self.git(self.repo, "merge-base", "HEAD", "origin/main"), gitio.git
        for name, question in (("delivered", (newest, base)), ("holds the fault", (fault, newest)),
                               ("undone, in the target", (still_faulty, base)), ("undone, before the fix", (still_faulty, newest))):
            asked = []

            def fails_once(cwd, *args, **options):
                if args != ("merge-base", "--is-ancestor", *question):
                    return real(cwd, *args, **options)
                asked.append(args)
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: unreadable")

            with self.subTest(question=name), patch.object(gitio, "git", side_effect=fails_once):
                self.assertEqual(self.opened_ids(), ["a2.1"])
                self.assertTrue(asked)

    def test_a_fix_of_the_file_mode_alone_stays_closed_until_the_old_mode_is_back(self):
        self.raised()
        (self.repo / "src/a.py").chmod(0o755)
        self.commit({})
        self.review("pass", paths_=["src/a.py"])
        self.deliver()
        self.other_job({"src/a.py": "a, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        self.other_job({"src/a.py": "a, and still more\n"}, mode=0o644)
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_a_delivered_finding_that_names_no_file_answers_for_every_path_of_its_review(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", [{"path": None, "required": True, "text": "the two disagree"}])
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass")
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        self.commit({"src/b.py": "b changed by this job\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_it_is_open_when_git_does_not_know_the_target(self):
        self.fixed()
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        self.git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_a_finding_on_a_file_that_stays_deleted_follows_the_files_that_closed_it(self):
        self.implement({"README.md": None, "src/b.py": "b\n"})
        self.review("fail", [{"path": "README.md", "required": True, "text": "b must replace it"}])
        self.commit({"src/b.py": "b fixed\n"})
        self.review("pass")
        self.assertEqual(self.opened_ids(), [])
        self.deliver()
        self.other_job({"src/b.py": "b fixed, and more\n"})
        self.assertEqual(self.opened_ids(), [])
        self.other_job({"src/b.py": "b\n"})
        self.assertEqual(self.opened_ids(), ["a2.1"])

    def test_the_way_after_a_pass_at_the_cap_counts_no_delivered_finding(self):
        self.write_routes(ROUTES + "review_cap: 1\n")
        self.raised()
        self.refused("review_cap", self.review)
        commands.record(self.repo, None, scope="Cut the optional part.")
        self.commit({"src/a.py": "a fixed\n"})
        self.review("pass", paths_=["src/a.py"])
        self.deliver()
        self.other_job({"src/a.py": "a fixed, and more\n"})
        self.commit({"src/c.py": "c, changed by this job\n"})
        self.review("pass")
        state = fold(self.entries("widget"))
        target = log.path("acme--widgets", "widget")
        self.assertTrue(commands._passed_last(state, target, self.repo))
