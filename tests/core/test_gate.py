import json
import os
import shlex
import subprocess
import sys

from unittest.mock import patch

from pod import cli, commands, gate, github, gitio, log, orca, project, proof
from pod.errors import PodError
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

    def test_a_clean_merge_state_must_still_describe_the_same_open_pull_request(self):
        self.ready()
        self.pull_request(checks=None)
        request = self.gh()["prs"]["7"]
        unknown = {**request, "mergeStateStatus": "UNKNOWN"}
        with patch.object(gate.github, "pull_request", side_effect=[unknown, request]):
            self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])
        for change, need in (({"baseRefName": "other"}, "targets other"),
                             ({"headRefOid": "f" * 40}, "is at ffffffffffff"),
                             ({"isDraft": True}, "is a draft"),
                             ({"state": "CLOSED"}, "is closed"),
                             ({"state": "MERGED"}, "is merged"),
                             ({"number": 8}, "pull request 7")):
            reads = [unknown, {**request, **change}]
            with self.subTest(change), patch.object(gate.github, "pull_request", side_effect=reads):
                verdict = gate.deliver(self.repo, None, check=True)
                self.assertFalse(verdict["pass"])
                self.assertIn(need, verdict["needs"][0])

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

    def test_git_read_failure_is_not_absent_rules_and_demands_deep_review(self):
        self.project(REQUIRED)
        self.ready()
        head = gitio.commit(self.repo, "origin/main")
        subfolder = self.repo / "src"
        subfolder.mkdir(exist_ok=True)
        self.assertEqual(gitio.show(subfolder, head, project.FILE), REQUIRED)
        run = subprocess.run
        for operation in (["ls-tree", "--full-tree", "-z", head, "--", project.FILE], ["show", f"{head}:{project.FILE}"]):
            def unreadable(args, **kwargs):
                if args == ["git", *operation]:
                    return subprocess.CompletedProcess(args, 128, b"", b"cannot read rules")
                return run(args, **kwargs)

            with self.subTest(operation), patch.object(subprocess, "run", side_effect=unreadable):
                self.refused("git_failed", gitio.show, self.repo, head, project.FILE)
                rules = project.rules(self.repo, head)
                self.assertIn("cannot read rules", rules["problem"])
                self.assertEqual(rules["source"], f"{project.FILE} at {head[:12]}")
                self.assertIn("--profile review-deep", self.needs()[0])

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
        self.assertEqual([need.split(":")[0] for need in needs], ["a deep independent passing review of 1 changed paths"])
        verdict = gate.deliver(self.repo, None, check=True)
        self.assertIn("expected pod-project/v1), so review is required", verdict["notes"][0])
        self.review("pass")
        self.assertIn("review-deep", self.needs()[0])
        self.write_routes(ROUTES + DEEP_PROFILES)
        self.review("pass", profile="review-deep")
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


DEEP_PROFILES = (
    "profiles:\n"
    "  review-fast: review claude/opus/high\n"
    "  review-deep: review codex/sol/high\n"
    "default_profiles:\n"
    "  review: review-fast\n"
    "review_agents: [codex, claude]\n"
)


class DeepReviewGateTests(GateCase):
    """Part A: the gate runs review_risk itself and demands deep coverage when required."""

    rules = REQUIRED + "review_risk: echo review-deep\n"

    def setUp(self):
        super().setUp()
        self.write_routes(ROUTES + DEEP_PROFILES)

    def review_with(self, *, objective: str | None = None, profile: str | None = None,
                    route: str | None = None, reason: str | None = None, words: str | None = None,
                    paths_: list[str] | None = None, verdict: str = "pass", findings: list | None = None) -> dict:
        started = commands.dispatch(
            self.repo, objective, role="review", title="review", spec="Review it.",
            profile=profile, route=route, reason=reason, words=words, paths_=paths_,
        )
        self.finish(started["task"], {"outcome": "succeeded", "verdict": verdict, "findings": findings or []})
        return commands.accept(self.repo, objective, started["assignment"])

    def test_fast_review_is_refused_with_paths_and_full_next_command_when_risk_is_deep(self):
        self.implement({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review_with(profile="review-fast")
        commands.record(self.repo, None, met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        self.pull_request()
        problem = self.refused("gate_closed", gate.deliver, self.repo, None)
        needs = problem.detail["needs"]
        self.assertEqual(len(needs), 1)
        self.assertIn("src/a.py, src/b.py", needs[0])
        self.assertIn("pod dispatch --profile review-deep", needs[0])
        self.assertIn("--paths src/a.py,src/b.py", needs[0])
        self.assertIn("pod dispatch --profile review-deep", problem.fix)
        self.assertIn("--paths src/a.py,src/b.py", problem.fix)

    def test_first_large_review_command_runs_for_the_right_objective_and_commit(self):
        files = {f"src/{i}.py": "a\n" for i in range(6)}
        candidate = self.commit(files)
        self.pull_request()
        commands.open_(self.repo, text="other task", objective="other", criteria=["done"])
        problem = self.refused("gate_closed", gate.deliver, self.repo, "issue-5")
        command = problem.fix.split("`")[1]
        self.assertIn(f"`{command}`", problem.detail["needs"][0])
        self.assertIn("--objective issue-5", command)
        self.assertIn(f"--commit {candidate}", command)
        self.assertIn('--reason "<why these files belong together>"', command)

        self.commit({"later": "not in the pull request\n"})
        verdict = gate.deliver(self.repo, "issue-5", check=True, commit=candidate)
        suggested = verdict["needs"][0].split("`")[1]
        self.assertEqual(suggested, command)
        args = cli.parser().parse_args(shlex.split(suggested)[1:])
        args.reason = "The six modules implement the same interface."
        started = cli.execute(args, self.repo)
        row = fold(self.entries("issue-5")).assignments[started["assignment"]]
        self.assertEqual((row["base"], row["paths"], row["size_reason"]), (candidate, sorted(files), args.reason))
        for pending in (True, False):
            if not pending:
                self.finish(started["task"], {"outcome": "succeeded", "verdict": "fail", "findings": []})
                commands.accept(self.repo, "issue-5", started["assignment"])
            again = gate.deliver(self.repo, "issue-5", check=True, commit=candidate)
            self.assertIn("--profile review-deep", again["needs"][0])
            self.assertNotIn("--reason", again["needs"][0])

    def test_small_review_command_runs_without_a_size_reason(self):
        candidate = self.ready(review=False)
        problem = self.refused("gate_closed", gate.deliver, self.repo, None)
        command = problem.fix.split("`")[1]
        self.assertIn(f"`{command}`", problem.detail["needs"][0])
        self.assertIn("--objective issue-5", command)
        self.assertIn(f"--commit {candidate}", command)
        self.assertNotIn("--reason", command)
        started = cli.execute(cli.parser().parse_args(shlex.split(command)[1:]), self.repo)
        self.assertEqual(started["profile"], "review-deep")

    def test_deep_profile_requires_the_actual_route_to_belong_to_it(self):
        self.ready(review=False)
        self.write_routes(ROUTES.replace("low: disabled", "low: enabled")
                          + DEEP_PROFILES.replace("review-fast: review claude/opus/high", "review-fast: review codex/sol/low"))
        self.review_with(profile="review-deep", route="codex/sol/low")
        self.assertIn("--profile review-deep", self.needs()[0])
        self.set_orca(effective={"agent": "codex", "model": "sol", "effort": "low"})
        self.review_with(profile="review-deep")
        self.assertIn("--profile review-deep", self.needs()[0])
        self.set_orca(effective=None)
        self.review_with(profile="review-deep", route="codex/sol/high")
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])

    def test_deep_profile_automatic_fallback_counts(self):
        self.ready(review=False)
        self.write_routes(ROUTES + DEEP_PROFILES.replace("review codex/sol/high", "review codex/sol/low codex/sol/high"))
        self.review_with(profile="review-deep")
        row = list(fold(self.entries("issue-5")).assignments.values())[-1]
        self.assertEqual(row["route"], "codex/sol/high")
        self.assertNotIn("explicit_route", row)
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])

    def test_deep_profile_on_refusal_route_counts(self):
        self.ready(review=False)
        self.write_routes(ROUTES + DEEP_PROFILES.replace("review codex/sol/high",
                                                         "review codex/sol/high on-refusal claude/opus/high"))
        first = commands.dispatch(self.repo, None, profile="review-deep", title="first", spec="Review.")
        native = self.orca()
        native["tasks"][first["task"]]["status"] = "blocked"
        native["workers"][first["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(json.dumps(native))
        commands.accept(self.repo, None, first["assignment"], refused=True)
        self.review_with(profile="review-deep")
        row = list(fold(self.entries("issue-5")).assignments.values())[-1]
        self.assertEqual(row["refusal_of"]["assignment"], first["assignment"])
        self.assertEqual(row["route"], "claude/opus/high")
        self.write_routes(ROUTES)  # Proof depends on the dispatch, even after a preference change.
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])

    def test_words_for_preferred_are_not_a_person_named_route_even_when_carried(self):
        self.project(REQUIRED)
        self.write_routes(ROUTES)
        head = self.ready(review=False)
        self.review_with(words="Allow the preferred reviewer.")
        row = list(fold(self.entries("issue-5")).assignments.values())[-1]
        self.assertEqual(row["review_exception"]["kind"], "words")
        self.assertNotIn("explicit_route", row)
        self.project(self.rules)
        self.commit({"src/a.py": "a\n"})
        self.pull_request()
        commands.open_(self.repo, text="carry review", objective="dest", criteria=["done"])
        commands.record(self.repo, "dest", carried="issue-5", commit=head, paths=["src/a.py"], verdict="pass")
        for objective in ("issue-5", "dest"):
            verdict = gate.deliver(self.repo, objective, check=True)
            self.assertIn("--profile review-deep", verdict["needs"][0])

    def test_person_named_route_needs_explicit_provenance_but_old_deep_profiles_still_count(self):
        self.ready(review=False)
        self.review_with(route="codex/sol/high", words="Use sol high for this review.")
        entries = self.entries("issue-5")
        row = next(item for item in entries if item.get("role") == "review" and item["kind"] == "assignment")
        self.assertIs(row.pop("explicit_route"), True)
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])
        for view in (commands.status(self.repo, None, remote=False, typed=True), commands.listing(typed=True)):
            self.assertNotIn("explicit_route", json.dumps(view))
        path = log.path("acme--widgets", "issue-5")
        path.write_text("".join(json.dumps(item) + "\n" for item in entries))
        self.assertIn("--profile review-deep", self.needs()[0])
        self.review_with(profile="review-deep")
        entries = self.entries("issue-5")
        next(item for item in entries if item.get("profile") == "review-deep").pop("profile_routes")
        path.write_text("".join(json.dumps(item) + "\n" for item in entries))
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])

    def test_person_named_route_requires_matching_effective_launch(self):
        self.ready(review=False)
        self.write_routes(ROUTES.replace("low: disabled", "low: enabled")
                          + DEEP_PROFILES.replace("review-fast: review claude/opus/high", "review-fast: review codex/sol/low"))
        self.set_orca(effective={"agent": "codex", "model": "sol", "effort": "low"})
        self.review_with(route="codex/sol/high", words="Use sol high for this review.")
        self.assertIn("--profile review-deep", self.needs()[0])
        self.set_orca(effective={"agent": "codex", "model": "sol", "effort": "high"})
        self.review_with(route="codex/sol/high", words="Use sol high for this review.")
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])

    def test_retry_and_investigation_follow_up_keep_the_explicit_route_in_the_log(self):
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", commands.dispatch, self.repo, None, role="investigate",
                     route="codex/sol/high", title="trace", spec="Trace the route.")
        parent = commands.dispatch(self.repo, None, retry="a1")
        self.finish(parent["task"], {"outcome": "succeeded", "summary": "traced"})
        child = commands.dispatch(self.repo, None, follow_up=parent["assignment"], spec="Trace the fallback.")
        rows = fold(self.entries("issue-5")).assignments
        for started in (parent, child):
            self.assertIs(rows[started["assignment"]]["explicit_route"], True)

    def test_deep_profile_review_passes_and_keeps_depth_while_content_is_unchanged(self):
        self.implement({"src/a.py": "a\n"})
        self.review_with(profile="review-deep")
        commands.record(self.repo, None, met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        # Another commit changes a different file; src/a.py keeps its deep coverage.
        self.commit({"src/b.py": "b\n"})
        self.pull_request()
        problem = self.refused("gate_closed", gate.deliver, self.repo, None)
        self.assertIn("--paths src/b.py", problem.fix)
        self.assertNotIn("src/a.py", problem.detail["needs"][0])
        self.review_with(profile="review-deep", paths_=["src/b.py"])
        commands.record(self.repo, None, authorize=True, words="merge the second commit")
        self.pull_request()
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

    def test_person_worded_route_counts_as_deep_while_unworded_route_does_not(self):
        self.implement({"src/a.py": "a\n"})
        self.review_with(route="codex/sol/high", reason="manual pick")
        commands.record(self.repo, None, met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        self.pull_request()
        self.refused("gate_closed", gate.deliver, self.repo, None)
        # Explicit route with the person's own --words satisfies the deep requirement.
        self.review_with(route="codex/sol/high", reason="person pick", words="Use sol high for this review.")
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

    def test_review_risk_error_invalid_output_or_timeout_counts_as_deep(self):
        commands.record(self.repo, None, met=["c1", "c2"], why="observed")
        for label, command in (("nonzero", "echo review-fast; exit 2"), ("invalid", "echo maybe")):
            with self.subTest(label):
                self.project(REQUIRED + f"review_risk: {command}\n")
                self.git(self.repo, "switch", "-q", "-C", "work", "main")
                self.commit({"src/a.py": f"{label}\n"})
                self.review_with(profile="review-fast")
                self.pull_request()
                verdict = gate.deliver(self.repo, None, check=True)
                self.assertFalse(verdict["pass"])
                self.assertTrue(any("review-deep is used" in note for note in verdict["notes"]))
                self.assertIn("--paths src/a.py", verdict["needs"][0])
        with self.subTest("timeout"):
            self.project(REQUIRED + "review_risk: sleep 600\n")
            self.git(self.repo, "switch", "-q", "-C", "work", "main")
            self.commit({"src/a.py": "timeout\n"})
            self.review_with(profile="review-fast")
            self.pull_request()
            real = gate.project.subprocess.run

            def cut(*args, **options):
                if args[0] == "sleep 600":
                    raise gate.project.subprocess.TimeoutExpired(args[0], options["timeout"])
                return real(*args, **options)

            with patch.object(gate.project.subprocess, "run", side_effect=cut):
                verdict = gate.deliver(self.repo, None, check=True)
            self.assertFalse(verdict["pass"])
            self.assertTrue(any("did not finish" in note for note in verdict["notes"]))
            self.assertIn("--paths src/a.py", verdict["needs"][0])

    def test_fast_answer_from_review_risk_allows_fast_review(self):
        self.project(REQUIRED + "review_risk: echo review-fast\n")
        self.git(self.repo, "switch", "-q", "-C", "work", "main")
        self.commit({"src/a.py": "a\n"})
        self.review_with(profile="review-fast")
        commands.record(self.repo, None, met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        self.pull_request()
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

    def test_carried_review_counts_as_deep_only_when_source_objective_log_proves_deep(self):
        # Source objective 1: deep review of src/a.py.
        commands.open_(self.repo, text="deep source", objective="src-deep", criteria=["x"])
        c_deep = self.commit({"src/a.py": "deep-content\n"})
        self.review_with(objective="src-deep", profile="review-deep")
        # Source objective 2: fast review of src/b.py.
        self.git(self.repo, "switch", "-q", "-C", "work", "main")
        commands.open_(self.repo, text="fast source", objective="src-fast", criteria=["x"])
        c_fast = self.commit({"src/b.py": "fast-content\n"})
        self.review_with(objective="src-fast", profile="review-fast")
        # Delivery objective on issue-5 carries both plus an external reference.
        self.git(self.repo, "switch", "-q", "-C", "work", "main")
        self.commit({"src/a.py": "deep-content\n", "src/b.py": "fast-content\n", "src/c.py": "ext\n"})
        commands.record(self.repo, "issue-5", carried="src-deep", commit=c_deep, paths=["src/a.py"], verdict="pass")
        commands.record(self.repo, "issue-5", carried="src-fast", commit=c_fast, paths=["src/b.py"], verdict="pass")
        commands.record(self.repo, "issue-5", carried="external-pr#9", commit="HEAD", paths=["src/c.py"], verdict="pass")
        commands.record(self.repo, "issue-5", met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        self.pull_request()
        problem = self.refused("gate_closed", gate.deliver, self.repo, "issue-5")
        # src/a.py is covered (deep proved in src-deep); src/b.py (only fast) and src/c.py (no objective log) are refused.
        self.assertNotIn("src/a.py", problem.detail["needs"][0])
        self.assertIn("src/b.py", problem.detail["needs"][0])
        self.assertIn("src/c.py", problem.detail["needs"][0])

    def test_correction_reviewer_prompt_warns_about_test_files_in_fixed_marks(self):
        self.implement({"src/a.py": "bad\n", "tests/test_a.py": "t1\n"})
        self.review_with(profile="review-deep", verdict="fail",
                         findings=[{"path": "src/a.py", "required": True, "text": "broken"}])
        self.commit({"src/a.py": "good\n", "tests/test_a.py": "t2\n"})
        started = commands.dispatch(self.repo, None, role="review", profile="review-deep",
                                    title="correction", spec="Check fix.", paths_=["src/a.py", "tests/test_a.py"])
        spec = self.orca()["tasks"][started["task"]]["spec"]
        spec = " ".join(spec.split())
        self.assertIn("name only the files that hold the fix", spec)
        self.assertIn("add a test file only when the finding is about that test", spec)
        self.assertIn("new test in that file opens the", spec)

    def test_review_none_still_demands_deep_when_risky_or_undecided(self):
        commands.record(self.repo, None, met=["c1", "c2"], why="observed")
        for command in ("echo review-deep", "exit 1", "echo unknown", "echo review-fast"):
            with self.subTest(command):
                self.project(f"schema: pod-project/v1\nreview: none\nreview_risk: {command}\n")
                self.commit({"src/a.py": "a\n"})
                self.pull_request()
                verdict = gate.deliver(self.repo, None, check=True)
                if command == "echo review-fast":
                    self.assertTrue(verdict["pass"], verdict)
                else:
                    self.assertIn("--profile review-deep", verdict["needs"][0])

    def test_status_never_runs_risk_and_complete_deep_coverage_skips_it_at_delivery(self):
        self.ready(review=False)
        with patch.object(gate.project, "review_depth", side_effect=AssertionError("unexpected risk command")):
            for remote in (False, True):
                status = commands.status(self.repo, None, remote=remote)
                self.assertTrue(any("review_risk" in note for note in status["notes"]))
                self.assertTrue(any("an independent passing review" in need for need in status["gate"]))
            commands.now(self.repo, None, {})
            self.review_with(profile="review-deep")
            self.assertNotIn("notes", gate.deliver(self.repo, None, check=True))
            self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

    def test_words_alone_do_not_make_an_ordinary_profile_an_exception(self):
        self.commit({"src/a.py": "a\n"})
        for route in (None, "codex/sol/high"):
            self.refused("review_exception_invalid", self.review_with, profile="review-deep", route=route,
                         words="Use this profile.")

    def test_a_damaged_source_cannot_prove_carried_depth(self):
        self.ready(review=False)
        commands.open_(self.repo, text="source", objective="source", criteria=["done"])
        self.review_with(objective="source", profile="review-deep", paths_=["src/a.py"])
        commands.resume(self.repo, "issue-5")
        commands.record(self.repo, "issue-5", carried="source", commit="HEAD", paths=["src/a.py"], verdict="pass")
        source = log.path("acme--widgets", "source")
        original = source.read_bytes()
        self.assertTrue(gate.deliver(self.repo, "issue-5", check=True)["pass"])
        for line in (b'{broken\n', b'{"kind":"assignment"}\n', b'{"kind":"fact","fact":"review"}\n'):
            source.write_bytes(original + line)
            verdict = gate.deliver(self.repo, "issue-5", check=True)
            self.assertIn("--paths src/a.py", verdict["needs"][0])

    def test_a_cycle_of_carried_reviews_proves_no_depth(self):
        self.ready(review=False)
        commands.open_(self.repo, text="source", objective="source", criteria=["done"])
        for dest, source in (("issue-5", "source"), ("source", "issue-5")):
            commands.record(self.repo, dest, carried=source, commit="HEAD", paths=["src/a.py"], verdict="pass")
        verdict = gate.deliver(self.repo, "issue-5", check=True)
        self.assertIn("--paths src/a.py", verdict["needs"][0])

    def test_non_object_finding_in_a_carried_source_proves_no_depth(self):
        self.ready(review=False)
        commands.open_(self.repo, text="source", objective="source", criteria=["done"])
        self.review_with(objective="source", profile="review-deep")
        commands.resume(self.repo, "issue-5")
        commands.record(self.repo, "issue-5", carried="source", commit="HEAD", paths=["src/a.py"], verdict="pass")
        entries = self.entries("source")
        next(row for row in entries if row.get("fact") == "review")["findings"] = [None]
        log.path("acme--widgets", "source").write_text("".join(json.dumps(row) + "\n" for row in entries))
        verdict = gate.deliver(self.repo, "issue-5", check=True)
        self.assertIn("--paths src/a.py", verdict["needs"][0])

    def test_a_carried_source_must_satisfy_the_same_final_tree_and_independence_rules(self):
        commands.open_(self.repo, text="source", objective="source", criteria=["done"])
        self.commit({"src/a.py": "a\n"})
        self.review_with(objective="source", profile="review-deep")
        head = self.commit({"other": "unrelated\n"})
        commands.record(self.repo, "issue-5", carried="source", commit=head, paths=["src/a.py"], verdict="pass")
        state = fold(self.entries("issue-5"))
        base = self.git(self.repo, "rev-parse", "origin/main")

        def covered(**options):
            return proof.coverage(self.repo, state, head, base, deep=True, **options)["covered"]

        self.assertIn("src/a.py", covered())
        self.assertNotIn("src/a.py", covered(final_tree=True))
        entries = self.entries("source")
        review = next(entry for entry in entries if entry.get("fact") == "review")
        original = review.copy()
        for change in ({"wrote": True}, {"same_session": True}, {"completed": False}, {"context": ["other"]}):
            review.clear()
            review.update(original, **change)
            log.path("acme--widgets", "source").write_text("".join(json.dumps(row) + "\n" for row in entries))
            self.assertNotIn("src/a.py", covered(), change)


class GateStatusTests(GateCase):
    """Part B and rollout proofs: commit status 'Pod gate' for a named target branch."""

    rules = REQUIRED + "review_risk: echo review-deep\ngate_status: main\n"

    def setUp(self):
        super().setUp()
        self.write_routes(ROUTES + DEEP_PROFILES)

    def review_deep(self, *, objective: str | None = None, paths_: list[str] | None = None) -> dict:
        started = commands.dispatch(
            self.repo, objective, role="review", profile="review-deep",
            title="deep review", spec="Review it.", paths_=paths_,
        )
        self.finish(started["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        return commands.accept(self.repo, objective, started["assignment"])

    def test_off_by_default_sets_no_commit_status(self):
        self.project(REQUIRED)
        self.git(self.repo, "switch", "-q", "-C", "work", "main")
        self.ready()
        gate.deliver(self.repo, None)
        self.assertEqual(self.gh().get("status_history", []), [])

    def test_sets_pod_gate_success_before_merging_for_the_named_target(self):
        commit = self.commit({"src/a.py": "a\n"})
        self.review_deep()
        commands.record(self.repo, None, met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        self.pull_request()
        self.set_gh(require_gate_status="main")
        output = gate.deliver(self.repo, None)
        self.assertEqual((output["merged"], output["state"]), (commit, "closed"))
        history = self.gh()["status_history"]
        self.assertEqual(len(history), 1)
        self.assertEqual((history[0]["sha"], history[0]["context"], history[0]["state"]),
                         (commit, "Pod gate", "success"))
        calls = self.gh()["calls"]
        status_idx = next(i for i, c in enumerate(calls) if c[0] == "api" and "/statuses/" in c[1])
        merge_idx = next(i for i, c in enumerate(calls) if c[:2] == ["pr", "merge"])
        self.assertLess(status_idx, merge_idx)

    def test_missing_or_failing_pod_gate_status_is_not_counted_as_missing_check_or_blocked_merge(self):
        commit = self.commit({"src/a.py": "a\n"})
        self.review_deep()
        commands.record(self.repo, None, met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        # Case 1: Pod gate is pending alongside a passing linux check.
        self.pull_request()
        state = self.gh()
        state["checks"].append({"name": "Pod gate", "bucket": "pending", "state": "PENDING"})
        self.gh_file.write_text(json.dumps(state))
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])
        # Case 2: No other check reported; GitHub reports BLOCKED because Pod gate is required and not yet success.
        self.pull_request(checks=None)
        state = self.gh()
        state["prs"]["7"]["mergeStateStatus"] = "BLOCKED"
        state["checks"] = [{"name": "Pod gate", "bucket": "fail", "state": "FAILURE"}]
        state["require_gate_status"] = "main"
        self.gh_file.write_text(json.dumps(state))
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])
        self.assertEqual(gate.deliver(self.repo, None)["merged"], commit)

    def test_failed_merge_and_later_closed_gate_do_not_leave_success(self):
        commit = self.commit({"src/a.py": "a\n"})
        self.review_deep()
        commands.record(self.repo, None, met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        self.pull_request()
        self.set_gh(fail_merge_once=True)
        self.refused("merge_refused", gate.deliver, self.repo, None)
        # Success was set before merge, then replaced with failure when merge did not happen.
        states = [row["state"] for row in self.gh()["status_history"]]
        self.assertEqual(states, ["success", "failure"])
        self.assertEqual(self.gh()["statuses"][commit]["Pod gate"]["state"], "failure")
        # If success is somehow still on that head when the gate no longer passes, deliver clears it too.
        state = self.gh()
        state["statuses"][commit]["Pod gate"]["state"] = "success"
        state["checks"] = [{"name": "linux", "bucket": "fail", "state": "FAILURE"}]
        self.gh_file.write_text(json.dumps(state))
        self.refused("gate_closed", gate.deliver, self.repo, None)
        self.assertEqual(self.gh()["statuses"][commit]["Pod gate"]["state"], "failure")

    def test_stacked_pr_targeting_another_branch_never_sets_pod_gate_status(self):
        # Create a base branch `stack-base` off main (carrying the same .pod/config.yaml with gate_status: main).
        self.git(self.repo, "push", "-q", "origin", "main:refs/heads/stack-base")
        commands.open_(self.repo, text="stacked work", objective="stacked", target="stack-base", criteria=["done"])
        commit = self.commit({"src/s.py": "stacked\n"})
        self.review_deep(objective="stacked")
        commands.record(self.repo, "stacked", met=["c1"], why="observed", authorize=True, words="merge it")
        self.pull_request(number=8, base="stack-base")
        commands.record(self.repo, "stacked", pr=8)
        output = gate.deliver(self.repo, "stacked")
        self.assertEqual((output["merged"], output["state"]), (commit, "closed"))
        # Passing for stack-base must NEVER set "Pod gate" on the commit.
        self.assertEqual(self.gh().get("status_history", []), [])

    def test_bundle_joining_reviewed_branches_passes_without_re_reviewing_unchanged_files(self):
        # Branch 1 (obj-1): deep review of src/a.py.
        commands.open_(self.repo, text="part 1", objective="part-1", criteria=["done"])
        c1 = self.commit({"src/a.py": "from-1\n"})
        self.review_deep(objective="part-1")
        self.git(self.repo, "branch", "feat-1")
        # Branch 2 (obj-2): deep review of src/b.py.
        self.git(self.repo, "switch", "-q", "-C", "work", "main")
        commands.open_(self.repo, text="part 2", objective="part-2", criteria=["done"])
        c2 = self.commit({"src/b.py": "from-2\n"})
        self.review_deep(objective="part-2")
        # Bundle joins feat-1 and feat-2 on work (issue-5).
        self.git(self.repo, "merge", "-q", "--no-edit", "feat-1")
        bundle_head = self.git(self.repo, "rev-parse", "HEAD")
        commands.record(self.repo, "issue-5", carried="part-1", commit=c1, paths=["src/a.py"], verdict="pass")
        commands.record(self.repo, "issue-5", carried="part-2", commit=c2, paths=["src/b.py"], verdict="pass")
        commands.record(self.repo, "issue-5", met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        self.pull_request()
        self.set_gh(require_gate_status="main")
        output = gate.deliver(self.repo, "issue-5")
        self.assertEqual((output["merged"], output["state"]), (bundle_head, "closed"))
        self.assertEqual(self.gh()["statuses"][bundle_head]["Pod gate"]["state"], "success")

    def test_branch_must_be_up_to_date_sets_status_on_new_head_without_new_review(self):
        first_head = self.commit({"src/a.py": "a\n"})
        self.review_deep()
        commands.record(self.repo, None, met=["c1", "c2"], why="observed", authorize=True, words="merge it")
        # Main advances with an unrelated file while work is open.
        self.git(self.repo, "switch", "-q", "main")
        self.commit({"unrelated.txt": "main moved\n"})
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        self.pull_request()
        self.set_gh(require_gate_status="main", require_up_to_date=True, land=str(self.repo))
        # First deliver refuses because branch is behind main, and clears success on first_head.
        self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertEqual(self.gh()["statuses"][first_head]["Pod gate"]["state"], "failure")
        # Bring base in; src/a.py content is unchanged, so no new review is needed.
        self.git(self.repo, "merge", "-q", "--no-edit", "origin/main")
        new_head = self.git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(new_head, first_head)
        self.pull_request()
        commands.record(self.repo, None, authorize=True, words="merge updated head")
        output = gate.deliver(self.repo, None)
        self.assertEqual((output["merged"], output["state"]), (new_head, "closed"))
        self.assertEqual(self.gh()["statuses"][new_head]["Pod gate"]["state"], "success")

    def ready_deep(self):
        commit = self.ready(review=False)
        self.review_deep()
        return commit

    def interrupt_delivery(self, *, before_status=False):
        commit = self.ready_deep()
        action = "set_status" if before_status else "merge"
        with patch.object(github, action, side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            gate.deliver(self.repo, None)
        intent, = self.effects()
        self.assertEqual((intent["head"], intent["phase"], intent["gate_status"]), (commit, "intent", True))
        ci = next(entry for entry in self.entries("issue-5") if entry.get("fact") == "ci")
        self.assertLess(ci["n"], intent["n"])
        return commit

    def owed(self):
        return [intent["head"] for intent in gate._owed_withdrawals(fold(self.entries("issue-5")))]

    def test_crash_before_status_set_reads_absence_before_delivering(self):
        head = self.interrupt_delivery(before_status=True)
        self.assertEqual(self.gh().get("status_history", []), [])
        self.assertEqual(gate.deliver(self.repo, None)["merged"], head)
        calls = self.gh()["calls"]
        self.assertLess(calls.index(["api", f"repos/{SLUG}/commits/{head}/status?per_page=100"]),
                        calls.index(["api", f"repos/{SLUG}/statuses/{head}", "-X"]))
        self.assertEqual([row["state"] for row in self.gh()["status_history"]], ["success"])
        self.assertEqual(self.owed(), [])

    def test_crash_after_status_set_withdraws_on_old_head_before_judging_new_head(self):
        old = self.interrupt_delivery()
        self.commit({"src/a.py": "new\n"})
        self.pull_request()
        self.assertFalse(gate.deliver(self.repo, None, check=True)["pass"])
        self.assertEqual(len(self.effects()), 1)
        self.assertEqual(self.gh()["statuses"][old]["Pod gate"]["state"], "success")
        self.refused("gate_closed", gate.deliver, self.repo, None)
        self.assertEqual([(row["sha"], row["state"]) for row in self.gh()["status_history"]],
                         [(old, "success"), (old, "failure")])
        self.assertEqual(self.owed(), [])

    def test_crash_then_lost_authorization_withdraws_even_on_same_head(self):
        head = self.interrupt_delivery()
        commands.record(self.repo, None, withdraw=True)
        self.set_gh(fail=["withdraw"])
        error = self.refused("authorization_required", gate.deliver, self.repo, None)
        self.assertIn("withdrawal failed", str(error))
        self.assertEqual(self.owed(), [head])
        self.set_gh(fail=[])
        self.refused("authorization_required", gate.deliver, self.repo, None)
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "failure")
        self.assertEqual(self.owed(), [])

    def test_refused_status_stops_before_merge_and_owes_a_read(self):
        head = self.ready_deep()
        self.set_gh(fail=["api status"])
        error = self.refused("gate_status_failed", gate.deliver, self.repo, None)
        self.assertIn("gh: status refused by host guard", str(error))
        self.assertEqual(self.gh().get("merge_attempts", 0), 0)
        self.assertFalse(self.effects()[-1]["merged"])
        self.assertEqual(self.owed(), [head])
        commands.record(self.repo, None, withdraw=True)
        self.refused("authorization_required", gate.deliver, self.repo, None)
        self.assertIn(["api", f"repos/{SLUG}/commits/{head}/status?per_page=100"], self.gh()["calls"])
        self.assertEqual(self.gh().get("status_history", []), [])
        self.assertEqual(self.owed(), [])

    def test_nonzero_exit_after_posting_success_still_owes_withdrawal(self):
        head = self.ready_deep()
        self.set_gh(lose_status_reply=True)
        error = self.refused("gate_status_failed", gate.deliver, self.repo, None)
        self.assertIn("gh: lost status reply", str(error))
        self.assertFalse(self.effects()[-1]["merged"])
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "success")
        self.assertEqual(self.owed(), [head])
        commands.record(self.repo, None, withdraw=True)
        self.refused("authorization_required", gate.deliver, self.repo, None)
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "failure")
        self.assertEqual(self.gh().get("merge_attempts", 0), 0)
        self.assertEqual(self.owed(), [])

    def refused_merge_with_status(self):
        head = self.ready_deep()
        self.set_gh(fail_merge_once=True, fail=["withdraw"])
        self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertEqual(self.owed(), [head])
        return head

    def test_drop_withdraws_after_a_refused_merge(self):
        head = self.refused_merge_with_status()
        self.set_gh(fail=[])
        self.assertEqual(commands.drop(self.repo, None, why="stop")["state"], "dropped")
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "failure")
        self.assertEqual(self.gh()["merge_attempts"], 1)
        self.assertEqual(self.owed(), [])

    def test_dropped_delivery_only_settles_an_unconfirmed_withdrawal(self):
        head = self.refused_merge_with_status()
        result = commands.drop(self.repo, None, why="stop")
        self.assertEqual(result["state"], "dropped")
        self.assertIn("withdrawal failed", result["notes"][0])
        self.assertEqual(self.owed(), [head])
        with patch.object(gate, "evaluate", side_effect=AssertionError("dropped work")):
            before = self.entries("issue-5")
            self.refused("gate_status_pending", gate.deliver, self.repo, "issue-5", check=True)
            self.assertEqual(self.entries("issue-5"), before)
            self.assertIn("withdrawal failed", gate.deliver(self.repo, "issue-5")["notes"][0])
            self.assertEqual(self.owed(), [head])
            self.set_gh(fail=[])
            result = gate.deliver(self.repo, "issue-5")
            self.assertEqual(result["state"], "dropped")
            self.refused("objective_closed", gate.deliver, self.repo, "issue-5")
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "failure")
        self.assertEqual(self.gh()["merge_attempts"], 1)
        self.assertEqual(self.gh().get("merges", 0), 0)
        self.assertEqual(self.owed(), [])

    def test_drop_after_crash_keeps_an_unknown_merge_until_readable(self):
        head = self.interrupt_delivery()
        self.set_gh(fail=["pr view"])
        result = commands.drop(self.repo, None, why="stop")
        self.assertEqual(result["state"], "dropped")
        self.assertIn("could not be read", result["notes"][0])
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "success")
        self.set_gh(fail=[])
        gate.deliver(self.repo, "issue-5")
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "failure")
        self.assertEqual(self.gh().get("merge_attempts", 0), 0)
        self.assertEqual(self.owed(), [])

    def test_reappeared_success_is_still_owed_after_head_and_rule_change(self):
        head = self.ready_deep()
        self.set_gh(fail_merge_once=True)
        self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertTrue(self.effects()[-1]["status_withdrawn"])
        statuses = self.gh()["statuses"]
        statuses[head]["Pod gate"]["state"] = "success"
        self.set_gh(statuses=statuses, fail=["withdraw"])
        self.pull_request(checks="fail")
        post = github.set_status

        def withdraw(*args, **kwargs):
            self.assertEqual(self.owed(), [head])
            return post(*args, **kwargs)

        with patch.object(github, "set_status", side_effect=withdraw):
            error = self.refused("gate_closed", gate.deliver, self.repo, None)
        self.assertIn("withdrawal failed", str(error))
        intent, = self.effects("gate_status")
        self.assertEqual((intent["phase"], intent["head"]), ("intent", head))
        self.assertEqual(self.owed(), [head])
        self.git(self.repo, "switch", "-q", "main")
        self.commit({".pod/config.yaml": REQUIRED})
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        self.commit({"src/a.py": "changed\n"})
        self.pull_request()
        self.set_gh(fail=[])
        self.refused("gate_closed", gate.deliver, self.repo, None)
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "failure")
        self.assertEqual(self.effects("gate_status")[-1]["id"], intent["id"])
        self.assertEqual(self.owed(), [])

    def test_withdrawal_timeout_after_merge_refusal_stays_owed_until_a_read_proves_failure(self):
        head = self.ready_deep()
        self.set_gh(fail_merge_once=True)
        real = github.set_status

        def lost(repo, sha, state, **kwargs):
            result = real(repo, sha, state, **kwargs)
            if state == "failure":
                raise PodError("github_unavailable", "reply lost")
            return result

        with patch.object(github, "set_status", side_effect=lost):
            error = self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertIn("withdrawal failed", str(error))
        self.assertIn("reply lost", self.effects()[-1]["withdrawal_error"])
        self.assertEqual(self.owed(), [head])
        self.pull_request(checks="fail")
        self.refused("gate_closed", gate.deliver, self.repo, None)
        self.assertEqual(self.owed(), [])
        self.assertEqual([row["state"] for row in self.gh()["status_history"]], ["success", "failure"])

    def test_an_enabled_gate_retries_withdrawal_before_publishing_again(self):
        head = self.interrupt_delivery()
        self.set_gh(fail=["withdraw"])
        error = self.refused("gate_status_failed", gate.deliver, self.repo, None)
        self.assertIn("withdrawal failed", str(error))
        self.assertEqual(self.owed(), [head])
        self.assertEqual(self.gh().get("merge_attempts", 0), 0)
        self.set_gh(fail=[])
        self.assertEqual(gate.deliver(self.repo, None)["merged"], head)
        self.assertEqual(self.owed(), [])
        self.assertEqual([row["state"] for row in self.gh()["status_history"]], ["success", "failure", "success"])

    def test_lost_status_reply_keeps_withdrawal_owed_until_readable(self):
        head = self.ready_deep()
        real = github.set_status

        def lost(*args, **kwargs):
            real(*args, **kwargs)
            raise PodError("github_unavailable", "timeout")

        with patch.object(github, "set_status", side_effect=lost):
            error = self.refused("gate_status_failed", gate.deliver, self.repo, None)
        self.assertIn("timeout", str(error))
        self.assertEqual(self.gh().get("merge_attempts", 0), 0)
        self.assertEqual(self.owed(), [head])
        self.pull_request(checks="fail")
        read = f"api repos/{SLUG}/commits/{head}/status?per_page=100"
        for fail, bad in (([read], []), ([], [read])):
            self.set_gh(fail=fail, bad_json=bad)
            error = self.refused("gate_closed", gate.deliver, self.repo, None)
            self.assertIn("withdrawal failed", str(error))
            self.assertEqual(self.owed(), [head])
        self.set_gh(fail=[], bad_json=[])
        self.refused("gate_closed", gate.deliver, self.repo, None)
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "failure")
        self.assertEqual(self.owed(), [])

    def test_failed_withdrawal_is_reported_and_retried_even_after_rules_change(self):
        head = self.ready_deep()
        self.set_gh(fail_merge_once=True, fail=["withdraw"])
        error = self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertIn("withdrawal failed", str(error))
        self.assertIn("status refused by host guard", str(error))
        self.assertFalse(self.effects()[-1]["status_withdrawn"])
        self.assertEqual(self.owed(), [head])
        self.git(self.repo, "switch", "-q", "main")
        self.commit({".pod/config.yaml": REQUIRED})
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(self.repo, "switch", "-q", "work")
        output = gate.deliver(self.repo, None)
        self.assertEqual(output["merged"], head)
        self.assertIn("withdrawal failed", output["notes"][0])
        self.assertEqual(self.owed(), [head])
        self.set_gh(fail=[])
        gate.deliver(self.repo, None)
        self.assertEqual(self.owed(), [])
        self.assertEqual(self.gh()["status_history"][-1]["description"], "Pod gate status withdrawn")
        self.assertEqual(self.gh()["merges"], 1)

    def test_unknown_merge_result_is_settled_before_any_withdrawal(self):
        head = self.ready_deep()
        real = github.pull_request

        def lose_readback(*args):
            return None if self.gh().get("merges") else real(*args)

        with patch.object(github, "pull_request", side_effect=lose_readback):
            self.refused("merge_unknown", gate.deliver, self.repo, None)
        self.assertEqual([entry["phase"] for entry in self.effects()], ["intent"])
        self.assertEqual(gate.deliver(self.repo, None)["merged"], head)
        self.assertEqual([row["state"] for row in self.gh()["status_history"]], ["success"])
        self.assertEqual(self.gh()["merge_attempts"], 1)

    def test_closed_pr_withdraws_and_only_fixed_status_fields_reach_github(self):
        head = self.ready_deep()
        self.set_gh(fail_merge_once=True, close_on_failure=True)
        self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertTrue(self.effects()[-1]["status_withdrawn"])
        self.assertEqual(self.owed(), [])
        self.assertRegex(head, r"^[a-f0-9]{40}$")
        self.assertEqual(self.gh()["status_requests"], [
            ["api", f"repos/{SLUG}/statuses/{head}", "-X", "POST",
             "-f", f"state={state}", "-f", "context=Pod gate", "-f", f"description={description}"]
            for state, description in (("success", "Pod gate passed for main"),
                                       ("failure", "Pod gate merge did not happen"))])
        for bad in (head[:12], "z" * 40):
            ok, _ = github.set_status(SLUG, bad, "failure", description="Pod gate status withdrawn")
            self.assertFalse(ok)
        self.assertEqual(len(self.gh()["status_requests"]), 2)

    def blocked(self):
        self.ready_deep()
        self.pull_request(checks=None)
        prs = self.gh()["prs"]
        prs["7"]["mergeStateStatus"] = "BLOCKED"
        self.set_gh(prs=prs)

    def test_blocked_with_no_reports_checks_rulesets_and_classic_protection(self):
        self.blocked()
        rules = [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "Pod gate"}, {"context": "linux"}]}}]
        protection = {"protection": {"required_status_checks": {
            "contexts": ["Pod gate", "docs"], "checks": [{"context": "build"}]}}}
        self.set_gh(branch_rules={"main": rules}, branch_protection={"main": protection})
        need, = self.needs()
        for name in ("linux", "docs", "build", "BLOCKED"):
            self.assertIn(name, need)
        self.assertNotIn("Pod gate", need)
        self.assertEqual(self.gh().get("status_requests", []), [])
        self.set_gh(branch_rules={"main": None}, branch_protection={})
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])
        rules[0]["parameters"]["required_status_checks"].pop()
        self.set_gh(branch_rules={"main": rules}, require_gate_status="main")
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

    def test_blocked_with_unreadable_rules_and_protection_stays_blocked(self):
        self.blocked()
        endpoints = [f"api repos/{SLUG}/rules/branches/main?per_page=100", f"api repos/{SLUG}/branches/main"]
        self.set_gh(fail=endpoints[:1], bad_json=endpoints[1:])
        need, = self.needs()
        self.assertIn("BLOCKED", need)
        self.assertIn("gh: refused", need)
        self.assertIn("JSON", need)

    def test_ruleset_404_needs_a_readable_branch_to_clear_blocked(self):
        self.blocked()
        self.set_gh(branch_rules={"main": None}, fail=[f"api repos/{SLUG}/branches/main"])
        self.refused("gate_status_unreadable", github.required_contexts, SLUG, "main")
        verdict = gate.deliver(self.repo, None, check=True)
        self.assertFalse(verdict["pass"])
        self.assertIn("BLOCKED", verdict["needs"][0])
        self.assertIn("gh: refused", verdict["needs"][0])
        self.refused("gate_closed", gate.deliver, self.repo, None)
        self.assertEqual(self.gh().get("status_requests", []), [])
        self.assertEqual(self.gh().get("merge_attempts", 0), 0)
        self.set_gh(fail=[], branch_protection={"main": {"name": "main"}})
        self.assertTrue(gate.deliver(self.repo, None, check=True)["pass"])
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")

    def test_blocked_refresh_must_still_name_the_same_target_before_publication(self):
        self.blocked()
        request = self.gh()["prs"]["7"]
        reads = [{**request, "mergeStateStatus": "UNKNOWN"}, {**request, "baseRefName": "other"}]
        with patch.object(github, "pull_request", side_effect=reads):
            self.assertIn("targets other", self.needs()[0])
        self.assertFalse(any(call[0] == "api" for call in self.gh()["calls"]))

    def test_branch_names_are_encoded_for_both_reads(self):
        self.set_gh(branch_protection={"release/next": {"protection": {"required_status_checks": {"contexts": ["linux"]}}}})
        self.assertEqual(github.required_contexts(SLUG, "release/next"), {"linux"})
        self.assertIn(["api", f"repos/{SLUG}/rules/branches/release%2Fnext?per_page=100"], self.gh()["calls"])
        self.assertIn(["api", f"repos/{SLUG}/branches/release%2Fnext"], self.gh()["calls"])

    def test_fake_github_decodes_branch_bytes_without_loading_network_modules(self):
        code = ("import sys\n"
                "sys.modules['urllib'] = None\n"
                "import fake_gh\n"
                "print(fake_gh.unquote('release%2Fcaf%C3%A9%25'))\n")
        done = subprocess.run([sys.executable, "-B", "-c", code], cwd=os.path.dirname(__file__),
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "release/café%")

    def test_partial_status_lists_do_not_prove_absence(self):
        for response in ({}, {"statuses": [{}]}, {"total_count": 2, "statuses": []},
                         {"statuses": [{"context": "Pod gate", "state": "unknown"}]}):
            with patch.object(github, "_json", return_value=(response, None)):
                self.refused("gate_status_unreadable", github.commit_status, SLUG, "a" * 40)

    def test_missing_or_inconsistent_count_cannot_clear_an_owed_status(self):
        head = self.interrupt_delivery(before_status=True)
        commands.record(self.repo, None, withdraw=True)
        for count in (None, 1, False, 0.0, "0"):
            with self.subTest(count=count):
                self.set_gh(status_total_count=count)
                self.refused("gate_status_unreadable", github.commit_status, SLUG, head)
                error = self.refused("authorization_required", gate.deliver, self.repo, None)
                self.assertIn("withdrawal failed", str(error))
                self.assertEqual(self.owed(), [head])
        self.set_gh(status_total_count=0)
        self.refused("authorization_required", gate.deliver, self.repo, None)
        self.assertEqual(self.owed(), [])

    def test_status_absence_reads_past_githubs_thirty_row_default_page(self):
        sha = "a" * 40
        other = {f"check-{i}": {"context": f"check-{i}", "state": "success", "description": "ok"} for i in range(31)}
        self.set_gh(statuses={sha: other})
        self.assertIsNone(github.commit_status(SLUG, sha))
        self.assertIn(["api", f"repos/{SLUG}/commits/{sha}/status?per_page=100"], self.gh()["calls"])

    def test_a_retargeted_merge_withdraws_status_and_reports_where_it_went(self):
        head = self.ready_deep()
        retargeted = {**self.gh()["prs"]["7"], "state": "MERGED", "baseRefName": "stack",
                      "mergeCommit": {"oid": "m" * 40}}
        with patch.object(github, "merge", return_value=(True, "")), \
             patch.object(gate, "_read_merge", return_value=retargeted):
            error = self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertIn("merged into stack", str(error))
        self.assertIn(head[:12], str(error))
        self.assertIn("nothing was merged into main", str(error))
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "failure")
        self.assertEqual(self.owed(), [])
        # If withdrawal fails on a retargeted merge, the debt stays owed.
        self.set_gh(fail=["withdraw"])
        with patch.object(github, "merge", return_value=(True, "")), \
             patch.object(gate, "_read_merge", return_value=retargeted):
            error = self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertIn("withdrawal failed", str(error))
        self.assertEqual(self.owed(), [head])
        # Meanwhile an unreadable PR after merge leaves the intent open and withdraws nothing.
        self.set_gh(fail=[])
        self.assertEqual(gate.deliver(self.repo, None)["state"], "closed")
        # Separate check: unreadable readback after merge raises merge_unknown and leaves success intact.
        self.git(self.repo, "switch", "-q", "-C", "work", "main")
        commands.open_(self.repo, text="unreadable merge", objective="other", criteria=["done"])
        head2 = self.commit({"src/u.py": "u\n"})
        self.review_deep(objective="other")
        commands.record(self.repo, "other", met=["c1"], why="observed", authorize=True, words="merge it")
        self.pull_request(number=9)
        commands.record(self.repo, "other", pr=9)
        with patch.object(github, "merge", return_value=(True, "")), \
             patch.object(github, "pull_request", side_effect=[self.gh()["prs"]["9"], None]):
            self.refused("merge_unknown", gate.deliver, self.repo, "other")
        self.assertEqual(self.gh()["statuses"][head2]["Pod gate"]["state"], "success")

    def test_dropped_objective_with_gone_run_settles_owed_status_by_repeating_drop(self):
        head = self.ready_deep()
        self.set_gh(fail_merge_once=True, fail=["withdraw"])
        self.refused("merge_refused", gate.deliver, self.repo, None)
        self.assertEqual(self.owed(), [head])
        # Simulate the Run being gone in Orca; drop still records drop and points to repeating drop.
        orca_state = self.orca()
        orca_state["runs"] = {}
        orca_state["bound"] = {}
        self.orca_file.write_text(json.dumps(orca_state))
        dropped = commands.drop(self.repo, "issue-5", why="abandoned")
        self.assertEqual(dropped["state"], "dropped")
        self.assertTrue(any("pod drop --objective issue-5 --why" in note for note in dropped.get("notes", [])))
        self.assertEqual(self.owed(), [head])
        # Once withdrawal can succeed, repeating drop clears the debt without merging.
        self.set_gh(fail=[])
        settled = commands.drop(self.repo, "issue-5", why="abandoned")
        self.assertEqual(settled["state"], "dropped")
        self.assertEqual(self.gh()["statuses"][head]["Pod gate"]["state"], "failure")
        self.assertEqual(self.owed(), [])
        self.assertEqual(self.gh().get("merges", 0), 0)
