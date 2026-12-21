import json
import os
import sys

from unittest.mock import patch

from pod import commands, gate, gitio, log, orca, proof
from pod.state import fold
from tests.core.support import CoreCase, ROUTES, SLUG

REQUIRED = "schema: pod-project/v1\nreview: required\n"
BODY = "## Proof of Done\n- [ ] it works\n- [ ] it is documented\n"


class GateCase(CoreCase):
    rules = REQUIRED

    def setUp(self):
        super().setUp()
        if self.rules:
            self.project(self.rules)
        self.issue(5, "Make the widget", BODY)
        commands.open_(self.repo, source="5")

    def ready(self, *, authorize: bool = True, review: bool = True) -> str:
        """A reviewed, pushed candidate with green checks and every criterion met."""
        commit, _ = self.implement({"src/a.py": "a\n"})
        if review:
            self.review("pass")
        commands.record(self.repo, None, met=["c1", "c2"], why="observed in the review")
        self.pull_request()
        if authorize:
            commands.record(self.repo, None, authorize=True, words="merge it")
        return commit

    def needs(self) -> list[str]:
        problem = self.refused("gate_closed", gate.deliver, self.repo, None)
        self.assertEqual(self.gh().get("merges", 0), 0)
        return problem.detail["needs"]

    def effects(self, kind="merge"):
        return [entry for entry in self.entries("issue-5") if entry.get("effect") == kind]


class GateTests(GateCase):
    def test_the_exact_candidate_merges_once_and_the_objective_closes_without_a_closing_write(self):
        commit = self.ready()
        output = gate.deliver(self.repo, None)
        self.assertEqual((output["merged"], output["state"]), (commit, "closed"))
        intent, outcome = self.effects()
        self.assertEqual((intent["phase"], intent["head"], intent["pr"]), ("intent", commit, 7))
        self.assertEqual((outcome["phase"], outcome["merged"], outcome["observed"]), ("outcome", True, "pull request merged"))
        self.assertLess(intent["n"], outcome["n"])
        self.assertEqual(self.gh()["merges"], 1)
        ci = [entry for entry in self.entries("issue-5") if entry.get("fact") == "ci"][0]
        self.assertEqual((ci["commit"], ci["state"]), (commit, "green"))

    def test_a_moved_head_is_refused(self):
        self.ready()
        self.commit({"src/a.py": "changed after the push\n"})
        self.assertTrue(any(need.startswith("push: pull request 7 is at") for need in self.needs()))

    def test_a_pull_request_head_someone_else_moved_is_refused(self):
        self.ready()
        self.pull_request(head="f" * 40)
        self.assertTrue(any(need.startswith("push: pull request 7 is at ffffffffffff") for need in self.needs()))

    def test_uncommitted_changes_are_refused(self):
        self.ready()
        (self.repo / "stray.txt").write_text("x\n")
        self.assertTrue(any("uncommitted" in need for need in self.needs()))

    def test_a_required_check_that_is_not_green_is_refused(self):
        self.ready()
        for bucket in ("fail", "pending"):
            self.pull_request(checks=bucket)
            self.assertTrue(any(f"required checks on" in need and "linux" in need for need in self.needs()), bucket)
        self.set_gh(down=True)
        self.assertTrue(self.needs())                                       # unknown is never green

    def test_a_changed_path_without_applicable_review_is_refused(self):
        self.ready(review=False)
        self.assertTrue(any("independent passing review" in need and "src/a.py" in need for need in self.needs()))

    def test_an_open_required_finding_is_refused(self):
        self.implement({"src/a.py": "a\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "wrong"}])
        self.pull_request()
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))

    def test_a_required_finding_with_advisory_basis_still_blocks_the_gate(self):
        self.implement({"src/a.py": "a\n"})
        self.review("fail", [{"path": "src/a.py", "required": True, "basis": "advisory", "text": "must fix"}])
        commands.record(self.repo, None, met=["c1", "c2"], why="observed")
        self.pull_request()
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))
        self.assertEqual(commands.status(self.repo, None, remote=False)["open_required_findings"],
                         ["a2.1 (basis: advisory) src/a.py: must fix"])
        self.implement({"src/a.py": "fixed\n"})
        self.review("pass", paths_=["src/a.py"])
        self.pull_request()
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])

    def test_a_review_can_close_a_finding_on_a_file_added_then_deleted_in_the_pr(self):
        path = "tests/live/retry.mjs"
        self.implement({path: "bad\n", "keep.py": "keep\n"})
        self.review("fail", [{"path": path + ":12:2", "required": True, "text": "remove this"}])
        original = self.entries("issue-5")
        commands.record(self.repo, None, met=["c1", "c2"], why="fixture criteria observed")
        self.review("pass", paths_=[path])
        self.pull_request()
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))  # unchanged content

        deleted = self.commit({path: None})
        self.assertEqual(self.git(self.repo, "diff", "--name-only", "origin/main", deleted), "keep.py")
        self.pull_request()
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))  # deletion alone
        self.review("pass", paths_=["keep.py"])
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))  # omitted deletion

        started = commands.dispatch(self.repo, None, role="review", title="deletion", spec="Review the removal.",
                                    route="codex/sol/high", reason="test review", paths_=["keep.py", path])
        assignment = self.entries("issue-5")[-2]
        self.assertEqual(assignment["paths"], ["keep.py", path])
        self.assertIn(path, self.orca()["tasks"][started["task"]]["spec"])
        self.finish(started["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        accepted = commands.accept(self.repo, None, started["assignment"])
        self.assertEqual(accepted["verdict"], "pass")
        review = self.entries("issue-5")[-1]
        self.assertEqual((review["commit"], review["paths"], review["completed"], review["wrote"]),
                         (deleted, ["keep.py", path], True, False))
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])
        self.assertEqual(self.entries("issue-5")[:len(original)], original)

        self.commit({path: "bad\n"})
        self.pull_request()
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))  # offending content returns

    def test_corrected_accepts_the_passing_commit_alone_as_the_host_gate_passes_it(self):
        # CE Dev's merge-ready gate calls proof._corrected(cwd, raised_sha, passed_sha, ...).
        path = "app.py"
        raised = self.commit({path: "bad\n"})
        fixed = self.commit({path: "good\n"})
        self.assertTrue(proof._corrected(self.repo, raised, fixed, [path], fixed, {}))
        self.assertTrue(proof._corrected(self.repo, raised, {"commit": fixed}, [path], fixed, {}))
        self.assertFalse(proof._corrected(self.repo, raised, raised, [path], fixed, {}))  # reviewed bad content
        reverted = self.commit({path: "bad\n"})
        self.assertFalse(proof._corrected(self.repo, raised, fixed, [path], reverted, {}))  # candidate lost the fix
        gone = self.commit({path: None})
        companion = self.commit({"other.py": "changed\n"})
        # A bare commit carries no verdict, so the absent-path rule never applies to it, and nothing raises.
        self.assertFalse(proof._corrected(self.repo, gone, companion, [path], companion, {}))

    def test_a_passing_review_closes_a_finding_on_an_already_deleted_path_after_companion_fix(self):
        deleted_path = ".github/workflows/nightly.yml"
        companion = "tests/test_tools.py"
        self.git(self.repo, "switch", "-q", "main")
        self.commit({deleted_path: "on: schedule\n", companion: "assert_manifest()\n"}, "seed tracked files")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        self.git(self.repo, "reset", "-q", "--hard", "main")

        self.implement({deleted_path: None})
        self.review("fail", [{"path": deleted_path, "required": True, "text": "deletion breaks manifest test"}])
        commands.record(self.repo, None, met=["c1", "c2"], why="fixture criteria observed")
        self.pull_request()
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))

        self.review("pass", paths_=[deleted_path])
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))  # second opinion on unchanged state

        self.commit({companion: "assert_manifest(ignore_deleted=True)\n"})
        self.pull_request()
        self.review("pass", paths_=[deleted_path])
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))  # reviewed nothing that changed

        self.review("fail", [{"path": companion, "required": True, "text": "companion fix still wrong"}],
                    paths_=[deleted_path, companion])
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))  # failing review does not close it

        self.commit({companion: "assert_manifest(first_parent=True)\n"})
        self.pull_request()
        commands.record(self.repo, None, decision="one more round", words="go ahead")
        self.review("pass", paths_=[deleted_path, companion])
        self.assertNotIn("open_required_findings", commands.status(self.repo, None, remote=False))
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])

        # An unrelated edit keeps the deleted-path finding closed while the reviewed companion content stays intact.
        self.commit({"unrelated.txt": "note\n"})
        self.pull_request()
        self.review("pass", paths_=["unrelated.txt"])
        self.assertNotIn("open_required_findings", commands.status(self.repo, None, remote=False))
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])

        # Reverting the companion fix to its original target-branch blob reopens the finding and blocks the gate.
        self.commit({companion: "assert_manifest()\n"})
        self.pull_request()
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))

        # Restoring the deleted file changes its blob away from the reviewed deletion, keeping the finding open until reviewed.
        self.commit({companion: "assert_manifest(first_parent=True)\n", deleted_path: "on: workflow_dispatch\n"})
        self.pull_request()
        self.assertTrue(any("finding a2.1" in need for need in self.needs()))

    def test_an_open_criterion_is_refused_unless_it_is_proved_after_the_merge(self):
        self.implement({"src/a.py": "a\n"})
        self.review("pass")
        self.pull_request()
        commands.record(self.repo, None, authorize=True, words="merge it", met=["c1"], why="seen")
        self.assertEqual(self.needs(), ["criterion c2 met or dropped: it is documented"])
        commands.record(self.repo, None, after_merge=["c2"])
        output = gate.deliver(self.repo, None)
        self.assertEqual(output["state"], "open")                           # merged, and c2 is still to prove
        self.assertEqual(self.gh()["issues"]["5"]["body"], BODY.replace("[ ] it works", "[x] it works"))
        commands.record(self.repo, None, met=["c2"], why="seen in production")
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        self.assertEqual(self.gh()["issues"]["5"]["body"], BODY.replace("[ ]", "[x]"))
        self.assertEqual(self.gh()["merges"], 1)

    def test_no_authorization_no_merge(self):
        self.ready(authorize=False)
        problem = self.refused("authorization_required", gate.deliver, self.repo, None)
        self.assertIn("pod record --authorize", problem.fix)
        self.assertEqual(self.gh().get("merge_attempts", 0), 0)

    def test_an_authorization_covers_only_the_commit_it_was_given_for(self):
        self.ready()
        self.implement({"src/b.py": "b\n"})
        self.review("pass")
        self.pull_request()
        self.refused("authorization_required", gate.deliver, self.repo, None)
        commands.record(self.repo, None, authorize=True, standing=True, words="merge whatever passes")
        gate.deliver(self.repo, None)
        self.assertEqual(self.gh()["merges"], 1)

    def test_a_withdrawn_authorization_no_longer_covers(self):
        self.ready()
        commands.record(self.repo, None, withdraw=True)
        self.refused("authorization_required", gate.deliver, self.repo, None)

    def test_the_coordinator_authorizes_only_when_the_person_set_that(self):
        self.ready(authorize=False)
        self.refused("person_decides", commands.record, self.repo, None, authorize=True)
        self.write_routes(ROUTES + "merge_authorization: coordinator\n")
        gate.deliver(self.repo, None)
        fact = [entry for entry in self.entries("issue-5") if entry.get("fact") == "authorization"][0]
        self.assertEqual((fact["by"], fact["candidate"]), ("coordinator", self.git(self.repo, "rev-parse", "HEAD")))

    def test_the_host_verifier_can_vouch_for_the_exact_candidate_and_nothing_else(self):
        commit = self.ready(authorize=False)
        seen = self.tmp / "request.json"
        answer = self.tmp / "answer.json"
        self.script("verifier", f"#!/bin/sh\ncat > {seen}\ncat {answer}\n")
        self.write_routes(ROUTES + f"authorization_verifier:\n- {self.bin / 'verifier'}\n")
        verdict = {"schema": "pod-authorization/v1", "verified": True, "action": "merge", "repository": "acme/widgets",
                   "target": "main", "pr": 7, "candidate": "0" * 40, "reference": "card-1"}
        for wrong in (verdict, {**verdict, "candidate": commit, "verified": "yes"}, {"verified": True}, "not json"):
            answer.write_text(wrong if isinstance(wrong, str) else json.dumps(wrong))
            self.refused("authorization_required", gate.deliver, self.repo, None)
        self.assertEqual(json.loads(seen.read_text())["candidate"], commit)
        answer.write_text(json.dumps({**verdict, "candidate": commit}))
        gate.deliver(self.repo, None)
        fact = [entry for entry in self.entries("issue-5") if entry.get("fact") == "authorization"][0]
        self.assertEqual((fact["by"], fact["reference"]), ("verifier", "card-1"))

    def test_a_repeated_deliver_after_a_lost_response_reads_github_and_never_merges_twice(self):
        commit = self.ready()
        self.set_gh(lose_merge_reply=True)
        output = gate.deliver(self.repo, None)                              # the reply was lost; the read-back settles it
        self.assertEqual(output["merged"], commit)
        self.assertEqual(gate.deliver(self.repo, None)["merged"], commit)
        self.assertEqual((self.gh()["merges"], self.gh()["merge_attempts"]), (1, 1))
        self.assertEqual(len(self.effects()), 2)

    def test_an_outcome_that_could_not_be_read_stays_unknown_and_is_settled_by_the_next_call(self):
        commit = self.ready()
        (self.bin / "gh.real").write_text((self.bin / "gh").read_text())
        (self.bin / "gh.real").chmod(0o755)
        marker = self.tmp / "merged"
        self.script("gh", f'#!/bin/sh\nif [ -e {marker} ]; then exit 1; fi\n'
                          f'if [ "$1 $2" = "pr merge" ]; then {self.bin / "gh.real"} "$@"; touch {marker}; exit 1; fi\n'
                          f'exec {self.bin / "gh.real"} "$@"\n')
        self.refused("merge_unknown", gate.deliver, self.repo, None)        # merged at GitHub, nothing readable after
        self.assertEqual([entry["phase"] for entry in self.effects()], ["intent"])
        marker.unlink()
        self.script("gh", (self.bin / "gh.real").read_text())
        self.assertEqual(gate.deliver(self.repo, None)["merged"], commit)
        self.assertEqual((self.gh()["merges"], self.gh()["merge_attempts"]), (1, 1))
        self.assertEqual([entry["phase"] for entry in self.effects()], ["intent", "outcome"])

    def test_a_merge_github_refuses_is_recorded_as_not_merged(self):
        self.ready()
        state = self.gh()
        state["prs"]["7"]["state"] = "OPEN"
        self.gh_file.write_text(json.dumps(state))
        real = self.bin / "gh.real"
        real.write_text((self.bin / "gh").read_text())
        real.chmod(0o755)
        self.script("gh", f'#!/bin/sh\nif [ "$1 $2" = "pr merge" ]; then echo "merge conflict" >&2; exit 1; fi\nexec {real} "$@"\n')
        self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertEqual(self.effects()[-1]["merged"], False)

    def test_check_only_prints_the_same_verdict_and_changes_nothing(self):
        commit = self.ready(authorize=False)
        before = self.entries("issue-5")
        verdict = gate.deliver(self.repo, None, check=True)
        self.assertEqual(verdict, {"candidate": commit, "tree": self.git(self.repo, "rev-parse", "HEAD^{tree}"),
                                   "target": "main", "pr": 7, "pass": True, "authorized": False, "needs": []})
        self.assertEqual(gate.deliver(self.repo, None, check=True, commit=commit)["pass"], True)
        self.pull_request(checks="fail")
        self.assertEqual(gate.deliver(self.repo, None, check=True)["pass"], False)
        self.assertEqual(self.entries("issue-5"), before)
        self.assertEqual(self.gh().get("merge_attempts", 0), 0)

    def test_a_delivery_the_host_performed_is_recorded_once_git_shows_the_candidate_on_the_target(self):
        commit = self.ready(authorize=False)
        self.refused("authorization_required", gate.deliver, self.repo, None)
        self.git(self.repo, "push", "-q", "origin", "HEAD:main")           # the host merged it itself
        output = gate.deliver(self.repo, None)
        self.assertEqual((output["merged"], output["state"]), (commit, "closed"))
        intent, outcome = self.effects()
        self.assertEqual((intent["performed_by"], outcome["observed"]), ("another party", "candidate is on main"))
        self.assertEqual(self.gh().get("merge_attempts", 0), 0)

    def test_a_fresh_objective_on_the_target_commit_is_not_taken_for_delivered(self):
        self.pull_request()
        self.assertTrue(self.needs())
        self.assertEqual(self.effects(), [])


class ClosureMailTests(GateCase):
    def lead(self, **verdict):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_lead"):
            lead = orca.run_create("Lead")
        seen = self.tmp / "verifier-request.json"
        seen.unlink(missing_ok=True)
        self.script("verify-lead", f"""#!{sys.executable}
import json
from pathlib import Path
import sys

request = json.load(sys.stdin)
Path({str(seen)!r}).write_text(json.dumps(request))
print(json.dumps({{**request, "verified": True, "lead_run": {lead!r}, **{verdict!r}}}))
""")
        self.write_routes(ROUTES + f"authorization_verifier:\n- {self.bin / 'verify-lead'}\n")
        return lead, seen

    def dispatched_sender(self):
        started = commands.dispatch(self.repo, None, role="investigate", title="Scout",
                                    spec="Inspect the objective.")
        workers = self.orca()["workers"]
        workers[started["dispatch"]]["agentTerminalHandle"] = os.environ["ORCA_TERMINAL_HANDLE"]
        self.set_orca(workers=workers)

    def test_self_merge_wakes_the_verified_lead_once_even_if_orca_loses_the_reply(self):
        lead, seen = self.lead()
        commit = self.ready()
        run = orca.run_current()["id"]
        self.set_orca(lose_wake_reply=True)

        result = gate.deliver(self.repo, None)
        self.assertEqual((result["merged"], result["state"]), (commit, "closed"))
        self.assertEqual(json.loads(seen.read_text()), {
            "schema": "pod-authorization/v1", "action": "dispatching-lead",
            "repository": SLUG, "objective": "issue-5", "run": run,
        })
        self.assertEqual(self.gh()["merges"], 1)
        gate.deliver(self.repo, None)
        self.assertEqual(self.orca()["wake_attempts"], 1)
        message, = self.orca()["run_mail"]
        self.assertEqual(message["to"], f"run:{lead}")
        self.assertIn("closed", message["subject"])
        self.assertIn(result["merge_commit"], message["body"])

    def test_drop_wakes_the_verified_lead_once(self):
        lead, _ = self.lead()
        self.ready()
        for _ in range(2):
            self.assertEqual(commands.drop(self.repo, None, why="superseded")["state"], "dropped")
        message, = self.orca()["run_mail"]
        self.assertEqual(message["to"], f"run:{lead}")
        self.assertIn("dropped", message["subject"])
        self.assertEqual(self.orca()["wake_attempts"], 1)

    def test_dispatched_coordinator_wakes_the_lead_across_runs(self):
        lead, _ = self.lead()
        self.ready()
        self.dispatched_sender()

        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        message, = self.orca()["run_mail"]
        self.assertEqual(message["to"], f"run:{lead}")

    def test_refused_handoff_can_send_once_when_the_lead_becomes_reachable(self):
        lead, _ = self.lead()
        self.ready()
        self.dispatched_sender()
        runs = self.orca()["runs"]
        lead_handle = runs[lead]["coordinator_handle"]
        runs[lead]["coordinator_handle"] = None
        self.set_orca(runs=runs)

        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        self.assertNotIn("run_mail", self.orca())
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        self.assertEqual(self.orca()["wake_attempts"], 1)

        runs[lead]["coordinator_handle"] = lead_handle
        self.set_orca(runs=runs)
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        gate.deliver(self.repo, None)

        message, = self.orca()["run_mail"]
        self.assertEqual(message["to"], f"run:{lead}")
        refused, accepted = self.orca()["wake_requests"]
        self.assertNotEqual(refused, accepted)
        _, refusal, _, outcome = self.effects("closure_mail")
        self.assertEqual(refusal["refused"], "dispatch_run_mismatch")
        self.assertTrue(outcome["sent"])

    def test_retry_recovers_pending_mail_without_waking_twice(self):
        lead, _ = self.lead()
        self.ready()
        self.set_orca(lose_pending_wake_reply=True)

        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        self.assertNotIn("run_mail", self.orca())
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        gate.deliver(self.repo, None)

        message, = self.orca()["run_mail"]
        self.assertEqual(message["to"], f"run:{lead}")
        first, second = self.orca()["wake_requests"]
        self.assertEqual(first, second)

    def test_retry_with_a_missing_receipt_does_not_repeat_an_uncertain_send(self):
        self.lead()
        self.ready()
        self.set_orca(lose_wake_reply=True)
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

        native = self.orca()
        request, = native["wake_requests"]
        del native["requests"][request]
        self.set_orca(requests=native["requests"])
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

        self.assertEqual(len(self.orca()["run_mail"]), 1)
        self.assertEqual(self.orca()["wake_attempts"], 1)
        intent, = self.effects("closure_mail")
        self.assertEqual(intent["phase"], "intent")

    def test_unrecognized_closure_mail_intent_is_left_untouched(self):
        lead, _ = self.lead()
        self.ready()
        with patch.object(commands, "_notify_closed"):
            self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        target, _, _, _ = commands.locate(self.repo, None)
        with log.writer(target) as writer:
            writer.append({"kind": "effect", "effect": "closure_mail", "phase": "intent", "id": "closure-mail",
                           "lead": lead, "recipient": f"run:{lead}", "closure": "closed"})
        original = self.effects("closure_mail")

        with patch.object(orca, "notify_run", wraps=orca.notify_run) as notify:
            self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        notify.assert_not_called()
        self.assertEqual(self.effects("closure_mail"), original)
        self.assertNotIn("run_mail", self.orca())

    def test_the_last_criterion_wakes_the_lead_when_it_closes_the_objective(self):
        lead, seen = self.lead()
        self.implement({"src/a.py": "a\n"})
        self.review("pass")
        self.pull_request()
        commands.record(self.repo, None, authorize=True, words="merge it", met=["c1"], why="seen")
        commands.record(self.repo, None, after_merge=["c2"])
        self.assertEqual(gate.deliver(self.repo, None)["state"], "open")
        self.assertFalse(seen.exists())
        commands.record(self.repo, None, met=["c2"], why="seen after merge")
        commands.record(self.repo, None, met=["c2"], why="seen after merge")
        message, = self.orca()["run_mail"]
        self.assertEqual(message["to"], f"run:{lead}")
        self.assertEqual(self.orca()["wake_attempts"], 1)

    def test_drop_without_a_verified_lead_does_not_send(self):
        self.ready()
        own_run = orca.run_current()["id"]
        for verdict in ({}, {"verified": False}, {"objective": "issue-999"}, {"lead_run": own_run},
                        {"lead_run": "run:a"}, {"lead_run": []}):
            with self.subTest(verdict=verdict):
                text = f"Drop without a verified lead {verdict!r}"
                if verdict:
                    _, seen = self.lead(**verdict)
                opened = commands.open_(self.repo, text=text, run=own_run)
                self.assertEqual(commands.drop(self.repo, opened["objective"], why="superseded")["state"], "dropped")
                if verdict:
                    self.assertTrue(seen.exists())
                self.assertNotIn("wake_attempts", self.orca())


class IssueUpdateTests(GateCase):
    def test_proved_criteria_are_ticked_in_one_edit_with_one_comment(self):
        self.ready()
        self.assertEqual(gate.deliver(self.repo, None)["issue"], "checklist ticked, evidence commented")
        state = self.gh()
        self.assertEqual((state["issues"]["5"]["body"], state["edits"], len(state["comments"])),
                         (BODY.replace("[ ]", "[x]"), 1, 1))
        self.assertIn("pull request 7", state["comments"][0])
        gate.deliver(self.repo, None)
        self.assertEqual((self.gh()["edits"], len(self.gh()["comments"])), (1, 1))

    def test_a_body_that_changed_since_open_is_commented_on_and_not_edited(self):
        self.ready()
        changed = "Rewritten by a person.\n" + BODY
        self.issue(5, "Make the widget", changed)
        self.assertEqual(gate.deliver(self.repo, None)["issue"], "checklist left unchanged, evidence commented")
        state = self.gh()
        self.assertEqual((state["issues"]["5"]["body"], state.get("edits", 0), len(state["comments"])), (changed, 0, 1))
        self.assertIn("left as it is", state["comments"][0])

    def test_only_checklist_lines_of_met_criteria_change_and_nothing_is_ever_unticked(self):
        from pod import issue
        body = "- [x] already\n- [ ] first\ntext [ ] not a box\n- [ ] second\r\n"
        self.assertEqual(issue.tick(body, [1]), "- [x] already\n- [x] first\ntext [ ] not a box\n- [ ] second\r\n")
        self.assertEqual(issue.tick(body, [0, 2, 3, 99]), "- [x] already\n- [ ] first\ntext [ ] not a box\n- [x] second\r\n")
        spaced = "- [ ] hard break after this   \n* [ ] second  \r\n  + [ ] nested [ ] twice\n"
        self.assertEqual(issue.tick(spaced, [0, 1, 2]), spaced.replace("- [ ]", "- [x]").replace("* [ ]", "* [x]")
                         .replace("+ [ ] nested", "+ [x] nested"))

    def test_fenced_code_is_neither_a_heading_nor_a_criterion(self):
        from pod import issue
        body = ("## Proof of Done\n- [ ] a\n```sh\n# run tests\n- [ ] not a criterion\n```\n- [ ] b\n~~~\n## Not a heading\n~~~\n"
                "- [ ] c\n## Notes\n- [ ] outside\n")
        self.assertEqual([(row["text"], row["line"]) for row in issue.criteria(body)], [("a", 1), ("b", 6), ("c", 10)])
        nested = "## Proof of Done\n- [ ] a\n````\n```\n# run tests\n```\n````\n- [ ] b\n```make test``` passes\n- [ ] c\n"
        self.assertEqual([row["text"] for row in issue.criteria(nested)], ["a", "b", "c"])
        commented = ("<!--\n- [ ] template only\n-->\n- [ ] real <!-- note -->\n1. [ ] numbered\n   ```\n   - [ ] in a nested fence\n   ```\n"
                     " ## Proof of Done\n- [ ] proof\n<!-- one line --> \n- [ ] also proof\n")
        self.assertEqual([row["text"] for row in issue.criteria(commented)], ["proof", "also proof"])
        self.assertEqual([row["text"] for row in issue.criteria(commented.replace(" ## Proof of Done", "text"))],
                         ["real <!-- note -->", "numbered", "proof", "also proof"])
        self.assertEqual(issue.tick("1. [ ] numbered\n2) [ ] other\n", [0, 1]), "1. [x] numbered\n2) [x] other\n")

    def test_a_document_type_is_recognised_whatever_its_case(self):
        from pod import issue
        self.assertEqual([issue.kind(title) for title in ("EEL: x", "eel: x", " Seal : y", "PES: z", "Peel: no", "An EEL: no")],
                         ["eel", "eel", "seal", "pes", None, None])


class ProjectRulesTests(GateCase):
    rules = None

    def test_without_project_rules_review_is_not_required_and_missing_required_checks_do_not_block(self):
        self.ready(review=False)
        self.pull_request(checks=None)
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

    def test_a_change_cannot_relax_the_gate_it_passes_through(self):
        self.project(REQUIRED)
        self.implement({".pod/config.yaml": "schema: pod-project/v1\nreview: none\n", "src/a.py": "a\n"})
        commands.record(self.repo, None, met=["c1", "c2"], why="seen", authorize=True, words="merge")
        self.pull_request()
        self.assertTrue(any("independent passing review of 2 changed paths" in need for need in self.needs()))

    def test_rules_this_version_cannot_read_require_review_and_say_so(self):
        self.project("schema: pod/v1\nwaste_governor:\n  preflight: [a, b]\n")
        self.ready(review=False)
        needs = self.needs()
        self.assertEqual([need.split(":")[0] for need in needs], ["an independent passing review of 1 changed paths"])
        verdict = gate.deliver(self.repo, None, check=True)
        self.assertIn("expected pod-project/v1), so review is required", verdict["notes"][0])
        self.review("pass")                           # the change that replaces the file is itself deliverable once reviewed
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

    def test_a_project_can_name_its_own_required_checks_and_ask_for_a_final_tree_review(self):
        self.project("schema: pod-project/v1\nreview: required\nfinal_tree_review: true\nmerge_method: squash\n"
                     "required_checks:\n- linux\n- docs\n")
        self.ready()
        self.assertTrue(any("docs MISSING" in need for need in self.needs()))
        state = self.gh()
        state["checks"].append({"name": "docs", "bucket": "pass", "state": "SUCCESS"})
        self.gh_file.write_text(json.dumps(state))
        gate.deliver(self.repo, None)
        self.assertEqual(self.effects()[0]["method"], "squash")


class TreeReadTests(CoreCase):
    def test_status_lists_each_commit_tree_once_and_computes_findings_once(self):
        self.project("schema: pod-project/v1\nreview: required\n")
        self.opened()
        for round_ in range(4):
            self.commit({"a.py": f"a{round_}", "b.py": f"b{round_}"})
            for _ in range(2):                                   # two reviews of the same commit
                self.review("pass", [{"path": name, "required": False, "text": f"Note {round_} on {name}."}
                                     for name in ("a.py", "b.py")])
        listed, computed, covered = [], [], []
        real_git, real_findings, real_coverage = gitio.git, proof.findings, proof.coverage

        def counting_git(cwd, *args, **kwargs):
            if args[:2] == ("ls-tree", "-r"):
                listed.append(args[-1])
            return real_git(cwd, *args, **kwargs)

        def counting_findings(*args, **kwargs):
            computed.append(args)
            return real_findings(*args, **kwargs)

        def counting_coverage(*args, **kwargs):
            covered.append(args)
            return real_coverage(*args, **kwargs)

        with patch.object(gitio, "git", side_effect=counting_git), \
                patch.object(proof, "findings", side_effect=counting_findings), \
                patch.object(proof, "coverage", side_effect=counting_coverage):
            commands.status(self.repo, "widget", remote=False, typed=True)
        self.assertEqual((len(computed), len(covered)), (1, 1))
        self.assertTrue(listed)
        self.assertEqual(len(listed), len(set(listed)))         # findings, locations and coverage share one cache

    def test_findings_and_coverage_list_a_commit_once_when_reviews_share_it(self):
        self.opened()
        self.commit({"a.py": "a", "b.py": "b"})
        for _ in range(5):
            self.review("pass", [{"path": "a.py", "required": False, "text": "Note."}])
        head = self.git(self.repo, "rev-parse", "HEAD")
        base = self.git(self.repo, "merge-base", "HEAD", "origin/main")
        state = fold(self.entries("widget"))
        for compute in (lambda: proof.findings(self.repo, state, head),
                        lambda: proof.coverage(self.repo, state, head, base)):
            listed = []
            real = gitio.git

            def counting(cwd, *args, **kwargs):
                if args[:2] == ("ls-tree", "-r"):
                    listed.append(args[-1])
                return real(cwd, *args, **kwargs)

            with patch.object(gitio, "git", side_effect=counting):
                compute()
            self.assertEqual(listed, [head])

    def test_an_unreadable_review_commit_is_tried_once_per_status(self):
        self.project("schema: pod-project/v1\nreview: required\n")
        self.opened()
        self.commit({"a.py": "a"})
        for _ in range(3):
            self.review("pass", [{"path": "a.py", "required": False, "text": "Note."}])
        entries = self.entries("widget")
        missing = "0" * 40
        for entry in entries:
            if entry.get("fact") == "review":
                entry["commit"] = missing
        log.path("acme--widgets", "widget").write_bytes(b"".join(
            json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            for entry in entries))
        before = commands.status(self.repo, "widget", remote=False, typed=True)
        listed = []
        real = gitio.git

        def counting(cwd, *args, **kwargs):
            if args[:2] == ("ls-tree", "-r"):
                listed.append(args[-1])
            return real(cwd, *args, **kwargs)

        with patch.object(gitio, "git", side_effect=counting):
            after = commands.status(self.repo, "widget", remote=False, typed=True)
        self.assertEqual(listed.count(missing), 1)
        self.assertEqual(after, before)

    def test_tree_listings_are_never_kept_between_computations(self):
        self.opened()
        self.commit({"a.py": "a"})
        head = self.git(self.repo, "rev-parse", "HEAD")
        trees = {}
        self.assertEqual(gitio.blobs(self.repo, head, ["a.py"], trees=trees)["a.py"].split()[0], "100644")
        other = self.tmp / "other"
        other.mkdir()
        self.git(other, "init", "-q")
        self.refused("git_failed", gitio.blobs, other, head, ["a.py"])
