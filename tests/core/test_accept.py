from contextlib import redirect_stderr
from copy import deepcopy
import io
import json
import subprocess
from unittest.mock import patch

from pod import cli, commands, orca
from tests.core.support import CoreCase, ROUTES


class AcceptTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.opened()

    def facts(self, kind):
        return [entry for entry in self.entries("widget") if entry.get("fact") == kind]

    def test_pod_reads_the_result_and_the_diff_and_the_coordinator_states_only_the_decision(self):
        commit, output = self.implement({"src/a.py": "a\n"}, paths=["src"], checks=[{"command": "make test", "exit": 0}])
        self.assertEqual((output["outcome"], output["decision"]), ("succeeded", "integrated"))
        result = self.facts("result")[0]
        self.assertEqual((result["commit"], result["paths"], result["integrated_at"], result["contained"]),
                         (commit, ["src/a.py"], commit, True))
        check = self.facts("check")[0]
        self.assertEqual((check["commit"], check["tree"], check["exit"], check["source"]),
                         (commit, self.git(self.repo, "rev-parse", "HEAD^{tree}"), 0, "reported by a1"))
        self.assertEqual(output["facts"], [result["n"], check["n"]])

    def test_paths_outside_the_declared_set_are_flagged(self):
        _, output = self.implement({"src/a.py": "a\n", "README.md": "changed\n"}, paths=["src"])
        self.assertEqual(output["outside_declared_paths"], ["README.md"])
        self.assertEqual(self.facts("result")[0]["outside"], ["README.md"])

    def test_a_decision_is_required_for_work_that_writes(self):
        started = commands.dispatch(self.repo, None, role="implement", title="w", spec="Do.")
        self.finish(started["task"], {"outcome": "succeeded"})
        self.refused("decision_required", commands.accept, self.repo, None, "a1")
        output = commands.accept(self.repo, None, "a1", discarded=True, why="superseded")
        self.assertEqual(output["decision"], "discarded")

    def test_a_result_is_never_recorded_before_the_worker_reports_and_is_recorded_once(self):
        started = commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        self.refused("not_finished", commands.accept, self.repo, None, "a1")
        self.refused("assignment_unknown", commands.accept, self.repo, None, "a9")
        self.assertEqual(self.facts("result"), [])
        self.finish(started["task"], {"outcome": "succeeded", "summary": "found it"})
        self.assertEqual(commands.accept(self.repo, None, "a1")["summary"], "found it")
        count = len(self.entries("widget"))
        self.assertEqual(commands.accept(self.repo, None, "a1")["already"], True)
        self.assertEqual(len(self.entries("widget")), count)

    def test_what_was_not_observed_is_not_recorded_as_success(self):
        started = commands.dispatch(self.repo, None, role="implement", title="w", spec="Do.")
        head = self.commit({"x": "x\n"})
        self.finish(started["task"], None, text="All tests pass, trust me.")       # no result object, no commit named
        output = commands.accept(self.repo, None, "a1", integrated=head)
        self.assertIn("named no result commit", output["note"])
        result = self.facts("result")[0]
        self.assertEqual((result["commit"], result["paths"], result["contained"]), (None, [], False))
        self.assertEqual(self.facts("check"), [])
        failed = commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        self.finish(failed["task"], {"outcome": "succeeded"}, outcome="failed")
        self.assertEqual(commands.accept(self.repo, None, "a2")["outcome"], "failed")   # Orca's outcome, not the claim

    def test_a_commit_that_does_not_hold_the_result_is_reported(self):
        started = commands.dispatch(self.repo, None, role="implement", title="w", spec="Do.")
        base = self.git(self.repo, "rev-parse", "HEAD")
        result = self.commit({"src/a.py": "worker\n"})
        self.git(self.repo, "reset", "-q", "--hard", base)
        elsewhere = self.commit({"src/a.py": "rewritten by hand\n"})
        self.finish(started["task"], {"outcome": "succeeded", "commit": result})
        output = commands.accept(self.repo, None, "a1", integrated=elsewhere)
        self.assertIn("does not contain", output["note"])
        self.assertFalse(self.facts("result")[0]["contained"])

    def test_a_review_becomes_a_review_fact_bound_to_the_reviewed_commit(self):
        commit, _ = self.implement({"src/a.py": "a\n"})
        output = self.review("fail", [{"path": "src/a.py", "required": True, "text": "off by one"},
                                      {"path": None, "required": False, "text": "naming"}])
        self.assertEqual(output["verdict"], "fail")
        self.assertEqual(output["findings"], ["a2.1 required (basis: none) src/a.py: off by one", "a2.2 advisory : naming"])
        review = self.facts("review")[0]
        self.assertEqual((review["commit"], review["paths"], review["reviewer"], review["wrote"]),
                         (commit, ["src/a.py"], "a2", False))
        self.assertNotIn("basis", review["findings"][0])
        self.assertNotIn("basis", review["findings"][1])

    def test_finding_basis_is_stored_when_valid_normalised_when_malformed_and_shown_in_status_and_resume(self):
        self.implement({"src/a.py": "a\n"})
        output = self.review("fail", [
            {"path": "src/a.py", "required": True, "basis": "a", "text": "repro bug"},
            {"path": "src/a.py", "required": True, "basis": "b", "text": "data loss"},
            {"path": "src/a.py", "required": True, "basis": "advisory", "text": "flagged"},
            {"path": "src/a.py", "required": True, "text": "missing basis"},
            {"path": "src/a.py", "required": True, "basis": "c", "text": "unknown string"},
            {"path": "src/a.py", "required": True, "basis": "A", "text": "wrong case"},
            {"path": "src/a.py", "required": True, "basis": 123, "text": "non-string int"},
            {"path": "src/a.py", "required": True, "basis": True, "text": "non-string bool"},
            {"path": "src/a.py", "required": False, "basis": "advisory", "text": "style note"},
            {"path": "src/a.py", "required": False, "text": "plain note"},
            {"path": "src/a.py", "required": False, "basis": ["a"], "text": "bad list basis"},
        ])
        stored = self.facts("review")[0]["findings"]
        self.assertEqual([row.get("basis") for row in stored[:3]], ["a", "b", "advisory"])
        for row in stored[3:8]:
            self.assertNotIn("basis", row)
        self.assertEqual(stored[8].get("basis"), "advisory")
        self.assertNotIn("basis", stored[9])
        self.assertNotIn("basis", stored[10])
        self.assertEqual(output["findings"][0], "a2.1 required (basis: a) src/a.py: repro bug")
        self.assertEqual(output["findings"][3], "a2.4 required (basis: none) src/a.py: missing basis")
        self.assertEqual(output["findings"][4], "a2.5 required (basis: none) src/a.py: unknown string")
        self.assertEqual(output["findings"][8], "a2.9 advisory (basis: advisory) src/a.py: style note")
        self.assertEqual(output["findings"][9], "a2.10 advisory src/a.py: plain note")
        self.assertEqual(output["findings"][10], "a2.11 advisory src/a.py: bad list basis")
        expected_open = [
            "a2.1 (basis: a) src/a.py: repro bug",
            "a2.2 (basis: b) src/a.py: data loss",
            "a2.3 (basis: advisory) src/a.py: flagged",
            "a2.4 (basis: none) src/a.py: missing basis",
            "a2.5 (basis: none) src/a.py: unknown string",
            "a2.6 (basis: none) src/a.py: wrong case",
            "a2.7 (basis: none) src/a.py: non-string int",
            "a2.8 (basis: none) src/a.py: non-string bool",
        ]
        for view in (commands.status(self.repo, None, remote=False),
                     commands.status(self.repo, None, remote=False, typed=True),
                     commands.resume(self.repo, None)):
            self.assertEqual(view["open_required_findings"], expected_open)

    def test_a_correction_review_lists_the_open_findings_and_records_only_well_formed_marks_on_them(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "off by one"},
                             {"path": "src/a.py", "required": False, "text": "naming"},
                             {"path": "src/b.py", "required": True, "text": "leaks"}])
        first = self.entries("widget")
        self.assertFalse([row for row in first if "corrects" in row or "marks" in row])      # a first review has neither
        self.assertNotIn("Earlier findings", self.orca()["tasks"]["task_2"]["spec"])
        self.commit({"src/a.py": "a fixed\n"})
        marks = [{"finding": "a2.1", "fixed": True, "files": [" src/a.py ", 7, ""], "extra": "x"},
                 {"finding": "a2.2", "fixed": True, "files": ["src/a.py"]},            # advisory: never listed
                 {"finding": "a2.3", "fixed": "no", "files": []}, {"finding": "a9.1", "fixed": True}, {"finding": ["a2.1"]}, "a2.1"]
        output = self.review("pass", marks=marks)
        spec = self.orca()["tasks"]["task_3"]["spec"]
        self.assertIn("- a2.1 (basis: none) src/a.py: off by one", spec)
        self.assertIn("- a2.3 (basis: none) src/b.py: leaks", spec)
        self.assertNotIn("a2.2 ", spec.split("## Earlier findings still open")[1].split("Check each one")[0])
        self.assertIn('"marks": [', spec)
        self.assertEqual(next(row["corrects"] for row in self.entries("widget") if row.get("corrects")), ["a2.1", "a2.3"])
        self.assertEqual(self.facts("review")[-1]["marks"], [{"finding": "a2.1", "fixed": True, "files": ["src/a.py"]}])
        self.assertEqual(output["earlier_findings"], [f"a2.1 fixed by src/a.py: closed (fixed in entry {self.facts('review')[-1]['n']})"])

        self.commit({"src/b.py": "b changed\n"})
        output = self.review("pass", marks=[{"finding": "a2.3", "fixed": True, "files": ["src/b.py"]}, {"finding": "a2.3", "fixed": False}])
        self.assertEqual(output["earlier_findings"], ["a2.3 still open"])   # contradictory marks leave it open
        for malformed in ("fixed", {"finding": "a2.3"}, 3):
            self.assertNotIn("earlier_findings", self.review("pass", marks=malformed))

    def test_partial_findings_without_a_verdict_preserve_and_display_basis(self):
        self.implement({"src/a.py": "a\n"})
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.",
                                    route="codex/sol/high", reason="test review")
        self.finish(started["task"], {
            "outcome": "succeeded",
            "findings": [
                {"path": "src/a.py", "required": True, "basis": "a", "text": "repro bug"},
                {"path": "src/a.py", "required": True, "text": "missing basis"},
                {"path": "src/a.py", "required": False, "text": "style note"},
            ],
        })
        output = commands.accept(self.repo, None, "a2")
        self.assertEqual(self.facts("review"), [])
        self.assertEqual(output["partial_findings"], [
            "a2.1 required (basis: a) src/a.py: repro bug",
            "a2.2 required (basis: none) src/a.py: missing basis",
            "a2.3 advisory src/a.py: style note",
        ])
        stored = self.facts("result")[-1]["partial_findings"]
        self.assertEqual(stored[0].get("basis"), "a")
        self.assertNotIn("basis", stored[1])
        self.assertNotIn("basis", stored[2])
        expected_notes = [
            "- a2 partial required (basis: a) src/a.py: repro bug",
            "- a2 partial required (basis: none) src/a.py: missing basis",
            "- a2 partial advisory src/a.py: style note",
        ]
        for view in (commands.status(self.repo, None, remote=False),
                     commands.resume(self.repo, None)):
            self.assertEqual(view["reviewer_notes"], expected_notes)
        retry = commands.dispatch(self.repo, None, role="review", title="r2", spec="Review again.",
                                  route="codex/sol/high", reason="retry review")
        packet = self.orca()["tasks"][retry["task"]]["spec"]
        for line in expected_notes:
            self.assertIn(line, packet)

    def test_review_packet_mentions_optional_finding_basis(self):
        self.implement({"src/a.py": "a\n"})
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.",
                                    route="codex/sol/high", reason="test review")
        packet = self.orca()["tasks"][started["task"]]["spec"]
        self.assertIn('optional "basis" ("a", "b" or "advisory")', packet)
        self.assertIn("project's review rules", packet)

    def test_accept_tidies_a_list_of_lines_and_says_which_locations_name_no_file(self):
        self.implement({"src/a.py": "a\n", "src/b.py:3\n4": "literal\n"})
        stated = {"src/a.py:970\n1221": "src/a.py:970, 1221", "src/a.py:1-4 ,\r\n 9  12 ": "src/a.py:1-4, 9, 12",
                  "src/a.py:120,223": "src/a.py:120,223", "src/a.py:7:2": "src/a.py:7:2", "src/a.py": "src/a.py",
                  "src/b.py:3\n4": "src/b.py:3\n4",                          # a tracked file of exactly that name
                  "src/gone.py:3\n4": "src/gone.py:3\n4", "src/a.py: pay()": "src/a.py: pay()", "src/": "src/",
                  "a.py": "a.py"}
        output = self.review("fail", [{"path": path, "required": True, "text": "wrong"} for path in stated])
        self.assertEqual([row["path"] for row in self.facts("review")[-1]["findings"]], list(stated.values()))
        self.assertIn("a2.1 required (basis: none) src/a.py:970, 1221: wrong", output["findings"])
        self.assertTrue(output["no_file"].startswith("a2.7, a2.8, a2.9: "), output["no_file"])
        self.assertIn(". a2.10 (a.py): no such file in the reviewed commit", output["no_file"])
        self.commit({"src/a.py": "a fixed\n"})
        output = self.review("pass", [{"path": ["src/a.py", "src/b.py"], "required": False, "text": "nit"}])
        self.assertTrue(output["no_file"].startswith("a3.1: "), output["no_file"])      # not text, and still recorded
        self.assertNotIn("no_file", self.review("pass", [{"path": None, "required": False, "text": "nit"},
                                                         {"path": "src/a.py:1", "required": False, "text": "nit"}]))

    def test_a_correction_review_blocks_only_on_a_finding_that_states_a_valid_reason(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "off by one"}])
        self.commit({"src/a.py": "a2\n", "src/b.py": "b2\n"})
        output = self.review("fail", [
            {"path": "src/a.py", "required": True, "basis": "a2.1", "text": "still off by one"},
            {"path": "src/a.py", "required": True, "basis": "a", "text": "real input breaks it"},
            {"path": "src/a.py", "required": True, "basis": "b", "text": "loses data"},
            {"path": "src/b.py", "required": True, "text": "could break one day"},
            {"path": "src/b.py", "required": True, "basis": "advisory", "text": "a nit"},
            {"path": "src/b.py", "required": True, "basis": "a9.9", "text": "names no open finding"},
            {"path": "src/b.py", "required": False, "text": "plain note"},
        ])
        stored = self.facts("review")[-1]["findings"]
        self.assertEqual([row["required"] for row in stored], [True, True, True, False, False, False, False])
        self.assertEqual([bool(row.get("lowered")) for row in stored], [False, False, False, True, True, True, False])
        self.assertEqual((stored[0]["basis"], stored[3]["text"]), ("a2.1", "could break one day"))
        self.assertNotIn("basis", stored[5])
        self.assertTrue(output["changed_to_advisory"].startswith("a3.4, a3.5, a3.6: the reviewer marked them required"))
        self.assertNotIn("covers nothing", output["changed_to_advisory"])
        self.assertEqual(output["findings"][0], "a3.1 required (basis: a2.1) src/a.py: still off by one")
        self.assertEqual(output["findings"][3], "a3.4 advisory src/b.py: could break one day")
        self.assertEqual(commands.status(self.repo, None, remote=False)["open_required_findings"], [
            "a2.1 (basis: none) src/a.py: off by one",
            "a3.1 (basis: a2.1) src/a.py: still off by one",
            "a3.2 (basis: a) src/a.py: real input breaks it",
            "a3.3 (basis: b) src/a.py: loses data",
        ])

    def test_a_failed_correction_review_with_no_valid_required_finding_never_becomes_a_pass(self):
        from pod import proof
        from pod.state import fold
        self.implement({"src/a.py": "a\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "off by one"}])
        fixed = self.commit({"src/a.py": "a2\n"})
        output = self.review("fail", [{"path": "src/a.py", "required": True, "text": "could break one day"}])
        self.assertEqual(output["verdict"], "fail")
        self.assertIn("it covers nothing", output["changed_to_advisory"])
        state = fold(self.entries("widget"))
        self.assertEqual(proof.coverage(self.repo, state, fixed, "origin/main")["uncovered"], ["src/a.py"])
        self.assertEqual([row["id"] for row in proof.open_required(self.repo, state, fixed)], ["a2.1"])
        self.assertEqual(commands.status(self.repo, None, remote=False)["review_rounds"]["failed"], 2)

    def test_a_finding_changed_to_advisory_keeps_the_earlier_finding_on_its_file_open(self):
        from pod import proof
        from pod.state import fold
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "off by one"}])
        elsewhere = {"path": "src/b.py", "required": True, "basis": "a", "text": "real input breaks it"}
        for path in ("src/a.py", "src/a.py:1", "src/gone.py:5", None, "src/", "src/a.py: pay()", "./src/a.py"):
            with self.subTest(path=path):
                fixed = self.commit({"src/a.py": f"a, fixed for {path}\n"})
                commands.record(self.repo, None, decision="One more round.", words="Go on.")
                self.review("fail", [elsewhere, {"path": path, "required": True, "text": "the earlier problem remains"}])
                rows = {row["id"]: row for row in proof.findings(self.repo, fold(self.entries("widget")), fixed)}
                self.assertTrue(rows["a2.1"]["open"])
        cover = proof.coverage(self.repo, fold(self.entries("widget")), fixed, "origin/main")
        self.assertNotIn("src/a.py", cover["uncovered"])                         # the changed finding blocks nothing itself
        fixed = self.commit({"src/a.py": "a, fixed at last\n"})
        commands.record(self.repo, None, decision="One more round.", words="Go on.")
        self.review("fail", [elsewhere, {"path": "src/b.py", "required": True, "text": "a nit on the other file"}])
        rows = {row["id"]: row for row in proof.findings(self.repo, fold(self.entries("widget")), fixed)}
        self.assertFalse(rows["a2.1"]["open"])                                   # nothing was changed on its own file

    def test_a_finding_on_a_deleted_file_stays_open_beside_one_changed_to_advisory(self):
        from pod import proof
        from pod.state import fold
        self.git(self.repo, "switch", "-q", "main")
        self.commit({"old.py": "old\n", "g.py": "import old\n"})
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        self.git(self.repo, "reset", "-q", "--hard", "main")
        self.commit({"old.py": None})
        self.review("fail", [{"path": "old.py", "required": True, "text": "g.py still imports it"}])
        self.commit({"g.py": "import old  # still\n"})
        output = self.review("pass", [{"path": "g.py", "required": True, "text": "it still imports old"}])
        self.assertIn("changed_to_advisory", output)
        opened = lambda: [row["id"] for row in proof.open_required(self.repo, fold(self.entries("widget")),
                                                                   self.git(self.repo, "rev-parse", "HEAD"))]
        self.assertEqual(opened(), ["a1.1"])
        self.commit({"g.py": "pass\n"})
        self.review("pass")
        self.assertEqual(opened(), [])

    def test_accept_says_when_a_fixed_mark_came_with_a_failure_that_closes_nothing(self):
        self.implement({"src/a.py": "a\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "off by one"}])
        self.commit({"src/a.py": "a fixed\n"})
        output = self.review("fail", [{"path": "src/a.py", "required": True, "text": "a nit"}],
                             marks=[{"finding": "a2.1", "fixed": True, "files": ["src/a.py"]}])
        self.assertEqual(output["earlier_findings"], [
            "a2.1 fixed by src/a.py: stays open, because a failed review with no required finding left closes nothing"])

    def test_a_fixed_mark_closes_the_earlier_finding_beside_one_changed_to_advisory(self):
        from pod import proof
        from pod.state import fold
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "off by one"}])
        fixed = self.commit({"src/a.py": "a fixed\n"})
        findings = [{"path": "src/b.py", "required": True, "basis": "a", "text": "real input breaks it"},
                    {"path": "src/a.py", "required": True, "text": "could break one day"}]
        for marks, closed in (([], False), ([{"finding": "a2.1", "fixed": False}], False),
                              ([{"finding": "a2.1", "fixed": True, "files": ["src/a.py"]}], True)):
            with self.subTest(marks=marks):
                commands.record(self.repo, None, decision="One more round.", words="Go on.")
                output = self.review("fail", findings, marks=marks)
                self.assertIn("changed_to_advisory", output)
                state = fold(self.entries("widget")[:self.facts("review")[-1]["n"] + 1])
                only = [row for row in state.of("review") if row["reviewer"] in ("a2", self.facts("review")[-1]["reviewer"])]
                state.facts = [row for row in state.facts if row["fact"] != "review" or row in only]
                self.assertEqual(bool(proof.finding_closed(self.repo, state, "a2.1", fixed)), closed)

    def test_pod_decides_and_says_what_a_correction_review_is(self):
        self.implement({"src/a.py": "a\n"})

        def dispatched():
            started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.",
                                        route="codex/sol/high", reason="r")
            return started, self.orca()["tasks"][started["task"]]["spec"]

        first, packet = dispatched()
        self.assertNotIn("correction review", packet)
        self.assertIn('optional "basis" ("a", "b" or "advisory")', packet)
        self.finish(first["task"], {"outcome": "succeeded", "verdict": "fail", "findings": [
            {"path": "src/a.py", "required": True, "basis": "a9.9", "text": "off by one"}]})
        output = commands.accept(self.repo, None, first["assignment"])
        self.assertNotIn("changed_to_advisory", output)                          # a first review keeps its rule
        self.assertEqual(output["findings"], ["a2.1 required (basis: none) src/a.py: off by one"])

        self.commit({"src/a.py": "a2\n"})
        second, packet = dispatched()
        self.assertIn("This is a correction review", packet)
        self.assertEqual(packet.count("- a2.1 (basis: none) src/a.py: off by one"), 1)
        self.assertIn('Every required finding must carry a "basis"', packet)
        self.assertNotIn('optional "basis"', packet)
        self.finish(second["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, second["assignment"])

        _, packet = dispatched()                                                 # nothing is open any more
        self.assertNotIn("correction review", packet)

    def test_a_review_without_a_verdict_or_by_a_reviewer_who_changed_files_proves_nothing(self):
        self.implement({"src/a.py": "a\n"})
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.",
                                    route="codex/sol/high", reason="test review")
        self.finish(started["task"], {"outcome": "succeeded", "summary": "looks good"})
        self.assertIn("no review is recorded", commands.accept(self.repo, None, "a2")["note"])
        self.assertEqual(self.facts("review"), [])
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.",
                                    route="codex/sol/high", reason="test review")
        fixed = self.commit({"src/a.py": "fixed by the reviewer\n"})
        self.finish(started["task"], {"outcome": "succeeded", "verdict": "pass", "commit": fixed})
        self.assertIn("covers nothing", commands.accept(self.repo, None, "a3")["note"])
        self.assertTrue(self.facts("review")[0]["wrote"])

    def stop(self, task, worker="stopped"):
        """What Orca 1.4.251 shows after `orchestration worker-stop`: the Task is blocked at once; a proven stop settles
        the worker as stopped and fails its Dispatch, a pending or unproven one leaves it stopping or stop_unknown.
        An abandon also fails the Dispatch without proving that the process ended."""
        state = self.orca()
        state["tasks"][task]["status"] = "blocked"
        row = next(item for item in state["workers"].values() if item["taskId"] == task)
        row.update(workerState=worker, **({"dispatchStatus": "failed"} if worker in ("stopped", "abandoned") else {}))
        row["terminalState"] = "retained" if worker == "stopped" else row["terminalState"]
        self.orca_file.write_text(json.dumps(state))

    def test_a_worker_orca_shows_stopped_before_it_reported_can_be_discarded_and_its_output_never_used(self):
        self.implement({"src/a.py": "a\n"})
        review = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.",
                                   route="codex/sol/high", reason="test review")
        writer = commands.dispatch(self.repo, None, role="implement", title="w", spec="Do.", paths_=["src"])
        head = self.commit({"src/a.py": "half done\n"})
        for started in (review, writer):
            self.stop(started["task"])
        self.refused("not_finished", commands.accept, self.repo, None, "a2")
        self.refused("not_finished", commands.accept, self.repo, None, "a3", integrated=head)
        output = commands.accept(self.repo, None, "a2", discarded=True, why="stopped by j3w1's decision")
        self.assertEqual((output["decision"], output["outcome"]), ("discarded", "unknown"))
        self.assertEqual(self.facts("review"), [])
        output = commands.accept(self.repo, None, "a3", discarded=True)
        self.assertEqual((output["decision"], output["outcome"]), ("discarded", "unknown"))
        result = self.facts("result")[-1]
        self.assertEqual((result["assignment"], result["commit"], result["paths"]), ("a3", None, []))
        self.assertEqual(self.facts("check"), [])

    def test_a_blocked_task_or_a_stop_orca_has_not_proven_is_not_a_stopped_worker(self):
        held = commands.dispatch(self.repo, None, role="investigate", title="asks", spec="Look.")
        state = self.orca()
        state["tasks"][held["task"]]["status"] = "blocked"          # waiting on a question or a permission
        self.orca_file.write_text(json.dumps(state))
        for worker in ("stopping", "stop_unknown", "abandoned", "stopped"):
            last = commands.dispatch(self.repo, None, role="investigate", title=worker, spec="Look.")
            self.stop(last["task"], worker=worker)
        state = self.orca()
        del state["workers"][last["dispatch"]]                      # a5 was stopped, and Orca no longer lists its worker
        self.orca_file.write_text(json.dumps(state))
        self.refused("not_finished", commands.accept, self.repo, None, "a1")
        for ident in ("a2", "a3", "a4", "a5"):
            self.refused("not_finished", commands.accept, self.repo, None, ident, discarded=True)
        self.assertEqual(self.orca().get("stop_calls", []), [])
        self.set_orca(worker_stop_error={"code": "stop_unknown", "message": "exit unproven"})
        self.refused("not_finished", commands.accept, self.repo, None, "a1", discarded=True)
        self.set_orca(worker_stop_error=None, fail="worker-list")
        self.refused("orca_unknown", commands.accept, self.repo, None, "a3", discarded=True)
        self.assertEqual(self.facts("result"), [])

    def test_the_refusal_for_a_worker_without_a_report_holds_the_whole_next_step(self):
        commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        fix = self.refused("not_finished", commands.accept, self.repo, None, "a1").fix
        for step in ("read its pane", "`pod accept a1 --refused` when its provider refused", "`pod accept a1 --discarded` otherwise",
                     "dispatch again"):
            self.assertIn(step, fix)

    def test_a_restart_abandoned_worker_is_refused_without_repeating_an_ineffective_stop(self):
        self.commit({"src/a.py": "candidate\n"})
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.",
                                    route="codex/sol/high", reason="test review")
        state = self.orca()
        state["tasks"][started["task"]]["status"] = "ready"
        state["workers"][started["dispatch"]].update(
            workerState="abandoned", dispatchStatus="failed", stage="terminal_missing",
            liveness="unverifiable", terminalState="retained")
        self.orca_file.write_text(json.dumps(state))
        before = self.entries("widget")
        for _ in range(2):
            error = self.refused("not_finished", commands.accept, self.repo, None, "a1", discarded=True)
            self.assertIn("its worker abandoned", str(error))
            self.assertIn("abandonment does not prove process exit", error.fix)
            self.assertIn("Pod cannot discard this unfinished Task", error.fix)
            self.assertIn(f"orca orchestration worker-show --dispatch {started['dispatch']}", error.fix)
            self.assertIn("follow Orca's recovery guidance", error.fix)
            self.assertIn("retain resources whose exit is unproven", error.fix)
            self.assertNotIn("stop the worker", error.fix)
        self.assertEqual(self.entries("widget"), before)
        self.assertEqual(self.orca(), state)

    def test_the_result_object_is_the_last_one_that_states_an_outcome(self):
        text = 'I ran {"x": 1} first.\n{"outcome": "failed"}\nthen fixed it\n{"outcome": "succeeded", "commit": null}\ntrailing {'
        self.assertEqual(commands.parse_result(text), {"outcome": "succeeded", "commit": None})
        self.assertEqual(commands.parse_result("no object here"), {})
        self.assertEqual(commands.parse_result(None), {})

    def test_refused_settle_records_void_structured_fact_and_status_fields(self):
        from pod import cli
        self.implement({"src/a.py": "a\n"})
        review = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.",
                                   route="codex/sol/high", reason="test review")
        self.stop(review["task"])
        # Cannot combine --refused with --integrated.
        self.refused("accept_invalid", commands.accept, self.repo, None, review["assignment"],
                     refused=True, integrated="HEAD")
        args = cli.parser().parse_args(["accept", review["assignment"], "--refused", "--why", "Codex refused"])
        before_settle = self.entries("widget")
        output = cli.execute(args, self.repo)
        self.assertEqual((output["decision"], output["void"], output["refusal"]), ("refused", True, "provider_refusal"))
        # a2.7: refusal settle writes one single atomic result fact (no separate assignment update line).
        added = self.entries("widget")[len(before_settle):]
        self.assertEqual(len(added), 1)
        self.assertEqual((added[0]["kind"], added[0]["fact"], added[0]["decision"], added[0]["refusal"]),
                         ("fact", "result", "refused", "provider_refusal"))
        self.assertEqual(self.facts("review"), [])
        result_fact = self.facts("result")[-1]
        self.assertEqual((result_fact["decision"], result_fact["refusal"], result_fact["why"]),
                         ("refused", "provider_refusal", "Codex refused"))
        # Repeating accept is idempotent and writes nothing more.
        before = self.entries("widget")
        repeat = commands.accept(self.repo, None, review["assignment"], refused=True)
        self.assertEqual(repeat, {"assignment": review["assignment"], "already": True, "decision": "refused",
                                  "void": True, "refusal": "provider_refusal"})
        self.assertEqual(self.entries("widget"), before)
        # pod status --json surfaces the refusal inside assignment_records[] and never at row or unaccepted level.
        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        self.assertIn("a2 review void (refused): r", status_doc["assignments"])
        rec = next(item for item in status_doc["assignment_records"] if item["assignment"] == review["assignment"])
        self.assertTrue(rec["void"])
        self.assertNotIn("accepted", rec)
        self.assertEqual([event["kind"] for event in rec["events"]], ["dispatched"])
        self.assertEqual(rec["refusal"], {
            "kind": "provider_refusal",
            "task": review["task"],
            "dispatch": review["dispatch"],
            "why": "Codex refused",
        })
        self.assertEqual(rec["effective_route"]["agent"], "codex")
        self.assertEqual(rec["review_independence"], rec["effective_route"]["fallback_tag"])
        impl_rec = next(item for item in status_doc["assignment_records"] if item["assignment"] == "a1")
        self.assertFalse(impl_rec["void"])
        self.assertEqual([event["kind"] for event in impl_rec["events"]], ["dispatched", "accepted"])
        listing = commands.listing(typed=True)
        row = listing["objectives"][0]
        self.assertNotIn("refusal", row)
        self.assertNotIn("refusal_of", row)
        self.assertEqual(row["unaccepted"], [])

    def test_refused_settle_allows_failed_task_without_report_and_refuses_any_reported_attempt(self):
        self.implement({"src/a.py": "a\n"})
        # Failed task with no report (Orca marked failed on refusal) settles cleanly.
        r1 = commands.dispatch(self.repo, None, role="review", title="r1", spec="Review.",
                               route="codex/sol/high", reason="test review")
        native = self.orca()
        native["tasks"][r1["task"]]["status"] = "failed"
        native["tasks"][r1["task"]]["result"] = None
        native["workers"][r1["dispatch"]].update(workerState="failed", dispatchStatus="failed")
        self.orca_file.write_text(json.dumps(native))
        settled = commands.accept(self.repo, None, r1["assignment"], refused=True)
        self.assertEqual((settled["decision"], settled["void"], settled["refusal"]), ("refused", True, "provider_refusal"))
        # Any attempt whose worker sent a report (verdict, partial finding, or plain failure text) is never void/refused.
        for name, payload, outcome in (
            ("verdict", {"outcome": "succeeded", "verdict": "fail", "findings": []}, "succeeded"),
            ("failed_with_report", {"outcome": "failed", "summary": "could not finish"}, "failed"),
            ("plain_text", None, "succeeded"),
        ):
            with self.subTest(name=name):
                r = commands.dispatch(self.repo, None, role="review", title=name, spec="Review.",
                                      route="codex/sol/high", reason="test review")
                self.finish(r["task"], payload, outcome=outcome)
                before = self.entries("widget")
                self.refused("refusal_has_report", commands.accept, self.repo, None, r["assignment"], refused=True)
                self.assertEqual(self.entries("widget"), before)

    def test_closed_tab_discarded_wakes_waiter_and_allows_replacement(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        started = commands.dispatch(self.repo, "widget", role="implement", title="write", spec="Do.", paths_=["src"])
        waiter = self.enqueue_waiter("waiter")
        handle = self.close_worker_tab(started)
        output = commands.accept(self.repo, "widget", started["assignment"], discarded=True)
        proof = {"proof": "terminal_closed", "handle": handle, "exit_cause": "operator_close",
                 "worker_stage": "process_exited"}
        self.assertEqual((output["decision"], output["outcome"], output["runtime_ended"]),
                         ("discarded", "unknown", proof))
        result, = self.facts("result")
        self.assertEqual((result["runtime_ended"], result["commit"], result["paths"]), (proof, None, []))
        self.assertEqual([row["to"] for row in self.orca()["run_mail"]], [f"run:{waiter}"])
        replacement = commands.dispatch(self.repo, "widget", role="implement", title="redo", spec="Redo.", paths_=["src"])
        self.assertEqual(replacement["assignment"], "a2")

    def test_closed_tab_refused_retries_failed_wake_on_replay(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        started = commands.dispatch(self.repo, "widget", role="implement", title="write", spec="Do.")
        waiter = self.enqueue_waiter("waiter")
        handle = self.close_worker_tab(started)
        self.set_orca(wake_refuses=True)
        with redirect_stderr(io.StringIO()):
            output = commands.accept(self.repo, "widget", started["assignment"], refused=True)
        self.assertEqual((output["decision"], output["void"], output["refusal"]), ("refused", True, "provider_refusal"))
        self.assertEqual(output["runtime_ended"], {"proof": "terminal_closed", "handle": handle,
                                                   "exit_cause": "operator_close", "worker_stage": "process_exited"})
        self.assertEqual(self.facts("result")[0]["runtime_ended"], output["runtime_ended"])
        self.assertEqual(self.orca().get("run_mail", []), [])
        before = self.entries("widget")
        self.set_orca(wake_refuses=False, terminal_show_unavailable=True)
        repeat = commands.accept(self.repo, "widget", started["assignment"], refused=True)
        self.assertTrue(repeat["already"])
        self.assertEqual(self.entries("widget"), before)
        self.assertEqual([row["to"] for row in self.orca()["run_mail"]], [f"run:{waiter}"])

    def test_closed_tab_accepts_only_observed_exit_kinds(self):
        started = commands.dispatch(self.repo, None, role="implement", title="write", spec="Do.")
        handle = self.close_worker_tab(started)
        state = self.orca()
        for cause in ({"kind": "unknown", "reason": "stop_unverified"}, {"kind": "unknown", "reason": "host_lost"},
                      {"kind": "stop_unverified"}, {"kind": "host_lost"}, {"kind": "future_kind"},
                      {"kind": "signaled", "signal": 15}, {"kind": "exited", "exitCode": 0}):
            with self.subTest(cause=cause):
                state["workers"][started["dispatch"]]["liveTerminal"]["exitCause"] = cause
                state["terminal_show_replies"][handle]["terminal"]["exitCause"] = cause
                self.set_orca(**state)
                if cause["kind"] in ("signaled", "exited"):
                    self.assertEqual(orca.terminal_closed(started["dispatch"])["exit_cause"], cause["kind"])
                else:
                    self.refused("not_finished", commands.accept, self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(self.facts("result"), [])

    def test_closed_tab_requires_discard_or_refusal_and_positive_exit_proof(self):
        started = commands.dispatch(self.repo, None, role="implement", title="write", spec="Do.")
        handle = self.close_worker_tab(started)
        args = (commands.accept, self.repo, None, started["assignment"])
        before = self.entries("widget")
        for flags in ({}, {"integrated": "HEAD"}, {"integrated": "HEAD", "discarded": True}):
            with self.subTest(flags=flags):
                self.refused("not_finished", *args, **flags)

        state = self.orca()
        for name, change in (
            ("connected", lambda w, t: t.update(connected=True)),
            ("missing connection", lambda w, t: t.pop("connected")),
            ("non-boolean connection", lambda w, t: t.update(connected=0)),
            ("missing cause", lambda w, t: t.pop("exitCause")),
            ("malformed cause", lambda w, t: t.update(exitCause="operator_close")),
            ("empty kind", lambda w, t: t.update(exitCause={"kind": " "})),
            ("different handle", lambda w, t: t.update(handle="term_other")),
            ("missing observation", lambda w, t: w.pop("observation")),
            ("missing status", lambda w, t: w["observation"].pop("status")),
            ("missing exact", lambda w, t: w["observation"].pop("exactWorker")),
            ("changed identity", lambda w, t: w["observation"].update(status="identity_changed")),
            ("not exact", lambda w, t: w["observation"].update(exactWorker=False)),
            ("non-boolean exact", lambda w, t: w["observation"].update(exactWorker=1)),
            ("live process", lambda w, t: w["observation"].update(status="live")),
            ("unverifiable process", lambda w, t: w["observation"].update(status="unverifiable")),
            ("changed incarnation", lambda w, t: t.update(incarnationId="other")),
            ("changed pty", lambda w, t: t.update(ptyId="other")),
            ("changed pane", lambda w, t: t.update(leafId="other")),
            ("connected in worker-show", lambda w, t: w["liveTerminal"].update(connected=True)),
            ("conflicting cause", lambda w, t: w["liveTerminal"].update(exitCause={"kind": "unknown", "reason": "host_lost"})),
            ("live terminal verdict", lambda w, t: t.update(verdict="live")),
            ("wrong stage", lambda w, t: w.update(stage="terminal_missing")),
            ("remote", lambda w, t: w.update(hostScope={"kind": "remote"})),
            ("abandoned", lambda w, t: w.update(workerState="abandoned")),
        ):
            with self.subTest(name=name):
                case = deepcopy(state)
                change(case["workers"][started["dispatch"]], case["terminal_show_replies"][handle]["terminal"])
                self.set_orca(**case)
                error = self.refused("not_finished", *args, discarded=True)
                if name == "abandoned":
                    self.assertIn("abandonment does not prove process exit", error.fix)
        self.set_orca(**state, terminal_show_runtime_id="rt-other")
        self.refused("not_finished", *args, discarded=True)
        self.set_orca(**state, terminal_show_unavailable=True)
        self.refused("orca_unknown", *args, discarded=True)
        self.assertEqual(self.entries("widget"), before)

    def test_closed_tab_checks_worker_show_even_when_worker_list_matches(self):
        started = commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        self.close_worker_tab(started)
        shown = orca.call("orchestration", "worker-show", "--dispatch", started["dispatch"])
        for field, change in (("dispatch", {"id": "ctx_other"}), ("worker", {"dispatchId": "ctx_other"}),
                              ("worker", {"state": "abandoned"}), ("worker", {"agentTerminalHandle": None}),
                              ("worker", {"agentTerminalHandle": " "}), ("dispatch", {"hostScope": "local"}),
                              ("dispatch", {"assigneeHandle": "term_other"}), ("dispatch", {"assigneePaneKey": "other:leaf"}),
                              ("dispatch", {"processIncarnation": "other"}), ("terminal", {"handle": "term_other"}),
                              ("terminal", {"incarnationId": "other"}), ("terminalResource", {"terminalHandle": "term_other"}),
                              ("terminalResource", {"endpointIncarnation": "other"}),
                              ("terminalResource", {"ownerDispatchId": "ctx_other"}), ("worker", {"worktreeId": "other"})):
            with self.subTest(field=field, change=change):
                self.set_orca(worker_show_reply={**shown, field: {**shown[field], **change}})
                self.refused("not_finished", commands.accept, self.repo, None, started["assignment"], refused=True)
        self.assertEqual(self.facts("result"), [])

    def _simulate_runtime_restart(self, started, *, shape="a", live_runtime="rt-2", stale=True, live_terminal=False,
                                  drop_endpoint_id=False):
        state = self.orca()
        old_runtime = state.get("runtime_id") or "rt-1"
        state["runtime_id"] = live_runtime
        row = state["workers"][started["dispatch"]]
        handle = row["agentTerminalHandle"]
        if shape == "a":
            state["tasks"][started["task"]]["status"] = "blocked"
            row.update(
                workerState="abandoned", dispatchStatus="failed", lastFailure="abandoned",
                stage="abandoned", runtimeEpoch=live_runtime, endpointId=old_runtime,
                terminalState="active",
            )
        else:
            state["tasks"][started["task"]]["status"] = "dispatched"
            row.update(
                workerState="ready", dispatchStatus="dispatched", lastFailure=None,
                stage="restart_offered", runtimeEpoch=old_runtime, endpointId=old_runtime,
                terminalState="active",
            )
        if drop_endpoint_id:
            row.pop("endpointId", None)
        stale_list = [item for item in state.get("stale_terminals", []) if item != handle]
        live_list = [item for item in state.get("live_terminals", []) if item != handle]
        if stale:
            stale_list.append(handle)
        if live_terminal:
            live_list.append(handle)
        state["stale_terminals"] = stale_list
        state["live_terminals"] = live_list
        self.orca_file.write_text(json.dumps(state))
        return old_runtime, live_runtime, handle, row.get("processIncarnation")

    def test_runtime_ended_shape_a_abandoned_settles_discarded_and_refused_and_refuses_integrated(self):
        writer = commands.dispatch(self.repo, None, role="implement", title="w1", spec="Do.", paths_=["src"])
        head = self.commit({"src/a.py": "half done\n"})
        old_rt, live_rt, handle, incarnation = self._simulate_runtime_restart(writer, shape="a")
        before = self.entries("widget")
        # --integrated stays refused even with valid runtime-ended proof.
        self.refused("not_finished", commands.accept, self.repo, None, writer["assignment"], integrated=head)
        self.refused("not_finished", commands.accept, self.repo, None, writer["assignment"],
                     discarded=True, integrated=head)
        self.refused("accept_invalid", commands.accept, self.repo, None, writer["assignment"],
                     refused=True, integrated=head)
        self.assertEqual(self.entries("widget"), before)
        # --discarded settles and records the exact runtime-ended proof on the ledger entry.
        output = commands.accept(self.repo, None, writer["assignment"], discarded=True, why="orca updated")
        expected_proof = {
            "live_runtime": live_rt,
            "launching_runtime": old_rt,
            "launching_field": "terminalResource.endpointId",
            "handle": handle,
            "terminal_error": "terminal_handle_stale",
            "process_incarnation": incarnation,
        }
        self.assertEqual((output["decision"], output["outcome"], output["runtime_ended"]),
                         ("discarded", "unknown", expected_proof))
        result = self.facts("result")[-1]
        self.assertEqual(result["decision"], "discarded")
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["why"], "orca updated")
        self.assertEqual(result["runtime_ended"], expected_proof)
        self.assertEqual((result["commit"], result["paths"]), (None, []))
        # Objective can now dispatch a replacement implementer on the same paths.
        replacement = commands.dispatch(self.repo, None, role="implement", title="w2", spec="Redo.", paths_=["src"])
        self.assertEqual(replacement["assignment"], "a2")
        self.finish(replacement["task"], {"outcome": "succeeded", "commit": head})
        commands.accept(self.repo, None, replacement["assignment"], integrated=head)
        # Shape A also settles --refused (void attempt with runtime_ended proof).
        review = commands.dispatch(self.repo, None, role="review", title="r1", spec="Review.",
                                   route="codex/sol/high", reason="test review")
        old_rt2, live_rt2, handle2, incarnation2 = self._simulate_runtime_restart(review, shape="a", live_runtime="rt-3")
        refused_out = commands.accept(self.repo, None, review["assignment"], refused=True, why="runtime exited")
        self.assertEqual((refused_out["decision"], refused_out["void"], refused_out["refusal"]),
                         ("refused", True, "provider_refusal"))
        refused_fact = self.facts("result")[-1]
        self.assertEqual(refused_fact["runtime_ended"], {
            "live_runtime": live_rt2,
            "launching_runtime": old_rt2,
            "launching_field": "terminalResource.endpointId",
            "handle": handle2,
            "terminal_error": "terminal_handle_stale",
            "process_incarnation": incarnation2,
        })
        # Status JSON shape is unchanged (no extra top-level or assignment_records keys).
        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        self.assertNotIn("runtime_ended", status_doc)
        rec = next(item for item in status_doc["assignment_records"] if item["assignment"] == writer["assignment"])
        self.assertNotIn("runtime_ended", rec)

    def test_runtime_ended_shape_b_restart_offered_settles_discarded_via_endpoint_and_runtime_epoch(self):
        # Shape B with terminalResource.endpointId present.
        first = commands.dispatch(self.repo, None, role="implement", title="w1", spec="Do.", paths_=["src"])
        head = self.commit({"src/a.py": "wip\n"})
        old_rt, live_rt, handle, incarnation = self._simulate_runtime_restart(first, shape="b", live_runtime="rt-2")
        self.refused("not_finished", commands.accept, self.repo, None, first["assignment"], integrated=head)
        out1 = commands.accept(self.repo, None, first["assignment"], discarded=True)
        self.assertEqual(out1["decision"], "discarded")
        self.assertEqual(self.facts("result")[-1]["runtime_ended"], {
            "live_runtime": live_rt,
            "launching_runtime": old_rt,
            "launching_field": "terminalResource.endpointId",
            "handle": handle,
            "terminal_error": "terminal_handle_stale",
            "process_incarnation": incarnation,
        })
        # Shape B with terminalResource omitted: falls back to worker.runtimeEpoch.
        second = commands.dispatch(self.repo, None, role="investigate", title="s1", spec="Look.")
        old_rt2, live_rt2, handle2, incarnation2 = self._simulate_runtime_restart(
            second, shape="b", live_runtime="rt-3", drop_endpoint_id=True)
        out2 = commands.accept(self.repo, None, second["assignment"], discarded=True)
        self.assertEqual(out2["decision"], "discarded")
        self.assertEqual(self.facts("result")[-1]["runtime_ended"], {
            "live_runtime": live_rt2,
            "launching_runtime": old_rt2,
            "launching_field": "worker.runtimeEpoch",
            "handle": handle2,
            "terminal_error": "terminal_handle_stale",
            "process_incarnation": incarnation2,
        })

    def test_runtime_ended_requires_different_runtime_and_stale_local_terminal(self):
        started = commands.dispatch(self.repo, None, role="implement", title="w", spec="Do.", paths_=["src"])
        dispatch = started["dispatch"]
        base_state = self.orca()
        handle = base_state["workers"][dispatch]["agentTerminalHandle"]

        def mutate(fn):
            state = json.loads(json.dumps(base_state))
            state["tasks"][started["task"]]["status"] = "blocked"
            state["runtime_id"] = "rt-2"
            state["workers"][dispatch].update(
                workerState="abandoned", dispatchStatus="failed", lastFailure="abandoned",
                stage="abandoned", runtimeEpoch="rt-2", endpointId="rt-1", terminalState="active",
            )
            state["stale_terminals"] = [handle]
            state["live_terminals"] = []
            fn(state)
            self.orca_file.write_text(json.dumps(state))

        def base_worker_show_reply():
            return {
                "dispatch": {
                    "id": dispatch,
                    "status": "failed",
                    "lastFailure": "abandoned",
                    "hostScope": {"kind": "local"},
                },
                "worker": {
                    "dispatchId": dispatch,
                    "state": "abandoned",
                    "agentTerminalHandle": handle,
                    "stage": "abandoned",
                    "runtimeEpoch": "rt-2",
                },
                "terminalResource": {
                    "terminalHandle": handle,
                    "endpointId": "rt-1",
                },
            }

        def show_reply(fn):
            def apply(state):
                payload = base_worker_show_reply()
                fn(payload)
                state["worker_show_reply"] = payload
            return apply

        cases = [
            ("same_runtime_even_if_stale", lambda s: s["workers"][dispatch].update(endpointId="rt-2", runtimeEpoch="rt-2")),
            ("live_terminal_even_if_old_runtime", lambda s: s.update(stale_terminals=[], live_terminals=[handle])),
            ("non_stale_terminal_error", lambda s: s.update(stale_terminals=[], live_terminals=[])),
            ("live_terminal_in_worker_show", lambda s: s["workers"][dispatch].update(liveTerminal={"handle": handle})),
            ("remote_worker", lambda s: s["workers"][dispatch].update(hostScope={"kind": "remote", "hostId": "peer-1"})),
            ("host_scope_missing", lambda s: s["workers"][dispatch].pop("hostScope", None)),
            ("host_scope_remote_string", lambda s: s["workers"][dispatch].update(hostScope="remote")),
            ("host_scope_local_string", lambda s: s["workers"][dispatch].update(hostScope="local")),
            ("host_scope_without_kind", lambda s: s["workers"][dispatch].update(hostScope={"hostId": "peer-1"})),
            ("projection_not_dict", show_reply(lambda p: p.update(projection="local"))),
            ("projection_host_remote", lambda s: s["workers"][dispatch].update(projection={"host": {"kind": "remote", "hostId": "peer-1"}})),
            ("projection_host_remote_string", lambda s: s["workers"][dispatch].update(projection={"host": "remote"})),
            ("projection_host_without_kind", lambda s: s["workers"][dispatch].update(projection={"host": {"hostId": "peer-1"}})),
            ("dispatch_missing", show_reply(lambda p: p.pop("dispatch"))),
            ("dispatch_not_dict", show_reply(lambda p: p.update(dispatch="bad"))),
            ("dispatch_id_missing", show_reply(lambda p: p["dispatch"].pop("id"))),
            ("dispatch_id_mismatched", show_reply(lambda p: p["dispatch"].update(id="ctx_other"))),
            ("worker_dispatch_id_missing", show_reply(lambda p: p["worker"].pop("dispatchId"))),
            ("worker_dispatch_id_mismatched", show_reply(lambda p: p["worker"].update(dispatchId="ctx_other"))),
            ("terminal_resource_not_dict", show_reply(lambda p: p.update(terminalResource="bad"))),
            ("worker_show_refused", lambda s: s.update(worker_show_error={"code": "dispatch_not_found", "message": "missing"})),
            ("missing_live_runtime_meta", lambda s: s.update(runtime_id=None)),
            ("missing_launching_runtime", lambda s: (s["workers"][dispatch].pop("endpointId", None),
                                                     s["workers"][dispatch].pop("runtimeEpoch", None))),
            ("mismatched_resource_handle", lambda s: s["workers"][dispatch].update(terminalResourceHandle="term_other")),
            ("empty_resource_handle", lambda s: s["workers"][dispatch].update(terminalResourceHandle="")),
            ("mid_restart_runtime_mismatch", lambda s: s.update(terminal_show_runtime_id="rt-3")),
            ("terminal_show_missing_runtime_meta", lambda s: s.update(terminal_show_runtime_id=None)),
        ]
        before = self.entries("widget")
        for name, mutator in cases:
            with self.subTest(case=name):
                mutate(mutator)
                error = self.refused("not_finished", commands.accept, self.repo, None, started["assignment"], discarded=True)
                self.assertIn("abandonment does not prove process exit", error.fix)
                self.assertIn(f"orca orchestration worker-show --dispatch {dispatch}", error.fix)
                self.assertEqual(self.entries("widget"), before)
        # With both proofs intact (including local projection.host), the exact same assignment settles discarded.
        mutate(lambda s: s["workers"][dispatch].update(projection={"host": {"kind": "local"}}))
        settled = commands.accept(self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(settled["decision"], "discarded")
        self.assertEqual(self.facts("result")[-1]["runtime_ended"]["launching_runtime"], "rt-1")

    def test_runtime_ended_orca_unreadable_refuses_without_writing(self):
        started = commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        self._simulate_runtime_restart(started, shape="a")
        before = self.entries("widget")
        self.set_orca(fail="worker-show")
        self.refused("orca_unknown", commands.accept, self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(self.entries("widget"), before)
        self.set_orca(worker_show_error={"code": "runtime_unavailable", "message": "worker lookup unavailable"})
        self.refused("orca_unknown", commands.accept, self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(self.entries("widget"), before)
        self.set_orca(worker_show_error=None)
        self.set_orca(fail="terminal-show")
        self.refused("orca_unknown", commands.accept, self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(self.entries("widget"), before)
        self.set_orca(terminal_show_unavailable=True)
        self.refused("orca_unknown", commands.accept, self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(self.entries("widget"), before)
        self.set_orca(terminal_show_unavailable=False)
        settled = commands.accept(self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(settled["decision"], "discarded")

    def test_runtime_ended_repeat_accept_is_idempotent_and_wakes_capacity(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")

        def mark_liveness_unknown(dispatch):
            state = self.orca()
            state["workers"][dispatch]["projection"] = {"host": {"kind": "local"}, "liveness": {"verdict": "unknown"}}
            self.orca_file.write_text(json.dumps(state))

        # 1. First settle via runtime_ended fires capacity wake, and repeating accept returns already with no new log write.
        first = commands.dispatch(self.repo, "widget", role="implement", title="w1", spec="Do.", paths_=["src"])
        waiter1 = self.enqueue_waiter("waiter1")
        self._simulate_runtime_restart(first, shape="a", live_runtime="rt-2")
        mark_liveness_unknown(first["dispatch"])
        settled1 = commands.accept(self.repo, "widget", first["assignment"], discarded=True)
        self.assertEqual(settled1["decision"], "discarded")
        self.assertEqual([row["to"] for row in self.orca().get("run_mail", [])], [f"run:{waiter1}"])
        entries_after_first = self.entries("widget")
        repeat1 = commands.accept(self.repo, "widget", first["assignment"], discarded=True)
        self.assertEqual(repeat1, {"assignment": first["assignment"], "already": True, "decision": "discarded"})
        self.assertEqual(self.entries("widget"), entries_after_first)
        self.assertEqual(len(self.orca().get("run_mail", [])), 1)

        # 2. If the first wake failed, an already-accepted retry on a runtime_ended settlement still wakes the waiter
        #    without writing any new log entry.
        second = commands.dispatch(self.repo, "widget", role="implement", title="w2", spec="Do.", paths_=["src"])
        waiter2 = self.enqueue_waiter("waiter2")
        self._simulate_runtime_restart(second, shape="a", live_runtime="rt-3")
        mark_liveness_unknown(second["dispatch"])
        self.set_orca(wake_refuses=True)
        with redirect_stderr(io.StringIO()):
            settled2 = commands.accept(self.repo, "widget", second["assignment"], refused=True, why="orca exited")
        self.assertEqual((settled2["decision"], settled2["void"], settled2["refusal"]),
                         ("refused", True, "provider_refusal"))
        self.assertEqual([row["to"] for row in self.orca().get("run_mail", [])], [f"run:{waiter1}"])
        entries_after_second = self.entries("widget")
        self.set_orca(wake_refuses=False)
        repeat2 = commands.accept(self.repo, "widget", second["assignment"], refused=True)
        self.assertEqual(repeat2, {"assignment": second["assignment"], "already": True, "decision": "refused",
                                   "void": True, "refusal": "provider_refusal"})
        self.assertEqual(self.entries("widget"), entries_after_second)
        self.assertEqual([row["to"] for row in self.orca().get("run_mail", [])],
                         [f"run:{waiter1}", f"run:{waiter2}"])

    def test_idle_unreported_worker_shown_in_status_without_new_json_keys(self):
        idle = commands.dispatch(self.repo, "widget", role="implement", title="stuck", spec="Do.", paths_=["src"])
        working = commands.dispatch(self.repo, "widget", role="investigate", title="busy", spec="Look.")
        self.idle_worker(idle, activity="done")
        self.idle_worker(working, activity="working")

        plain_local = commands.status(self.repo, "widget", remote=False, typed=False)
        self.assertIn("a1 implement not read: stuck", plain_local["assignments"])

        typed_before = commands.status(self.repo, "widget", remote=False, typed=True)
        plain = commands.status(self.repo, "widget", remote=True, typed=False)
        typed = commands.status(self.repo, "widget", remote=True, typed=True)
        resumed = commands.resume(self.repo, "widget")

        expected_idle = "a1 implement idle, no report (next: pod accept a1 --refused|--discarded): stuck"
        for shown in (plain, typed, resumed):
            self.assertIn(expected_idle, shown["assignments"])
            self.assertIn("a2 investigate running: busy", shown["assignments"])
        # No new pod status --json top-level or assignment_records keys are introduced.
        self.assertEqual(set(typed), set(typed_before))
        for rec, rec_before in zip(typed["assignment_records"], typed_before["assignment_records"]):
            self.assertEqual(set(rec), set(rec_before))
        self.assertEqual(self.orca().get("stop_calls", []), [])

        # A reported worker is not shown as idle even if worker-list/worker-show still look ready.
        state = self.orca()
        state["tasks"][idle["task"]]["result"] = json.dumps({"outcome": "succeeded", "subject": "r", "body": "ok"})
        self.orca_file.write_text(json.dumps(state))
        after_report = commands.status(self.repo, "widget", remote=True, typed=False)
        self.assertIn("a1 implement running: stuck", after_report["assignments"])

    def test_idle_unreported_worker_discarded_stops_settles_wakes_and_frees_capacity(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        started = commands.dispatch(self.repo, "widget", role="implement", title="stuck", spec="Do.", paths_=["src"])
        waiter = self.enqueue_waiter("waiter")
        handle = self.idle_worker(started, activity="done")

        output = commands.accept(self.repo, "widget", started["assignment"], discarded=True, why="stuck on survey")
        proof = {"proof": "worker_stopped", "worker_state": "stopped", "handle": handle, "activity": "done"}
        self.assertEqual((output["decision"], output["outcome"], output["runtime_ended"]),
                         ("discarded", "unknown", proof))
        result, = self.facts("result")
        self.assertEqual((result["decision"], result["why"], result["runtime_ended"], result["commit"], result["paths"]),
                         ("discarded", "stuck on survey", proof, None, []))
        self.assertEqual(self.orca()["stop_calls"], [started["dispatch"]])
        self.assertEqual(self.orca()["workers"][started["dispatch"]]["workerState"], "stopped")
        self.assertEqual([row["to"] for row in self.orca().get("run_mail", [])], [f"run:{waiter}"])

        # Repeat accept is idempotent and does not call worker-stop again.
        before = self.entries("widget")
        repeat = commands.accept(self.repo, "widget", started["assignment"], discarded=True)
        self.assertEqual(repeat, {"assignment": started["assignment"], "already": True, "decision": "discarded"})
        self.assertEqual(self.entries("widget"), before)
        self.assertEqual(self.orca()["stop_calls"], [started["dispatch"]])

        # Capacity and overlapping paths are now free for a replacement dispatch.
        replacement = commands.dispatch(self.repo, "widget", role="implement", title="redo", spec="Redo.", paths_=["src"])
        self.assertEqual(replacement["assignment"], "a2")

    def test_idle_unreported_worker_refused_stops_settles_void_and_retries_failed_wake(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        self.implement({"src/a.py": "a\n"})
        review = commands.dispatch(self.repo, "widget", role="review", title="r1", spec="Review.",
                                   route="codex/sol/high", reason="test review")
        waiter = self.enqueue_waiter("waiter")
        handle = self.idle_worker(review, activity="done")

        self.set_orca(wake_refuses=True)
        before_settle = self.entries("widget")
        with redirect_stderr(io.StringIO()):
            output = commands.accept(self.repo, "widget", review["assignment"], refused=True, why="provider refusal screen")
        proof = {"proof": "worker_stopped", "worker_state": "stopped", "handle": handle, "activity": "done"}
        self.assertEqual((output["decision"], output["void"], output["refusal"], output["runtime_ended"]),
                         ("refused", True, "provider_refusal", proof))
        added = self.entries("widget")[len(before_settle):]
        self.assertEqual(len(added), 1)
        self.assertEqual((added[0]["kind"], added[0]["fact"], added[0]["decision"], added[0]["refusal"], added[0]["runtime_ended"]),
                         ("fact", "result", "refused", "provider_refusal", proof))
        self.assertEqual(self.facts("review"), [])
        self.assertEqual(self.orca()["stop_calls"], [review["dispatch"]])
        self.assertEqual(self.orca().get("run_mail", []), [])

        # Repeat accept retries the capacity wake without writing or stopping again.
        before_repeat = self.entries("widget")
        self.set_orca(wake_refuses=False)
        repeat = commands.accept(self.repo, "widget", review["assignment"], refused=True)
        self.assertEqual(repeat, {"assignment": review["assignment"], "already": True, "decision": "refused",
                                  "void": True, "refusal": "provider_refusal"})
        self.assertEqual(self.entries("widget"), before_repeat)
        self.assertEqual(self.orca()["stop_calls"], [review["dispatch"]])
        self.assertEqual([row["to"] for row in self.orca().get("run_mail", [])], [f"run:{waiter}"])

    def test_working_live_worker_without_report_stops_and_settles_on_refused_and_discarded(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        self.implement({"src/a.py": "a\n"})

        # Content-gate refusal mid-tool-call: activity is still 'working', no escalation.
        review = commands.dispatch(self.repo, "widget", role="review", title="r-cut", spec="Review.",
                                   route="codex/sol/high", reason="test review")
        waiter1 = self.enqueue_waiter("waiter1")
        handle1 = self.idle_worker(review, activity="working")
        # pod status still hints idle only when activity is done.
        shown = commands.status(self.repo, "widget", remote=True)
        self.assertIn("a2 review running: r-cut", shown["assignments"])

        refused_out = commands.accept(self.repo, "widget", review["assignment"], refused=True, why="content gate mid tool call")
        proof1 = {"proof": "worker_stopped", "worker_state": "stopped", "handle": handle1, "activity": "working"}
        self.assertEqual((refused_out["decision"], refused_out["void"], refused_out["refusal"], refused_out["runtime_ended"]),
                         ("refused", True, "provider_refusal", proof1))
        self.assertEqual(self.orca()["stop_calls"], [review["dispatch"]])
        self.assertEqual([row["to"] for row in self.orca().get("run_mail", [])], [f"run:{waiter1}"])

        # Live worker in workerState='running' with no stage activity also stops and settles on --discarded.
        runner = commands.dispatch(self.repo, "widget", role="implement", title="w-run", spec="Do.", paths_=["src"])
        waiter2 = self.enqueue_waiter("waiter2")
        handle2 = self.orca()["workers"][runner["dispatch"]]["agentTerminalHandle"]
        discarded_out = commands.accept(self.repo, "widget", runner["assignment"], discarded=True, why="superseded")
        proof2 = {"proof": "worker_stopped", "worker_state": "stopped", "handle": handle2}
        self.assertEqual((discarded_out["decision"], discarded_out["outcome"], discarded_out["runtime_ended"]),
                         ("discarded", "unknown", proof2))
        self.assertEqual(self.orca()["stop_calls"], [review["dispatch"], runner["dispatch"]])
        self.assertEqual([row["to"] for row in self.orca().get("run_mail", [])], [f"run:{waiter1}", f"run:{waiter2}"])

    def test_live_unreported_worker_negatives_stay_refused_without_stopping(self):
        started = commands.dispatch(self.repo, "widget", role="implement", title="w1", spec="Do.", paths_=["src"])
        head = self.commit({"src/a.py": "wip\n"})
        self.idle_worker(started, activity="done")
        dispatch = started["dispatch"]
        base_state = self.orca()
        before = self.entries("widget")

        # Plain accept and --integrated stay refused without calling worker-stop.
        for flags, code in (
            ({}, "not_finished"),
            ({"integrated": head}, "not_finished"),
            ({"discarded": True, "integrated": head}, "not_finished"),
            ({"refused": True, "integrated": head}, "accept_invalid"),
        ):
            with self.subTest(flags=flags):
                self.set_orca(**deepcopy(base_state))
                self.refused(code, commands.accept, self.repo, "widget", started["assignment"], **flags)
                self.assertEqual(self.orca().get("stop_calls", []), [])

        # Non-live/ineligible states, mismatched IDs, and reported tasks stay refused without calling worker-stop.
        def mutate_show(fn):
            def apply(state):
                shown = {
                    "dispatch": {"id": dispatch, "status": "dispatched", "lastFailure": None},
                    "worker": {"dispatchId": dispatch, "state": "ready", "agentTerminalHandle": f"term_{dispatch}",
                               "stage": "input_accepted", "lastError": None},
                    "projection": {"stage": {"activity": "done"}, "liveness": {"verdict": "live", "source": "agent_status"}},
                    "evidence": {"liveStatus": "fresh"},
                    "nextAction": {"kind": "none"},
                    "attention": {"categories": []},
                    "terminal": {"handle": f"term_{dispatch}", "connected": True},
                }
                fn(shown)
                state["worker_show_reply"] = shown
            return apply

        cases = [
            ("worker_stopping", lambda s: s["workers"][dispatch].update(workerState="stopping")),
            ("worker_stop_unknown", lambda s: s["workers"][dispatch].update(workerState="stop_unknown")),
            ("worker_abandoned", lambda s: s["workers"][dispatch].update(workerState="abandoned")),
            ("worker_failed", lambda s: s["workers"][dispatch].update(workerState="failed")),
            ("dispatch_failed", lambda s: s["workers"][dispatch].update(dispatchStatus="failed")),
            ("dispatch_completed", lambda s: s["workers"][dispatch].update(dispatchStatus="completed")),
            ("dispatch_id_mismatch", mutate_show(lambda p: p["dispatch"].update(id="ctx_other"))),
            ("worker_dispatch_mismatch", mutate_show(lambda p: p["worker"].update(dispatchId="ctx_other"))),
            ("task_has_report_in_list", lambda s: s["tasks"][started["task"]].update(
                result=json.dumps({"outcome": "succeeded", "subject": "r", "body": "done"}))),
            ("task_has_report_in_show", mutate_show(lambda p: p.update(task={"status": "dispatched", "result": {"outcome": "succeeded"}}))),
            ("task_completed_in_show", mutate_show(lambda p: p.update(task={"status": "completed", "result": None}))),
            ("worker_show_refused", lambda s: s.update(worker_show_error={"code": "dispatch_not_found", "message": "missing"})),
        ]
        for name, mutator in cases:
            with self.subTest(case=name):
                state = deepcopy(base_state)
                mutator(state)
                self.orca_file.write_text(json.dumps(state))
                err = self.refused("not_finished", commands.accept, self.repo, "widget", started["assignment"], discarded=True)
                if name == "worker_abandoned":
                    self.assertIn("abandonment does not prove process exit", err.fix)
                self.refused("not_finished", commands.accept, self.repo, "widget", started["assignment"], refused=True)
                self.assertEqual(self.orca().get("stop_calls", []), [])
        self.assertEqual(self.entries("widget"), before)

        # A completed worker with a report refuses --refused with refusal_has_report and never calls worker-stop,
        # and --discarded settles normally without worker-stop or runtime_ended proof.
        self.set_orca(**deepcopy(base_state))
        self.finish(started["task"], {"outcome": "succeeded", "commit": head})
        self.refused("refusal_has_report", commands.accept, self.repo, "widget", started["assignment"], refused=True)
        self.assertEqual(self.orca().get("stop_calls", []), [])
        discarded = commands.accept(self.repo, "widget", started["assignment"], discarded=True)
        self.assertEqual(discarded["decision"], "discarded")
        self.assertNotIn("runtime_ended", discarded)
        self.assertEqual(self.orca().get("stop_calls", []), [])

    def test_idle_unreported_worker_requires_confirmed_stop_and_handles_orca_errors(self):
        started = commands.dispatch(self.repo, "widget", role="investigate", title="look", spec="Look.")
        self.idle_worker(started, activity="done")
        dispatch = started["dispatch"]
        base_state = self.orca()
        before = self.entries("widget")

        for name, changes in (
            ("stop_unknown_error", {"worker_stop_error": {"code": "stop_unknown", "message": "exit unproven"}}),
            ("stop_refused", {"worker_stop_error": {"code": "worker_not_stoppable", "message": "kept open"}}),
            ("stop_unavailable", {"worker_stop_error": {"code": "runtime_unavailable", "message": "down"}}),
            ("stop_invalid_json", {"fail": "worker-stop"}),
            ("stop_returns_stopping", {"worker_stop_state": "stopping"}),
            ("stop_returns_stop_unknown", {"worker_stop_state": "stop_unknown"}),
            ("readback_still_ready", {"worker_stop_state": "stopped", "worker_stop_after_state": "ready"}),
            ("readback_still_stopping", {"worker_stop_state": "stopped", "worker_stop_after_state": "stopping"}),
            ("lost_readback", {"worker_stop_lose_readback": True}),
        ):
            with self.subTest(case=name):
                self.orca_file.write_text(json.dumps({**deepcopy(base_state), **changes}))
                error = self.refused("not_finished", commands.accept, self.repo, "widget", started["assignment"], discarded=True)
                self.assertIn(f"orca orchestration worker-show --dispatch {dispatch}", error.fix)
                if name != "stop_invalid_json":
                    self.assertEqual(self.orca()["stop_calls"], [dispatch])
                self.assertEqual(self.entries("widget"), before)

        # Unreadable worker-show before stopping still refuses with orca_unknown without calling worker-stop.
        self.orca_file.write_text(json.dumps({**deepcopy(base_state), "fail": "worker-show"}))
        self.refused("orca_unknown", commands.accept, self.repo, "widget", started["assignment"], refused=True)
        self.assertEqual(self.orca().get("stop_calls", []), [])
        self.assertEqual(self.entries("widget"), before)

    def test_worker_stop_ok_envelope_with_nonzero_exit_does_not_settle(self):
        self.implement({"src/a.py": "a\n"})
        review = commands.dispatch(self.repo, "widget", role="review", title="r-helpers", spec="Review.",
                                   route="codex/sol/high", reason="test review")
        self.idle_worker(review, activity="done")
        dispatch = review["dispatch"]
        base_state = self.orca()
        before = self.entries("widget")

        # Orca CLI in --full mode can emit an ok:true envelope with state 'stopped' and exit 1.
        for name, flags in (
            ("refused_ok_envelope_exit_1", {"refused": True}),
            ("discarded_ok_envelope_exit_1", {"discarded": True}),
        ):
            with self.subTest(case=name):
                self.orca_file.write_text(json.dumps({
                    **deepcopy(base_state),
                    "worker_stop_state": "stopped",
                    "worker_stop_exit_code": 1,
                }))
                error = self.refused("not_finished", commands.accept, self.repo, "widget", review["assignment"], **flags)
                self.assertIn(f"orca orchestration worker-show --dispatch {dispatch}", error.fix)
                self.assertEqual(self.orca()["stop_calls"], [dispatch])
                # Even though the worker state changed to stopped, Pod did not settle in that accept.
                self.assertEqual(self.orca()["workers"][dispatch]["workerState"], "stopped")
                self.assertEqual(self.entries("widget"), before)
                self.assertEqual([fact for fact in self.facts("result") if fact["assignment"] == review["assignment"]], [])

    def test_exited_liveness_verdict_is_not_idle_hint_and_never_sends_worker_stop(self):
        started = commands.dispatch(self.repo, "widget", role="implement", title="evicted", spec="Do.", paths_=["src"])
        handle = self.idle_worker(started, activity="done")
        dispatch = started["dispatch"]
        base_state = self.orca()
        before = self.entries("widget")

        # Exact evicted-worker shape: dispatched, ready, activity: done, projection.liveness.verdict: exited.
        evicted = deepcopy(base_state)
        evicted["workers"][dispatch]["projection"] = {
            "stage": {"activity": "done"},
            "liveness": {"verdict": "exited", "source": "agent_status"},
        }
        self.orca_file.write_text(json.dumps(evicted))
        for shown in (
            commands.status(self.repo, "widget", remote=True, typed=False),
            commands.status(self.repo, "widget", remote=True, typed=True),
            commands.resume(self.repo, "widget"),
        ):
            self.assertIn("a1 implement running: evicted", shown["assignments"])
            self.assertFalse(any("idle, no report" in line for line in shown["assignments"]))
        before = self.entries("widget")
        self.refused("not_finished", commands.accept, self.repo, "widget", started["assignment"], discarded=True)
        self.refused("not_finished", commands.accept, self.repo, "widget", started["assignment"], refused=True)
        self.assertEqual(self.orca().get("stop_calls", []), [])
        self.assertEqual(self.entries("widget"), before)

        # Even when worker-list still looks live, fresh worker-show liveness evidence governs both hint and stop.
        def show_payload(mutate):
            payload = {
                "dispatch": {"id": dispatch, "status": "dispatched", "lastFailure": None},
                "worker": {"dispatchId": dispatch, "state": "ready", "agentTerminalHandle": handle,
                           "stage": "input_accepted", "lastError": None},
                "projection": {"stage": {"activity": "done"}, "liveness": {"verdict": "live", "source": "agent_status"}},
                "terminal": {"handle": handle, "connected": True},
            }
            mutate(payload)
            return payload

        for name, mutator in (
            ("show_verdict_exited", lambda p: p["projection"]["liveness"].update(verdict="exited")),
            ("show_verdict_unverifiable", lambda p: p["projection"]["liveness"].update(verdict="unverifiable")),
            ("show_verdict_unknown", lambda p: p["projection"]["liveness"].update(verdict="unknown")),
            ("show_missing_liveness", lambda p: p["projection"].pop("liveness")),
            ("show_observation_exited", lambda p: p.update(observation={"status": "exited", "exactWorker": True})),
            ("show_terminal_disconnected", lambda p: p["terminal"].update(connected=False)),
            ("show_terminal_verdict_exited", lambda p: p["terminal"].update(verdict="exited")),
        ):
            with self.subTest(case=name):
                case_state = deepcopy(base_state)
                case_state["worker_show_reply"] = show_payload(mutator)
                self.orca_file.write_text(json.dumps(case_state))
                shown = commands.status(self.repo, "widget", remote=True)
                self.assertIn("a1 implement running: evicted", shown["assignments"])
                self.refused("not_finished", commands.accept, self.repo, "widget", started["assignment"], discarded=True)
                self.refused("not_finished", commands.accept, self.repo, "widget", started["assignment"], refused=True)
                self.assertEqual(self.orca().get("stop_calls", []), [])
        self.assertEqual(self.entries("widget"), before)

    def test_following_accept_after_unconfirmed_stop_settles_via_stopped_branch_without_second_stop(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        for case, stop_opts, mode, flags in (
            ("lost_readback_discarded", {"worker_stop_lose_readback": True},
             "discarded", {"discarded": True, "why": "lost readback"}),
            ("exit_1_then_stopped_discarded", {"worker_stop_state": "stopped", "worker_stop_exit_code": 1},
             "discarded", {"discarded": True, "why": "stopped after exit 1"}),
            ("lost_readback_refused", {"worker_stop_lose_readback": True},
             "refused", {"refused": True, "why": "refusal after lost readback"}),
        ):
            with self.subTest(case=case):
                started = commands.dispatch(self.repo, "widget", role="implement", title=case, spec="Do.",
                                            paths_=["src"])
                waiter = self.enqueue_waiter(f"waiter-{case}")
                self.idle_worker(started, activity="done")
                dispatch = started["dispatch"]
                before = self.entries("widget")

                self.set_orca(**stop_opts)
                error = self.refused("not_finished", commands.accept, self.repo, "widget", started["assignment"], **flags)
                self.assertIn(f"orca orchestration worker-show --dispatch {dispatch}", error.fix)
                self.assertEqual(self.entries("widget"), before)
                self.assertEqual(self.orca()["workers"][dispatch]["workerState"], "stopped")
                stops_after_first = list(self.orca()["stop_calls"])
                self.assertEqual(stops_after_first.count(dispatch), 1)

                # Once Orca shows the worker stopped, a following accept settles via the unchanged
                # Orca-stopped branch with no request-show dependency and no second worker-stop.
                self.set_orca(worker_stop_exit_code=0, fail="request-show")
                output = commands.accept(self.repo, "widget", started["assignment"], **flags)
                self.assertEqual((output["decision"], output["outcome"]), (mode, "unknown"))
                self.assertNotIn("runtime_ended", output)
                if mode == "refused":
                    self.assertEqual((output["void"], output["refusal"]), (True, "provider_refusal"))
                result = next(fact for fact in self.facts("result") if fact["assignment"] == started["assignment"])
                self.assertNotIn("runtime_ended", result)
                self.assertEqual(self.orca()["stop_calls"], stops_after_first)
                self.assertEqual(self.orca()["fail"], "request-show")
                self.assertIn(f"run:{waiter}", [row["to"] for row in self.orca().get("run_mail", [])])
                self.set_orca(fail=None)

    def test_status_idle_hint_is_best_effort_on_task_list_and_worker_show_outages(self):
        first = commands.dispatch(self.repo, "widget", role="implement", title="one", spec="Do.", paths_=["src"])
        second = commands.dispatch(self.repo, "widget", role="investigate", title="two", spec="Look.")
        self.idle_worker(first, activity="done")
        self.idle_worker(second, activity="done")
        base_state = self.orca()

        # task-list outage: status still succeeds and falls back to running.
        self.orca_file.write_text(json.dumps({**deepcopy(base_state), "fail": "task-list"}))
        shown = commands.status(self.repo, "widget", remote=True, typed=True)
        self.assertIn("a1 implement running: one", shown["assignments"])
        self.assertIn("a2 investigate running: two", shown["assignments"])

        # worker-show outage: status still succeeds and falls back to running.
        self.orca_file.write_text(json.dumps({
            **deepcopy(base_state),
            "worker_show_error": {"code": "runtime_unavailable", "message": "worker lookup down"},
        }))
        shown = commands.status(self.repo, "widget", remote=True, typed=False)
        self.assertIn("a1 implement running: one", shown["assignments"])
        self.assertIn("a2 investigate running: two", shown["assignments"])

        # One-shot worker-show failure only degrades that assignment; the next ready assignment still gets the hint.
        self.orca_file.write_text(json.dumps({**deepcopy(base_state), "fail": "worker-show"}))
        partial = commands.status(self.repo, "widget", remote=True, typed=False)
        self.assertIn("a1 implement running: one", partial["assignments"])
        self.assertIn("a2 investigate idle, no report (next: pod accept a2 --refused|--discarded): two",
                      partial["assignments"])

    def test_stopped_worker_with_nonzero_exit_worker_list_still_settles_without_stop(self):
        for decision, flags in (
            ("discarded", {"discarded": True, "why": "already stopped"}),
            ("refused", {"refused": True, "why": "stopped on refusal"}),
        ):
            with self.subTest(decision=decision):
                started = commands.dispatch(self.repo, "widget", role="investigate", title=decision, spec="Look.")
                self.stop(started["task"])
                self.set_orca(worker_list_exit_code=1)
                output = commands.accept(self.repo, "widget", started["assignment"], **flags)
                self.assertEqual((output["decision"], output["outcome"]), (decision, "unknown"))
                self.assertNotIn("runtime_ended", output)
                if decision == "refused":
                    self.assertEqual((output["void"], output["refusal"]), (True, "provider_refusal"))
                result = next(fact for fact in self.facts("result") if fact["assignment"] == started["assignment"])
                self.assertNotIn("runtime_ended", result)
                self.assertEqual(self.orca().get("stop_calls", []), [])
                self.set_orca(worker_list_exit_code=None)

    def test_readback_launch_failure_after_stop_exit_zero_is_unconfirmed_stop(self):
        real_run = subprocess.run
        cases = (
            ("file_not_found_discarded", FileNotFoundError("orca"), {"discarded": True, "why": "lost binary"}, "discarded"),
            ("permission_error_discarded", PermissionError("orca"), {"discarded": True, "why": "cannot exec"}, "discarded"),
            ("readback_exit_1_stopped", "exit_1", {"discarded": True, "why": "nonzero readback"}, "discarded"),
            ("file_not_found_refused", FileNotFoundError("orca"), {"refused": True, "why": "lost binary"}, "refused"),
        )
        for name, failure, flags, decision in cases:
            with self.subTest(case=name):
                started = commands.dispatch(self.repo, "widget", role="investigate", title=name, spec="Look.")
                self.idle_worker(started, activity="done")
                dispatch = started["dispatch"]
                before = self.entries("widget")
                seen = {"stopped": False, "intercepted": False}

                def fake_run(cmd, *args, **kwargs):
                    if seen["stopped"] and not seen["intercepted"] and cmd[:3] == ["orca", "orchestration", "worker-show"]:
                        seen["intercepted"] = True
                        if failure == "exit_1":
                            done = real_run(cmd, *args, **kwargs)
                            return subprocess.CompletedProcess(done.args, 1, done.stdout, done.stderr)
                        raise failure
                    done = real_run(cmd, *args, **kwargs)
                    if cmd[:3] == ["orca", "orchestration", "worker-stop"]:
                        self.assertEqual(done.returncode, 0)
                        seen["stopped"] = True
                    return done

                with patch.object(orca.subprocess, "run", side_effect=fake_run):
                    error = self.refused("not_finished", commands.accept, self.repo, "widget", started["assignment"], **flags)
                self.assertTrue(seen["stopped"] and seen["intercepted"])
                self.assertIn(f"orca orchestration worker-show --dispatch {dispatch}", error.fix)
                self.assertIn("accept again once Orca shows it stopped", error.fix)
                self.assertEqual(self.entries("widget"), before)
                stops_after_first = list(self.orca()["stop_calls"])
                self.assertEqual(stops_after_first.count(dispatch), 1)
                self.assertEqual(self.orca()["workers"][dispatch]["workerState"], "stopped")

                # Once Orca is reachable again, accepting settles via the stopped branch with no second stop.
                settled = commands.accept(self.repo, "widget", started["assignment"], **flags)
                self.assertEqual((settled["decision"], settled["outcome"]), (decision, "unknown"))
                self.assertNotIn("runtime_ended", settled)
                self.assertEqual(self.orca()["stop_calls"], stops_after_first)

    def test_accept_help_distinguishes_stopped_from_live_worker(self):
        accept_parser = next(
            action.choices["accept"]
            for action in cli.parser()._actions
            if getattr(action, "choices", None) and "accept" in action.choices
        )
        helps = {opt: action.help for action in accept_parser._actions for opt in action.option_strings}
        for flag in ("--discarded", "--refused"):
            self.assertIn("without sending a stop", helps[flag])
            self.assertIn("live", helps[flag])
