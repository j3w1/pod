"""What ends with an objective: the lock on its folder, its issue and its GitHub branch."""

import contextlib
from datetime import datetime, timedelta
import errno
import fcntl
import hashlib
import io
from itertools import product
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch

from pod import cli, commands, ending, github, gitio, log, orca
from pod.errors import PodError
from pod.state import fold
from tests.core.support import CoreCase, ROUTES, SLUG

ON = ROUTES + "merge_authorization: coordinator\nclose_out: true\n"
OFF = ROUTES + "merge_authorization: coordinator\n"
BODY = "## Proof of Done\n- [ ] it works\n"
LOCK = "Pod job open"
FINISH = "pod record --finish --objective issue-5"
EMPTY = {"schema": "pod-endings/v1", "done": [], "due": [], "held": []}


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

    def failed(self, ended, step="issue", error="other", code=1):
        row, = ended["failed"]
        self.assertEqual((row["step"], row["error_class"], row.get("exit_code")), (step, error, code))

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
        checkout_lock = log.checkout_lock

        @contextlib.contextmanager
        def before_release(folder):
            with patch.object(log, "checkout_lock", checkout_lock):
                commands.open_(self.repo, text="second", objective="two")
            with checkout_lock(folder):
                yield

        with patch.object(log, "checkout_lock", side_effect=before_release):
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
        self.write_routes(ON)
        with patch.object(github, "gh", side_effect=AssertionError("GitHub")), patch.object(
                gitio, "fetch", side_effect=AssertionError("fetch")):
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
        self.assertEqual((self.issue_state(), bool(self.on_github())), ("OPEN", True))

    def test_a_reopened_investigation_releases_its_new_lock(self):
        self.pod("open", "--text", "Investigate", "--no-delivery", "-o", "look")
        self.pod("record", "--met", "c1", "--why", "seen")
        self.assertIsNone(self.locked())
        self.pod("record", "--add-criterion", "Look again")
        self.assertEqual(self.locked(), LOCK)
        self.pod("record", "--met", "c2", "--why", "seen again")
        self.assertIsNone(self.locked())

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

    def test_status_fetching_staging_cannot_supply_the_main_ending_commit(self):
        work = self.recorded()
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/staging")
        self.pod("open", "--text", "Stage", "-o", "stage", "--target", "staging")
        git, fetched = gitio.git, []

        def interleave(root, *args, **kwargs):
            done = git(root, *args, **kwargs)
            if args[0] == "fetch":
                fetched.append(args[-1])
                if len(fetched) == 1:
                    self.assertEqual(self.pod("status", "-o", "stage")["target"], "staging")
            return done

        with patch.object(gitio, "git", side_effect=interleave):
            self.assertIn("not_landed", self.drop()["ended"])
        self.assertEqual(len(fetched), 2)
        self.assertIn("main", fetched[0])
        self.assertIn("staging", fetched[1])
        self.assertFalse(fold(self.entries("issue-5")).merges())
        self.assertEqual(self.on_github("staging"), work)
        self.assert_untouched()

    def test_fetch_does_not_follow_a_configured_refspec_into_a_checked_out_branch(self):
        main = self.git(self.main, "rev-parse", "HEAD")
        work = self.recorded()
        self.land()
        self.git(self.repo, "config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
        self.assertEqual(gitio.fetch(self.repo, "origin", "main"), work)
        self.assertEqual(self.git(self.main, "rev-parse", "HEAD"), main)
        self.git(self.repo, "symbolic-ref", "refs/remotes/origin/main", "refs/heads/main")
        self.assertIsNone(gitio.fetch(self.repo, "origin", "main"))
        self.assertEqual(self.git(self.main, "rev-parse", "HEAD"), main)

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
        self.assertIn(FINISH, reply["next"])
        self.assertEqual((self.locked(), self.issue_state()), (LOCK, "OPEN"))
        (self.tmp / "away.git").rename(self.bare)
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

    def test_a_push_that_failed_releases_the_lock_and_the_next_run_deletes_the_branch(self):
        self.recorded()
        self.land()
        real = gitio.git

        def git(cwd, *args, **options):
            if args[0] == "push":
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: the connection was lost")
            return real(cwd, *args, **options)

        with patch.object(gitio, "git", side_effect=git):
            reply = self.drop()
        self.failed(reply["ended"], "branch", "unavailable", 128)
        self.assertNotIn("the connection was lost", json.dumps([reply, self.entries("issue-5")]))
        self.assertIn(FINISH, reply["next"])
        self.assertEqual((self.locked(), bool(self.on_github())), (None, True))
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")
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
        self.failed(ended, "branch", "refused", 1)
        self.assertEqual(self.pod("record", "--finish")["held"][0]["step"], "branch")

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
        self.pod("open", "--text", "PR base", "-o", "base")
        self.recorded("src/base.py", objective="base")
        self.land()
        self.pull_request(base="work")
        prs = self.gh()["prs"]
        prs["7"]["headRefName"] = "elsewhere"
        self.set_gh(prs=prs)
        self.assertIn("open pull request 7 uses it", self.drop("base")["ended"]["branch"])
        self.pod("open", "--text", "Unreadable PRs", "-o", "unreadable")
        self.recorded("src/unreadable.py", objective="unreadable")
        self.land()
        self.set_gh(fail=["pr list"])
        self.failed(self.drop("unreadable")["ended"], "branch")
        self.assertIsNone(self.locked())
        self.assertTrue(self.on_github())

    def test_the_branch_goes_with_the_last_open_objective_of_the_folder(self):
        self.recorded()
        self.pod("open", "--text", "The other half", "--objective", "two")
        self.recorded("src/b.py", objective="two")
        self.land()
        self.assertIn("acme--widgets/two still uses it or its folder", self.drop()["ended"]["branch"])
        self.assertTrue(self.on_github())
        self.assertEqual(self.drop("two")["ended"]["branch"], "work deleted on GitHub")
        self.assertIsNone(self.locked())
        before = self.entries("issue-5")
        with patch.object(gitio, "fetch", return_value=None) as fetch:
            self.drop()
        fetch.assert_not_called()
        self.assertEqual(self.entries("issue-5"), before)
        self.assertEqual(self.pod("record", "--finish"), EMPTY)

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

    def test_an_initial_title_does_not_claim_a_box_unticked_before_the_first_closure(self):
        self.issue(5, "T", "- [x] T\n")
        self.pod("open", "--issue", "5", "--no-delivery")
        head = self.commit({"src/a.py": "a\n"})
        self.pod("record", "--carried", "review", "--commit", head, "--paths", "src/a.py", "--verdict", "pass")
        self.land()
        self.change_issue(body="- [ ] T\n")
        result = self.pod("record", "--met", "c1", "--why", "seen")
        self.assertEqual(self.gh()["issues"]["5"]["body"], "- [ ] T\n")
        self.assert_open(result["ended"]["issue"], "it has a box that is not ticked")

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
        with patch.object(github, "gh", side_effect=AssertionError("already settled")):
            self.drop()
            self.assertEqual(self.pod("record", "--finish", "-o", "issue-5"), EMPTY)
        self.assertEqual((self.issue_state(), self.gh()["closes"], len(self.gh()["comments"])), ("OPEN", 1, 1))

    def test_a_close_that_never_got_its_answer_counts_when_somebody_opened_the_issue_again(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        with patch.object(github, "close_issue", side_effect=PodError("gh_timeout", "no answer")):
            self.failed(self.drop()["ended"], error="unavailable", code=None)
        self.assert_open(self.drop()["ended"]["issue"], "Pod closed it before, or may have, and it is open")

    def test_a_nonzero_exit_after_a_real_close_cannot_close_a_reopened_issue(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        gh = github.gh

        def lose_reply(*args, **kwargs):
            done = gh(*args, **kwargs)
            if args[:2] == ("issue", "close"):
                done.returncode, done.stderr = 1, b"connection lost"
            return done

        with patch.object(github, "gh", side_effect=lose_reply):
            self.failed(self.drop()["ended"], error="unavailable")
        self.assertEqual(self.issue_state(), "CLOSED")
        self.change_issue(state="OPEN")
        issue, = self.pod("record", "--finish")["due"]
        with patch.object(log, "now", return_value=issue["next_at"]):
            self.assertEqual([row["step"] for row in self.pod("record", "--finish")["done"]], ["issue"])
        self.assertEqual((self.issue_state(), self.gh()["closes"]), ("OPEN", 1))

    def test_a_server_error_on_close_stays_doubtful_and_does_not_reclose_a_reopened_issue(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        self.set_gh(fail=["issue close"], stderr="HTTP 502: Bad Gateway")
        self.failed(self.drop()["ended"], error="unavailable")
        self.set_gh(fail=[])
        issue, = self.pod("record", "--finish")["due"]
        with patch.object(log, "now", return_value=issue["next_at"]):
            self.assertEqual([row["step"] for row in self.pod("record", "--finish")["done"]], ["issue"])
        self.assertEqual((self.issue_state(), self.gh().get("closes", 0)), ("OPEN", 0))

    def test_pods_own_tick_is_no_change_by_somebody_else_when_its_reply_was_lost(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        self.set_gh(lost=["issue edit"])
        self.failed(self.drop()["ended"])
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
            self.failed(self.drop()["ended"], error="unavailable", code=None)
        self.assertEqual(self.drop()["ended"]["issue"], "closed")
        self.assertEqual((len(self.gh()["comments"]), self.gh()["closes"]), (1, 1))

    def test_a_comment_or_a_close_that_failed_is_done_by_the_next_run_and_nothing_twice(self):
        self.set_gh(fail=["issue comment"])
        self.pod("open", "--issue", "5")
        self.recorded()
        self.land()
        self.failed(self.drop()["ended"])
        self.set_gh(fail=["issue close"], stderr="HTTP 403")
        self.failed(self.drop()["ended"], error="refused")
        self.assertEqual((self.locked(), bool(self.on_github())), (None, False))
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
        self.set_gh(fail=["issue close"], stderr="HTTP 403")
        reply = self.pod("deliver")
        self.assertEqual((reply["state"], reply["next"]), ("closed", f"run `{FINISH}` to finish"))
        self.assertIsNone(self.locked())
        self.set_gh(fail=[])
        self.assertEqual(self.pod("record", "--finish", "-o", "issue-5")["done"][0]["step"], "issue")
        state = self.gh()
        self.assertEqual((state["merges"], state["edits"], len(state["comments"]), state["closes"]), (1, 1, 1, 1))
        self.assertIsNone(self.locked())

    def test_deliver_retries_evidence_after_closing_with_the_preference_off(self):
        head = self.ready()
        self.write_routes(OFF)
        self.set_gh(fail=["issue comment"])
        self.assertEqual(self.pod("deliver")["issue_owed"], ["the evidence comment"])
        self.assertIsNone(self.locked())
        self.write_routes(ON)
        self.set_gh(fail=[])
        self.pod("deliver")
        comment, = self.gh()["comments"]
        self.assertIn("- it works (seen)", comment)
        self.assertEqual((self.gh()["edits"], self.issue_state(), self.on_github()), (1, "OPEN", head))

    def test_an_unreadable_issue_after_merge_does_not_prevent_release(self):
        head = self.ready()
        self.write_routes(OFF)
        self.set_gh(fail=["issue view"])
        result = self.pod("deliver")
        self.assertEqual((result["merged"], result["state"], self.locked()), (head, "closed", None))
        self.assertEqual(result["issue_owed"], ["the checklist edit", "the evidence comment"])
        self.assertIn("pod deliver", result["next"])
        self.set_gh(fail=[])
        self.pod("deliver")
        self.assertEqual((self.gh()["merges"], self.gh()["edits"], len(self.gh()["comments"])), (1, 1, 1))
        self.assertEqual((self.issue_state(), self.on_github()), ("OPEN", head))

    def test_only_real_closures_capture_the_preference(self):
        self.ready()
        self.write_routes(OFF)
        self.pod("deliver")
        self.write_routes(ON)
        self.recorded("src/next.py")
        self.pull_request()
        self.set_gh(fail=["pr merge"])
        self.assertEqual(self.pod("deliver", code=2)["code"], "merge_refused")
        self.pod("record", "--note", "still closed")
        self.assertEqual([e["close_out"] for e in self.entries("issue-5") if "close_out" in e], [False])
        self.set_gh(fail=[])
        self.pod("deliver")
        self.write_routes(OFF)
        self.pod("record", "--add-criterion", "again")
        self.pod("record", "--drop-criterion", "c2", "--why", "not needed")
        self.write_routes(ON)
        self.pod("record", "--met", "c2", "--why", "seen")
        self.drop()
        state = fold(self.entries("issue-5"))
        self.assertEqual([(state.entries[n]["kind"], state.entries[n]["close_out"]) for n in ending.closures(state)],
                         [("effect", False), ("effect", True), ("criterion", False)])
        self.assertEqual(sum("close_out" in e for e in state.entries), 3)

    def test_observing_a_merge_after_a_closing_criterion_keeps_the_first_decision(self):
        self.pod("open", "--issue", "5", "--no-delivery")
        head = self.commit({"file": "work"})
        self.land()
        self.pod("record", "--met", "c1", "--why", "seen", "--carried", "review", "--commit", head,
                 "--paths", "file", "--verdict", "pass")
        state = fold(self.entries("issue-5"))
        n, = ending.closures(state)
        self.assertIs(state.entries[n]["close_out"], True)
        self.assertTrue(state.merges())
        self.assertIsNone(self.locked())
        self.assertEqual(self.pod("record", "--finish"), EMPTY)
        self.write_routes(OFF)
        self.pod("record", "--add-criterion", "more evidence")
        self.pod("record", "--met", "c2", "--why", "confirmed")
        self.pod("deliver")
        self.assertIn("- more evidence (confirmed)", self.gh()["comments"][-1])

    def test_an_interrupted_merge_observation_keeps_the_job_closed_for_both_retries(self):
        self.pod("open", "--issue", "5", "--no-delivery")
        head = self.commit({"file": "work"})
        self.land()
        with patch.object(github, "issue", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.pod("record", "--met", "c1", "--why", "seen", "--carried", "review", "--commit", head,
                     "--paths", "file", "--verdict", "pass")
        path = log.path("acme--widgets", "issue-5")
        merge, = fold(log.read(path)).merges()
        self.assertEqual(merge["intent"]["performed_by"], "another party")
        lines = path.read_bytes().splitlines(keepends=True)
        n = merge["outcome"]["n"]
        prefix = b"".join(lines[:n]) + lines[n][:20]
        for selector in ((), ("-o", "issue-5")):
            with self.subTest(selector=selector):
                path.write_bytes(prefix)
                self.issue(5, "Make the widget", BODY)
                ending._lock(self.repo, [str(self.repo)], take=True)
                result = self.pod("record", "--finish", *selector)
                self.assertIn("issue", [row["step"] for row in result["done"]])
                state = fold(log.read(path))
                self.assertTrue(any(state.merged(effect) for effect in state.merges()))
                self.assertEqual((state.closed, self.issue_state(), self.locked()), (True, "CLOSED", None))

    def test_turning_off_close_out_hides_a_failed_close_until_enabled_again(self):
        self.ready()
        self.set_gh(fail=["issue close"], stderr="HTTP 403")
        self.failed(self.pod("deliver")["ended"], error="refused")
        self.assertIsNone(self.locked())
        before = self.entries("issue-5")
        self.write_routes(OFF)
        with patch.object(github, "gh", side_effect=AssertionError("GitHub")):
            status = self.pod("status")
            self.assertNotIn("endings", status)
            self.assertNotIn("next", status)
            self.assertEqual(commands.now(self.repo, "issue-5", {}), "closed")
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
            self.assertEqual(self.pod("record", "--finish", "-o", "issue-5"), EMPTY)
        self.assertEqual(self.entries("issue-5"), before)
        self.write_routes(ON)
        self.set_gh(fail=[])
        self.assertEqual(self.pod("status")["endings"]["held"][0]["step"], "issue")
        self.assertIn(FINISH, commands.now(self.repo, "issue-5", {}))
        self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual(self.issue_state(), "CLOSED")

    def deliver_with_dropped_box(self):
        self.issue(5, "Make the widget", BODY + "- [ ] it runs\n")
        self.ready()
        self.pod("record", "--drop-criterion", "c2", "--why", "not yet")
        self.assertIn("c2 not met", self.pod("deliver")["ended"]["issue"])
        self.assertEqual(self.issue_state(), "OPEN")

    def test_meeting_a_dropped_box_finishes_a_skipped_issue_immediately(self):
        self.deliver_with_dropped_box()
        result = self.pod("record", "--met", "c2", "--why", "seen")
        self.assertEqual((result["ended"]["issue"], result["now"]), ("closed", "closed"))
        self.assertEqual((self.issue_state(), self.gh()["edits"], len(self.gh()["comments"])), ("CLOSED", 2, 2))

    def test_a_skip_after_new_proof_waits_for_a_named_retry(self):
        self.deliver_with_dropped_box()
        self.commit({"src/new.py": "more\n"})
        result = self.pod("record", "--met", "c2", "--why", "seen")
        self.assertIn("not touched", result["ended"]["issue"])
        self.assertIn(FINISH, result["now"])
        before = self.entries("issue-5")
        with (patch.object(gitio, "fetch", side_effect=AssertionError("fetch")),
              patch.object(gitio, "remote_branch", side_effect=AssertionError("ls-remote")),
              patch.object(github, "gh", side_effect=AssertionError("gh"))):
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
        self.assertEqual(self.entries("issue-5"), before)
        self.land()
        self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual((self.issue_state(), len(self.gh()["comments"])), ("CLOSED", 2))

    def test_new_proof_after_a_skip_is_retryable_even_if_the_first_attempt_is_interrupted(self):
        self.deliver_with_dropped_box()
        with patch.object(ending, "finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.pod("record", "--met", "c2", "--why", "seen")
        self.assertEqual(self.pod("status")["next"], FINISH)
        self.assertIn(FINISH, commands.now(self.repo, "issue-5", {}))
        self.pod("record", "--finish")
        self.assertEqual(self.issue_state(), "CLOSED")

    def test_failed_update_after_meeting_a_dropped_box_directs_to_a_working_retry(self):
        self.deliver_with_dropped_box()
        self.set_gh(fail=["issue edit"])
        result = self.pod("record", "--met", "c2", "--why", "seen")
        self.failed(result["ended"])
        self.assertIn(FINISH, result["now"])
        self.assertEqual(self.pod("status")["next"], FINISH)
        self.set_gh(fail=[])
        self.assertEqual(self.pod(*FINISH.split()[1:])["done"][0]["step"], "issue")
        self.assertEqual((self.issue_state(), len(self.gh()["comments"])), ("CLOSED", 2))

    def test_reopened_boxes_are_ticked_even_when_one_is_reported_before_closure(self):
        extra = "- [x] it runs\n- [x] it stops\n"
        self.issue(5, "Make the widget", BODY + extra)
        self.ready()
        self.pod("deliver")
        first = BODY.replace("[ ]", "[x]")
        self.change_issue(state="OPEN", body=first + extra.replace("[x]", "[ ]"))
        self.pod("record", "--add-criterion", "it runs", "--add-criterion", "it stops")
        self.pod("record", "--met", "c2", "--why", "ran")
        self.assertEqual(self.pod("deliver")["state"], "open")
        self.pod("record", "--met", "c3", "--why", "stopped")
        self.assertEqual(self.gh()["issues"]["5"]["body"], first + extra)
        lines = [line for comment in self.gh()["comments"] for line in comment.splitlines() if line.startswith("- ")]
        self.assertEqual(lines, ["- it works (seen)", "- it runs (ran)", "- it stops (stopped)"])

    def test_reopening_after_delivery_without_close_out_ticks_the_added_box(self):
        self.write_routes(OFF)
        self.issue(5, "Make the widget", BODY + "- [x] it runs\n")
        self.ready()
        self.pod("deliver")
        self.write_routes(ON)
        first = BODY.replace("[ ]", "[x]")
        self.change_issue(body=first + "- [ ] it runs\n")
        self.pod("record", "--add-criterion", "it runs")
        self.pod("record", "--met", "c2", "--why", "ran")
        self.assertEqual(self.gh()["issues"]["5"]["body"], first + "- [x] it runs\n")
        self.assertEqual([text.splitlines()[-1] for text in self.gh()["comments"]], ["- it works (seen)", "- it runs (ran)"])
        self.assertEqual(self.issue_state(), "CLOSED")

    def test_a_comment_without_a_tick_intent_does_not_hide_a_newly_unchecked_box(self):
        self.issue(5, "Make the widget", BODY + "- [x] it runs\n")
        self.ready()
        self.pod("deliver")
        self.change_issue(state="OPEN")
        self.pod("record", "--add-criterion", "it runs", "--add-criterion", "more")
        self.pod("record", "--met", "c2", "--why", "ran")
        self.pod("deliver")
        comments = self.gh()["comments"]
        self.assertIn("- it runs (ran)", comments[-1])
        first = BODY.replace("[ ]", "[x]")
        self.change_issue(body=first + "- [ ] it runs\n")
        self.pod("record", "--drop-criterion", "c3", "--why", "not needed")
        self.assertEqual(self.gh()["issues"]["5"]["body"], first + "- [x] it runs\n")
        self.assertEqual(self.gh()["comments"], comments)

    def test_reopening_after_delivery_updates_only_the_new_criterion(self):
        self.issue(5, "Make the widget", BODY + "- [x] it runs\n")
        self.ready()
        self.pod("deliver")
        self.assertIsNone(self.locked())
        self.change_issue(state="OPEN", body=BODY.replace("[ ]", "[x]") + "- [ ] it runs\n")
        self.pod("record", "--add-criterion", "it runs")
        self.assertEqual(self.locked(), LOCK)
        again = self.pod("record", "--met", "c2", "--why", "ran it")
        self.assertIn("Pod closed it before, or may have, and it is open", again["ended"]["issue"])
        self.assertEqual(self.issue_state(), "OPEN")
        self.assertIsNone(self.locked())
        with patch.object(github, "gh", side_effect=AssertionError("settled")):
            self.pod("record", "--note", "done")
            self.pod("deliver")
        gh = self.gh()
        self.assertEqual((gh["edits"], gh["closes"], len(gh["comments"])), (2, 1, 2))
        self.assertEqual(gh["issues"]["5"]["body"], BODY.replace("[ ]", "[x]") + "- [x] it runs\n")
        self.assertEqual([text.splitlines()[-1] for text in gh["comments"]], ["- it works (seen)", "- it runs (ran it)"])
        self.assertNotIn("it works", gh["comments"][1])

    def test_a_lost_reply_to_the_comment_posts_no_second_one_in_the_same_delivery(self):
        self.ready()
        self.set_gh(lost=["issue comment"])
        self.assertEqual(self.pod("deliver")["ended"]["issue"], "closed")
        self.assertEqual((len(self.gh()["comments"]), self.gh()["closes"]), (1, 1))

    def test_the_command_that_finishes_names_its_own_objective_when_another_is_open_in_the_folder(self):
        self.ready()
        self.pod("open", "--text", "The next thing", "--objective", "two")
        self.set_gh(fail=["issue close"], stderr="HTTP 403")
        reply = self.pod("deliver", "-o", "issue-5")
        self.assertIn(FINISH, reply["next"])
        self.set_gh(fail=[])
        self.assertEqual(self.pod("record", "--finish", "-o", "issue-5")["done"][0]["step"], "issue")
        self.assertEqual((self.issue_state(), self.locked(), bool(self.on_github())), ("CLOSED", LOCK, True))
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
        self.assertEqual((set(reply), reply["schema"]), ({"schema", "objectives", "unreadable", "endings"}, "pod-landed/v1"))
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
        self.failed(reply["ended"], "target", "target_unreadable", 128)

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


class FinishTests(EndingCase):
    def landed_job(self):
        self.pod("open", "--issue", "5")
        head = self.recorded()
        self.land()
        return head

    @contextlib.contextmanager
    def local_only(self):
        with (patch.object(gitio, "fetch", side_effect=AssertionError("fetch")),
              patch.object(gitio, "remote_branch", side_effect=AssertionError("ls-remote")),
              patch.object(github, "gh", side_effect=AssertionError("gh")),
              patch.object(orca, "call", side_effect=AssertionError("orca"))):
            yield

    def test_unmarked_job_checks_only_a_free_lock_and_never_ends_remote_work(self):
        head = self.landed_job()
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            writer.append({"kind": "objective", "dropped": True})
        with patch.object(gitio, "fetch", return_value=None):
            result = self.pod("record", "--finish")
        self.assertEqual((result["due"][0]["step"], self.locked()), ("target", LOCK))
        with (patch.object(github, "gh", side_effect=AssertionError("gh")),
              patch.object(gitio, "remote_branch", side_effect=AssertionError("branch"))):
            self.assert_released(self.pod("record", "--finish", "-o", "issue-5"))
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
            self.assertEqual(self.pod("record", "--finish", "-o", "issue-5")["done"], [])
        self.assertEqual((self.issue_state(), self.on_github()), ("OPEN", head))
        self.assertFalse(any(e.get("step") in ("branch", "issue") for e in self.entries("issue-5")))

    def unmarked_target_with_sibling(self, sibling):
        self.pod("open", "--text", "Other work", "-o", sibling)
        self.landed_job()
        self.drop(sibling)
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            writer.append({"kind": "objective", "dropped": True})
        with patch.object(gitio, "fetch", return_value=None):
            paused = self.pod("record", "--finish", "-o", "issue-5")
        target, = paused["due"]
        self.assertEqual((target["step"], target["error_class"]), ("target", "target_unreadable"))
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish"), paused)
            self.assertEqual(self.pod("status", "--all", "--landed")["endings"], paused)
        self.assertIn("issue-5", self.drop(sibling)["ended"]["lock"][0])
        self.assertEqual(self.locked(), LOCK)
        with patch.object(log, "now", return_value=target["next_at"]):
            self.assert_released(self.pod("record", "--finish"))

    def test_an_unmarked_target_in_backoff_holds_against_an_earlier_sibling(self):
        self.unmarked_target_with_sibling("a")

    def test_an_unmarked_target_in_backoff_holds_against_a_later_sibling(self):
        self.unmarked_target_with_sibling("z")

    def test_landed_status_leaves_an_expired_overlay_in_the_preference_file(self):
        text = ON + (
            "profiles:\n  build-fast: implement codex/sol/high\n"
            "overlays:\n  - name: temporary\n    kind: profile\n    scope: host\n"
            "    until: time:2001-01-02T00:00:00Z\n    words: switch\n    set_by: owner\n"
            "    set_at: 2001-01-01T00:00:00Z\n    change:\n      build-fast: claude/opus/high\n"
        )
        config = self.write_routes(text)
        self.assertTrue(ending._Scan().on)
        self.assertEqual(self.pod("status", "--all", "--landed")["endings"], EMPTY)
        self.assertEqual(config.read_text(), text)

    def test_unreadable_listing_on_repeat_drop_cannot_create_target_debt(self):
        self.landed_job()
        self.pod("open", "--text", "second", "-o", "second")
        self.drop()
        self.drop("second")
        before = self.entries("issue-5")
        with self.local_only(), patch.object(gitio, "worktrees", return_value=None):
            self.drop()
            self.assertEqual(self.pod("record", "--finish")["held"][0]["reason"], "lock state unknown")
        self.assertEqual(self.entries("issue-5"), before)
        self.assertEqual(self.pod("record", "--finish"), EMPTY)

    def test_interrupted_release_reports_unknown_without_authorizing_an_unlock(self):
        self.landed_job()
        with patch.object(ending, "release", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.drop()
        with self.local_only(), patch.object(gitio, "worktrees", side_effect=PodError("git_unavailable", "timeout")):
            status = self.pod("status", "--all", "--landed")["endings"]
            self.assertEqual(status["held"][0]["reason"], "lock state unknown")
            self.assertEqual(self.pod("record", "--finish", "-o", "issue-5"), status)
        self.assertEqual(self.locked(), LOCK)
        with self.local_only():
            self.assert_released(self.pod("record", "--finish"))

    def test_off_closure_shared_with_another_job_stays_local_even_after_unlock_failure(self):
        head = self.landed_job()
        self.pod("open", "--text", "second", "-o", "second")
        self.write_routes(OFF)
        self.drop()
        self.assertEqual(self.locked(), LOCK)
        self.write_routes(ON)
        with patch.object(ending, "_lock", side_effect=OSError()):
            self.failed(self.drop("second")["ended"], "lock", "unavailable", None)
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish")["done"], [])
            self.assert_released(self.pod("record", "--finish", "-o", "issue-5"))
        self.assertEqual((self.issue_state(), self.on_github()), ("OPEN", head))

    def test_first_decision_holds_from_the_closing_line_even_when_disabled_later(self):
        self.landed_job()
        self.pod("open", "--text", "second", "-o", "second")
        with patch.object(ending, "finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.drop()
        path = log.path("acme--widgets", "issue-5")
        entries = log.read(path)
        closing, = [e for e in entries if e.get("dropped")]
        self.assertIs(closing["close_out"], True)
        path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:closing["n"] + 1]) + b'{"kind":')
        self.drop("second")
        self.assertEqual(self.locked(), LOCK)
        with patch.object(gitio, "fetch", return_value=None):
            self.pod("record", "--finish", "-o", "issue-5")
        self.write_routes(OFF)
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
            self.assertEqual(self.pod("record", "--finish", "-o", "issue-5"), EMPTY)
            self.assertNotIn("next", self.pod("status", "-o", "issue-5"))
            self.assertEqual(commands.now(self.repo, "issue-5", {}), "dropped")
        self.assertEqual(self.locked(), LOCK)
        self.write_routes(ON)
        self.assert_released(self.pod("record", "--finish", "-o", "issue-5"))

    def test_tip_timeout_cannot_use_a_recorded_merge_as_if_the_branch_were_absent(self):
        head = self.landed_job()
        self.pull_request(state="MERGED")
        git = gitio.git

        def timeout(root, *args, **kwargs):
            if args[0] == "rev-parse" and args[-1].startswith("refs/heads/work"):
                raise PodError("git_unavailable", "timeout")
            return git(root, *args, **kwargs)

        with patch.object(gitio, "git", side_effect=timeout):
            result = self.pod("deliver")
        failure, = result["ended"]["failed"]
        self.assertEqual((failure["step"], failure["exit_code"], self.locked()), ("target", None, LOCK))
        self.assertEqual((self.on_github(), self.issue_state()), (head, "OPEN"))
        self.git(self.repo, "switch", "--detach")
        self.git(self.repo, "branch", "-D", "work")
        self.assert_released(self.pod("record", "--finish", "-o", "issue-5"))

    def test_second_tip_read_timing_out_leaves_tracking_due_but_unlocks(self):
        head = self.landed_job()
        git, reads = gitio.git, 0

        def timeout(root, *args, **kwargs):
            nonlocal reads
            if args[0] == "rev-parse" and args[-1].startswith("refs/heads/work"):
                reads += 1
                if reads == 2:
                    raise PodError("git_unavailable", "timeout")
            return git(root, *args, **kwargs)

        with patch.object(gitio, "git", side_effect=timeout):
            self.failed(self.drop()["ended"], "branch", "unavailable", None)
        self.assertEqual((self.issue_state(), self.on_github(), self.locked()), ("CLOSED", head, None))
        self.assertEqual(self.pod("record", "--finish")["due"][0]["step"], "branch")
        self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")
        self.assertFalse(self.on_github())

    def test_unreadable_upstream_and_incomplete_remote_listing_keep_the_branch_due(self):
        head = self.landed_job()
        run = subprocess.run

        def incomplete(args, **kwargs):
            if args[:2] == ["git", "for-each-ref"]:
                return subprocess.CompletedProcess(args, 128, b"", b"fatal")
            return run(args, **kwargs)

        with patch.object(subprocess, "run", side_effect=incomplete):
            self.failed(self.drop()["ended"], "branch", "other", 128)
        with patch.object(gitio, "_text", return_value="ref: refs/heads/main\tHEAD\npartial"):
            self.failed(self.drop()["ended"], "branch", "unavailable", None)
        self.assertEqual((self.on_github(), self.locked()), (head, None))

    def test_truncated_worktree_listing_cannot_settle_an_unlock(self):
        self.pod("open", "--text", "work", "-o", "folder")
        git = gitio.git

        def truncate(root, *args, **kwargs):
            done = git(root, *args, **kwargs)
            if args[:2] == ("worktree", "list"):
                done.stdout = done.stdout[:-1]
            return done

        with patch.object(gitio, "git", side_effect=truncate):
            self.drop("folder")
            row, = self.pod("record", "--finish")["held"]
            self.assertEqual(row["reason"], "lock state unknown")
        self.assertEqual(self.locked(), LOCK)

    def test_fatal_ancestry_or_merge_tree_read_keeps_the_lock_and_the_exit(self):
        self.pod("open", "--issue", "5")
        self.recorded()
        git = gitio.git

        def fatal(root, *args, **kwargs):
            if args[0] == operation:
                return subprocess.CompletedProcess(args, 128, b"", b"fatal")
            return git(root, *args, **kwargs)

        for operation in ("merge-base", "merge-tree"):
            with patch.object(gitio, "git", side_effect=fatal):
                result = self.drop()
            failure, = result["ended"]["failed"]
            self.assertEqual((failure["step"], failure["exit_code"], self.locked()), ("target", 128, LOCK))

    def test_a_write_guard_is_held_while_local_tracking_deletion_and_unlock_finish(self):
        self.landed_job()
        self.git(self.repo, "branch", "--set-upstream-to=origin/main", "work")
        self.change_issue(body=BODY + "private input\n")
        self.set_gh(fail=["issue comment"], exit_code=2, stderr="private diagnostic\n")
        reply = self.drop()
        self.failed(reply["ended"], error="write_guard", code=2)
        self.assertEqual((self.locked(), self.on_github()), (None, ""))
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")
        self.assertNotEqual(gitio.git(self.repo, "config", "--get", "branch.work.merge", check=False).returncode, 0)
        before = self.entries("issue-5")
        self.assertNotIn("private", json.dumps([reply, before]))
        with self.local_only():
            listed = self.pod("status", "--all", "--landed")["endings"]
            self.assertEqual(self.pod("record", "--finish"), listed)
            self.assertEqual(self.pod("status", "--all").keys(), {"schema", "objectives", "coordinator_refusals"})
            status = self.pod("status", "-o", "issue-5")
            self.assertEqual((status["next"], status["endings"]), (FINISH, listed))
            self.assertIn(FINISH, commands.now(self.repo, "issue-5", {}))
        self.assertEqual(before, self.entries("issue-5"))
        self.assertEqual(listed, {**EMPTY, "held": [{"objective": "issue-5", "repository": SLUG, "step": "issue",
                                                     "reason": "write guard", "exit_code": 2, "error_class": "write_guard"}]})
        self.set_gh(fail=[])
        self.assertEqual(self.pod("record", "--finish", "-o", "issue-5", cwd=self.main)["done"],
                         [{"objective": "issue-5", "repository": SLUG, "step": "issue"}])
        self.assertEqual(self.issue_state(), "OPEN")   # changed text stays open and the step is done
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish"), EMPTY)

    def test_safe_classes_and_write_result_truth(self):
        for code, message, expected in (
            (2, "guard", "write_guard"), (2, "Unreadable file, object or malformed privacy input. Nothing sent.", "could_not_check"),
            (1, "HTTP 403", "refused"), (1, "HTTP 422", "refused"), (1, "HTTP 404: not found", "other"),
            (1, "HTTP 429", "unavailable"), (1, "HTTP 503", "unavailable"), (1, "network unreachable", "unavailable"),
            (1, "secondary rate limit (HTTP 403)", "unavailable"), (1, "HTTP 403: abuse detection", "unavailable"),
            (1, "HTTP 403 Forbidden (https://api.github.com/repos/acme/abuse-reports/issues/5)", "refused"),
            (1, "HTTP 404: Not Found (https://api.github.com/repos/acme/widgets/issues/403/comments)", "other"),
            (1, "HTTP 404: Not Found (https://api.github.com/repos/acme/widgets/issues/547/comments)", "other"),
            (1, "Resource not accessible by integration", "refused"), (1, "Unprocessable Entity", "refused"),
            (1, "status: 422", "refused"), (1, "HTTP status 500", "unavailable"),
        ):
            with self.subTest(message=message):
                self.set_gh(fail=["issue edit", "issue comment", "issue close"], exit_code=code, stderr=message)
                for result in (github.edit_issue(SLUG, 5, "body"), github.comment_issue(SLUG, 5, "text"), github.close_issue(SLUG, 5)):
                    self.assertFalse(result)
                    self.assertEqual((result.ok, result.error_class, result.exit_code), (False, expected, code))
        with patch("subprocess.run", side_effect=FileNotFoundError()):
            self.assertEqual(github.close_issue(SLUG, 5).error_class, "unavailable")

    def test_rate_limited_issue_is_due_but_integration_refusal_is_held(self):
        self.landed_job()
        self.set_gh(fail=["issue close"], stderr="HTTP 403: API rate limit exceeded")
        self.failed(self.drop()["ended"], error="unavailable")
        self.assertEqual(self.pod("record", "--finish")["due"][0]["step"], "issue")
        self.set_gh(stderr="Resource not accessible by integration")
        held, = self.pod("record", "--finish", "-o", "issue-5")["held"]
        self.assertEqual(held["error_class"], "refused")

    def test_open_names_the_unreadable_issue_and_explains_why(self):
        self.set_gh(fail=["issue view"], stderr="gh: issue not found")
        refused = self.pod("open", "--issue", "5", code=2)
        self.assertEqual(refused["message"], f"Issue {SLUG}#5 could not be read: gh: issue not found")

    def test_readback_failure_does_not_lose_the_guard_or_the_update_outcome(self):
        self.landed_job()
        first = github.issue(SLUG, 5)
        with (patch.object(github, "issue", side_effect=[first, PodError("github_unavailable", "network")]),
              patch.object(github, "edit_issue", return_value=github.WriteResult(False, 2, "write_guard", "write guard")),
              patch.object(github, "comment_issue", return_value=github.WriteResult(False, 1, "other"))):
            self.failed(self.drop()["ended"], error="write_guard", code=2)
        outcome, = [e for e in self.entries("issue-5") if e.get("effect") == "issue_update" and e["phase"] == "outcome"]
        self.assertEqual((outcome["ticked"], outcome["commented"]), ([], []))
        self.assertEqual(self.pod("record", "--finish")["held"][0]["error_class"], "write_guard")

    def test_git_subprocess_failure_keeps_the_exit_but_no_diagnostic(self):
        self.landed_job()
        run = subprocess.run

        def fail_remote(args, **options):
            if args[:2] == ["git", "ls-remote"]:
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: private network error")
            return run(args, **options)

        with patch.object(subprocess, "run", side_effect=fail_remote):
            self.failed(self.drop()["ended"], "branch", "unavailable", 128)
        self.assertEqual(self.pod("record", "--finish")["due"][0]["exit_code"], 128)
        self.assertNotIn("private network error", json.dumps(self.entries("issue-5")))

    def test_open_during_the_pr_read_prevents_the_delete(self):
        head = self.landed_job()
        requests = github.requests_on

        def before_push(*args):
            result = requests(*args)
            self.pod("open", "--text", "Further changes", "-o", "next")
            return result

        with patch.object(github, "requests_on", side_effect=before_push):
            self.assertIn("acme--widgets/next", self.drop()["ended"]["branch"])
        self.assertEqual((self.on_github(), self.locked()), (head, LOCK))
        branch, = [e for e in self.entries("issue-5") if e.get("step") == "branch" and e["phase"] == "outcome"]
        self.assertEqual(branch["status"], "skipped")

    def test_delete_push_holds_the_checkout_lock(self):
        self.landed_job()
        git, flock, pushes = gitio.git, fcntl.flock, []

        def intercept(root, *args, **options):
            if args[0] == "push":
                pushes.append(args)
                with patch.object(fcntl, "flock", side_effect=lambda fd, op: flock(fd, op | fcntl.LOCK_NB)):
                    with log.rebind_lock():
                        pass
                    with self.assertRaises(BlockingIOError), log.checkout_lock(self.repo):
                        pass
            return git(root, *args, **options)

        with patch.object(gitio, "git", side_effect=intercept):
            self.drop()
        self.assertEqual(len(pushes), 1)

    def closed_sibling(self):
        other = self.worktree("other")
        self.sits_in(other)
        self.pod("open", "--text", "investigate", "--no-delivery", "-o", "sibling", "--target", "work", cwd=other)
        self.pod("record", "--met", "c1", "--why", "seen", cwd=other)
        return other

    def test_delete_push_excludes_opens_and_reopens_in_other_linked_checkouts(self):
        self.landed_job()
        other = self.closed_sibling()
        self.pod("open", "--text", "another", "-o", "another", cwd=other)
        git, flock = gitio.git, fcntl.flock

        def intercept(root, *args, **options):
            if args[0] == "push":
                with patch.object(fcntl, "flock", side_effect=lambda fd, op: flock(fd, op | fcntl.LOCK_NB)):
                    with self.assertRaises(BlockingIOError):
                        commands.open_(other, text="next", objective="next", target="work")
                    with self.assertRaises(BlockingIOError):
                        commands.record(other, "sibling", add_criterion=["again"])
                    with self.assertRaises(BlockingIOError):
                        commands.record(other, "another", branch="work")
            return git(root, *args, **options)

        with patch.object(gitio, "git", side_effect=intercept):
            self.assertEqual(self.drop()["ended"]["branch"], "work deleted on GitHub")

    def test_other_checkout_claiming_the_target_before_delete_keeps_the_branch(self):
        head = self.landed_job()
        other = self.closed_sibling()
        requests = github.requests_on

        def before_delete(*args):
            result = requests(*args)
            self.pod("open", "--text", "next", "-o", "next", "--target", "work", cwd=other)
            self.pod("record", "-o", "sibling", "--add-criterion", "again", cwd=other)
            return result

        with patch.object(github, "requests_on", side_effect=before_delete):
            branch = self.drop()["ended"]["branch"]
        self.assertIn("acme--widgets/next", branch)
        self.assertIn("acme--widgets/sibling", branch)
        self.assertEqual(self.on_github(), head)
        outcome, = [e for e in self.entries("issue-5") if e.get("step") == "branch" and e["phase"] == "outcome"]
        self.assertEqual(outcome["status"], "skipped")

    def test_a_drop_during_the_first_target_fetch_keeps_the_shared_lock(self):
        self.landed_job()
        self.pod("open", "--text", "second", "-o", "second")

        def during_fetch(*args, **kwargs):
            commands.drop(self.repo, "second", why="finished")
            self.assertEqual(self.locked(), LOCK)
            return None

        with patch.object(gitio, "fetch", side_effect=during_fetch):
            self.failed(self.drop()["ended"], "target", "target_unreadable", None)
        intent, outcome = [e for e in self.entries("issue-5") if e.get("step") == "target"]
        self.assertEqual((intent["phase"], outcome["phase"], outcome["status"]), ("intent", "outcome", "failed"))
        self.assertEqual(self.locked(), LOCK)

    def test_a_drop_during_a_successful_first_target_fetch_releases_the_shared_lock(self):
        self.landed_job()
        self.pod("open", "--text", "second", "-o", "second")
        fetch = gitio.fetch

        def during_fetch(*args, **kwargs):
            commands.drop(self.repo, "second", why="finished")
            self.assertEqual(self.locked(), LOCK)
            return fetch(*args, **kwargs)

        with patch.object(gitio, "fetch", side_effect=during_fetch):
            self.assertEqual(self.drop()["ended"]["lock"], [f"{self.repo} unlocked"])
        self.assertIsNone(self.locked())

    def retry_during_sibling_drop(self, *selector):
        self.landed_job()
        self.pod("open", "--text", "second", "-o", "second")
        with patch.object(gitio, "fetch", return_value=None):
            self.failed(self.drop()["ended"], "target", "target_unreadable", None)
        target, = self.pod("status", "-o", "issue-5")["endings"]["due"]
        fetch = gitio.fetch

        def during_fetch(*args, **kwargs):
            commands.drop(self.repo, "second", why="finished")
            self.assertEqual(self.locked(), LOCK)
            return fetch(*args, **kwargs)

        with patch.object(log, "now", return_value=target["next_at"]), patch.object(gitio, "fetch", side_effect=during_fetch):
            return self.pod("record", "--finish", *selector)

    def assert_released(self, result):
        self.assertIsNone(self.locked())
        self.assertIn({"objective": "issue-5", "repository": SLUG, "step": "lock", "folder": 0}, result["done"])
        self.assertEqual((result["due"], result["held"]), ([], []))

    def test_a_drop_during_a_named_target_retry_releases_the_shared_lock(self):
        self.assert_released(self.retry_during_sibling_drop("-o", "issue-5"))

    def test_a_drop_during_an_automatic_target_retry_releases_the_shared_lock(self):
        self.assert_released(self.retry_during_sibling_drop())

    def test_an_issue_retry_does_not_claim_a_lock_already_returned(self):
        self.landed_job()
        self.set_gh(fail=["issue view"])
        self.failed(self.drop()["ended"])
        self.assertIsNone(self.locked())
        self.set_gh(fail=[])
        self.pod("open", "--text", "second", "-o", "second")
        self.assertEqual(self.locked(), LOCK)
        issue, = self.pod("status", "-o", "issue-5")["endings"]["due"]
        self.assertEqual(issue["step"], "issue")
        fetch = gitio.fetch

        def during_fetch(*args, **kwargs):
            dropped = commands.drop(self.repo, "second", why="finished")
            self.assertEqual(dropped["ended"]["lock"], [f"{self.repo} unlocked"])
            self.assertIsNone(self.locked())
            return fetch(*args, **kwargs)

        with patch.object(log, "now", return_value=issue["next_at"]), patch.object(gitio, "fetch", side_effect=during_fetch):
            result = self.pod("record", "--finish")
        self.assertEqual(result, {**EMPTY, "done": [{"objective": "issue-5", "repository": SLUG, "step": "issue"}]})
        self.assertEqual((self.issue_state(), self.locked()), ("CLOSED", None))
        self.assertFalse(any(e.get("step") == "lock" and "status" in e for e in self.entries("issue-5")))

    def test_shared_folder_across_target_attempts(self):
        for name in ("first", "second"):
            self.pod("open", "--text", name, "-o", name)
        work = self.commit({"work.txt": "change"})
        first, second = (log.path("acme--widgets", name) for name in ("first", "second"))
        opened = {path: path.read_bytes() for path in (first, second)}
        head = self.git(self.main, "rev-parse", "main")

        def attempt(ident, status):
            if status == "none":
                return []
            effect = {"kind": "effect", "effect": "ending", "step": "target", "id": ident}
            rows = [{**effect, "phase": "intent"}]
            if status != "intent":
                rows.append({**effect, "phase": "outcome", "status": status,
                             **({"error_class": "other"} if status == "failed" else {})})
            return rows

        def assert_after_drop():
            self.assertEqual(self.locked(), LOCK if protected else None)
            if protected:
                rows = ending.pending(primary, self.repo, fold(log.read(primary)))
                self.assertIn("target", [row["step"] for row in rows])

        def during_fetch(*args, **kwargs):
            if timing == "during":
                commands.drop(self.repo, sibling.stem, why="finished")
                assert_after_drop()
            return head

        for primary, prior, last, timing in product((first, second), (True, False), ("none", "intent", "failed", "done"),
                                                   ("open", "before", "during")):
            sibling = second if primary == first else first
            with self.subTest(primary=primary.stem, prior=prior, last=last, timing=timing):
                for path, data in opened.items():
                    path.write_bytes(data)
                ending._lock(self.repo, [str(self.repo)], take=True)
                self.reviewed(work, primary.stem)
                with log.writer(primary) as writer:
                    writer.append({"kind": "objective", "dropped": True, "close_out": True},
                                  *attempt("e1", "done" if prior else "none"), *attempt("e2", last))
                protected = not prior and last != "done"
                if timing == "before":
                    with log.writer(sibling) as writer:
                        ending.append_closing(writer, {"kind": "objective", "dropped": True})
                        planned = ending.pending(sibling, self.repo, fold(writer.entries))
                        self.assertEqual(any(row["step"] == "lock" for row in planned), not protected)
                        ending.finish(writer, sibling, self.repo)
                    assert_after_drop()
                due = (datetime.fromisoformat(log.now()) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
                with patch.object(log, "now", return_value=due), patch.object(gitio, "fetch", side_effect=during_fetch) as fetch:
                    result = ending.retry(self.repo, None)
                fetch.assert_called_once()
                self.assertEqual((result["due"], result["held"]), ([], []))
                self.assertEqual(self.locked(), LOCK if timing == "open" else None)

    def test_unlock_retries_never_fetch_and_share_one_failure_streak(self):
        self.landed_job()
        self.pod("open", "--text", "second", "-o", "second")
        self.drop("second")
        with patch.object(ending, "_lock", side_effect=PodError("git_failed", "unlock failed")):
            self.failed(self.drop()["ended"], "lock", "other", None)
            with self.local_only():
                first, = self.pod("record", "--finish")["due"]
                with patch.object(log, "now", return_value=first["next_at"]):
                    second, = self.pod("record", "--finish")["due"]
                self.assertEqual(datetime.fromisoformat(second["next_at"]), datetime.fromisoformat(first["next_at"]) + timedelta(hours=1))
                for name in ("second", "issue-5", "second"):
                    result = self.pod("record", "--finish", "-o", name)
                self.assertEqual(result["held"][0]["reason"], "five failures")
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish")["held"][0]["reason"], "five failures")
            self.assert_released(self.pod("record", "--finish", "-o", "issue-5"))

    def test_automatic_retry_honors_a_new_unlock_pause_from_a_sibling_ending_during_fetch(self):
        self.landed_job()
        self.set_gh(fail=["issue view"])
        self.failed(self.drop()["ended"])
        self.set_gh(fail=[])
        self.pod("open", "--text", "next", "-o", "next")
        issue, = self.pod("status", "-o", "issue-5")["endings"]["due"]
        fetch = gitio.fetch

        def during_fetch(*args, **kwargs):
            with patch.object(ending, "_lock", side_effect=OSError()):
                self.failed(self.drop("next")["ended"], "lock", "unavailable", None)
            return fetch(*args, **kwargs)

        with patch.object(log, "now", return_value=issue["next_at"]), patch.object(gitio, "fetch", side_effect=during_fetch):
            result = self.pod("record", "--finish")
        self.assertEqual([row["step"] for row in result["done"]], ["issue"])
        lock, = result["due"]
        self.assertEqual((lock["step"], self.locked()), ("lock", LOCK))
        with self.local_only(), patch.object(log, "now", return_value=lock["next_at"]):
            self.assert_released(self.pod("record", "--finish"))

    def test_reacquisition_after_confirmed_absence_starts_a_new_failure_streak(self):
        self.pod("open", "--text", "first", "-o", "first")
        with patch.object(ending, "_lock", side_effect=PodError("git_failed", "unlock failed")):
            for _ in range(5):
                self.drop("first")
        self.assertEqual(self.pod("record", "--finish")["held"][0]["reason"], "five failures")
        self.git(self.main, "worktree", "unlock", str(self.repo))
        self.assertEqual(self.pod("record", "--finish"), EMPTY)
        self.pod("open", "--text", "second", "-o", "second")
        with patch.object(ending, "_lock", side_effect=PodError("git_failed", "unlock failed")):
            self.drop("second")
        row, = self.pod("record", "--finish")["due"]
        failure, = [e for e in self.entries("second") if e.get("status") == "failed"]
        self.assertEqual(datetime.fromisoformat(row["next_at"]), datetime.fromisoformat(failure["at"]) + timedelta(minutes=10))

    def test_interrupted_target_fetch_keeps_the_lock_until_recovery(self):
        self.landed_job()
        self.pod("open", "--text", "second", "-o", "second")
        with patch.object(gitio, "fetch", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.drop()
        self.drop("second")
        self.assertEqual(self.locked(), LOCK)
        self.assertEqual([row["step"] for row in self.pod("status", "-o", "issue-5")["endings"]["due"]], ["target"])
        self.pod("record", "--finish")
        intent, outcome = [e for e in self.entries("issue-5") if e.get("step") == "target"]
        self.assertEqual((intent["id"], outcome["status"]), (outcome["id"], "done"))
        self.assertIsNone(self.locked())

    def test_two_target_recoveries_release_the_shared_lock_in_one_pass(self):
        self.pod("open", "--text", "second", "-o", "second")
        self.reviewed(self.landed_job(), "second")
        with patch.object(gitio, "fetch", return_value=None):
            for name in ("issue-5", "second"):
                self.failed(self.drop(name)["ended"], "target", "target_unreadable", None)
        self.assertEqual(self.locked(), LOCK)
        due = self.pod("status", "--all", "--landed")["endings"]["due"]
        with patch.object(log, "now", return_value=max(row["next_at"] for row in due)):
            result = self.pod("record", "--finish")
        self.assertCountEqual([row["objective"] for row in result["done"] if row["step"] == "target"], ["issue-5", "second"])
        self.assertEqual((result["due"], result["held"]), ([], []))
        self.assertIsNone(self.locked())

    def test_releasing_a_shared_lock_does_not_trigger_another_fetch_in_the_same_pass(self):
        self.pod("open", "--text", "first", "-o", "a")
        self.reviewed(self.landed_job(), "a")
        self.drop()
        before = self.entries("issue-5")
        self.assertFalse(any(e.get("step") == "lock" for e in before))
        with patch.object(gitio, "fetch", return_value=None):
            self.failed(self.drop("a")["ended"], "target", "target_unreadable", None)
        target, = self.pod("status", "-o", "a")["endings"]["due"]
        with (patch.object(log, "now", return_value=target["next_at"]),
              patch.object(gitio, "fetch", wraps=gitio.fetch) as fetch):
            result = self.pod("record", "--finish")
        fetch.assert_called_once()
        self.assertEqual({row["objective"] for row in result["done"]}, {"a"})
        self.assertEqual(self.entries("issue-5"), before)
        self.assertIsNone(self.locked())

    def test_an_older_job_cannot_release_a_shared_lock_during_target_backoff(self):
        self.pod("open", "--text", "first", "-o", "first")
        self.landed_job()
        self.drop("first")
        with patch.object(gitio, "fetch", return_value=None):
            self.failed(self.drop()["ended"], "target", "target_unreadable", None)
        with self.local_only():
            result = self.pod("record", "--finish")
            self.assertEqual(result["done"], [])
            target, = result["due"]
            self.assertEqual((target["objective"], target["step"]), ("issue-5", "target"))
        self.assertEqual(self.locked(), LOCK)
        self.assertIn("issue-5", self.drop("first")["ended"]["lock"][0])
        self.assertEqual(self.locked(), LOCK)
        with patch.object(log, "now", return_value=target["next_at"]):
            finished = self.pod("record", "--finish")
        self.assertEqual({row["step"] for row in finished["done"]}, {"target", "issue", "branch", "lock"})
        self.assertEqual((self.locked(), self.issue_state()), (None, "CLOSED"))

    def target_holding_unrecorded_folder(self, sibling):
        self.write_routes(OFF)
        self.landed_job()
        self.write_routes(ON)
        self.pod("open", "--text", sibling, "-o", sibling)
        self.drop(sibling)
        self.assertEqual(self.locked(), LOCK)

        def during_fetch(*args, **kwargs):
            commands.drop(self.repo, sibling, why="finished")
            self.assertEqual(self.locked(), LOCK)
            return None

        with patch.object(gitio, "fetch", side_effect=during_fetch):
            self.failed(self.drop()["ended"], "target", "target_unreadable", None)
        with self.local_only():
            result = self.pod("record", "--finish")
        self.assertEqual(result["done"], [])
        target, = result["due"]
        self.assertEqual((target["objective"], target["step"]), ("issue-5", "target"))
        self.assertEqual(self.locked(), LOCK)
        return target

    def test_a_job_opened_without_close_out_holds_the_shared_lock_until_the_target_recovers(self):
        target = self.target_holding_unrecorded_folder("second")
        with patch.object(log, "now", return_value=target["next_at"]):
            finished = self.pod("record", "--finish")
        self.assertIn({"objective": "second", "repository": SLUG, "step": "lock", "folder": 0}, finished["done"])
        self.assertIsNone(self.locked())

    def test_named_primary_only_recovery_can_release_a_recorded_siblings_lock(self):
        self.target_holding_unrecorded_folder("a")
        before = self.entries("a")
        result = self.pod("record", "--finish", "-o", "issue-5")
        self.assertIn({"objective": "issue-5", "repository": SLUG, "step": "lock"}, result["done"])
        self.assertEqual(self.entries("a"), before)
        self.assertIsNone(self.locked())

    def test_target_recovery_revisits_a_sibling_that_sorted_first(self):
        target = self.target_holding_unrecorded_folder("a")
        with patch.object(log, "now", return_value=target["next_at"]):
            result = self.pod("record", "--finish")
        self.assertIn({"objective": "a", "repository": SLUG, "step": "lock", "folder": 0}, result["done"])
        self.assertEqual((result["due"], result["held"], self.locked()), ([], [], None))

    def test_target_recovery_lists_an_earlier_sibling_when_time_runs_out(self):
        target = self.target_holding_unrecorded_folder("a")
        with patch.object(log, "now", return_value=target["next_at"]), patch.object(ending, "time") as clock:
            clock.monotonic.side_effect = [0, 0, 60]
            result = self.pod("record", "--finish")
        lock, = result["due"]
        self.assertEqual((lock["objective"], lock["step"], lock["folder"], self.locked()), ("a", "lock", 0, LOCK))
        with self.local_only():
            self.pod("record", "--finish")
        self.assertIsNone(self.locked())

    def issue_retry_during_drop(self, sibling):
        self.write_routes(OFF)
        self.landed_job()
        self.write_routes(ON)
        self.set_gh(fail=["issue view"])
        self.failed(self.drop()["ended"])
        self.set_gh(fail=[])
        self.assertFalse(fold(self.entries("issue-5")).objective.get("folders"))
        self.pod("open", "--text", sibling, "-o", sibling)
        issue, = self.pod("status", "-o", "issue-5")["endings"]["due"]
        fetch = gitio.fetch

        def during_fetch(*args, **kwargs):
            dropped = commands.drop(self.repo, sibling, why="finished")
            self.assertEqual(dropped["ended"]["lock"], [f"{self.repo} unlocked"])
            self.assertIsNone(self.locked())
            return fetch(*args, **kwargs)

        with patch.object(log, "now", return_value=issue["next_at"]), patch.object(gitio, "fetch", side_effect=during_fetch):
            result = self.pod("record", "--finish")
        self.assertEqual([row["step"] for row in result["done"]], ["issue"])
        self.assertEqual((self.issue_state(), self.locked(), result["due"], result["held"]), ("CLOSED", None, [], []))

    def test_a_sibling_can_unlock_during_an_issue_retry(self):
        self.issue_retry_during_drop("second")

    def test_a_sibling_that_sorts_first_can_unlock_during_an_issue_retry(self):
        self.issue_retry_during_drop("a")

    def test_failed_issue_retry_does_not_reclaim_even_a_continuously_shared_lock(self):
        self.landed_job()
        self.pod("open", "--text", "second", "-o", "second")
        self.set_gh(fail=["issue view"])
        self.failed(self.drop()["ended"])
        with patch.object(gitio, "fetch", return_value=None):
            result = self.pod("record", "--finish", "-o", "issue-5")
        self.assertIn("target", [row["step"] for row in result["due"]])
        self.assertEqual(self.drop("second")["ended"]["lock"], [f"{self.repo} unlocked"])
        self.assertIsNone(self.locked())
        self.set_gh(fail=[])
        self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual(self.issue_state(), "CLOSED")

    def test_a_shared_deferral_does_not_hide_a_free_pod_lock(self):
        for name in ("first", "second"):
            self.pod("open", "--text", name, "-o", name)
        self.drop("first")
        self.assertFalse(any(e.get("step") == "lock" for e in self.entries("first")))
        with log.writer(log.path("acme--widgets", "second")) as writer:
            writer.append({"kind": "objective", "dropped": True})
        with self.local_only():
            result = self.pod("record", "--finish")
        self.assertEqual(result, {**EMPTY, "done": [{"objective": "first", "repository": SLUG, "step": "lock", "folder": 0}]})
        self.assertIsNone(self.locked())

    def test_a_failed_unlock_is_settled_when_git_no_longer_has_the_lock(self):
        self.landed_job()
        with patch.object(ending, "_lock", side_effect=PodError("git_failed", "unlock failed")):
            self.failed(self.drop()["ended"], "lock", "other", None)
        pending = self.pod("status", "-o", "issue-5")["endings"]
        lock, = pending["due"]
        self.assertEqual((lock["step"], lock["error_class"]), ("lock", "other"))
        with self.local_only(), patch.object(gitio, "worktrees", side_effect=PodError("git_unavailable", "timeout")):
            self.assertEqual(self.pod("status", "-o", "issue-5")["endings"], pending)
            self.assertEqual(self.pod("record", "--finish"), pending)
        with patch.object(gitio, "worktrees", side_effect=PodError("git_unavailable", "timeout")):
            result = self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual((result, self.locked()), (pending, LOCK))
        self.assertEqual(self.pod("status", "-o", "issue-5")["endings"], result)
        self.git(self.main, "worktree", "unlock", str(self.repo))
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
            self.assertEqual(self.pod("record", "--finish", "-o", "issue-5"), EMPTY)

    def test_a_sibling_unlock_clears_the_earlier_jobs_pause_or_hold_in_the_same_reply(self):
        git = gitio.git

        def fail_unlock(root, *args, **kwargs):
            if args == ("worktree", "unlock", str(self.repo)):
                return subprocess.CompletedProcess(args, 1, stderr=message)
            return git(root, *args, **kwargs)

        for key, message in (("due", b"failed"), ("held", b"permission denied")):
            with self.subTest(key=key), patch.dict(os.environ, POD_STATE_HOME=str(self.tmp / key)):
                for name in ("a", "z"):
                    self.pod("open", "--text", name, "-o", name)
                self.drop("z")
                with patch.object(gitio, "git", side_effect=fail_unlock):
                    self.drop("a")
                lock, = self.pod("status", "-o", "a")["endings"][key]
                self.assertEqual((lock["step"], lock["folder"], self.locked()), ("lock", 0, LOCK))
                with self.local_only():
                    with patch.object(gitio, "worktrees", side_effect=PodError("git_unavailable", "timeout")):
                        self.assertEqual(self.pod("record", "--finish"), {**EMPTY, key: [lock]})
                    self.assertEqual(self.pod("record", "--finish"), {**EMPTY, key: [lock]})
                    result = self.pod("record", "--finish", "-o", "z")
                self.assertEqual(result, {**EMPTY, "done": [{"objective": "z", "repository": SLUG, "step": "lock", "folder": 0}]})
                self.assertIsNone(self.locked())

    def test_shared_locks_cost_one_read_per_log_and_one_worktree_listing(self):
        self.pod("open", "--text", "Using the folder", "-o", "active")
        for i in range(12):
            name = f"old-{i}"
            with log.writer(log.path("acme--widgets", name), create=True) as writer:
                writer.append({"kind": "objective", "id": name, "repository": SLUG, "worktree": str(self.repo),
                               "folders": [str(self.repo)], "source": {"kind": "text", "text": "old"}, "dropped": True})
        for command in (("record", "--finish"), ("status", "--all", "--landed")):
            with (self.local_only(), patch.object(log, "read", wraps=log.read) as read,
                  patch.object(gitio, "worktrees", wraps=gitio.worktrees) as listed):
                result = self.pod(*command)
                self.assertEqual(result.get("endings", result), EMPTY)
                self.assertCountEqual([call.args[0] for call in read.call_args_list], log.every())
                self.assertEqual(listed.call_count, 1)

    def test_one_free_lock_cannot_start_two_unmarked_endings_in_one_pass(self):
        for name in ("first", "second"):
            self.pod("open", "--text", name, "-o", name)
            with log.writer(log.path("acme--widgets", name)) as writer:
                writer.append({"kind": "objective", "dropped": True})
        before = self.entries("second")
        with self.local_only():
            reply = self.pod("record", "--finish")
        self.assertEqual({row["objective"] for row in reply["done"]}, {"first"})
        self.assertEqual(self.entries("second"), before)
        self.assertIsNone(self.locked())

    def test_repository_case_matches_but_unrelated_local_repositories_do_not(self):
        self.landed_job()
        self.set_gh(fail=["issue close"], stderr="HTTP 403")
        self.drop()
        self.set_gh(fail=[])
        url = f"https://github.com/{SLUG.upper()}.git"
        self.git(self.main, "config", "--add", f"url.{self.bare}.insteadOf", url)
        self.git(self.main, "remote", "set-url", "origin", url)
        self.pod("record", "--finish", "-o", "issue-5", cwd=self.main)
        self.assertEqual(self.issue_state(), "CLOSED")
        self.git(self.main, "remote", "remove", "origin")
        other = self.tmp / "unrelated"
        self.git(self.tmp, "init", "-q", str(other))
        self.pod("open", "--text", "Local", "-o", "local")
        state = fold(log.read(log.path(gitio.repository(self.repo)[0], "local")))
        self.assertEqual(ending.home(state, self.main), self.repo)
        self.assertEqual(ending.home(state, other), other)

    def test_a_different_casing_of_the_same_branch_owner_still_protects_it(self):
        head = self.landed_job()
        other = self.worktree("other")
        self.sits_in(other)
        self.pod("open", "--text", "Using work", "-o", "next", "--target", "work", cwd=other)
        with log.writer(log.path("acme--widgets", "next")) as writer:
            writer.append({"kind": "objective", "repository": SLUG.upper()})
        self.assertIn("acme--widgets/next", self.drop()["ended"]["branch"])
        self.assertEqual(self.on_github(), head)

    def test_shared_lock_does_not_hide_a_paused_or_held_issue(self):
        self.landed_job()
        self.pod("open", "--text", "Using the folder", "-o", "active")
        for code, error, key in ((1, "other", "due"), (2, "write_guard", "held")):
            with self.subTest(error=error):
                self.set_gh(fail=["issue comment"], exit_code=code)
                self.failed(self.drop()["ended"], error=error, code=code)
                with self.local_only():
                    result = self.pod("record", "--finish")
                    self.assertEqual(self.pod("status", "-o", "issue-5")["endings"], result)
                    self.assertEqual(self.pod("status", "--all", "--landed")["endings"], result)
                    self.assertIn(FINISH, commands.now(self.repo, "issue-5", {}))
                row, = result[key]
                self.assertEqual(result, {**EMPTY, key: [row]})
                self.assertEqual((row["step"], row["error_class"], self.locked()), ("issue", error, LOCK))

    def test_shared_lock_does_not_hide_an_unanswered_issue_attempt(self):
        self.landed_job()
        self.pod("open", "--text", "Using the folder", "-o", "active")
        with patch.object(github, "close_issue", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.drop()
        with self.local_only():
            pending = self.pod("status", "-o", "issue-5")["endings"]
            self.assertEqual([row["step"] for row in pending["due"]], ["issue", "branch"])
        self.pod("record", "--finish")
        self.assertEqual((self.issue_state(), self.locked(), bool(self.on_github())), ("OPEN", LOCK, True))
        self.assertEqual(len(self.gh()["comments"]), 1)
        self.assertEqual(self.pod("record", "--finish"), EMPTY)

    def test_settled_steps_need_no_github_reads(self):
        self.landed_job()
        self.change_issue(labels=[{"name": "wait:release"}])
        self.drop()
        before = self.entries("issue-5")
        self.assertEqual({e["step"]: e["status"] for e in before if e.get("effect") == "ending" and "status" in e},
                         {"target": "done", "issue": "skipped", "branch": "done"})
        self.assertIsNone(self.locked())
        with self.local_only():
            self.drop()
            self.pod("record", "--note", "finished")
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
        self.change_issue(labels=[])
        with patch.object(gitio, "remote_branch", side_effect=AssertionError("branch done")):
            self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual((self.issue_state(), len(self.gh()["comments"])), ("CLOSED", 1))

    def test_only_a_named_retry_revisits_work_that_landed_later(self):
        self.pod("open", "--issue", "5")
        head = self.recorded()
        self.drop()
        self.assertEqual([e["step"] for e in self.entries("issue-5") if e.get("status") == "skipped"], ["issue", "branch"])
        self.land()
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
            self.drop()
        self.assertEqual((self.issue_state(), self.on_github()), ("OPEN", head))
        self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual((self.issue_state(), self.on_github()), ("CLOSED", ""))

    def test_cleanup_fetch_timeout_still_records_the_target_failure(self):
        for command in ("drop", "record"):
            with self.subTest(command=command):
                self.pod("open", "--text", "Check it", "--no-delivery", "-o", command)
                self.pod("dispatch", "-o", command, "--role", "investigate", "--title", "Look", "--spec", "Look.")
                self.reviewed(self.commit({f"src/{command}": command}), command)

                def timeout(*args, **kwargs):
                    intent, = [e for e in self.entries(command) if e.get("step") == "target"]
                    self.assertEqual(intent["phase"], "intent")
                    raise PodError("git_unavailable", "timed out")

                with patch.object(gitio, "fetch", side_effect=timeout) as fetch:
                    reply = self.drop(command) if command == "drop" else self.pod("record", "-o", command, "--met", "c1", "--why", "seen")
                self.assertEqual(fetch.call_count, 2)
                self.failed(reply["ended"], "target", "target_unreadable", None)
                self.assertIn(f"pod record --finish --objective {command}", reply["next"])
                self.assertEqual(self.locked(), LOCK)
                with self.local_only():
                    row, = self.pod("record", "--finish")["due"]
                self.assertEqual((row["step"], row["error_class"]), ("target", "target_unreadable"))
                self.pod("record", "--finish", "-o", command)
                self.assertIsNone(self.locked())

    def test_a_failed_remote_read_does_not_skip_local_tracking_or_unlock(self):
        self.landed_job()
        self.git(self.repo, "branch", "--set-upstream-to=origin/main", "work")
        with patch.object(gitio, "remote_branch", side_effect=PodError("git_failed", "network unavailable")):
            self.failed(self.drop()["ended"], "branch", "unavailable", None)
        self.assertEqual(self.git(self.repo, "config", "branch.work.base"), "refs/remotes/origin/main")
        self.assertNotEqual(gitio.git(self.repo, "config", "--get", "branch.work.merge", check=False).returncode, 0)
        self.assertEqual((self.issue_state(), self.locked(), bool(self.on_github())), ("CLOSED", None, True))
        with patch.object(github, "issue", side_effect=AssertionError("issue done")):
            self.pod("record", "--finish", "-o", "issue-5")
        self.assertFalse(self.on_github())

    def test_unreadable_target_pauses_all_steps_and_preserves_tracking(self):
        self.landed_job()
        self.git(self.repo, "branch", "--set-upstream-to=origin/main", "work")
        before = self.gh()
        with patch.object(gitio, "fetch", return_value=None):
            self.failed(self.drop()["ended"], "target", "target_unreadable", None)
        self.assertEqual(self.gh(), before)
        self.assertEqual(self.git(self.repo, "config", "branch.work.merge"), "refs/heads/main")
        self.assertNotEqual(gitio.git(self.repo, "config", "--get", "branch.work.base", check=False).returncode, 0)
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish")["due"][0]["error_class"], "target_unreadable")
            self.assertEqual([r["step"] for r in self.pod("record", "--finish")["due"]], ["target"])
        self.assertEqual((self.locked(), bool(self.on_github())), (LOCK, True))
        self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual((self.issue_state(), self.locked(), self.on_github()), ("CLOSED", None, ""))

    def test_a_held_target_hides_unattempted_steps_until_it_recovers(self):
        self.landed_job()
        with patch.object(gitio, "fetch", return_value=None):
            self.drop()
            for _ in range(4):
                self.pod("record", "--finish", "-o", "issue-5")
        with self.local_only():
            listed = self.pod("record", "--finish")
            self.assertEqual(listed, self.pod("status", "-o", "issue-5")["endings"])
            self.assertEqual(listed["due"], [])
            self.assertEqual([row["step"] for row in listed["held"]], ["target"])
        self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual((self.issue_state(), self.locked(), self.on_github()), ("CLOSED", None, ""))

    def test_preference_off_recovers_only_pods_lock_with_no_worker_or_network_activity(self):
        self.landed_job()
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            writer.append({"kind": "objective", "dropped": True, "close_out": False})
        self.write_routes(OFF)
        with self.local_only():
            self.assertEqual([r["step"] for r in self.pod("record", "--finish")["done"]], ["lock"])
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
        self.assertEqual((self.issue_state(), self.locked(), bool(self.on_github())), ("OPEN", None, True))
        self.assertEqual({e["step"] for e in self.entries("issue-5") if e.get("effect") == "ending"}, {"lock"})

    def test_git_and_gh_inherit_the_guard_environment_and_use_path(self):
        env = {"CE_CONTEXT": "test context", "BASH_ENV": str(self.tmp / "shell"), "PATH": str(self.bin)}
        with patch.dict(os.environ, env), patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run:
            github.comment_issue(SLUG, 5, "evidence")
            gitio.git(self.repo, "push", "origin", ":refs/heads/work")
            self.assertEqual([call.args[0][0] for call in run.call_args_list], ["gh", "git"])
            for call in run.call_args_list:
                self.assertNotIn("env", call.kwargs)
                self.assertEqual({key: os.environ[key] for key in env}, env)

    def test_backoff_uses_failure_times_then_holds_until_named(self):
        self.landed_job()
        self.set_gh(fail=["issue close"], exit_code=2, stderr="gh: Unreadable file, object or malformed privacy input. Nothing sent.")
        when = datetime.fromisoformat("2026-01-01T00:00:00Z")
        with patch.object(log, "now", side_effect=lambda: when.isoformat().replace("+00:00", "Z")):
            self.failed(self.drop()["ended"], error="could_not_check", code=2)
            for minutes in (10, 60, 360, 1440):
                with self.local_only():
                    row, = self.pod("record", "--finish")["due"]
                    self.assertEqual(row["error_class"], "could_not_check")
                    when += timedelta(minutes=minutes)
                    self.assertEqual(datetime.fromisoformat(row["next_at"]), when)
                reply = self.pod("record", "--finish")
            self.assertEqual((reply["due"], reply["held"][0]["step"]), ([], "issue"))
            self.assertEqual(self.gh()["calls"].count(["issue", "close", "5"]), 5)
            when += timedelta(days=10)
            with self.local_only():
                self.assertEqual(self.pod("record", "--finish"), reply)
            self.set_gh(fail=[])
            self.pod("record", "--finish", "-o", "issue-5")
        self.assertEqual(self.issue_state(), "CLOSED")

    def test_a_delivery_tries_each_write_once_and_an_explicit_finish_ignores_the_pause(self):
        self.pod("open", "--issue", "5", "--run", orca.run_create("Widget"))
        self.recorded()
        self.pull_request()
        self.set_gh(land=str(self.repo), fail=["issue edit", "issue comment"], stderr="HTTP 404: not found")
        self.failed(self.pod("deliver")["ended"])
        for action in ("edit", "comment"):
            self.assertEqual(self.gh()["calls"].count(["issue", action, "5"]), 1)
        self.assertIn(FINISH, commands.now(self.repo, "issue-5", {}))
        self.assertEqual(self.pod("status")["endings"]["due"][0]["error_class"], "other")
        other = self.worktree("elsewhere")
        self.git(self.main, "worktree", "remove", str(self.repo))
        self.set_orca(runs={})
        self.set_gh(fail=[])
        with patch.object(orca, "call", side_effect=AssertionError("orca")):
            self.assertEqual(self.pod("record", "--finish", "-o", "issue-5", cwd=other)["done"][0]["step"], "issue")
            self.assertEqual(self.pod("record", "--finish", "-o", "issue-5", cwd=self.main), EMPTY)
        self.assertEqual((self.gh()["merges"], self.gh()["edits"], len(self.gh()["comments"]), self.gh()["closes"]), (1, 1, 1, 1))
        self.assertFalse(any("note" in row or row.get("dropped") or row.get("fact") == "takeover" for row in self.entries("issue-5")))

    def test_no_finish_from_outside_git_for_an_open_job_or_with_other_flags(self):
        self.pod("open", "--issue", "5")
        with self.local_only():
            for flags, error in ((("-o", "issue-5"), "objective_open"), (("-o", "absent"), "objective_unknown"),
                                 (("--note", ""), "finish_exclusive"), (("--authorize",), "finish_exclusive"),
                                 (("--pr", "0"), "finish_exclusive")):
                self.assertEqual(self.pod("record", "--finish", *flags, code=2)["code"], error)
            self.assertEqual(self.pod("record", "--finish", cwd=self.tmp, code=2)["code"], "not_a_repository")
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
        self.assertEqual(self.locked(), LOCK)

    def test_old_delivery_owing_a_comment_without_a_lock_is_never_picked_up(self):
        head = self.landed_job()
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            merge = {"kind": "effect", "effect": "merge", "id": "m1"}
            writer.append({**merge, "phase": "intent", "head": head, "target": "main", "pr": 7},
                          {**merge, "phase": "outcome", "merged": True})
        self.git(self.main, "worktree", "unlock", str(self.repo))
        before = self.entries("issue-5")
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
            self.assertEqual(self.pod("status", "--all", "--landed")["endings"], EMPTY)
            self.assertEqual(self.pod("record", "--finish", "-o", "issue-5"),
                             {**EMPTY, "note": "already finished before ending records; no Pod lock remains"})
        self.assertEqual(self.entries("issue-5"), before)
        self.assertEqual((self.issue_state(), self.on_github()), ("OPEN", head))

    def test_a_shared_lock_or_an_unreadable_log_does_not_start_a_recovery(self):
        self.landed_job()
        self.pod("open", "--text", "next", "-o", "two")
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            writer.append({"kind": "objective", "dropped": True})
        before = self.entries("issue-5")
        with self.local_only():
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
            self.assertEqual(self.pod("status", "--all", "--landed")["endings"], EMPTY)
            log.path("acme--widgets", "two").write_text("damaged\n")
            self.assertEqual(self.pod("record", "--finish"), EMPTY)
        self.assertEqual((self.entries("issue-5"), self.locked()), (before, LOCK))

    def test_crash_before_finish_and_again_after_branch_intent(self):
        self.landed_job()
        with log.writer(log.path("acme--widgets", "issue-5")) as writer:
            ending.append_closing(writer, {"kind": "objective", "dropped": True})
        with patch.object(gitio, "remote_branch", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.pod("record", "--finish", cwd=self.main)
        self.assertEqual(self.locked(), LOCK)
        with patch.object(github, "issue", side_effect=AssertionError("issue done")):
            done = self.pod("record", "--finish", cwd=self.main)["done"]
        self.assertEqual({row["step"] for row in done}, {"branch", "lock"})
        self.assertEqual((self.locked(), self.on_github(), self.issue_state()), (None, "", "CLOSED"))
        seen = set()
        for row in self.entries("issue-5"):
            if row.get("effect") == "ending":
                self.assertTrue(row["id"].startswith("e"))
                if row["phase"] == "intent":
                    seen.add(row["id"])
                else:
                    self.assertIn(row["id"], seen)
        self.assertTrue(seen)

    def test_recovery_leaves_running_workers_dirty_files_and_unmerged_work_alone(self):
        self.pod("open", "--issue", "5")
        head = self.recorded()
        self.pod("dispatch", "--role", "investigate", "--title", "Look", "--spec", "Look.")
        dirty = self.repo / "src/a.py"
        dirty.write_text("still editing\n")
        with patch.object(ending, "finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.drop()
        before = self.orca()
        with patch.object(orca, "call", side_effect=AssertionError("worker operation")):
            self.pod("record", "--finish", cwd=self.main)
        self.assertEqual((self.orca(), dirty.read_text(), self.on_github()), (before, "still editing\n", head))
        self.assertEqual((self.issue_state(), self.locked()), ("OPEN", None))

    def test_an_unlock_failure_leaves_only_that_folder_due(self):
        seat = self.worktree("seat")
        self.sits_in(seat)
        self.landed_job()
        git = gitio.git

        def fail_one(root, *args, **kwargs):
            if args == ("worktree", "unlock", str(self.repo)):
                raise PodError("git_failed", "private message")
            return git(root, *args, **kwargs)

        with patch.object(gitio, "git", side_effect=fail_one):
            self.failed(self.drop()["ended"], "lock", "other", None)
        self.assertEqual((self.locked(), self.locked(seat)), (LOCK, None))
        self.assertNotIn("private message", json.dumps(self.entries("issue-5")))
        self.assertEqual([row["step"] for row in self.pod("record", "--finish", "-o", "issue-5")["done"]], ["lock"])
        self.assertIsNone(self.locked())

    def test_a_checkout_lock_error_records_a_failure_and_releases_the_next_folder(self):
        seat = self.worktree("seat")
        self.sits_in(seat)
        self.pod("open", "--text", "two folders", "-o", "both")
        checkout_lock = log.checkout_lock

        @contextlib.contextmanager
        def deny_first(folder):
            if Path(folder) == self.repo:
                raise OSError(errno.EACCES, "private diagnostic")
            with checkout_lock(folder):
                yield

        with patch.object(log, "checkout_lock", side_effect=deny_first):
            reply = self.drop("both")
        self.failed(reply["ended"], "lock", "unavailable", None)
        self.assertEqual((self.locked(), self.locked(seat)), (LOCK, None))
        rows = [e for e in self.entries("both") if e.get("step") == "lock"]
        self.assertEqual([(e["path"], e["phase"], e.get("status")) for e in rows if e["path"] == str(self.repo)],
                         [(str(self.repo), "intent", None), (str(self.repo), "outcome", "failed")])
        self.assertFalse(any("folder" in e or "close_out" in e or e.get("status") in ("done", "skipped") for e in rows))
        self.assertEqual((rows[0]["id"], rows[1]["error_class"]), (rows[1]["id"], "unavailable"))
        self.assertNotIn("private diagnostic", json.dumps([reply, rows]))
        lock, = self.pod("status", "-o", "both")["endings"]["due"]
        with patch.object(log, "now", return_value=lock["next_at"]):
            result = self.pod("record", "--finish")
        self.assertEqual(result, {**EMPTY, "done": [{"objective": "both", "repository": SLUG, "step": "lock", "folder": 0}]})
        self.assertIsNone(self.locked())

    def test_a_fresh_worktree_read_failure_records_the_exit_and_pauses_release(self):
        self.pod("open", "--text", "Check it", "-o", "job")
        run, reads = subprocess.run, 0

        def fail_fresh_read(args, **kwargs):
            nonlocal reads
            if args[:3] == ["git", "worktree", "list"]:
                reads += 1
                if reads == 1:
                    return subprocess.CompletedProcess(args, 128, b"", b"fatal: private diagnostic")
            return run(args, **kwargs)

        with patch.object(subprocess, "run", side_effect=fail_fresh_read):
            result = self.drop("job")
        self.failed(result["ended"], "lock", "other", 128)
        self.assertIn("pod record --finish --objective job", result["next"])
        self.assertNotIn("private diagnostic", json.dumps(self.entries("job")))
        with self.local_only():
            paused = self.pod("record", "--finish")
            row, = paused["due"]
            self.assertEqual((paused["done"], row["error_class"], row["exit_code"], self.locked()), ([], "other", 128, LOCK))
            with patch.object(log, "now", return_value=row["next_at"]):
                self.assertEqual(self.pod("record", "--finish")["done"][0]["step"], "lock")
        self.assertIsNone(self.locked())

    def test_accepting_a_review_during_sibling_unlock_cannot_revive_a_hold(self):
        self.pod("open", "--text", "Review", "-o", "review")
        head = self.commit({"src/a.py": "change"})
        started = commands.dispatch(self.repo, "review", role="review", title="Review", spec="Read it.",
                                    route="codex/sol/high", reason="test review")
        self.pod("open", "--text", "Other work", "-o", "sibling")
        self.finish(started["task"], {"outcome": "succeeded", "verdict": "pass", "findings": [], "summary": "read"})
        self.drop("review")
        self.assertEqual(self.locked(), LOCK)
        git, flock = gitio.git, fcntl.flock

        def accept_before_unlock(root, *args, **kwargs):
            if args[:2] == ("worktree", "unlock"):
                with patch.object(fcntl, "flock", side_effect=lambda fd, op: flock(fd, op | fcntl.LOCK_NB)):
                    commands.accept(self.repo, "review", started["assignment"])
                state = fold(self.entries("review"))
                self.assertEqual(ending.recorded(state), [head])
                self.assertFalse(ending._held_folders(state))
            return git(root, *args, **kwargs)

        with patch.object(gitio, "git", side_effect=accept_before_unlock):
            self.assertEqual(self.drop("sibling")["ended"]["lock"], [f"{self.repo} unlocked"])
        self.assertIsNone(self.locked())

    def test_open_and_unlock_cannot_enter_each_others_checkout_decision(self):
        # The linked checkout is the first job's worktree and the second job's terminal folder.
        for name, cwd in (("old", self.repo), ("seated", self.main)):
            self.pod("open", "--text", "investigate", "--no-delivery", "-o", name, cwd=cwd)
            self.pod("record", "-o", name, "--met", "c1", "--why", "seen", cwd=cwd)
        flock, git, seen = fcntl.flock, gitio.git, []
        run = orca.run_create("Widget")

        def intercept(root, *args, **kwargs):
            if args[:2] in (("worktree", "unlock"), ("worktree", "lock")):
                seen.append(args[1])
                with patch.object(fcntl, "flock", side_effect=lambda fd, op: flock(fd, op | fcntl.LOCK_NB)):
                    with log.rebind_lock(), log.run_lock(run):
                        pass   # neither lock can be held while touching the checkout
                    with self.assertRaises(BlockingIOError):
                        commands.open_(self.repo, text="next", objective="next")
                    if args[1] == "unlock":
                        for name in ("old", "seated"):
                            with self.assertRaises(BlockingIOError):
                                commands.record(self.main, name, add_criterion=["again"])
            return git(root, *args, **kwargs)

        with patch.object(gitio, "git", side_effect=intercept):
            self.pod("open", "--issue", "5", "--run", run)
            self.drop()
        self.assertEqual(seen, ["lock", "unlock"])
        self.pod("open", "--text", "next", "-o", "next")
        self.assertEqual(self.locked(), LOCK)

    def test_lock_only_jobs_count_toward_the_automatic_limit(self):
        for n in range(6):
            root = self.worktree(f"job-{n}")
            self.sits_in(root)
            self.pod("open", "--text", "stop", "-o", root.name, cwd=root)
            with log.writer(log.path("acme--widgets", root.name)) as writer:
                writer.append({"kind": "objective", "dropped": True, "close_out": False})
        with self.local_only():
            result = self.pod("record", "--finish")
            self.assertEqual([row["step"] for row in result["done"]], ["lock"] * 5)
            self.assertEqual([row["objective"] for row in result["due"]], ["job-5"])
            self.assertEqual(len(self.pod("record", "--finish")["done"]), 1)

    def test_a_pass_is_scoped_to_one_repository_five_jobs_and_sixty_seconds(self):
        for i in range(7):
            with log.writer(log.path("acme--widgets", f"job-{i}"), create=True) as writer:
                writer.append({"kind": "objective", "id": f"job-{i}", "worktree": str(self.repo), "repository": SLUG,
                               "target": "main", "source": {"kind": "text", "text": "stop"}, "dropped": True, "close_out": True},
                              {"kind": "effect", "effect": "ending", "phase": "intent", "step": "branch", "id": "e1"})
        foreign = log.path("acme--other", "foreign")
        foreign.parent.mkdir(parents=True)
        foreign.write_bytes(log.path("acme--widgets", "job-0").read_bytes())
        self.assertEqual(len(self.pod("record", "--finish")["done"]), 5)
        with patch.object(ending, "time") as clock:
            clock.monotonic.side_effect = [0, 0, 60]
            self.assertEqual(len(self.pod("record", "--finish")["done"]), 1)
        self.assertEqual(len(self.pod("record", "--finish")["done"]), 1)
        self.assertEqual(len(log.read(foreign)), 2)

    def test_a_recorded_merge_survives_a_later_conflicting_target_change_but_not_new_work(self):
        self.pod("open", "--issue", "5")
        head = self.recorded()
        self.squash()
        (self.main / "src/a.py").write_text("revised\n")
        self.git(self.main, "commit", "-am", "revise")
        self.git(self.main, "push", "-q", "origin", "main")
        target = log.path("acme--widgets", "issue-5")
        self.assertIsNone(ending.landed(self.repo, fold(log.read(target))))
        with log.writer(target) as writer:
            merge = {"kind": "effect", "effect": "merge", "id": "m1"}
            writer.append({**merge, "phase": "intent", "head": head, "target": "main", "pr": 7},
                          {**merge, "phase": "outcome", "merged": True})
        state = fold(log.read(target))
        self.assertEqual(ending.landed(self.repo, state), head)
        self.commit({"src/new.py": "new\n"})
        self.assertIsNone(ending.landed(self.repo, state))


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
