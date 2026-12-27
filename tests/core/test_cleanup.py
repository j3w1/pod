"""Cleanup when accepting a builder or ending the objective."""

import json
import os
from pathlib import Path
from unittest.mock import patch

from pod import cleanup, cli, commands, gate, orca, proof
from pod.errors import PodError
from pod.state import fold
from tests.core.test_gate import GateCase
from tests.support import ROOT


class CleanupCase(GateCase):
    def start_builder(self, paths: list[str]) -> tuple[Path, dict]:
        started = commands.dispatch(self.repo, None, role="implement", title="write", spec="Do.", paths_=paths,
                                    worktree="new-child")
        place = Path(self.orca()["workers"][started["dispatch"]]["resource"]["worktreeId"].partition("::")[2])
        return place, started

    def worker(self, files: dict, *, paths: list[str], integrate: bool = True) -> tuple[Path, str]:
        """Write a result, optionally accepting it as an older Pod would, for closure tests."""
        place, started = self.start_builder(paths)
        for name, text in files.items():
            (place / name).parent.mkdir(parents=True, exist_ok=True)
            (place / name).write_text(text)
        self.git(place, "add", "-A")
        self.git(place, "commit", "-q", "-m", "worker change")
        commit = self.git(place, "rev-parse", "HEAD")
        self.finish(started["task"], {"outcome": "succeeded", "commit": commit})
        if integrate:
            with patch("pod.cleanup.tidy", return_value={}):
                self.accept_work(place, started["assignment"])
        return place, started["assignment"]

    def accept_work(self, place, assignment, *, copied=False):
        commit = self.git(place, "rev-parse", "HEAD")
        if copied:
            self.git(self.repo, "cherry-pick", "--no-commit", commit)
            self.git(self.repo, "commit", "-q", "-m", "Copy worker change")
        else:
            self.git(self.repo, "merge", "-q", "--no-edit", commit)
        return commands.accept(self.repo, None, assignment, integrated=self.git(self.repo, "rev-parse", "HEAD"))

    def finished(self):
        """Review, meet the criteria, push and authorize: everything but the delivery itself."""
        self.review("pass")
        commands.record(self.repo, None, met=["c1", "c2"], why="seen", authorize=True, words="merge it")
        self.pull_request()

    def failed_worker(self, *, worktree="current", closed=False):
        started = commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.", worktree=worktree)
        if closed:
            self.close_worker_tab(started)
        state = self.orca()
        state["workers"][started["dispatch"]].update(dispatchStatus="failed", workerState="failed", terminalState="reclaimable")
        self.orca_file.write_text(json.dumps(state))
        return started

    def cleanups(self):
        return [entry for entry in self.entries("issue-5") if entry.get("effect") == "cleanup"]


class AcceptanceCleanupTests(CleanupCase):
    def test_accept_keeps_a_branch_claimed_by_another_objective(self):
        place, assignment = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        branch = self.git(place, "branch", "--show-current")
        elsewhere = self.tmp / "branch-claim"
        self.git(self.repo, "worktree", "add", "-qb", "elsewhere", str(elsewhere), "main")
        commands.open_(elsewhere, text="Use the builder branch", objective="branch-claim", branch=branch)
        reply = self.accept_work(place, assignment)
        self.assertIn(f"worktree {place}: objective branch-claim uses its branch", reply["cleanup"]["kept"])
        self.assertTrue(place.exists())
        self.assertEqual(self.git(place, "branch", "--show-current"), branch)
        self.assertEqual(self.orca().get("releases", 0), 0)

    def test_accept_rechecks_the_local_target_after_release(self):
        place, assignment = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        before = self.git(self.repo, "rev-parse", "HEAD")
        result = self.git(place, "rev-parse", "HEAD")
        self.git(self.repo, "cherry-pick", "--no-commit", result)
        self.git(self.repo, "commit", "-qm", "Copy worker change")
        integrated = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "update-ref", "refs/remotes/origin/main", integrated)
        self.git(self.repo, "reset", "--hard", before)
        release = cleanup._release

        def release_then_rewind_target(dispatch):
            problem = release(dispatch)
            self.git(self.repo, "update-ref", "refs/remotes/origin/main", before)
            return problem

        with patch("pod.cleanup._release", side_effect=release_then_rewind_target):
            reply = commands.accept(self.repo, None, assignment, integrated=integrated)
        self.assertIn("its integration is no longer reachable", reply["cleanup"]["kept"][0])
        self.assertTrue(place.exists())
        self.assertEqual(self.orca().get("removal_attempts", 0), 0)

    def test_lost_removal_reply_does_not_authorize_removing_a_recreated_checkout(self):
        place, a1 = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        branch = self.git(place, "branch", "--show-current")
        call = orca.call

        def remove_then_lose_reply(*args, **kwargs):
            response = call(*args, **kwargs)
            if args[:2] == ("worktree", "rm"):
                raise PodError("orca_unknown", "removal reply lost")
            return response

        with patch("pod.orca.call", side_effect=remove_then_lose_reply):
            reply = self.accept_work(place, a1)
        self.assertEqual(reply["decision"], "integrated")
        self.assertFalse(place.exists())
        self.assertIn("removal reply lost", reply["cleanup"]["kept"][0])
        self.git(self.repo, "worktree", "add", "-q", str(place), branch)
        fresh, a2 = self.worker({"two.py": "b\n"}, paths=["two.py"], integrate=False)
        retry = self.accept_work(fresh, a2)
        self.assertIn(f"worktree {place}: the original checkout could not be verified after a previous cleanup", retry["cleanup"]["kept"])
        self.assertEqual(retry["cleanup"]["removed"], [str(fresh)])
        self.assertTrue(place.exists())

    def test_failed_branch_deletion_is_reported_after_checkout_removal(self):
        place, assignment = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        branch = self.git(place, "branch", "--show-current")
        lock = self.repo / ".git" / f"refs/heads/{branch}.lock"
        lock.touch()
        try:
            reply = self.accept_work(place, assignment)
        finally:
            lock.unlink()
        self.assertEqual(reply["decision"], "integrated")
        self.assertEqual(reply["cleanup"]["removed"], [str(place)])
        self.assertIn(f"branch {branch}: Git did not delete it after worktree removal", reply["cleanup"]["kept"])
        self.assertEqual(self.git(self.repo, "branch", "--list", branch), branch)

    def test_cleanup_keeps_the_adopted_objective_branch(self):
        place, assignment = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        branch = self.git(place, "branch", "--show-current")
        commit = self.git(place, "rev-parse", "HEAD")
        commands.record(self.repo, None, branch=branch)
        accepted = commands.accept(self.repo, None, assignment, integrated=commit)
        self.assertIn(f"worktree {place}: it holds the objective branch", accepted["cleanup"]["kept"])
        dropped = commands.drop(self.repo, None, why="stop")
        self.assertIn(f"worktree {place}: it holds the objective branch", dropped["cleanup"]["kept"])
        self.assertTrue(place.exists())
        self.assertEqual(self.git(self.repo, "rev-parse", branch), commit)
        self.assertEqual(self.orca().get("releases", 0), 0)

    def test_reusing_a_removed_path_does_not_give_the_old_dispatch_ownership(self):
        place, a1 = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        self.accept_work(place, a1)
        self.assertFalse(place.exists())
        self.git(self.repo, "worktree", "add", "-qb", "replacement", str(place))
        fresh, a2 = self.worker({"two.py": "b\n"}, paths=["two.py"], integrate=False)
        reply = self.accept_work(fresh, a2)
        self.assertEqual(reply["cleanup"]["removed"], [str(fresh)])
        self.assertTrue(place.exists())
        self.assertEqual(self.git(place, "branch", "--show-current"), "replacement")

    def test_accept_keeps_the_worktree_of_a_finished_investigation(self):
        place, assignment = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        look = commands.dispatch(self.repo, None, role="investigate", title="read", spec="Look.", worktree=f"path:{place}")
        self.finish(look["task"], {"outcome": "succeeded"})
        commands.accept(self.repo, None, look["assignment"])
        orca.call("orchestration", "worker-release", "--dispatch", look["dispatch"])
        reply = self.accept_work(place, assignment)
        self.assertIn(f"worktree {place}: another worker is using it", reply["cleanup"]["kept"])
        follow = commands.dispatch(self.repo, None, follow_up=look["assignment"], spec="Look again.")
        self.assertTrue(place.exists())
        self.assertEqual(self.orca()["workers"][follow["dispatch"]]["resource"]["worktreeId"].partition("::")[2], str(place))

    def test_accept_rechecks_integration_after_the_terminal_release(self):
        place, assignment = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        before = self.git(self.repo, "rev-parse", "HEAD")
        release = cleanup._release

        def release_then_reset(dispatch):
            problem = release(dispatch)
            self.git(self.repo, "reset", "--hard", before)
            return problem

        with patch("pod.cleanup._release", side_effect=release_then_reset):
            reply = self.accept_work(place, assignment, copied=True)
        self.assertIn("its integration is no longer reachable", reply["cleanup"]["kept"][0])
        self.assertTrue(place.exists())
        self.assertEqual(self.orca().get("removal_attempts", 0), 0)
        self.assertTrue(fold(self.entries("issue-5")).result(assignment)["contained"])

    def test_accept_removes_merged_and_copied_builders_while_objective_stays_open(self):
        for copied in (False, True):
            with self.subTest(copied=copied):
                place, assignment = self.worker({f"src/{copied}.py": "a\n"}, paths=["src"], integrate=False)
                commit = self.git(place, "rev-parse", "HEAD")
                branch = self.git(place, "branch", "--show-current")
                reply = self.accept_work(place, assignment, copied=copied)
                state = fold(self.entries("issue-5"))
                self.assertFalse(state.closed)
                self.assertTrue(state.result(assignment)["contained"])
                self.assertEqual(reply["cleanup"], {"removed": [str(place)],
                                                    "released": [state.assignments[assignment]["dispatch"]]})
                self.assertFalse(place.exists())
                self.assertEqual(self.git(self.repo, "branch", "--list", branch), "")
                if copied:
                    self.assertNotEqual(state.result(assignment)["integrated_at"], commit)

    def test_end_and_repeat_recognize_copied_work_on_the_target(self):
        one, a1 = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        two, a2 = self.worker({"two.py": "b\n"}, paths=["two.py"], integrate=False)
        with patch("pod.cleanup.tidy", return_value={}):
            self.accept_work(one, a1, copied=True)
            self.accept_work(two, a2, copied=True)
        self.git(self.repo, "push", "-q", "origin", "HEAD:main")
        self.git(self.repo, "switch", "--detach", "HEAD")
        self.git(self.repo, "branch", "-D", "work")
        self.set_orca(open_terminals={str(two): [{"handle": "term_person"}]})
        first = commands.drop(self.repo, "issue-5", why="already on target")
        self.assertEqual(first["cleanup"]["removed"], [str(one)])
        self.assertIn(f"worktree {two}: a terminal other than its worker's is open in it", first["cleanup"]["kept"])
        self.set_orca(open_terminals={})
        again = commands.drop(self.repo, "issue-5", why="already on target")
        self.assertEqual(again["cleanup"]["removed"], [str(two)])

    def test_accept_keeps_an_uncontained_result_and_an_integration_that_is_no_longer_reachable(self):
        uncontained, a1 = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        before = self.git(self.repo, "rev-parse", "HEAD")
        reply = commands.accept(self.repo, None, a1, integrated=before)
        reason = "it holds commits that were not delivered"
        self.assertIn(f"worktree {uncontained}: {reason}", reply["cleanup"]["kept"])
        copied, a2 = self.worker({"two.py": "b\n"}, paths=["two.py"], integrate=False)
        self.set_orca(release_stays="retained")
        self.accept_work(copied, a2, copied=True)
        self.git(self.repo, "reset", "--hard", before)
        self.set_orca(release_stays=None)
        fresh, a3 = self.worker({"three.py": "c\n"}, paths=["three.py"], integrate=False)
        reply = self.accept_work(fresh, a3)
        self.assertEqual(reply["cleanup"]["removed"], [str(fresh)])
        self.assertIn(f"worktree {copied}: {reason}", reply["cleanup"]["kept"])
        self.assertTrue(uncontained.exists() and copied.exists())

    def test_accept_keeps_dirty_work_and_a_head_past_the_result(self):
        dirty, a1 = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        (dirty / "notes.txt").write_text("untracked\n")
        reply = self.accept_work(dirty, a1)
        self.assertIn(f"worktree {dirty}: it has uncommitted or untracked files", reply["cleanup"]["kept"])
        (dirty / "notes.txt").unlink()
        (dirty / "one.py").write_text("uncommitted\n")
        ahead, a2 = self.worker({"two.py": "b\n"}, paths=["two.py"], integrate=False)
        result = self.git(ahead, "rev-parse", "HEAD")
        self.git(self.repo, "merge", "-q", "--no-edit", result)
        (ahead / "two.py").write_text("more\n")
        self.git(ahead, "commit", "-qam", "More work")
        reply = commands.accept(self.repo, None, a2, integrated=result)
        self.assertIn(f"worktree {dirty}: it has uncommitted or untracked files", reply["cleanup"]["kept"])
        self.assertIn(f"worktree {ahead}: it holds commits that were not delivered", reply["cleanup"]["kept"])
        self.assertTrue(dirty.exists() and ahead.exists())

    def test_accept_keeps_a_shared_worktree(self):
        busy, a1 = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        claimed, a2 = self.worker({"two.py": "b\n"}, paths=["two.py"], integrate=False)
        visited, a3 = self.worker({"three.py": "c\n"}, paths=["three.py"], integrate=False)
        commands.dispatch(self.repo, None, role="investigate", title="read", spec="Read it.", worktree=f"path:{busy}")
        commands.open_(claimed, text="Follow-up in that worktree", objective="follow-up", delivery=False)
        self.set_orca(open_terminals={str(visited): [{"handle": "term_person"}]})
        self.accept_work(busy, a1)
        self.accept_work(claimed, a2)
        reply = self.accept_work(visited, a3)
        self.assertCountEqual(reply["cleanup"]["kept"], [
            f"worktree {busy}: another worker is using it",
            f"worktree {claimed}: objective follow-up works in it",
            f"worktree {visited}: a terminal other than its worker's is open in it",
        ])
        self.assertTrue(busy.exists() and claimed.exists() and visited.exists())

    def test_accept_skips_running_and_discarded_builders_and_keeps_investigate_available(self):
        look = commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        self.finish(look["task"], {"outcome": "succeeded"})
        commands.accept(self.repo, None, look["assignment"])
        running, _ = self.start_builder(["running.py"])
        discarded, discarded_id = self.worker({"discarded.py": "a\n"}, paths=["discarded.py"], integrate=False)
        commands.accept(self.repo, None, discarded_id, discarded=True)
        place, assignment = self.worker({"used.py": "b\n"}, paths=["used.py"], integrate=False)
        reply = self.accept_work(place, assignment)
        self.assertEqual(reply["cleanup"]["removed"], [str(place)])
        self.assertNotIn("kept", reply["cleanup"])
        self.assertTrue(running.exists() and discarded.exists())
        self.assertEqual(self.orca()["workers"][look["dispatch"]]["terminalState"], "reclaimable")
        follow = commands.dispatch(self.repo, None, follow_up=look["assignment"], spec="Look again.")
        self.assertEqual(follow["follows"], look["assignment"])

    def test_an_accept_retries_after_unreadable_orca_failed_release_and_failed_removal(self):
        one, a1 = self.worker({"one.py": "a\n"}, paths=["one.py"], integrate=False)
        two, a2 = self.worker({"two.py": "b\n"}, paths=["two.py"], integrate=False)
        three, a3 = self.worker({"three.py": "c\n"}, paths=["three.py"], integrate=False)
        four, a4 = self.worker({"four.py": "d\n"}, paths=["four.py"], integrate=False)
        for place, assignment, changes, reason in (
            (one, a1, {"fail": "worker-list"}, "Orca could not be read"),
            (two, a2, {"fail": None, "release_stays": "retained"}, "terminal was not released"),
            (three, a3, {"release_stays": None, "removal_fails": True}, "Orca did not remove it"),
        ):
            self.set_orca(**changes)
            reply = self.accept_work(place, assignment)
            self.assertIn(reason, "\n".join(reply["cleanup"]["kept"]))
            self.assertEqual(reply["decision"], "integrated")
            self.assertTrue(fold(self.entries("issue-5")).result(assignment)["contained"])
            self.assertTrue(place.exists())
        self.set_orca(removal_fails=False)
        self.assertCountEqual(self.accept_work(four, a4)["cleanup"]["removed"], map(str, (one, two, three, four)))


class CleanupTests(CleanupCase):
    def test_a_completed_objective_releases_its_workers_and_removes_their_worktrees_with_no_further_command(self):
        one, _ = self.worker({"src/a.py": "a\n"}, paths=["src"])
        two, _ = self.worker({"docs/b.md": "b\n"}, paths=["docs"])
        self.finished()
        calls_before = len(self.gh()["calls"])
        output = gate.deliver(self.repo, None)
        self.assertEqual(output["state"], "closed")
        self.assertEqual(sorted(output["cleanup"]["removed"]), sorted([str(one), str(two)]))
        self.assertEqual(len(output["cleanup"]["released"]), 3)               # two implementers and the reviewer
        self.assertNotIn("kept", output["cleanup"])
        self.assertFalse(one.exists() or two.exists())
        self.assertEqual(self.git(self.repo, "branch", "--list", "worker/*"), "")
        self.assertTrue(self.repo.exists() and self.git(self.repo, "status", "--porcelain") == "")   # its own worktree stays
        self.assertTrue(all(row["terminalState"] == "released" for row in self.orca()["workers"].values()))
        intent, outcome = self.cleanups()
        self.assertEqual((sorted(intent["remove"]), sorted(outcome["removed"])), (sorted([str(one), str(two)]),) * 2)
        self.assertLess(intent["n"], outcome["n"])
        self.assertNotIn("pr checks", [" ".join(call[:2]) for call in self.gh()["calls"][calls_before:]][-3:])

    def test_deliver_releases_a_worker_with_terminal_closed_proof(self):
        started = self.failed_worker(closed=True)
        result = commands.accept(self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(result["runtime_ended"]["proof"], "terminal_closed")
        self.ready()
        cleanup = gate.deliver(self.repo, None)["cleanup"]
        self.assertIn(started["dispatch"], cleanup["released"])
        self.assertEqual(self.orca()["workers"][started["dispatch"]]["terminalState"], "released")

    def test_deliver_releases_a_worker_with_worker_stopped_proof(self):
        started = commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.")
        self.idle_worker(started, activity="done")
        result = commands.accept(self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(result["runtime_ended"]["proof"], "worker_stopped")
        state = self.orca()
        state["workers"][started["dispatch"]]["terminalState"] = "reclaimable"
        self.orca_file.write_text(json.dumps(state))
        self.ready()
        cleanup = gate.deliver(self.repo, None)["cleanup"]
        self.assertIn(started["dispatch"], cleanup["released"])
        self.assertEqual(self.orca()["workers"][started["dispatch"]]["terminalState"], "released")

    def test_deliver_releases_a_worker_with_runtime_change_proof_and_removes_its_worktree(self):
        started = self.failed_worker(worktree="new-child")
        worker = self.orca()["workers"][started["dispatch"]]
        place = Path(worker["resource"]["worktreeId"].partition("::")[2])
        self.set_orca(runtime_id="rt-2", stale_terminals=[worker["agentTerminalHandle"]])
        result = commands.accept(self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(result["runtime_ended"]["live_runtime"], "rt-2")
        self.ready()
        cleanup = gate.deliver(self.repo, None)["cleanup"]
        self.assertIn(started["dispatch"], cleanup["released"])
        self.assertEqual(cleanup["removed"], [str(place)])
        self.assertFalse(place.exists())

    def test_deliver_keeps_a_live_worker_despite_exit_proof(self):
        started = self.failed_worker(worktree="new-child", closed=True)
        result = commands.accept(self.repo, None, started["assignment"], discarded=True)
        self.assertEqual(result["runtime_ended"]["proof"], "terminal_closed")
        self.ready()
        state = self.orca()
        worker = state["workers"][started["dispatch"]]
        place = Path(worker["resource"]["worktreeId"].partition("::")[2])
        worker.update(dispatchStatus="dispatched", workerState="running")
        self.orca_file.write_text(json.dumps(state))

        cleanup = gate.deliver(self.repo, None)["cleanup"]
        self.assertIn("a1 (look): still running", cleanup.get("kept", []))
        self.assertEqual(self.orca()["workers"][started["dispatch"]]["terminalState"], "reclaimable")
        self.assertEqual(self.orca().get("removal_attempts", 0), 0)
        self.assertTrue(place.exists())

    def test_deliver_keeps_a_failed_worker_without_exit_proof(self):
        started = self.failed_worker()
        self.ready()
        cleanup = gate.deliver(self.repo, None)["cleanup"]
        self.assertIn("a1 (look): Orca does not show that it finished (failed, failed)", cleanup["kept"])
        self.assertEqual(self.orca()["workers"][started["dispatch"]]["terminalState"], "reclaimable")

    def test_repeating_it_is_safe_and_does_nothing_twice(self):
        self.worker({"src/a.py": "a\n"}, paths=["src"])
        self.finished()
        gate.deliver(self.repo, None)
        counts = (self.orca()["releases"], self.orca()["removal_attempts"], len(self.cleanups()))
        again = gate.deliver(self.repo, None)
        self.assertNotIn("cleanup", again)
        self.assertEqual((self.orca()["releases"], self.orca()["removal_attempts"], len(self.cleanups())), counts)

    def test_running_kept_open_changed_and_unmerged_work_is_left_exactly_as_it_is(self):
        dirty, _ = self.worker({"src/a.py": "a\n"}, paths=["src"])
        (dirty / "notes.txt").write_text("not committed\n")
        ahead, _ = self.worker({"docs/b.md": "b\n"}, paths=["docs"])
        (ahead / "docs/later.md").write_text("after the hand-in\n")
        self.git(ahead, "add", "-A")
        self.git(ahead, "commit", "-q", "-m", "more, never integrated")
        visited, _ = self.worker({"lib/c.py": "c\n"}, paths=["lib"])
        running = commands.dispatch(self.repo, None, role="investigate", title="still looking", spec="Look.")
        self.review("pass")
        state = self.orca()
        reviewer = max(state["workers"], key=lambda key: int(key.split("_")[1]))       # it worked in the objective's own worktree
        state["workers"][reviewer].update(terminalState="retained")
        state["workers"][reviewer]["resource"]["retainedReason"] = "user_requested"
        state["open_terminals"] = {str(visited): [{"handle": "term_person"}]}
        self.orca_file.write_text(json.dumps(state))
        commands.record(self.repo, None, met=["c1", "c2"], why="seen", authorize=True, words="merge it")
        self.pull_request()
        output = gate.deliver(self.repo, None)
        self.assertEqual(output["state"], "closed")
        kept = "\n".join(output["cleanup"]["kept"])
        for reason in ("still running", "(review): its terminal is retained (user_requested)",
                       f"worktree {dirty}: it has uncommitted or untracked files",
                       f"worktree {ahead}: it holds commits that were not delivered",
                       f"worktree {visited}: a terminal other than its worker's is open in it"):
            self.assertIn(reason, kept)
        self.assertTrue(dirty.exists() and ahead.exists() and visited.exists())
        self.assertEqual((dirty / "notes.txt").read_text(), "not committed\n")
        self.assertEqual(len(self.git(self.repo, "branch", "--list", "worker/*").splitlines()), 3)
        workers = self.orca()["workers"]
        self.assertEqual([workers[key]["terminalState"] for key in ("ctx_1", "ctx_2", "ctx_3", reviewer, running["dispatch"])],
                         ["retained", "retained", "retained", "retained", "active"])     # nothing kept was released
        self.assertNotIn("removed", output["cleanup"])

    def test_a_worktree_another_worker_is_still_using_stays(self):
        place, _ = self.worker({"src/a.py": "a\n"}, paths=["src"])
        commands.dispatch(self.repo, None, role="investigate", title="reading there", spec="Look.", worktree=f"path:{place}")
        self.finished()
        output = gate.deliver(self.repo, None)
        self.assertIn(f"worktree {place}: another worker is using it", output["cleanup"]["kept"])
        self.assertTrue(place.exists())

    def test_a_worker_orca_does_not_show_as_finished_keeps_its_terminal_and_worktree(self):
        place, _ = self.worker({"src/a.py": "a\n"}, paths=["src"])
        state = self.orca()
        state["workers"]["ctx_1"].update(dispatchStatus="failed", workerState="abandoned", terminalState="active")
        self.orca_file.write_text(json.dumps(state))
        self.finished()
        output = gate.deliver(self.repo, None)
        self.assertIn("a1 (write): Orca does not show that it finished (failed, abandoned)", output["cleanup"]["kept"])
        self.assertTrue(place.exists())
        self.assertEqual(self.orca()["workers"]["ctx_1"]["terminalState"], "active")

    def test_a_worktree_is_removed_only_after_orca_confirms_its_terminal_was_released(self):
        place, _ = self.worker({"src/a.py": "a\n"}, paths=["src"])
        self.finished()
        self.set_orca(release_stays="retained")
        output = gate.deliver(self.repo, None)
        kept = "\n".join(output["cleanup"]["kept"])
        self.assertIn(f"worktree {place}: its worker's terminal was not released: Orca reports it retained", kept)
        self.assertIn("Orca reports it retained after the release was asked", kept)
        self.assertEqual((place.exists(), "released" in output["cleanup"], self.orca().get("removal_attempts", 0)), (True, False, 0))
        self.assertIn("pod deliver", output["next"])
        self.set_orca(release_stays=None)
        self.assertEqual(gate.deliver(self.repo, None)["cleanup"]["removed"], [str(place)])

    def test_terminals_that_cannot_be_read_or_a_terminal_orca_does_not_own_keep_the_worktree(self):
        place, _ = self.worker({"src/a.py": "a\n"}, paths=["src"])
        self.finished()
        real = self.bin / "orca.real"
        real.write_text((self.bin / "orca").read_text())
        real.chmod(0o755)
        self.script("orca", f'#!/bin/sh\nif [ "$1 $2" = "terminal list" ]; then echo \'{{"ok": true, "result": {{}}}}\'; exit 0; fi\n'
                            f'exec {real} "$@"\n')
        output = gate.deliver(self.repo, None)
        self.assertIn(f"worktree {place}: the terminals open in it could not be read", output["cleanup"]["kept"])
        self.script("orca", real.read_text())
        state = self.orca()
        state["workers"]["ctx_1"]["resource"]["ownershipState"] = "user_owned"
        self.orca_file.write_text(json.dumps(state))
        again = gate.deliver(self.repo, None)
        self.assertIn(f"worktree {place}: its worker's terminal is not Orca's to release", again["cleanup"]["kept"])
        self.assertTrue(place.exists())
        self.assertEqual(self.orca()["workers"]["ctx_1"]["terminalState"], "retained")

    def test_a_worktree_another_objective_now_works_in_stays(self):
        place, _ = self.worker({"src/a.py": "a\n"}, paths=["src"])
        commands.open_(place, text="Follow-up in that worktree", objective="follow-up", delivery=False)
        self.finished()
        output = gate.deliver(self.repo, "issue-5")
        self.assertIn(f"worktree {place}: objective follow-up works in it", output["cleanup"]["kept"])
        self.assertTrue(place.exists())

    def test_cleanup_after_an_objective_that_record_closed_can_be_tried_again(self):
        commands.open_(self.repo, text="Find out why", objective="why", delivery=False)
        started = commands.dispatch(self.repo, "why", role="investigate", title="look", spec="Look.", worktree="new-child")
        place = Path(self.orca()["workers"][started["dispatch"]]["resource"]["worktreeId"].partition("::")[2])
        self.finish(started["task"], {"outcome": "succeeded"})
        commands.accept(self.repo, "why", "a1")
        self.set_orca(removal_fails=True)
        first = commands.record(self.repo, "why", met=["c1"], why="found")
        self.assertIn("pod deliver", first["next"])
        self.assertTrue(place.exists())
        self.set_orca(removal_fails=False)
        again = gate.deliver(self.repo, "why")
        self.assertEqual((again["state"], again["cleanup"]["removed"]), ("closed", [str(place)]))
        self.assertNotIn("cleanup", commands.record(self.repo, "why", note="done"))

    def test_a_failed_removal_says_what_remains_and_never_reopens_the_delivery(self):
        place, _ = self.worker({"src/a.py": "a\n"}, paths=["src"])
        self.finished()
        self.set_orca(removal_fails=True)
        output = gate.deliver(self.repo, None)
        self.assertEqual((output["state"], self.gh()["merges"]), ("closed", 1))
        self.assertIn(f"worktree {place}: Orca did not remove it (worktree_remove_failed", output["cleanup"]["kept"][0])
        self.assertIn("run `pod deliver` again to finish cleaning up; the delivery itself is unaffected", output["next"])
        self.assertTrue(place.exists())
        self.assertEqual(commands.listing()["objectives"], [])               # still closed
        self.set_orca(removal_fails=False)
        again = gate.deliver(self.repo, None)
        self.assertEqual((again["cleanup"]["removed"], again["state"], self.gh()["merges"]), ([str(place)], "closed", 1))
        self.assertFalse(place.exists())

    def test_orca_being_unreadable_keeps_everything_and_the_delivery_stands(self):
        place, _ = self.worker({"src/a.py": "a\n"}, paths=["src"])
        self.finished()
        real = self.bin / "orca.real"
        real.write_text((self.bin / "orca").read_text())
        real.chmod(0o755)
        marker = self.tmp / "merged"
        self.script("gh", (self.bin / "gh").read_text().replace('exec ', f'if [ "$1 $2" = "pr merge" ]; then touch {marker}; fi\nexec '))
        self.script("orca", f'#!/bin/sh\nif [ -e {marker} ]; then echo "not json"; exit 1; fi\nexec {real} "$@"\n')
        output = gate.deliver(self.repo, None)
        self.assertEqual(output["state"], "closed")
        self.assertIn("Orca could not be read", output["cleanup"]["kept"][0])
        self.assertTrue(place.exists())

    def test_a_dropped_objective_releases_settled_workers_and_keeps_unfinished_work(self):
        unmerged, _ = self.worker({"src/a.py": "a\n"}, paths=["src"], integrate=False)
        idle = commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.", worktree="new-child")
        empty = Path(self.orca()["workers"][idle["dispatch"]]["resource"]["worktreeId"].partition("::")[2])
        self.finish(idle["task"], {"outcome": "succeeded"})
        output = commands.drop(self.repo, None, why="no longer wanted")
        self.assertEqual(output["cleanup"]["removed"], [str(empty)])          # it never held anything of its own
        self.assertIn(f"worktree {unmerged}: it holds commits that were not delivered", output["cleanup"]["kept"])
        self.assertTrue(unmerged.exists())
        states = [row["terminalState"] for row in self.orca()["workers"].values()]
        self.assertEqual((self.orca()["releases"], states), (1, ["retained", "released"]))   # the unfinished work keeps its terminal

    def test_an_objective_without_a_delivery_is_tidied_when_its_last_criterion_is_met(self):
        commands.open_(self.repo, text="Find out why", objective="why", delivery=False)
        started = commands.dispatch(self.repo, "why", role="investigate", title="look", spec="Look.")
        self.finish(started["task"], {"outcome": "succeeded"})
        commands.accept(self.repo, "why", "a1")
        output = commands.record(self.repo, "why", met=["c1"], why="found")
        self.assertEqual(output["cleanup"]["released"], [started["dispatch"]])

    def test_it_never_touches_another_objectives_workers(self):
        elsewhere = self.tmp / "elsewhere"
        self.git(self.repo, "worktree", "add", "-q", "-b", "other", str(elsewhere), "main")
        commands.open_(elsewhere, text="Another", objective="another", delivery=False)
        other = commands.dispatch(elsewhere, "another", role="investigate", title="other", spec="Look.")
        self.finish(other["task"], {"outcome": "succeeded"})
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"                       # each objective has its own Run
        self.worker({"src/a.py": "a\n"}, paths=["src"])
        self.finished()
        gate.deliver(self.repo, "issue-5")
        self.assertEqual(self.orca()["workers"][other["dispatch"]]["terminalState"], "reclaimable")


class CleanupSmallnessTests(CleanupCase):
    def test_an_unrelated_release_on_the_target_reopens_no_review_of_cleanup_code(self):
        self.implement({"skills/pod/cleanup.py": "def tidy(): ...\n", "tests/test_cleanup.py": "pass\n"})
        self.review("pass")
        head = lambda: self.git(self.repo, "rev-parse", "HEAD")
        base = lambda: self.git(self.repo, "merge-base", "HEAD", "origin/main")
        for release in ("0.22.1", "0.22.2"):                                 # two unrelated releases move the target
            self.git(self.repo, "switch", "-q", "main")
            self.commit({"VERSION": release + "\n", "CHANGES.md": release + "\n"}, "release " + release)
            self.git(self.repo, "push", "-q", "origin", "main")
            self.git(self.repo, "switch", "-q", "work")
            self.git(self.repo, "merge", "-q", "--no-edit", "main")
            self.assertEqual(proof.coverage(self.repo, fold(self.entries("issue-5")), head(), base())["uncovered"], [])
        self.assertEqual(len(fold(self.entries("issue-5")).of("review")), 1)

    def test_using_cleanup_needs_no_review_authorization_or_command_of_its_own(self):
        self.worker({"src/a.py": "a\n"}, paths=["src"])
        self.finished()
        before = {kind: len(fold(self.entries("issue-5")).of(kind)) for kind in ("review", "authorization", "waiver")}
        self.assertIn("cleanup", gate.deliver(self.repo, None))
        state = fold(self.entries("issue-5"))
        self.assertEqual({kind: len(state.of(kind)) for kind in before}, before)
        self.assertNotIn("cleanup", cli.parser()._subparsers._group_actions[0].choices)

    def test_it_is_one_small_module_over_orca_and_git_with_no_host_dependency_and_no_state_of_its_own(self):
        text = (ROOT / "skills/pod/cleanup.py").read_text()
        self.assertLess(len(text.splitlines()), 140)
        self.assertNotRegex(text, r"ce-devbox|ce_|subprocess|open\(|json|class |--force\b(?!:)")
        self.assertEqual(sorted(path.name for path in (ROOT / "skills/pod").glob("*cleanup*")), ["cleanup.py"])
        self.worker({"src/a.py": "a\n"}, paths=["src"])
        self.finished()
        gate.deliver(self.repo, None)
        self.assertEqual({entry["kind"] for entry in self.entries("issue-5")},
                         {"objective", "criterion", "assignment", "fact", "effect"})
        from pod import log
        self.assertEqual([path.name for path in log.path("acme--widgets", "issue-5").parent.iterdir()], ["issue-5.jsonl"])
