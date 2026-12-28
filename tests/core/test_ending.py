"""What ends with an objective: the lock on its folder, its issue and its GitHub branch."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch

from pod import cli, ending, github, gitio, log, orca
from pod.errors import PodError
from tests.core.support import CoreCase, ROUTES, SLUG

ON = ROUTES + "merge_authorization: coordinator\nclose_out: true\n"
OFF = ROUTES + "merge_authorization: coordinator\n"
BODY = "## Proof of Done\n- [ ] it works\n"
LOCK = "Pod job open"


class EndingCase(CoreCase):
    """An objective from issue 5 in a linked worktree on branch `work`; the main checkout is on `main`."""

    def setUp(self):
        super().setUp()
        self.main, self.repo = self.repo, self.tmp / "job"
        self.git(self.main, "switch", "-q", "main")
        self.git(self.main, "worktree", "add", "-q", str(self.repo), "work")
        self.sits_in(self.repo)
        self.write_routes(ON)
        self.issue(5, "Make the widget", BODY)

    def pod(self, *argv, cwd: Path | None = None, code: int = 0) -> dict:
        out, here = io.StringIO(), os.getcwd()
        os.chdir(cwd or self.repo)
        try:
            with contextlib.redirect_stdout(out):
                got = cli.main([*argv, "--json"])
        finally:
            os.chdir(here)
        reply = json.loads(out.getvalue())
        self.assertEqual(got, code, reply)
        return reply["refused"] if code == 2 else reply

    def sits_in(self, folder: Path, handle: str = "term_one") -> None:
        known = self.orca().get("terminal_show_replies", {}) if self.orca_file.exists() else {}
        self.set_orca(terminal_show_replies={**known, handle: {"terminal": {"handle": handle, "worktreePath": str(folder)}}})

    def worktree(self, name: str) -> Path:
        self.git(self.main, "worktree", "add", "-q", "-b", name, str(self.tmp / name), "main")
        return self.tmp / name

    def locked(self, folder: Path | None = None) -> str | None:
        return {row["worktree"]: row.get("locked") for row in gitio.worktrees(self.main)}.get(str(folder or self.repo))

    def on_github(self, name: str = "work") -> str:
        return self.git(self.main, "ls-remote", "origin", f"refs/heads/{name}").partition("\t")[0]

    def fact(self, objective: str, **fields) -> None:
        with log.writer(log.path("acme--widgets", objective)) as writer:
            writer.append({"kind": "fact", **fields})

    def reviewed(self, commit: str, objective: str = "issue-5") -> None:
        self.fact(objective, fact="review", commit=commit, tree=self.git(self.main, "rev-parse", f"{commit}^{{tree}}"), paths=["src"],
                  context=[], verdict="pass", reviewer="carried", wrote=False, findings=[])

    def recorded(self, name: str = "src/a.py", *, met: bool = True, objective: str = "issue-5") -> str:
        """A reviewed and authorized commit of the objective, pushed to its own branch."""
        commit = self.commit({name: "a\n"})
        self.reviewed(commit, objective)
        self.pod("record", "-o", objective, "--authorize", *(["--met", "c1", "--why", "seen"] if met else []))
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/work")
        return commit

    def land(self) -> None:
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/main")

    def squash(self) -> None:
        """The work lands as another commit, and the target goes on in another file."""
        self.git(self.main, "merge", "-q", "--squash", "work")
        self.git(self.main, "commit", "-q", "-m", "squashed")
        (self.main / "other.txt").write_text("other\n")
        self.git(self.main, "add", "-A")
        self.git(self.main, "commit", "-q", "-m", "other work")
        self.git(self.main, "push", "-q", "origin", "main")

    def drop(self, objective: str = "issue-5", **options) -> dict:
        return self.pod("drop", "-o", objective, "--why", "it landed elsewhere", **options)

    def change_issue(self, **fields) -> None:
        issues = self.gh()["issues"]
        issues["5"].update(fields)
        self.set_gh(issues=issues)

    def issue_state(self) -> str:
        return self.gh()["issues"]["5"].get("state", "OPEN")

    def lead(self) -> tuple[Path, str]:
        """The repository's lead in its own worktree, and a host that verifies it."""
        folder = self.worktree("lead")
        self.sits_in(folder, "term_lead")
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_lead"):
            run = orca.run_create("Lead")
        self.script("verify-lead", f"""#!{sys.executable}
import json, sys
print(json.dumps({{**json.load(sys.stdin), "verified": True, "lead_run": {run!r}}}))
""")
        self.write_routes(ON + f"authorization_verifier:\n- {self.bin / 'verify-lead'}\n")
        return folder, run

    def unowned(self, run: str) -> None:
        runs = self.orca()["runs"]
        runs[run]["coordinator_handle"] = None
        self.set_orca(runs=runs)


class LockTests(EndingCase):
    def test_open_locks_the_folder_and_the_end_unlocks_it(self):
        self.assertEqual(self.pod("open", "--issue", "5")["lock"], [f"{self.repo} locked"])
        self.assertEqual(self.locked(), LOCK)
        self.assertNotIn("lock", self.pod("record", "--note", "going on"))          # nothing new, nothing said
        self.assertEqual(self.drop()["ended"]["lock"], [f"{self.repo} unlocked"])
        self.assertIsNone(self.locked())

    def test_an_objective_opened_before_the_preference_is_locked_the_next_time_pod_handles_it(self):
        for command in (("resume",), ("record", "--note", "going on")):
            with self.subTest(command=command[0]):
                self.write_routes(OFF)
                self.pod("open", "--issue", "5", "--objective", command[0])
                self.assertIsNone(self.locked())
                self.write_routes(ON)
                self.pod(*command, "-o", command[0])
                self.assertEqual(self.locked(), LOCK)
                self.drop(command[0])
                self.assertIsNone(self.locked())

    def test_a_lock_with_pods_own_text_is_adopted(self):
        self.git(self.main, "worktree", "lock", "--reason", LOCK, str(self.repo))
        self.assertNotIn("lock", self.pod("open", "--issue", "5"))
        self.drop()
        self.assertIsNone(self.locked())

    def test_a_foreign_lock_is_never_touched_with_or_without_a_reason(self):
        for reason, said in ((["--reason", "mine"], "mine"), ([], "no reason given")):
            with self.subTest(said=said):
                self.git(self.main, "worktree", "lock", *reason, str(self.repo))
                name = f"job-{len(reason)}"
                warning = [f"{self.repo} has another lock ({said}), left as it is"]
                self.assertEqual(self.pod("open", "--issue", "5", "--objective", name)["lock"], warning)
                self.assertEqual(self.drop(name)["ended"]["lock"], warning)
                self.assertEqual(self.locked(), reason[-1] if reason else "")
                self.git(self.main, "worktree", "unlock", str(self.repo))

    def test_two_objectives_in_one_folder_share_the_lock_until_the_last_one_ends(self):
        self.pod("open", "--issue", "5")
        self.pod("open", "--text", "Something else", "--objective", "two")
        self.assertIn("acme--widgets/two", self.drop()["ended"]["lock"][0])
        self.assertEqual(self.locked(), LOCK)
        self.drop("two")
        self.assertIsNone(self.locked())

    def test_an_objective_that_opens_while_another_ends_keeps_the_lock(self):
        self.pod("open", "--issue", "5")
        real, seen = ending._using, []

        def using(target, uses):
            seen.append(target)
            return real(target, uses) if len(seen) == 1 else ["acme--widgets/two"]      # it appears after the first look

        with patch.object(ending, "_using", side_effect=using):
            self.drop()
        self.assertEqual(self.locked(), LOCK)

    def test_the_folder_the_coordinators_terminal_sits_in_is_locked_too(self):
        seat = self.worktree("seat")
        self.sits_in(seat)
        self.pod("open", "--issue", "5")
        self.assertEqual((self.locked(), self.locked(seat)), (LOCK, LOCK))
        self.pod("open", "--text", "Work in the other folder", "--objective", "two", cwd=seat)
        self.drop()
        self.assertEqual((self.locked(), self.locked(seat)), (None, LOCK))            # another open objective is there
        self.drop("two", cwd=seat)
        self.assertIsNone(self.locked(seat))

    def test_a_missing_folder_is_named_and_skipped(self):
        seat = self.worktree("seat")
        self.sits_in(seat)
        self.pod("open", "--issue", "5")
        shutil.rmtree(seat)
        self.assertEqual(self.pod("record", "--note", "going on")["lock"], [f"{seat} is missing and was skipped"])
        self.drop()
        self.assertEqual((self.locked(), self.locked(seat)), (None, None))

    def test_the_main_checkout_needs_no_lock(self):
        self.sits_in(self.main)
        self.assertNotIn("lock", self.pod("open", "--issue", "5", cwd=self.main))

    def test_a_lock_that_fails_never_fails_the_command(self):
        with patch.object(gitio, "worktrees", side_effect=PodError("git_failed", "no list")):
            reply = self.pod("open", "--issue", "5")
        self.assertEqual((reply["state"], reply["lock"]), ("open", ["not locked: no list"]))
        self.set_orca(terminal_show_unavailable=True)
        self.assertIn("could not be read (orca_unknown)", self.pod("resume")["lock"][0])
        self.assertEqual(self.locked(), LOCK)

    def test_the_hook_costs_one_worktree_list_and_nothing_with_the_preference_off(self):
        self.pod("open", "--issue", "5")
        for text, lists in ((ON, 1), (OFF, 0)):
            self.write_routes(text)
            with patch.object(gitio, "worktrees", wraps=gitio.worktrees) as listed:
                self.pod("record", "--note", "going on")
            self.assertEqual(listed.call_count, lists)

    def test_a_log_that_cannot_be_read_counts_as_an_open_objective(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        log.path("acme--widgets", "broken").write_text("not json\n")
        ended = self.drop()["ended"]
        for said in (ended["issue"], ended["branch"], ended["lock"][0]):
            self.assertIn("acme--widgets/broken", said)
        self.assertEqual((self.issue_state(), self.locked(), bool(self.on_github())), ("OPEN", LOCK, True))

    def test_a_preference_turned_off_meanwhile_still_gives_back_the_lock_and_does_nothing_else(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        self.write_routes(OFF)
        self.assertEqual(self.drop()["ended"], {"lock": [f"{self.repo} unlocked"]})
        self.assertEqual((self.issue_state(), bool(self.on_github())), ("OPEN", True))

    def test_a_folder_workspace_has_no_git_and_its_issue_stays_open(self):
        folder = self.tmp / "notes"
        folder.mkdir()
        self.set_orca(folders=[{"id": "folder:f-1", "repoId": "p-1", "path": str(folder), "address": "folder:f-1", "instanceId": "i-1"}],
                      repos={"p-1": "folder"}, terminals={"term_f": "folder:f-1"})
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_f"):
            self.assertNotIn("lock", self.pod("open", "--issue", f"{SLUG}#5", "--no-delivery", cwd=folder))
            ended = self.pod("record", "--met", "c1", "--why", "seen", cwd=folder)["ended"]
        self.assertEqual(ended, {"issue": "not touched: nothing shows its work on the target", "lock": []})

    def test_a_folder_of_another_repository_is_neither_locked_nor_held_by_this_objective(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        far, origin = self.tmp / "far", self.tmp / "far.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.bare), str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(far)], check=True, capture_output=True)
        self.git(far, "switch", "-q", "-c", "far-work", "origin/main")
        self.pod("open", "--text", "Work elsewhere", "--objective", "far", cwd=far)       # its terminal sits in self.repo
        opened, = [path for path in log.every() if path.stem == "far"]
        self.assertNotIn(str(self.repo), [name for row in log.read(opened) for name in row.get("folders", [])])
        ended = self.drop()["ended"]
        self.assertEqual((ended["branch"], ended["lock"]), ("work deleted on GitHub", [f"{self.repo} unlocked"]))


class LandedTests(EndingCase):
    def setUp(self):
        super().setUp()
        self.pod("open", "--issue", "5")

    def assert_finished(self, ended: dict) -> None:
        self.assertEqual((ended["issue"], ended["branch"]), ("closed", "work deleted on GitHub"))
        self.assertEqual((self.issue_state(), self.on_github(), self.locked()), ("CLOSED", "", None))
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")
        self.assertTrue(self.repo.is_dir() and self.git(self.main, "rev-parse", "refs/heads/work"))      # Orca removes these

    def assert_untouched(self) -> None:
        self.assertEqual((self.issue_state(), bool(self.on_github()), self.gh().get("comments", [])), ("OPEN", True, []))

    def test_landed_by_containment_and_a_second_run_changes_nothing(self):
        self.recorded()
        self.land()
        (self.repo / ".git-ignored").write_text("x")
        exclude = Path(self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text(".git-ignored\n")
        ended = self.drop()["ended"]
        self.assert_finished(ended)
        self.assertEqual(ended["ignored"], f"Git ignores in {self.repo}: .git-ignored. Delete only what you made yourself.")
        before, entries = self.gh(), self.entries("issue-5")
        self.assertEqual((before["edits"], len(before["comments"]), before["closes"]), (1, 1, 1))
        again = self.drop()["ended"]
        self.assertEqual((again["issue"], again["branch"], again["lock"]), ("already closed", "work is not on GitHub", []))
        after = self.gh()
        self.assertEqual({key: after[key] for key in ("issues", "edits", "comments", "closes")},
                         {key: before[key] for key in ("issues", "edits", "comments", "closes")})
        self.assertEqual(self.entries("issue-5"), entries)

    def test_landed_by_an_equal_tree(self):
        commit = self.recorded()
        self.squash()
        self.assertFalse(gitio.is_ancestor(self.main, commit, "main"))
        self.assert_finished(self.drop()["ended"])

    def test_not_landed_unlocks_and_deletes_nothing(self):
        self.recorded()
        ended = self.drop()["ended"]
        self.assert_untouched()
        self.assertEqual(ended["not_landed"], f"Nothing was deleted: branch work in {self.repo}.")
        self.assertIsNone(self.locked())

    def test_the_base_is_no_work_and_a_branch_that_went_on_has_not_landed(self):
        self.pod("record", "--authorize")                       # the target's own commit
        self.assertIn("not_landed", self.drop()["ended"])
        self.pod("open", "--text", "Go on", "--objective", "two")
        self.recorded(objective="two")
        self.land()
        self.commit({"src/more.py": "more\n"})
        self.assertIn("not_landed", self.drop("two")["ended"])
        self.assertTrue(self.on_github())

    def test_a_commit_that_was_the_targets_own_is_no_work_of_the_objective(self):
        other = self.worktree("other")
        (other / "other.txt").write_text("other\n")
        self.git(other, "add", "-A")
        self.git(other, "commit", "-q", "-m", "somebody else's")
        self.git(other, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.git(self.repo, "reset", "-q", "--hard", "other")                       # the branch only caught up
        moved = self.git(self.repo, "rev-parse", "HEAD")
        self.pod("record", "--authorize")
        self.fact("issue-5", fact="result", assignment="a1", role="investigate", outcome="succeeded", commit=moved, decision="read", summary="")
        self.fact("issue-5", fact="result", assignment="a2", role="implement", outcome="succeeded", commit=moved, decision="discarded",
                  summary="", paths=["src/a.py"])
        self.assertEqual(self.pod("status", "--all", "--landed")["objectives"], [])
        self.assertIn("not_landed", self.drop()["ended"])
        self.assertFalse(any(row.get("effect") == "merge" for row in self.entries("issue-5")))

    def test_a_newer_recorded_commit_on_another_branch_must_have_landed_too(self):
        self.recorded()
        self.land()
        self.git(self.repo, "switch", "-q", "-c", "fix")
        self.reviewed(self.commit({"src/fix.py": "fix\n"}))
        self.assertIn("not_landed", self.drop()["ended"])
        self.assertTrue(self.on_github())

    def test_an_unreadable_target_keeps_everything_and_the_next_run_finishes(self):
        self.recorded()
        self.land()
        self.bare.rename(self.tmp / "away.git")
        reply = self.drop()
        self.assertEqual(reply["state"], "dropped")
        self.assertIn("target branch main could not be read", reply["ended"]["unfinished"])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        self.assertEqual((self.locked(), self.issue_state()), (LOCK, "OPEN"))
        (self.tmp / "away.git").rename(self.bare)
        self.assert_finished(self.drop()["ended"])

    def test_a_target_fetch_timeout_counts_as_unreadable_and_names_next(self):
        self.recorded()
        self.land()
        investigator = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.finish(investigator["task"], {"outcome": "succeeded", "summary": "done"})
        child = self.pod("dispatch", "--role", "implement", "--title", "child", "--spec", "Do.", "--paths", "src/a.py", "--worktree", "new-child")
        child_dir = Path(self.orca()["workers"][child["dispatch"]]["resource"]["worktreeId"].partition("::")[2])
        self.finish(child["task"], {"outcome": "succeeded", "commit": self.git(child_dir, "rev-parse", "HEAD")})
        real_run = subprocess.run

        def slow_fetch(args, *rest, **options):
            if list(args[:2]) == ["git", "fetch"]:
                raise subprocess.TimeoutExpired(args, options.get("timeout", 120))
            return real_run(args, *rest, **options)

        with patch.object(gitio.subprocess, "run", side_effect=slow_fetch):
            reply = self.drop()
        self.assertEqual(reply["state"], "dropped")
        self.assertIn("target:", reply["ended"]["unfinished"])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        self.assertNotIn("cleanup", reply)
        self.assertEqual(self.orca()["workers"][investigator["dispatch"]]["terminalState"], "reclaimable")
        self.assertTrue(child_dir.is_dir())
        self.assertEqual((self.locked(), self.issue_state(), bool(self.on_github())), (LOCK, "OPEN", True))
        self.assert_finished(self.drop()["ended"])
        self.assertEqual(self.orca()["workers"][investigator["dispatch"]]["terminalState"], "released")
        self.assertFalse(child_dir.exists())

    def test_a_running_worker_keeps_its_folder_locked_and_branch_on_github_until_it_finishes(self):
        self.recorded()
        self.land()
        started = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        reply = self.drop()
        self.assertEqual(reply["state"], "dropped")
        self.assertEqual((self.locked(), bool(self.on_github())), (LOCK, True))
        self.assertIn("worker a1", reply["ended"]["branch"])
        self.assertIn("worker a1", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        again = self.drop()
        self.assertEqual((again["ended"]["branch"], again["ended"]["lock"]), ("work deleted on GitHub", [f"{self.repo} unlocked"]))
        self.assertEqual((self.locked(), self.on_github()), (None, ""))
        self.assertNotIn("next", again)

    def test_a_stopped_exited_worker_releases_folder_but_unverifiable_abandoned_holds(self):
        self.recorded()
        self.land()
        started = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        state = self.orca()
        state["workers"][started["dispatch"]].update(
            dispatchStatus="stopped", workerState="stopped", projection={"liveness": {"verdict": "exited"}}
        )
        self.set_orca(workers=state["workers"])
        self.assert_finished(self.drop()["ended"])
        self.pod("open", "--text", "Abandoned", "--objective", "two")
        other = self.pod("dispatch", "-o", "two", "--role", "investigate", "--title", "look", "--spec", "Look.")
        state = self.orca()
        state["workers"][other["dispatch"]].update(
            dispatchStatus="abandoned", workerState="abandoned", projection={"liveness": {"verdict": "unknown"}}
        )
        self.set_orca(workers=state["workers"])
        reply = self.drop("two")
        self.assertEqual(self.locked(), LOCK)
        self.assertIn("worker a1", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective two", reply["next"])

    def test_an_unresolved_start_without_dispatch_keeps_folder_and_branch_until_settled(self):
        self.recorded()
        self.land()
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            writer.append({"kind": "assignment", "id": "a1", "role": "investigate", "title": "look",
                           "worktree": "current", "request": "req-lost-1"})
        reply = self.drop()
        self.assertEqual((self.locked(), bool(self.on_github())), (LOCK, True))
        self.assertIn("worker a1", reply["ended"]["branch"])
        self.assertIn("worker a1", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        self.fact("issue-5", fact="result", assignment="a1", role="investigate", outcome="failed", decision="discarded", summary="")
        again = self.drop()
        self.assertEqual((again["ended"]["branch"], again["ended"]["lock"]), ("work deleted on GitHub", [f"{self.repo} unlocked"]))
        self.assertEqual((self.locked(), self.on_github()), (None, ""))
        self.assertNotIn("next", again)

    def test_a_running_worker_of_an_ended_job_keeps_a_shared_folder_and_branch_safe(self):
        self.pod("open", "--text", "Second", "--objective", "two")
        started = self.pod("dispatch", "-o", "issue-5", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.drop("issue-5")
        self.assertEqual(self.locked(), LOCK)
        self.recorded(objective="two")
        self.land()
        reply = self.drop("two")
        self.assertEqual((self.locked(), bool(self.on_github())), (LOCK, True))
        self.assertIn("acme--widgets/issue-5 (worker a1)", reply["ended"]["branch"])
        self.assertIn("acme--widgets/issue-5 (worker a1)", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective two", reply["next"])
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        again = self.drop("two")
        self.assertEqual((again["ended"]["branch"], again["ended"]["lock"]), ("work deleted on GitHub", [f"{self.repo} unlocked"]))
        self.assertEqual((self.locked(), self.on_github()), (None, ""))
        self.assertNotIn("next", again)

    def test_a_running_worker_of_an_ended_job_targeting_this_branch_from_another_folder_keeps_the_branch(self):
        self.recorded()
        self.land()
        other = self.worktree("other")
        self.sits_in(other)
        self.pod("open", "--text", "Based on work", "--objective", "child", "--target", "work", cwd=other)
        started = self.pod("dispatch", "-o", "child", "--role", "investigate", "--title", "look", "--spec", "Look.", cwd=other)
        self.drop("child", cwd=other)
        self.sits_in(self.repo)
        reply = self.drop("issue-5")
        self.assertEqual((self.locked(), bool(self.on_github())), (None, True))
        self.assertIn("acme--widgets/child (worker a1)", reply["ended"]["branch"])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        again = self.drop("issue-5")
        self.assertEqual(again["ended"]["branch"], "work deleted on GitHub")
        self.assertEqual(self.on_github(), "")
        self.assertNotIn("next", again)

    def test_path_and_id_worktree_selectors_hold_right_folders_when_orca_is_unavailable(self):
        seat = self.worktree("seat")
        self.sits_in(seat)
        run = orca.run_create("Test")
        self.pod("open", "--text", "Path selector", "--objective", "pathjob", "--run", run)
        self.drop("issue-5")
        with log.writer(log.path("acme--widgets", "pathjob")) as writer:
            writer.append({"kind": "assignment", "id": "a1", "role": "investigate", "title": "look",
                           "worktree": f"path:{seat}", "dispatch": "ctx_1"})
        with patch.object(orca, "workers", side_effect=PodError("orca_unknown", "Orca unreachable")):
            reply = self.drop("pathjob")
        self.assertEqual((self.locked(), self.locked(seat)), (None, LOCK))
        self.assertIn("pod drop --objective pathjob", reply["next"])
        self.git(self.main, "worktree", "unlock", str(seat))
        self.pod("open", "--text", "Id selector", "--objective", "idjob", "--run", run)
        with log.writer(log.path("acme--widgets", "idjob")) as writer:
            writer.append({"kind": "assignment", "id": "a1", "role": "investigate", "title": "look",
                           "worktree": "id:wt-123", "dispatch": "ctx_2"})
        with patch.object(orca, "workers", side_effect=PodError("orca_unknown", "Orca unreachable")):
            reply = self.drop("idjob")
        self.assertEqual((self.locked(), self.locked(seat)), (LOCK, LOCK))
        self.assertIn("pod drop --objective idjob", reply["next"])

    def test_a_void_failed_start_with_dispatch_id_does_not_hold_the_folder(self):
        self.recorded()
        self.land()
        run = orca.run_create("Test")
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            writer.append({"kind": "objective", "run": run},
                          {"kind": "assignment", "id": "a1", "role": "investigate", "title": "look",
                           "worktree": "current", "dispatch": "ctx_fail", "void": True, "refused": "start failed"})
        self.set_orca(workers={"ctx_fail": {"dispatchId": "ctx_fail", "taskId": "t1", "runId": run,
                                            "workerState": "failed", "dispatchStatus": "failed", "terminalState": "reclaimable",
                                            "agentTerminalHandle": "term_x", "resource": {"ownershipState": "owned", "worktreeId": f"repo::{self.repo}"}}})
        self.assert_finished(self.drop()["ended"])

    def test_a_running_worker_keeps_its_folder_locked_even_when_close_out_is_off(self):
        started = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.write_routes(OFF)
        reply = self.drop()
        self.assertEqual(self.locked(), LOCK)
        self.assertIn("worker a1", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        again = self.drop()
        self.assertEqual(again["ended"]["lock"], [f"{self.repo} unlocked"])
        self.assertIsNone(self.locked())
        self.assertNotIn("next", again)

    def test_an_unlisted_worker_with_a_result_does_not_hold_the_folder_but_one_without_does(self):
        self.recorded()
        self.land()
        started = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        self.pod("accept", started["assignment"])
        state = self.orca()
        state["workers"].pop(started["dispatch"], None)
        self.set_orca(workers=state["workers"])
        self.assert_finished(self.drop()["ended"])
        self.pod("open", "--text", "Another", "--objective", "two")
        other = self.pod("dispatch", "-o", "two", "--role", "investigate", "--title", "look", "--spec", "Look.")
        state = self.orca()
        state["workers"].pop(other["dispatch"], None)
        self.set_orca(workers=state["workers"])
        reply = self.drop("two")
        self.assertEqual(self.locked(), LOCK)
        self.assertIn("worker a1", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective two", reply["next"])

    def test_unreadable_orca_still_closes_the_issue_while_keeping_branch_and_lock(self):
        self.recorded()
        self.land()
        started = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        with patch.object(orca, "workers", side_effect=PodError("orca_unknown", "Orca unreachable")):
            reply = self.drop()
        self.assertEqual((reply["ended"]["issue"], self.issue_state()), ("closed", "CLOSED"))
        self.assertEqual((self.locked(), bool(self.on_github())), (LOCK, True))
        self.assertIn("worker a1", reply["ended"]["branch"])
        self.assertIn("worker a1", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        again = self.drop()
        self.assertEqual((again["ended"]["branch"], again["ended"]["lock"]), ("work deleted on GitHub", [f"{self.repo} unlocked"]))
        self.assertEqual((self.locked(), self.on_github()), (None, ""))
        self.assertNotIn("next", again)

    def test_a_stopped_exited_worker_releases_folder_but_unverifiable_abandoned_holds(self):
        self.recorded()
        self.land()
        started = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        state = self.orca()
        state["workers"][started["dispatch"]].update(
            dispatchStatus="stopped", workerState="stopped", projection={"liveness": {"verdict": "exited"}}
        )
        self.set_orca(workers=state["workers"])
        self.assert_finished(self.drop()["ended"])
        self.pod("open", "--text", "Abandoned", "--objective", "two")
        other = self.pod("dispatch", "-o", "two", "--role", "investigate", "--title", "look", "--spec", "Look.")
        state = self.orca()
        state["workers"][other["dispatch"]].update(
            dispatchStatus="abandoned", workerState="abandoned", projection={"liveness": {"verdict": "unknown"}}
        )
        self.set_orca(workers=state["workers"])
        reply = self.drop("two")
        self.assertEqual(self.locked(), LOCK)
        self.assertIn("worker a1", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective two", reply["next"])

    def test_an_unresolved_start_without_dispatch_keeps_folder_and_branch_until_settled(self):
        self.recorded()
        self.land()
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            writer.append({"kind": "assignment", "id": "a1", "role": "investigate", "title": "look",
                           "worktree": "current", "request": "req-lost-1"})
        reply = self.drop()
        self.assertEqual((self.locked(), bool(self.on_github())), (LOCK, True))
        self.assertIn("worker a1", reply["ended"]["branch"])
        self.assertIn("worker a1", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        self.fact("issue-5", fact="result", assignment="a1", role="investigate", outcome="failed", decision="discarded", summary="")
        again = self.drop()
        self.assertEqual((again["ended"]["branch"], again["ended"]["lock"]), ("work deleted on GitHub", [f"{self.repo} unlocked"]))
        self.assertEqual((self.locked(), self.on_github()), (None, ""))
        self.assertNotIn("next", again)

    def test_a_running_worker_of_an_ended_job_keeps_a_shared_folder_and_branch_safe(self):
        self.pod("open", "--text", "Second", "--objective", "two")
        started = self.pod("dispatch", "-o", "issue-5", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.drop("issue-5")
        self.assertEqual(self.locked(), LOCK)
        self.recorded(objective="two")
        self.land()
        reply = self.drop("two")
        self.assertEqual((self.locked(), bool(self.on_github())), (LOCK, True))
        self.assertIn("acme--widgets/issue-5 (worker a1)", reply["ended"]["branch"])
        self.assertIn("acme--widgets/issue-5 (worker a1)", reply["ended"]["lock"][0])
        self.assertIn("pod drop --objective two", reply["next"])
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        again = self.drop("two")
        self.assertEqual((again["ended"]["branch"], again["ended"]["lock"]), ("work deleted on GitHub", [f"{self.repo} unlocked"]))
        self.assertEqual((self.locked(), self.on_github()), (None, ""))
        self.assertNotIn("next", again)

    def test_a_running_worker_of_an_ended_job_targeting_this_branch_from_another_folder_keeps_the_branch(self):
        self.recorded()
        self.land()
        other = self.worktree("other")
        self.sits_in(other)
        self.pod("open", "--text", "Based on work", "--objective", "child", "--target", "work", cwd=other)
        started = self.pod("dispatch", "-o", "child", "--role", "investigate", "--title", "look", "--spec", "Look.", cwd=other)
        self.drop("child", cwd=other)
        self.sits_in(self.repo)
        reply = self.drop("issue-5")
        self.assertEqual((self.locked(), bool(self.on_github())), (None, True))
        self.assertIn("acme--widgets/child (worker a1)", reply["ended"]["branch"])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        again = self.drop("issue-5")
        self.assertEqual(again["ended"]["branch"], "work deleted on GitHub")
        self.assertEqual(self.on_github(), "")
        self.assertNotIn("next", again)

    def test_path_and_id_worktree_selectors_hold_right_folders_when_orca_is_unavailable(self):
        seat = self.worktree("seat")
        self.sits_in(seat)
        run = orca.run_create("Test")
        self.pod("open", "--text", "Path selector", "--objective", "pathjob", "--run", run)
        self.drop("issue-5")
        with log.writer(log.path("acme--widgets", "pathjob")) as writer:
            writer.append({"kind": "assignment", "id": "a1", "role": "investigate", "title": "look",
                           "worktree": f"path:{seat}", "dispatch": "ctx_1"})
        with patch.object(orca, "workers", side_effect=PodError("orca_unknown", "Orca unreachable")):
            reply = self.drop("pathjob")
        self.assertEqual((self.locked(), self.locked(seat)), (None, LOCK))
        self.assertIn("pod drop --objective pathjob", reply["next"])
        self.git(self.main, "worktree", "unlock", str(seat))
        self.pod("open", "--text", "Id selector", "--objective", "idjob", "--run", run)
        with log.writer(log.path("acme--widgets", "idjob")) as writer:
            writer.append({"kind": "assignment", "id": "a1", "role": "investigate", "title": "look",
                           "worktree": "id:wt-123", "dispatch": "ctx_2"})
        with patch.object(orca, "workers", side_effect=PodError("orca_unknown", "Orca unreachable")):
            reply = self.drop("idjob")
        self.assertEqual((self.locked(), self.locked(seat)), (LOCK, LOCK))
        self.assertIn("pod drop --objective idjob", reply["next"])

    def test_a_void_failed_start_with_dispatch_id_does_not_hold_the_folder(self):
        self.recorded()
        self.land()
        run = orca.run_create("Test")
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            writer.append({"kind": "objective", "run": run},
                          {"kind": "assignment", "id": "a1", "role": "investigate", "title": "look",
                           "worktree": "current", "dispatch": "ctx_fail", "void": True, "refused": "start failed"})
        self.set_orca(workers={"ctx_fail": {"dispatchId": "ctx_fail", "taskId": "t1", "runId": run,
                                            "workerState": "failed", "dispatchStatus": "failed", "terminalState": "reclaimable",
                                            "agentTerminalHandle": "term_x", "resource": {"ownershipState": "owned", "worktreeId": f"repo::{self.repo}"}}})
        self.assert_finished(self.drop()["ended"])

    def test_a_github_branch_that_moved_stays(self):
        self.recorded()
        self.land()
        moved = self.git(self.repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "someone else")
        self.git(self.repo, "push", "-q", "origin", f"{moved}:refs/heads/work")
        self.assertEqual(self.drop()["ended"]["branch"], f"work stays on GitHub: it moved to {moved[:12]}")
        self.assertEqual((self.on_github(), self.locked()), (moved, None))

    def test_github_itself_refuses_when_the_branch_moves_at_the_last_moment(self):
        commit = self.recorded()
        self.land()
        moved = self.git(self.repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "someone else")
        self.git(self.repo, "push", "-q", "origin", f"{moved}:refs/heads/work")
        with patch.object(gitio, "remote_branch", side_effect=[("main", commit), ("main", moved)]):
            self.assertIn("GitHub refused to delete it", self.drop()["ended"]["branch"])
        self.assertEqual(self.on_github(), moved)

    def test_a_push_that_failed_keeps_the_lock_and_the_next_run_deletes_the_branch(self):
        self.recorded()
        self.land()
        real = gitio.git

        def git(cwd, *args, **options):
            if args[0] == "push":
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: the connection was lost")
            return real(cwd, *args, **options)

        with patch.object(gitio, "git", side_effect=git):
            reply = self.drop()
        self.assertIn("the connection was lost", reply["ended"]["unfinished"])
        self.assertIn("pod drop --objective issue-5", reply["next"])
        self.assertEqual((self.locked(), bool(self.on_github())), (LOCK, True))
        self.assert_finished({**self.drop()["ended"], "issue": "closed"})

    def test_a_deletion_whose_reply_was_lost_counts_as_done(self):
        self.recorded()
        self.land()
        real = gitio.git

        def git(cwd, *args, **options):
            done = real(cwd, *args, **options)
            return subprocess.CompletedProcess(args, 1, b"", b"fatal: the reply was lost") if args[0] == "push" else done

        with patch.object(gitio, "git", side_effect=git):
            self.assertEqual(self.drop()["ended"]["branch"], "work deleted on GitHub")

    def test_githubs_own_refusal_is_final(self):
        self.recorded()
        self.land()
        hook = self.bare / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nprintf '%0300d\\n' 0 >&2        # a long explanation comes first\nexit 1\n")
        hook.chmod(0o755)
        ended = self.drop()["ended"]
        self.assertIn("GitHub refused to delete it", ended["branch"])
        self.assertEqual((ended["lock"], bool(self.on_github())), ([f"{self.repo} unlocked"], True))

    def test_a_branch_already_deleted_on_github_is_said_and_the_local_one_can_be_proved(self):
        self.recorded()
        self.land()
        self.git(self.repo, "push", "-q", "origin", ":refs/heads/work")
        self.assertEqual(self.drop()["ended"]["branch"], "work is not on GitHub")
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")

    def test_the_default_branch_and_the_target_stay(self):
        self.recorded()
        self.land()
        self.git(self.bare, "symbolic-ref", "HEAD", "refs/heads/work")
        self.assertIn("target or the default", self.drop()["ended"]["branch"])
        self.git(self.bare, "symbolic-ref", "HEAD", "refs/heads/main")
        self.pod("open", "--text", "Into its own branch", "--objective", "two", "--target", "work")
        self.recorded("src/b.py", objective="two")
        self.assertIn("target or the default", self.drop("two")["ended"]["branch"])
        self.assertTrue(self.on_github())

    def test_a_branch_an_open_pull_request_uses_stays(self):
        self.recorded()
        self.land()
        self.pull_request()
        self.assertIn("open pull request 7 uses it", self.drop()["ended"]["branch"])
        self.pull_request(base="work")
        prs = self.gh()["prs"]
        prs["7"]["headRefName"] = "elsewhere"
        self.set_gh(prs=prs)
        self.assertIn("open pull request 7 uses it", self.drop()["ended"]["branch"])
        self.set_gh(fail=["pr list"])
        self.assertIn("could not be read", self.drop()["ended"]["unfinished"])
        self.assertTrue(self.on_github())

    def test_the_branch_goes_with_the_last_open_objective_of_the_folder(self):
        self.recorded()
        self.pod("open", "--text", "The other half", "--objective", "two")
        self.recorded("src/b.py", objective="two")
        self.land()
        self.assertIn("acme--widgets/two still uses it or its folder", self.drop()["ended"]["branch"])
        self.assertTrue(self.on_github())
        self.assertEqual(self.drop("two")["ended"]["branch"], "work deleted on GitHub")

    def test_a_landed_drop_with_an_open_or_dropped_criterion_leaves_the_issue_open(self):
        self.recorded(met=False)
        self.land()
        reply = self.drop()
        self.assertEqual((reply["state"], reply["ended"]["issue"]), ("dropped", "stays open: c1 not met; it has a box that is not ticked"))
        self.assertEqual((self.issue_state(), self.pod("status", "-o", "issue-5", "--local")["state"]), ("OPEN", "dropped"))
        outcome = next(row for row in self.entries("issue-5") if row.get("effect") == "merge" and row["phase"] == "outcome")
        self.assertEqual((outcome["merged"], outcome["observed"]), (True, "its work is on main"))
        self.pod("open", "--issue", "5", "--objective", "two")
        self.recorded("src/b.py", met=False, objective="two")
        self.pod("record", "-o", "two", "--drop-criterion", "c1", "--why", "not wanted")
        self.land()
        self.assertIn("c1 not met", self.drop("two")["ended"]["issue"])


class IssueTests(EndingCase):
    """The work has landed and every criterion is met: only what is said here keeps the issue open."""

    def ended(self, *criteria: str) -> str:
        self.pod("open", "--issue", "5", *(part for text in criteria for part in ("--criterion", text)))
        self.recorded()
        self.land()
        return self.drop()["ended"]["issue"]

    def assert_open(self, said: str, why: str) -> None:
        self.assertIn(why, said)
        self.assertEqual((self.issue_state(), self.gh().get("closes", 0)), ("OPEN", 0))

    def test_a_wait_or_an_on_hold_label(self):
        self.change_issue(labels=[{"name": "complex"}, {"name": "wait:release"}, {"name": "on-hold:owner"}])
        self.assert_open(self.ended(), "it is labelled wait:release, on-hold:owner")

    def test_another_label_does_not_keep_it_open(self):
        self.change_issue(labels=[{"name": "complex"}])
        self.assertEqual(self.ended(), "closed")

    def test_a_box_outside_the_proof_that_is_not_ticked(self):
        self.issue(5, "Make the widget", "> - [ ] ask first\n\n" + BODY)
        self.assert_open(self.ended(), "it has a box that is not ticked")

    def test_a_box_in_a_code_block_is_no_box(self):
        self.issue(5, "Make the widget", BODY + "```\n- [ ] example\n```\n")
        self.assertEqual(self.ended(), "closed")

    def test_a_comment_mark_in_inline_code_hides_no_box(self):
        self.issue(5, "Make the widget", BODY + "Write `<!--` first.\n\n- [ ] ask first\n")
        self.pod("open", "--issue", "5", "--criterion", "it works")
        self.recorded()
        self.land()
        self.assert_open(self.drop()["ended"]["issue"], "it has a box that is not ticked")

    def test_a_text_that_changed_meanwhile(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        self.change_issue(body=BODY.replace("[ ]", "[x]") + "- [x] one more\n")
        self.assert_open(self.drop()["ended"]["issue"], "its text changed after the objective opened")

    def test_a_box_ticked_by_hand_does_not_keep_the_issue_open(self):
        for name, mark in (("tick-lower", "x"), ("tick-upper", "X")):
            with self.subTest(mark=mark):
                self.issue(5, "Make the widget", "> - [ ] ask first\n\n" + BODY)
                self.pod("open", "--issue", "5", "--objective", name)
                self.recorded(f"src/{name}.py", objective=name)
                self.land()
                self.change_issue(body=f"> - [{mark}] ask first\n\n" + BODY.replace("[ ]", f"[{mark}]"))
                self.assertEqual(self.drop(name)["ended"]["issue"], "closed")
                self.assertEqual((self.issue_state(), self.gh().get("edits", 0)), ("CLOSED", 0))

    def test_a_word_or_line_change_still_keeps_it_open_even_when_boxes_were_ticked(self):
        body = "## Proof of Done\n- [ ] it works\n- [ ] it passes\nNote [ ] here.\n```\n- [ ] example\n```\n"
        ticked = body.replace("- [ ] it works", "- [x] it works").replace("- [ ] it passes", "- [x] it passes")
        cases = (
            ("word", ticked.replace("it works", "it mostly works")),
            ("added_box", ticked + "- [x] one more\n"),
            ("removed_box", ticked.replace("- [x] it passes\n", "")),
            ("added_line", ticked + "Extra line.\n"),
            ("removed_line", ticked.replace("Note [ ] here.\n", "")),
            ("inline_box", ticked.replace("Note [ ] here.", "Note [x] here.")),
            ("code", ticked.replace("- [ ] example", "- [x] example")),
        )
        for name, changed in cases:
            with self.subTest(case=name):
                obj = f"change-{name}"
                self.issue(5, "Make the widget", body)
                self.pod("open", "--issue", "5", "--objective", obj)
                self.recorded(f"src/{name}.py", objective=obj)
                self.pod("record", "-o", obj, "--met", "c2", "--why", "seen")
                self.land()
                self.change_issue(body=changed)
                self.assert_open(self.drop(obj)["ended"]["issue"], "its text changed after the objective opened")

    def test_an_objective_recorded_with_the_old_digest_is_recognised_after_a_tick_by_hand(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        entries = self.entries("issue-5")
        entries[0]["source"]["digest"] = hashlib.sha256(BODY.encode()).hexdigest()
        log.path("acme--widgets", "issue-5").write_text("".join(json.dumps(row) + "\n" for row in entries))
        self.change_issue(body=BODY.replace("[ ]", "[x]"))
        self.assertEqual(self.drop()["ended"]["issue"], "closed")
        self.assertEqual(self.issue_state(), "CLOSED")

    def test_an_objective_recorded_with_an_old_raw_digest_of_a_pre_ticked_issue_still_closes_when_unchanged(self):
        body = "## Proof of Done\n- [x] already done\n- [ ] it works\n"
        self.issue(5, "Make the widget", body)
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        entries = self.entries("issue-5")
        entries[0]["source"]["digest"] = hashlib.sha256(body.encode()).hexdigest()
        log.path("acme--widgets", "issue-5").write_text("".join(json.dumps(row) + "\n" for row in entries))
        self.assertEqual(self.drop()["ended"]["issue"], "closed")
        self.assertEqual((self.issue_state(), self.gh()["issues"]["5"]["body"]), ("CLOSED", body.replace("[ ]", "[x]")))

    def test_a_box_that_a_person_unticks_again_keeps_the_issue_open(self):
        body = "## Proof of Done\n- [x] already done\n- [ ] it works\n"
        self.issue(5, "Make the widget", body)
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        self.change_issue(body="## Proof of Done\n- [ ] already done\n- [x] it works\n")
        said = self.drop()["ended"]["issue"]
        self.assert_open(said, "it has a box that is not ticked")
        self.assertNotIn("its text changed", said)

    def test_a_box_ticked_by_hand_plus_trailing_line_breaks_closes_the_issue(self):
        base = "## Proof of Done\n- [ ] it works"
        cases = (
            ("lf", "\n", "\n\n"),
            ("many-lf", "", "\n\n\n"),
            ("crlf", "\n", "\r\n"),
            ("mixed-crlf", "\r\n", "\r\n\n\r\n"),
        )
        for name, initial_end, edited_end in cases:
            with self.subTest(case=name):
                self.issue(5, "Make the widget", base + initial_end)
                self.pod("open", "--issue", "5", "--objective", name)
                self.recorded(f"src/{name}.py", objective=name)
                self.land()
                self.change_issue(body=base.replace("[ ]", "[x]") + edited_end)
                self.assertEqual(self.drop(name)["ended"]["issue"], "closed")
                self.assertEqual(self.issue_state(), "CLOSED")

    def test_earlier_raw_and_unticked_digests_are_recognised_after_trailing_line_breaks(self):
        base_unchecked = "## Proof of Done\n- [ ] it works"
        base_preticked = "## Proof of Done\n- [x] already done\n- [ ] it works"
        for tag, orig_end in (("none", ""), ("lf", "\n"), ("crlf", "\r\n"), ("two-lf", "\n\n"), ("two-crlf", "\r\n\r\n")):
            with self.subTest(kind="raw-unchecked", orig_end=orig_end):
                name = f"raw-un-{tag}"
                orig = base_unchecked + orig_end
                self.issue(5, "Make the widget", orig)
                self.pod("open", "--issue", "5", "--objective", name)
                self.recorded(f"src/{name}.py", objective=name)
                self.land()
                entries = self.entries(name)
                entries[0]["source"]["digest"] = hashlib.sha256(orig.encode()).hexdigest()
                log.path("acme--widgets", name).write_text("".join(json.dumps(row) + "\n" for row in entries))
                self.change_issue(body=base_unchecked.replace("[ ]", "[x]") + orig_end + "\n")
                self.assertEqual(self.drop(name)["ended"]["issue"], "closed")
                self.assertEqual(self.issue_state(), "CLOSED")
            with self.subTest(kind="raw-preticked", orig_end=orig_end):
                name = f"raw-pre-{tag}"
                orig = base_preticked + orig_end
                self.issue(5, "Make the widget", orig)
                self.pod("open", "--issue", "5", "--objective", name)
                self.recorded(f"src/{name}.py", objective=name)
                self.land()
                entries = self.entries(name)
                entries[0]["source"]["digest"] = hashlib.sha256(orig.encode()).hexdigest()
                log.path("acme--widgets", name).write_text("".join(json.dumps(row) + "\n" for row in entries))
                self.change_issue(body=orig + "\r\n")
                self.assertEqual(self.drop(name)["ended"]["issue"], "closed")
                self.assertEqual(self.issue_state(), "CLOSED")
            with self.subTest(kind="unticked-preticked", orig_end=orig_end):
                name = f"unticked-{tag}"
                orig = base_preticked + orig_end
                self.issue(5, "Make the widget", orig)
                self.pod("open", "--issue", "5", "--objective", name)
                self.recorded(f"src/{name}.py", objective=name)
                self.land()
                entries = self.entries(name)
                unticked_orig = base_preticked.replace("[x]", "[ ]") + orig_end
                entries[0]["source"]["digest"] = hashlib.sha256(unticked_orig.encode()).hexdigest()
                log.path("acme--widgets", name).write_text("".join(json.dumps(row) + "\n" for row in entries))
                self.change_issue(body=base_preticked.replace("[ ]", "[x]") + orig_end + "\n\r\n")
                self.assertEqual(self.drop(name)["ended"]["issue"], "closed")
                self.assertEqual(self.issue_state(), "CLOSED")

    def test_internal_empty_line_changed_word_or_trailing_space_with_trailing_break_keeps_issue_open(self):
        body = "## Proof of Done\n- [ ] it works\n"
        ticked = body.replace("[ ]", "[x]")
        cases = (
            ("internal-blank", "## Proof of Done\n\n- [x] it works\n"),
            ("word-and-break", "## Proof of Done\n- [x] it mostly works\n\n"),
            ("trailing-space-line", "## Proof of Done\n- [x] it works \n"),
            ("trailing-space-end", ticked + " "),
            ("trailing-space-before-break", ticked + " \n"),
        )
        for name, changed in cases:
            with self.subTest(case=name):
                obj = f"still-open-{name}"
                self.issue(5, "Make the widget", body)
                self.pod("open", "--issue", "5", "--objective", obj)
                self.recorded(f"src/{name}.py", objective=obj)
                self.land()
                self.change_issue(body=changed)
                self.assert_open(self.drop(obj)["ended"]["issue"], "its text changed after the objective opened")

    def test_only_a_title(self):
        self.issue(5, "Make the widget", "Please.")
        self.assert_open(self.ended(), "it names no criteria, only a title")

    def test_no_boxes_and_named_criteria_close_it_and_the_comment_lists_them(self):
        self.issue(5, "Make the widget", "Please.")
        self.assertEqual(self.ended("it turns"), "closed")
        self.assertIn("- it turns (seen)", self.gh()["comments"][0])

    def test_another_open_objective_from_the_issue_or_from_text_that_names_it(self):
        other = self.worktree("other")
        for name, source in (("same", ("--issue", "5")), ("text", ("--text", "Finish what #5 left"))):
            self.pod("open", *source, "--objective", name, cwd=other)
        said = self.ended()
        self.assert_open(said, "acme--widgets/same, acme--widgets/text still uses it")

    def test_which_texts_name_an_issue(self):
        source = {"kind": "issue", "repository": SLUG, "number": 5}
        for text, home, named in (("Deliver #5", SLUG, True), ("see acme/widgets#5.", "acme/other", True), ("widgets#5", "acme/other", True),
                                  ("https://github.com/Acme/Widgets/issues/5", None, True), ("issue 5 again", SLUG, True),
                                  ("#5", "folder-notes", True), ("#5", "acme/other", False), ("acme/other#5", SLUG, False),
                                  ("Finish what issue-5 left", SLUG, True), ("issue: 5", SLUG, True), ("issue no. 5", SLUG, True),
                                  ("GH-5", SLUG, True), ("issue#5", SLUG, True), ("closes#5", SLUG, True), ("issue-15", SLUG, False),
                                  ("issue-5", "acme/other", False), ("gadgets#5", "acme/other", False),
                                  ("https://github.com/acme/other/issues/5", SLUG, False), ("#55", SLUG, False), ("5 things", SLUG, False)):
            with self.subTest(text=text, home=home):
                self.assertEqual(ending._names({"source": {"kind": "text", "text": text}, "repository": home}, source), named)

    def test_an_issue_somebody_opened_again_stays_open(self):
        self.assertEqual(self.ended(), "closed")
        self.change_issue(state="OPEN")
        self.assertIn("Pod closed it before, or may have, and it is open", self.drop()["ended"]["issue"])
        self.assertEqual((self.issue_state(), self.gh()["closes"], len(self.gh()["comments"])), ("OPEN", 1, 1))

    def test_a_close_that_never_got_its_answer_counts_when_somebody_opened_the_issue_again(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        with patch.object(github, "close_issue", side_effect=PodError("gh_timeout", "no answer")):
            self.assertIn("no answer", self.drop()["ended"]["unfinished"])
        self.assert_open(self.drop()["ended"]["issue"], "Pod closed it before, or may have, and it is open")

    def test_pods_own_tick_is_no_change_by_somebody_else_when_its_reply_was_lost(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        self.set_gh(lost=["issue edit"])
        self.assertIn("did not take", self.drop()["ended"]["unfinished"])
        self.assertEqual(self.drop()["ended"]["issue"], "closed")
        self.assertEqual((self.gh()["edits"], len(self.gh()["comments"]), self.gh()["closes"]), (1, 1, 1))
        self.assertNotIn("left as it is", self.gh()["comments"][0])

    def test_a_change_after_a_tick_whose_reply_was_lost_keeps_the_issue_open(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        self.set_gh(lost=["issue edit"])
        self.drop()
        self.change_issue(body=self.gh()["issues"]["5"]["body"] + "One more wish.\n")
        self.assert_open(self.drop()["ended"]["issue"], "its text changed after the objective opened")

    def test_a_comment_whose_reply_was_lost_is_never_posted_twice(self):
        real = github.comment_issue

        def killed(*args):
            real(*args)
            raise PodError("gh_timeout", "no answer")

        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        with patch.object(github, "comment_issue", side_effect=killed):
            self.assertIn("no answer", self.drop()["ended"]["unfinished"])
        self.assertEqual(self.drop()["ended"]["issue"], "closed")
        self.assertEqual((len(self.gh()["comments"]), self.gh()["closes"]), (1, 1))

    def test_a_comment_or_a_close_that_failed_is_done_by_the_next_run_and_nothing_twice(self):
        self.set_gh(fail=["issue comment"])
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        self.assertIn("did not take", self.drop()["ended"]["unfinished"])
        self.set_gh(fail=["issue close"])
        self.assertIn("did not close", self.drop()["ended"]["unfinished"])
        self.assertEqual((self.locked(), bool(self.on_github())), (LOCK, True))
        self.set_gh(fail=[])
        self.assertEqual(self.drop()["ended"]["issue"], "closed")
        self.assertEqual((self.gh()["edits"], len(self.gh()["comments"]), self.gh()["closes"], self.locked()), (1, 1, 1, None))


class DeliverTests(EndingCase):
    def ready(self) -> str:
        self.pod("open", "--issue", "5")
        commit = self.recorded()
        self.pull_request()
        self.set_gh(land=str(self.repo))
        return commit

    def test_a_delivery_ends_with_the_issue_closed_the_branch_deleted_and_the_folder_released(self):
        commit = self.ready()
        reply = self.pod("deliver")
        self.assertEqual((reply["merged"], reply["state"], reply["issue"]), (commit, "closed", "checklist ticked, evidence commented"))
        self.assertEqual(reply["ended"], {"issue": "closed", "branch": "work deleted on GitHub", "lock": [f"{self.repo} unlocked"]})
        self.assertIn("pull request 7", self.gh()["comments"][0])
        self.assertNotIn("landed_open", reply)

    def test_deliver_again_after_a_failed_issue_close(self):
        self.ready()
        self.set_gh(fail=["issue close"])
        reply = self.pod("deliver")
        self.assertEqual((reply["state"], reply["next"]), ("closed", "run `pod record --objective issue-5 --note …` to finish"))
        self.assertEqual(self.locked(), LOCK)
        self.set_gh(fail=[])
        self.assertEqual(self.pod("record", "-o", "issue-5", "--note", "finish")["ended"]["issue"], "closed")
        state = self.gh()
        self.assertEqual((state["merges"], state["edits"], len(state["comments"]), state["closes"]), (1, 1, 1, 1))
        self.assertIsNone(self.locked())

    def test_a_lost_reply_to_the_comment_posts_no_second_one_in_the_same_delivery(self):
        self.ready()
        self.set_gh(lost=["issue comment"])
        self.assertEqual(self.pod("deliver")["ended"]["issue"], "closed")
        self.assertEqual((len(self.gh()["comments"]), self.gh()["closes"]), (1, 1))

    def test_the_command_that_finishes_names_its_own_objective_when_another_is_open_in_the_folder(self):
        self.ready()
        self.pod("open", "--text", "The next thing", "--objective", "two")
        self.set_gh(fail=["issue close"])
        reply = self.pod("deliver", "-o", "issue-5")
        self.assertIn("pod record --objective issue-5", reply["next"])
        self.set_gh(fail=[])
        ended = self.pod("record", "-o", "issue-5", "--note", "finish")["ended"]
        self.assertEqual(ended["issue"], "closed")
        self.assertIn("acme--widgets/two still uses it", ended["branch"])
        self.assertFalse(any(row.get("effect") == "merge" for row in self.entries("two")))

    def test_the_last_criterion_after_the_merge_ends_it_the_same_way(self):
        self.issue(5, "Make the widget", BODY + "- [ ] it runs\n")
        self.pod("open", "--issue", "5")
        self.pod("record", "--after-merge", "c2")
        self.recorded()
        self.pull_request()
        self.set_gh(land=str(self.repo))
        reply = self.pod("deliver")
        self.assertEqual((reply["state"], "ended" in reply, "landed_open" in reply), ("open", False, False))
        self.assertEqual((self.locked(), self.issue_state()), (LOCK, "OPEN"))
        self.assertEqual(self.pod("record", "--met", "c2", "--why", "it runs")["ended"]["issue"], "closed")
        self.assertIsNone(self.locked())

    def test_a_target_fetch_timeout_when_record_closes_keeps_everything_and_names_next(self):
        self.issue(5, "Make the widget", BODY + "- [ ] it runs\n")
        self.pod("open", "--issue", "5")
        self.pod("record", "--after-merge", "c2")
        self.recorded()
        self.pull_request()
        self.set_gh(land=str(self.repo))
        self.pod("deliver")
        real_run = subprocess.run

        def slow_fetch(args, *rest, **options):
            if list(args[:2]) == ["git", "fetch"]:
                raise subprocess.TimeoutExpired(args, options.get("timeout", 120))
            return real_run(args, *rest, **options)

        with patch.object(gitio.subprocess, "run", side_effect=slow_fetch):
            reply = self.pod("record", "--met", "c2", "--why", "it runs")
        self.assertIn("target:", reply["ended"]["unfinished"])
        self.assertIn("pod record --objective issue-5", reply["next"])
        self.assertEqual((self.locked(), self.issue_state(), bool(self.on_github())), (LOCK, "OPEN", True))
        ended = self.pod("record", "-o", "issue-5", "--note", "finish")["ended"]
        self.assertEqual((ended["issue"], ended["branch"], self.locked()), ("closed", "work deleted on GitHub", None))

    def test_an_unreadable_issue_after_merge_does_not_stop_cleanup_or_unlock(self):
        commit = self.ready()
        started = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        self.write_routes(OFF)
        self.set_gh(fail=["issue view"])
        reply = self.pod("deliver")
        self.assertEqual((reply["merged"], reply["state"]), (commit, "closed"))
        self.assertIn("could not be read", reply["issue"])
        self.assertEqual(reply["issue_owed"], ["the checklist edit", "the evidence comment"])
        self.assertIn("pod deliver", reply["next"])
        self.assertIn(started["dispatch"], reply["cleanup"]["released"])
        self.assertEqual(reply["ended"], {"lock": [f"{self.repo} unlocked"]})
        self.assertIsNone(self.locked())
        self.set_gh(fail=[])
        again = self.pod("deliver")
        self.assertEqual(again["issue"], "checklist ticked, evidence commented")
        self.assertNotIn("issue_owed", again)
        self.assertEqual(self.gh()["merges"], 1)

    def test_an_unreadable_issue_after_merge_with_close_out_still_runs_cleanup(self):
        commit = self.ready()
        started = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        self.set_gh(fail=["issue view"])
        reply = self.pod("deliver")
        self.assertEqual((reply["merged"], reply["state"]), (commit, "closed"))
        self.assertEqual(reply["issue_owed"], ["the checklist edit", "the evidence comment"])
        self.assertIn(started["dispatch"], reply["cleanup"]["released"])
        self.assertEqual(self.locked(), LOCK)
        self.assertIn("pod deliver", reply["next"])
        self.set_gh(fail=[])
        again = self.pod("deliver")
        self.assertEqual(again["issue"], "checklist ticked, evidence commented")
        self.assertEqual((again["ended"]["issue"], again["ended"]["branch"], self.locked()), ("closed", "work deleted on GitHub", None))
        self.assertNotIn("next", again)

    def test_an_unreadable_issue_plus_running_worker_with_close_out_off_keeps_pod_deliver_as_next(self):
        commit = self.ready()
        started = self.pod("dispatch", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.write_routes(OFF)
        self.set_gh(fail=["issue view"])
        reply = self.pod("deliver")
        self.assertEqual((reply["merged"], reply["state"]), (commit, "closed"))
        self.assertEqual(reply["issue_owed"], ["the checklist edit", "the evidence comment"])
        self.assertEqual(self.locked(), LOCK)
        self.assertIn("worker a1", reply["ended"]["lock"][0])
        self.assertIn("pod deliver", reply["next"])
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        self.set_gh(fail=[])
        again = self.pod("deliver")
        self.assertEqual(again["issue"], "checklist ticked, evidence commented")
        self.assertNotIn("issue_owed", again)
        self.assertIn(started["dispatch"], again["cleanup"]["released"])
        self.assertEqual(again["ended"], {"lock": [f"{self.repo} unlocked"]})
        self.assertIsNone(self.locked())
        self.assertNotIn("next", again)

    def test_an_unreadable_issue_names_its_own_objective_when_another_is_open_in_the_folder(self):
        self.ready()
        self.pod("open", "--text", "Next job", "--objective", "two")
        self.set_gh(fail=["issue view"])
        reply = self.pod("deliver", "-o", "issue-5")
        self.assertIn("pod deliver --objective issue-5", reply["next"])
        self.set_gh(fail=[])
        again = self.pod("deliver", "-o", "issue-5")
        self.assertEqual((again["issue"], again["ended"]["issue"]), ("checklist ticked, evidence commented", "closed"))
        self.assertFalse(any(row.get("effect") == "merge" for row in self.entries("two")))

    def test_a_single_failed_issue_read_followed_by_close_out_success_clears_owed_and_next(self):
        commit = self.ready()
        real_issue, calls = github.issue, []

        def flaky_issue(*args):
            calls.append(args)
            if len(calls) == 1:
                raise PodError("issue_unreadable", "temporary failure")
            return real_issue(*args)

        with patch.object(github, "issue", side_effect=flaky_issue):
            reply = self.pod("deliver")
        self.assertEqual((reply["merged"], reply["state"], reply["ended"]["issue"]), (commit, "closed", "closed"))
        self.assertNotIn("issue", reply)
        self.assertNotIn("issue_owed", reply)
        self.assertNotIn("next", reply)
        self.assertIsNone(self.locked())

    def test_a_failed_cleanup_and_ending_name_their_own_objective_when_another_is_open(self):
        self.issue(5, "Make the widget", BODY + "- [ ] it runs\n")
        self.pod("open", "--issue", "5")
        self.pod("record", "--after-merge", "c2")
        self.recorded()
        self.pull_request()
        self.set_gh(land=str(self.repo))
        self.pod("deliver")
        started = self.pod("dispatch", "-o", "issue-5", "--role", "investigate", "--title", "look", "--spec", "Look.")
        self.finish(started["task"], {"outcome": "succeeded", "summary": "done"})
        self.pod("open", "--text", "Next job", "--objective", "two")
        with patch.object(orca, "workers", side_effect=PodError("orca_unknown", "Orca unreachable")):
            reply = self.pod("record", "-o", "issue-5", "--met", "c2", "--why", "it runs")
        self.assertEqual(reply["ended"]["issue"], "closed")
        self.assertIn("pod record --objective issue-5", reply["next"])
        again = self.pod("record", "-o", "issue-5", "--note", "finish")
        self.assertEqual(again["ended"]["issue"], "already closed")
        self.assertIn(started["dispatch"], again["cleanup"]["released"])

    def test_with_one_of_two_boxes_ticked_by_hand_a_delivery_ticks_the_other(self):
        body = "## Proof of Done\n- [ ] first\n- [ ] second\n"
        self.issue(5, "Make the widget", body)
        self.pod("open", "--issue", "5")
        self.recorded()
        self.pod("record", "-o", "issue-5", "--met", "c2", "--why", "seen")
        self.pull_request()
        self.set_gh(land=str(self.repo))
        self.change_issue(body=body.replace("- [ ] first", "- [x] first"))
        reply = self.pod("deliver")
        self.assertEqual((reply["issue"], reply["ended"]["issue"]), ("checklist ticked, evidence commented", "closed"))
        self.assertEqual((self.gh()["issues"]["5"]["body"], self.gh()["edits"]),
                         ("## Proof of Done\n- [x] first\n- [x] second\n", 1))

    def test_with_one_box_ticked_and_trailing_line_breaks_a_delivery_ticks_the_other(self):
        body = "## Proof of Done\n- [ ] first\n- [ ] second\n"
        self.issue(5, "Make the widget", body)
        self.pod("open", "--issue", "5")
        self.recorded()
        self.pod("record", "-o", "issue-5", "--met", "c2", "--why", "seen")
        self.pull_request()
        self.set_gh(land=str(self.repo))
        self.change_issue(body=body.replace("- [ ] first", "- [x] first") + "\n\r\n")
        reply = self.pod("deliver")
        self.assertEqual((reply["issue"], reply["ended"]["issue"]), ("checklist ticked, evidence commented", "closed"))
        self.assertEqual((self.gh()["issues"]["5"]["body"], self.gh()["edits"]),
                         ("## Proof of Done\n- [x] first\n- [x] second\n\n\r\n", 1))

    def test_a_box_unticked_after_delivery_keeps_the_issue_open(self):
        self.issue(5, "Make the widget", BODY + "- [ ] it runs\n")
        self.pod("open", "--issue", "5")
        self.pod("record", "--after-merge", "c2")
        self.recorded()
        self.pull_request()
        self.set_gh(land=str(self.repo))
        self.pod("deliver")
        self.change_issue(body=self.gh()["issues"]["5"]["body"].replace("- [x] it works", "- [ ] it works"))
        ended = self.pod("record", "--met", "c2", "--why", "it runs")["ended"]["issue"]
        self.assertIn("it has a box that is not ticked", ended)
        self.assertNotIn("its text changed", ended)
        self.assertEqual(self.issue_state(), "OPEN")

    def test_a_delivery_names_the_other_landed_objectives_and_no_failure_there_undoes_it(self):
        other = self.worktree("other")
        self.pod("open", "--text", "Landed before", "--objective", "two", cwd=other)
        (other / "two.txt").write_text("two\n")
        self.git(other, "add", "-A")
        self.git(other, "commit", "-q", "-m", "two")
        self.pod("record", "--authorize", cwd=other)
        self.reviewed(self.git(other, "rev-parse", "HEAD"), "two")
        self.git(other, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.git(self.repo, "reset", "-q", "--hard", "other")
        self.ready()
        with patch.object(ending, "_way", side_effect=KeyError("coordinator_handle")):
            reply = self.pod("deliver")
        self.assertEqual((reply["state"], "landed_open" in reply), ("closed", False))
        row, = self.pod("deliver")["landed_open"]
        self.assertEqual((row["objective"], row["open_criteria"], row["command"]),
                         ("two", 1, 'pod drop --objective two --why "landed on main"'))

    def test_with_the_preference_off_nothing_new_is_written_or_said(self):
        self.write_routes(OFF)
        self.assertNotIn("close_out", self.pod("config"))
        self.assertNotIn("lock", self.pod("open", "--issue", "5"))
        self.assertNotIn("folders", json.dumps(self.entries("issue-5")))
        self.recorded()
        self.pull_request()
        self.set_gh(land=str(self.repo))
        self.assertEqual(set(self.pod("deliver")), {"merge_commit", "objective", "merged", "issue", "state"})
        self.assertEqual((self.issue_state(), bool(self.on_github()), self.locked()), ("OPEN", True, None))
        self.pod("open", "--text", "Stop this", "--objective", "two")
        self.assertEqual(self.drop("two"), {"objective": "two", "state": "dropped"})

    def test_the_preference_is_true_or_false(self):
        self.assertIs(self.pod("config")["close_out"], True)
        self.write_routes(ROUTES + "close_out: maybe\n")
        self.assertEqual(self.pod("config")["problem"], "close_out must be true or false")


class ListingTests(EndingCase):
    def landed(self) -> list[dict]:
        reply = self.pod("status", "--all", "--landed")
        self.assertEqual((set(reply), reply["schema"]), ({"schema", "objectives", "unreadable"}, "pod-landed/v1"))
        return reply["objectives"]

    def test_the_three_forms_and_a_new_objective_is_not_listed(self):
        run = orca.run_create("Widget")
        self.pod("open", "--issue", "5", "--run", run)
        self.pod("record", "--authorize")                                  # its base is not its own commit
        self.assertEqual(self.landed(), [])
        commit = self.recorded(met=False)
        self.assertEqual(self.landed(), [])
        self.land()
        row = {"objective": "issue-5", "repository": SLUG, "commit": commit, "open_criteria": 1}
        self.assertEqual(self.landed(), [{**row, "held_by": "term_one"}])
        self.pod("record", "--wait", "release:#5")
        self.assertEqual(self.landed(), [{**row, "waits": ["release:#5"]}])
        self.pod("record", "--clear-wait", "release:#5")
        self.unowned(run)
        end = 'pod drop --objective issue-5 --why "landed on main"'
        self.assertEqual(self.landed(), [{**row, "command": end}])
        self.write_routes(OFF)                                             # it reads only, so it needs no preference
        self.assertEqual(self.landed(), [{**row, "command": f"pod resume --objective issue-5 && {end}"}])

    def test_the_normal_list_has_the_same_fields(self):
        self.write_routes(OFF)
        self.pod("open", "--issue", "5")
        before = self.pod("status", "--all")
        self.write_routes(ON)
        self.pod("record", "--note", "going on")
        self.assertIn("folders", json.dumps(self.entries("issue-5")))
        self.assertEqual(self.pod("status", "--all"), before)

    def test_what_cannot_be_read_is_listed_apart(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        log.path("acme--widgets", "broken").write_text("not json\n")
        self.bare.rename(self.tmp / "away.git")
        reply = self.pod("status", "--all", "--landed")
        self.assertEqual(reply["objectives"], [])
        self.assertEqual({row["objective"]: row["problem"] for row in reply["unreadable"]},
                         {"broken": "log_damaged", "issue-5": "target_unreadable"})


class ElsewhereTests(EndingCase):
    def setUp(self):
        super().setUp()
        self.folder, self.lead_run = self.lead()
        self.run_id = orca.run_create("Widget")
        self.pod("open", "--issue", "5", "--run", self.run_id)

    def from_the_lead(self, **options) -> dict:
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_lead"):
            return self.drop(cwd=self.folder, **options)

    def test_the_lead_ends_a_landed_objective_in_its_own_folder_and_on_its_own_branch(self):
        self.recorded()
        self.land()
        self.git(self.folder, "push", "-q", "origin", "HEAD:refs/heads/lead")
        for folder, name in ((self.repo, "job.log"), (self.folder, "lead.log")):
            (folder / name).write_text("x")
        exclude = Path(self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("*.log\n")
        self.git(self.main, "worktree", "lock", "--reason", LOCK, str(self.folder))
        self.unowned(self.run_id)
        reply = self.from_the_lead()
        self.assertEqual((reply["ended"]["issue"], reply["ended"]["branch"]), ("closed", "work deleted on GitHub"))
        self.assertIn("job.log", reply["ended"]["ignored"])
        self.assertNotIn("lead.log", reply["ended"]["ignored"])
        self.assertEqual((self.on_github(), bool(self.on_github("lead"))), ("", True))
        self.assertEqual((self.locked(), self.locked(self.folder)), (None, LOCK))
        dropped = next(row for row in self.entries("issue-5") if row.get("dropped"))
        self.assertEqual(dropped["run_unowned"], {"run": self.run_id, "orca": "no_coordinator"})
        self.assertEqual(dropped["landed"], self.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(orca.run_show(self.lead_run)["coordinator_handle"], "term_lead")

    def test_a_folder_that_is_gone_shows_nothing_of_the_leads_own(self):
        self.recorded()
        self.land()
        (self.folder / "lead.log").write_text("x")
        self.unowned(self.run_id)
        self.git(self.main, "worktree", "unlock", str(self.repo))
        self.git(self.main, "worktree", "remove", "--force", str(self.repo))
        ended = self.from_the_lead()["ended"]
        self.assertEqual((ended["issue"], ended["branch"], "ignored" in ended), ("closed", "work deleted on GitHub", False))

    def test_a_coordinator_orca_shows_is_named_and_nothing_is_dropped(self):
        self.recorded()
        self.land()
        refused = self.from_the_lead(code=2)
        self.assertEqual(refused["code"], "not_current_owner")
        self.assertIn("term_one", refused["message"])
        self.assertFalse(any(row.get("dropped") for row in self.entries("issue-5")))

    def test_work_that_has_not_landed_is_not_ended_from_elsewhere(self):
        self.recorded()
        self.unowned(self.run_id)
        self.assertEqual(self.from_the_lead(code=2)["code"], "not_current_owner")
        self.land()
        self.write_routes(OFF)
        self.assertEqual(self.from_the_lead(code=2)["code"], "not_current_owner")

    def test_an_unreadable_target_does_not_block_the_drop_of_an_orphan(self):
        self.recorded()
        self.change_issue(state="CLOSED")
        self.unowned(self.run_id)
        self.git(self.main, "worktree", "unlock", str(self.repo))
        self.git(self.main, "worktree", "remove", "--force", str(self.repo))
        self.bare.rename(self.tmp / "away.git")
        reply = self.from_the_lead()
        self.assertEqual(reply["state"], "dropped")
        self.assertIn("could not be read", reply["ended"]["unfinished"])

    def test_the_closing_mail_names_branch_and_folder_of_work_that_did_not_land(self):
        self.recorded()
        self.drop()
        message, = self.orca()["run_mail"]
        self.assertIn(f"Nothing was deleted: branch work in {self.repo}.", message["body"])

    def test_the_closing_mail_of_landed_work_says_nothing_of_it(self):
        self.recorded()
        self.land()
        self.drop()
        message, = self.orca()["run_mail"]
        self.assertNotIn("Nothing was deleted", message["body"])


class ParentTests(EndingCase):
    def setUp(self):
        super().setUp()
        self.set_orca(worktree_parents={str(self.repo): "repo::/parent"})

    def test_landed_keeps_its_parent_with_no_worktree_set_call(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        ended = self.drop()["ended"]
        self.assertEqual(self.orca().get("worktree_set_calls", []), [])
        self.assertEqual(self.orca().get("shows", 0), 0)
        self.assertEqual(self.orca()["worktree_parents"][str(self.repo)], "repo::/parent")
        self.assertNotIn("parent", ended)
        self.assertIsNone(self.locked())
        self.assertEqual(ended["lock"], [f"{self.repo} unlocked"])

    def upstream(self, branch: str = "work") -> str | None:
        done = gitio.git(self.repo, "rev-parse", "--symbolic-full-name", f"{branch}@{{upstream}}", check=False)
        return done.stdout.decode().strip() if done.returncode == 0 else None

    def test_upstream_pointing_to_target_is_unset_and_base_is_set(self):
        self.pod("open", "--issue", "5")
        self.git(self.repo, "branch", "--set-upstream-to=origin/main", "work")
        self.recorded()
        self.land()
        ended = self.drop()["ended"]
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")
        self.assertIsNone(self.upstream())
        self.assertNotIn("upstream", ended)

    def test_other_upstream_is_left_alone(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.git(self.repo, "branch", "--set-upstream-to=origin/work", "work")
        self.land()
        ended = self.drop()["ended"]
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")
        self.assertEqual((self.git(self.repo, "config", "branch.work.remote"),
                          self.git(self.repo, "config", "branch.work.merge")), ("origin", "refs/heads/work"))
        self.assertNotIn("upstream", ended)

    def test_local_target_upstream_is_left_alone(self):
        self.pod("open", "--issue", "5")
        self.git(self.repo, "branch", "--set-upstream-to=main", "work")
        self.recorded()
        self.land()
        ended = self.drop()["ended"]
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")
        self.assertEqual(self.upstream(), "refs/heads/main")
        self.assertNotIn("upstream", ended)

    def test_no_upstream_is_left_alone(self):
        self.pod("open", "--issue", "5")
        self.assertIsNone(self.upstream())
        self.recorded()
        self.land()
        ended = self.drop()["ended"]
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")
        self.assertIsNone(self.upstream())
        self.assertNotIn("upstream", ended)

    def test_failed_unset_upstream_is_reported_and_never_fails(self):
        self.pod("open", "--issue", "5")
        self.git(self.repo, "branch", "--set-upstream-to=origin/main", "work")
        self.recorded()
        self.land()
        real_git = gitio.git

        def flaky(cwd, *args, **kwargs):
            if args[:2] == ("branch", "--unset-upstream"):
                raise PodError("git_failed", "cannot unset upstream")
            return real_git(cwd, *args, **kwargs)

        with patch.object(gitio, "git", side_effect=flaky):
            ended = self.drop()["ended"]
        self.assertIn("upstream not unset", ended["upstream"])
        self.assertIn("cannot unset upstream", ended["upstream"])
        self.assertEqual(ended["branch"], "work deleted on GitHub")
        self.assertIsNone(self.locked())
