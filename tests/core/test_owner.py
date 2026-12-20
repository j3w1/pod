import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import sys
import threading
from unittest.mock import call, patch

from pod import commands, gate, gitio, log, orca, paths
from pod.errors import PodError
from pod.state import fold
from tests.core.support import CoreCase, ROUTES


class OwnerTests(CoreCase):
    def scout(self, **options):
        return commands.dispatch(self.repo, "widget", role="investigate", title="look", spec="Look.", **options)

    def _orphan_fixture(self, *, issue_state="CLOSED", remove=True, live=False):
        worktree = self.tmp / "objective-checkout"
        self.git(self.repo, "worktree", "add", "-q", "-b", "objective", str(worktree))
        self.issue(42, "Track the widget", "")
        run = orca.run_create("Track the widget")
        commands.open_(worktree, source="42", run=run)
        issue = self.gh()["issues"]
        issue["42"]["state"] = issue_state
        self.set_gh(issues=issue)
        if remove:
            self.git(self.repo, "worktree", "remove", str(worktree))
        if not live:
            runs = self.orca()["runs"]
            runs[run]["coordinator_handle"] = None
            self.set_orca(runs=runs)
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        lead_run = orca.run_create("Lead")
        return run, lead_run

    def _drop_verifier(self, verdict, exit_code=0):
        seen = self.tmp / "verifier-request.json"
        command = self.script("lead-verifier", f"""#!{sys.executable}
import json
from pathlib import Path
import sys

request = json.load(sys.stdin)
if request["action"] != "drop-orphan":
    sys.exit(1)
Path({str(seen)!r}).write_text(json.dumps(request))
print(json.dumps({verdict!r}))
sys.exit({exit_code})
""")
        self.write_routes(ROUTES + f"authorization_verifier:\n  - {command}\n")
        return seen

    def test_drop_orphan_with_verified_lead_keeps_both_runs_and_resources(self):
        run, lead_run = self._orphan_fixture()
        request = {"schema": "pod-authorization/v1", "action": "drop-orphan", "repository": "acme/widgets",
                   "objective": "issue-42", "run": run}
        seen = self._drop_verifier({**request, "verified": True})
        before = self.orca()
        result = commands.drop(self.repo, "issue-42", why="issue already closed")
        self.assertEqual(json.loads(seen.read_text()), request)
        self.assertEqual(result["state"], "dropped")
        self.assertEqual(result["cleanup"]["kept"], [f"everything: Run {run} has no coordinator"])
        self.assertEqual(self.orca(), before)
        self.assertEqual(orca.run_current()["id"], lead_run)
        self.assertEqual(self.entries("issue-42")[-1]["run_unowned"], {"run": run, "orca": "no_coordinator"})
        entries = self.entries("issue-42")
        self.assertEqual(commands.drop(self.repo, "issue-42", why="retry"), result)
        self.assertEqual(self.entries("issue-42"), entries)

    def test_drop_orphan_with_owner_words(self):
        run, _ = self._orphan_fixture()
        commands.drop(self.repo, "issue-42", why="already closed", words="Drop this orphan")
        self.assertEqual(self.entries("issue-42")[-1]["words"], "Drop this orphan")
        self.assertEqual(self.entries("issue-42")[0]["run"], run)

    def _assert_orphan_drop_refused(self, **kwargs):
        entries, state = self.entries("issue-42"), self.orca()
        self.refused("not_current_owner", commands.drop, self.repo, "issue-42", why="stop", **kwargs)
        self.assertEqual(self.entries("issue-42"), entries)
        self.assertEqual(self.orca(), state)

    def test_drop_orphan_refuses_open_issue(self):
        self._orphan_fixture(issue_state="OPEN")
        self._assert_orphan_drop_refused(words="Drop this orphan")

    def test_drop_orphan_refuses_existing_checkout(self):
        self._orphan_fixture(remove=False)
        self._assert_orphan_drop_refused(words="Drop this orphan")

    def test_drop_orphan_refuses_live_holder(self):
        self._orphan_fixture(live=True)
        self._assert_orphan_drop_refused(words="Drop this orphan")

    def test_drop_orphan_refuses_if_run_changes_during_evidence_reads(self):
        run, _ = self._orphan_fixture()
        shown = orca.run_show(run)
        rebound = {**shown, "consumer_generation": shown["consumer_generation"] + 1}
        with patch.object(orca, "run_show", side_effect=[shown, rebound]):
            self._assert_orphan_drop_refused(words="Drop this orphan")

    def test_drop_orphan_refuses_holder_discovered_on_recheck(self):
        run, _ = self._orphan_fixture()
        shown = orca.run_show(run)
        held = {**shown, "coordinator_handle": "term_one"}
        with patch.object(orca, "run_show", side_effect=[shown, held]):
            self._assert_orphan_drop_refused(words="Drop this orphan")

    def test_drop_orphan_refuses_checkout_recreated_during_evidence_reads(self):
        run, _ = self._orphan_fixture()
        shown = orca.run_show(run)
        worktree = self.tmp / "objective-checkout"

        def show_run(_run):
            if read.call_count == 2:
                self.git(self.repo, "worktree", "add", "-q", str(worktree), "objective")
            return shown

        with patch.object(orca, "run_show", side_effect=show_run) as read:
            self._assert_orphan_drop_refused(words="Drop this orphan")

    def test_drop_orphan_refuses_unreadable_or_mismatched_issue(self):
        self._orphan_fixture()
        before = self.entries("issue-42")
        self.set_gh(down=True)
        self.refused("issue_unreadable", commands.drop, self.repo, "issue-42", why="stop", words="Drop this orphan")
        self.assertEqual(self.entries("issue-42"), before)
        issues = self.gh()["issues"]
        issues["42"]["number"] = 43
        self.set_gh(down=False, issues=issues)
        self._assert_orphan_drop_refused(words="Drop this orphan")

    def test_drop_orphan_refuses_unverified_lead(self):
        run, _ = self._orphan_fixture()
        request = {"schema": "pod-authorization/v1", "action": "drop-orphan", "repository": "acme/widgets",
                   "objective": "issue-42", "run": run}
        self._assert_orphan_drop_refused(words="  ")
        for verdict, exit_code in (({**request, "verified": False}, 0),
                                   ({**request, "verified": True, "run": "another-run"}, 0),
                                   ({**request, "verified": True}, 1)):
            with self.subTest(verdict=verdict, exit_code=exit_code):
                seen = self._drop_verifier(verdict, exit_code)
                self._assert_orphan_drop_refused()
                self.assertEqual(json.loads(seen.read_text()), request)

    def test_drop_records_missing_run_and_keeps_worker_resources(self):
        self.opened()
        worker = self.scout()
        self.finish(worker["task"], {"outcome": "succeeded"})
        self.set_orca(runs={})
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        self.refused("not_current_owner", commands.record, self.repo, "widget", note="still fenced")
        before = self.orca()
        result = commands.drop(self.repo, "widget", why="already shipped")
        self.assertEqual(result["state"], "dropped")
        self.assertEqual(result["cleanup"]["kept"], ["everything: Run run_1 is gone"])
        self.assertEqual(self.orca(), before)
        entry = self.entries("widget")[-1]
        self.assertTrue(entry["dropped"])
        self.assertEqual(entry["run_gone"], {"run": "run_1", "orca": "run_not_found"})

    def test_drop_requires_positive_proof_of_missing_run(self):
        self.opened(run=orca.run_create("widget"))
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        before = self.entries("widget")
        for error in (None, "orca_unavailable", "orca_unknown", "permission_denied"):
            with self.subTest(error=error):
                self.set_orca(run_show_error=error)
                self.refused("not_current_owner", commands.drop, self.repo, "widget", why="stop")
                self.assertEqual(self.entries("widget"), before)

    def test_drop_missing_run_still_requires_seat_words(self):
        self.opened(run=orca.run_create("widget"), delivery=False, seat=True)
        self.set_orca(runs={})
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        before = self.entries("widget")
        self.refused("seat_words_required", commands.drop, self.repo, "widget", why="stop")
        self.assertEqual(self.entries("widget"), before)
        result = commands.drop(self.repo, "widget", why="stop", words="end this seat")
        self.assertEqual(result["cleanup"]["kept"], ["everything: Run run_1 is gone"])
        self.assertEqual(self.entries("widget")[-1]["words"], "end this seat")

    def test_drop_records_unowned_run_for_seat_with_words_and_keeps_resources(self):
        self.opened(delivery=False, seat=True)
        worker = self.scout()
        self.finish(worker["task"], {"outcome": "succeeded"})
        runs = self.orca()["runs"]
        runs["run_1"]["coordinator_handle"] = None
        self.set_orca(runs=runs)
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        self.refused("not_current_owner", commands.record, self.repo, "widget", note="still fenced")
        before = self.orca()
        result = commands.drop(self.repo, "widget", why="orphaned seat", words="end this seat")
        self.assertEqual(result["state"], "dropped")
        self.assertEqual(result["cleanup"]["kept"], ["everything: Run run_1 has no coordinator"])
        self.assertEqual(self.orca(), before)
        entry = self.entries("widget")[-1]
        self.assertTrue(entry["dropped"])
        self.assertEqual(entry["run_unowned"], {"run": "run_1", "orca": "no_coordinator"})
        self.assertEqual(entry["words"], "end this seat")

    def test_drop_unowned_run_refuses_without_words_or_positive_proof_or_non_seat(self):
        self.opened(run=orca.run_create("widget"), delivery=False, seat=True)
        runs = self.orca()["runs"]
        runs["run_1"]["coordinator_handle"] = None
        self.set_orca(runs=runs)
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        before = self.entries("widget")
        for words in (None, "", "   "):
            with self.subTest(case="no_words", words=words):
                self.refused("seat_words_required", commands.drop, self.repo, "widget", why="stop", words=words)
                self.assertEqual(self.entries("widget"), before)
        for error in ("orca_unavailable", "orca_unknown", "permission_denied"):
            with self.subTest(case="orca_error", error=error):
                self.set_orca(run_show_error=error)
                self.refused("not_current_owner", commands.drop, self.repo, "widget", why="stop", words="end this seat")
                self.assertEqual(self.entries("widget"), before)
        self.set_orca(run_show_error=None)
        for bad_reply in (
            {"run": {"id": "run_1", "consumer_generation": 1}},
            {"run": {"id": "run_1", "coordinator_handle": "", "consumer_generation": 1}},
            {"run": {"id": "run_2", "coordinator_handle": None, "consumer_generation": 1}},
            {"run": {"id": "run_1", "coordinator_handle": "term_one", "consumer_generation": 1}},
        ):
            with self.subTest(case="bad_reply", reply=bad_reply):
                self.set_orca(run_show_reply=bad_reply)
                self.refused("not_current_owner", commands.drop, self.repo, "widget", why="stop", words="end this seat")
                self.assertEqual(self.entries("widget"), before)

    def test_drop_unowned_run_still_refuses_non_seat_objective(self):
        self.opened(run=orca.run_create("widget"))
        runs = self.orca()["runs"]
        runs["run_1"]["coordinator_handle"] = None
        self.set_orca(runs=runs)
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        before = self.entries("widget")
        self.refused("not_current_owner", commands.drop, self.repo, "widget", why="stop", words="end this")
        self.assertEqual(self.entries("widget"), before)

    def test_repeat_drop_unowned_run_still_requires_seat_words(self):
        self.opened(run=orca.run_create("widget"), delivery=False, seat=True)
        commands.drop(self.repo, "widget", why="initial drop", words="end this seat")
        runs = self.orca()["runs"]
        runs["run_1"]["coordinator_handle"] = None
        self.set_orca(runs=runs)
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        before = self.entries("widget")
        for words in (None, "", "   "):
            with self.subTest(words=words):
                self.refused("seat_words_required", commands.drop, self.repo, "widget", why="repeat", words=words)
                self.assertEqual(self.entries("widget"), before)
        result = commands.drop(self.repo, "widget", why="repeat", words="end this seat")
        self.assertEqual(result["state"], "dropped")
        self.assertEqual(result["cleanup"]["kept"], ["everything: Run run_1 has no coordinator"])
        self.assertEqual(self.entries("widget"), before)

    def test_mutations_refuse_a_fenced_twin_and_unknown_binding_before_any_effect(self):
        self.project("schema: pod-project/v1\nreview: none\n")
        self.write_routes(ROUTES + "merge_authorization: coordinator\n")
        self.opened()
        self.commit({"README.md": "updated\n"})
        self.pull_request()
        first = self.scout()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.scout)       # a2 has a receipt to settle and a tab to rename
        commands.record(self.repo, "widget", met=["c1"], why="observed")
        self.assertTrue(gate.deliver(self.repo, "widget", check=True)["pass"])
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        commands.resume(self.repo, "widget")

        calls = [
            ("open", self.opened, (), {}),
            ("dispatch", self.scout, (), {}),
            ("retry", commands.dispatch, (self.repo, "widget"), {"retry": "a2"}),
            ("follow-up", commands.dispatch, (self.repo, "widget"), {"follow_up": "a1", "spec": "More."}),
            ("accept", commands.accept, (self.repo, "widget", "a1"), {}),
            ("record", commands.record, (self.repo, "widget"), {"check": "touch fenced-check"}),
            ("deliver", gate.deliver, (self.repo, "widget"), {}),
            ("drop", commands.drop, (self.repo, "widget"), {"why": "finished"}),
        ]
        target = log.path("acme--widgets", "widget")
        real_call = orca.call

        def check_lock(*args, **kwargs):
            with target.open() as opened, self.assertRaises(BlockingIOError):
                fcntl.flock(opened, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return real_call(*args, **kwargs)

        entries, github, native = self.entries("widget"), self.gh(), self.orca()
        for name, action, args, kwargs in calls:
            for code, terminal in (("not_current_owner", "term_one"), ("orca_unknown", "term_two")):
                with self.subTest(command=name, refusal=code), patch.object(orca, "call", side_effect=check_lock) as native_call:
                    os.environ["ORCA_TERMINAL_HANDLE"] = terminal
                    if code == "orca_unknown":
                        self.set_orca(fail="run-current")
                    problem = self.refused(code, action, *args, **kwargs)
                    if code == "not_current_owner":
                        self.assertIn("pod resume --objective widget", problem.fix)
                    expected = [call("orchestration", "run-current")]
                    if name == "drop" and code == "not_current_owner":
                        expected.append(call("orchestration", "run-show", "--id", "run_1"))
                    self.assertEqual(native_call.call_args_list, expected)
                    self.assertEqual(self.entries("widget"), entries)
                    self.assertEqual(self.gh(), github)
                    self.assertEqual(self.orca(), native)
                    self.assertFalse((self.repo / "fenced-check").exists())

        self.assertEqual(self.opened(), "widget")
        self.assertEqual(commands.dispatch(self.repo, "widget", retry="a2")["assignment"], "a2")
        self.assertEqual(commands.dispatch(self.repo, "widget", follow_up="a1", spec="More.")["assignment"], "a3")
        commands.accept(self.repo, "widget", "a1")
        commands.record(self.repo, "widget", note="the new coordinator")
        self.assertEqual(gate.deliver(self.repo, "widget")["state"], "closed")
        self.assertEqual(commands.drop(self.repo, "widget", why="done")["state"], "dropped")
        self.assertEqual(self.gh()["merges"], 1)

    def test_binding_must_name_this_run_and_agree_with_latest_takeover(self):
        self.opened()
        self.scout()
        commands.resume(self.repo, "widget")
        orca.run_create("Another objective")
        self.refused("not_current_owner", commands.record, self.repo, "widget", note="wrong current Run")
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        commands.resume(self.repo, "widget")
        run = self.orca()["runs"]["run_1"]
        entries = self.entries("widget")
        for change, code in (({"id": "run_another"}, "not_current_owner"),
                             ({"consumer_generation": run["consumer_generation"] - 1}, "not_current_owner"),
                             ({"consumer_generation": None}, "orca_unknown")):
            with self.subTest(change=change):
                self.set_orca(run_current_reply={"run": {**run, **change}})
                self.refused(code, commands.record, self.repo, "widget", note="refused")
                self.assertEqual(self.entries("widget"), entries)
        self.set_orca(run_current_reply={})
        self.refused("orca_unknown", commands.record, self.repo, "widget", note="unreadable binding")
        self.assertEqual(self.entries("widget"), entries)
        self.set_orca(run_current_reply={"run": {**run, "consumer_generation": run["consumer_generation"] + 1}})
        commands.record(self.repo, "widget", note="newer generation")
        self.assertEqual(commands.status(self.repo, "widget", remote=False)["note"], "newer generation")

    def test_structured_owner_needs_no_terminal_handle(self):
        run = orca.run_create("Widget")
        self.opened(run=run)
        native = self.orca()["runs"]
        native[run]["coordinator_handle"] = None
        self.set_orca(runs=native, session_runs={"session_owner": run})
        del os.environ["ORCA_TERMINAL_HANDLE"]
        os.environ["ORCA_AGENT_SESSION_ID"] = "session_owner"

        commands.record(self.repo, "widget", note="from a structured session")
        self.assertEqual(commands.status(self.repo, "widget", remote=False)["note"], "from a structured session")
        os.environ["ORCA_AGENT_SESSION_ID"] = "session_other"
        self.refused("not_current_owner", commands.record, self.repo, "widget", note="other session")

    def test_terminal_owner_keeps_its_binding_after_a_remint(self):
        run = orca.run_create("Widget")
        self.opened(run=run)
        native = self.orca()["runs"]
        old_handle = os.environ["ORCA_TERMINAL_HANDLE"]
        native[run]["coordinator_handle"] = "term_reminted"
        os.environ["ORCA_PANE_KEY"] = "pane_widget"
        self.set_orca(runs=native, pane_handles={"pane_widget": "term_reminted"})

        commands.record(self.repo, "widget", note="from the same pane")
        self.assertEqual(commands.status(self.repo, "widget", remote=False)["note"], "from the same pane")
        self.assertEqual(os.environ["ORCA_TERMINAL_HANDLE"], old_handle)

    def test_partial_binding_cannot_mutate_or_log_a_takeover(self):
        run = orca.run_create("Widget")
        self.opened(run=run)
        before = self.entries("widget")
        native = self.orca()["runs"][run]
        for missing in ("coordinator_handle", "consumer_generation"):
            with self.subTest(field=missing):
                partial = {"run": {key: value for key, value in native.items() if key != missing}}
                self.set_orca(run_current_reply=partial, run_use_reply=partial)
                self.refused("orca_unknown", commands.record, self.repo, "widget", note="invalid binding")
                self.assertEqual(self.entries("widget"), before)
                self.refused("orca_unknown", commands.resume, self.repo, "widget")
                self.assertEqual(self.entries("widget"), before)

    def test_resume_on_another_objective_waits_for_the_checked_writer(self):
        run = orca.run_create("Shared work")
        self.opened(run=run)
        other = self.tmp / "other"
        self.git(self.tmp, "clone", "-q", str(self.repo), str(other))
        self.git(other, "remote", "set-url", "origin", "https://github.com/fork-owner/widgets.git")
        commands.open_(other, text="Other work", objective="other", run=run)
        resume_target = log.path("fork-owner--widgets", "other")
        before = log.read(resume_target)
        flock, append = fcntl.flock, log.Writer.append

        def nonblocking(fd, operation):
            flock(fd, operation | fcntl.LOCK_NB)

        def check_before_append(writer, *entries):
            with patch.object(fcntl, "flock", side_effect=nonblocking):
                if entries[0].get("fact") == "takeover":
                    with self.assertRaises(BlockingIOError), log.run_lock(run):
                        pass
                else:
                    with (patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"),
                          patch.object(orca, "run_use", wraps=orca.run_use) as take_over):
                        with self.assertRaises(BlockingIOError):
                            commands.resume(other, "other")
                        take_over.assert_not_called()
                    self.assertEqual(log.read(resume_target), before)
            return append(writer, *entries)

        with patch.object(log.Writer, "append", autospec=True, side_effect=check_before_append):
            commands.record(self.repo, "widget", note="committed before takeover")
            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
                commands.resume(other, "other")
        self.assertEqual(commands.status(self.repo, "widget", remote=False)["note"], "committed before takeover")
        self.assertEqual(log.read(resume_target)[-1]["fact"], "takeover")
        committed = self.entries("widget")
        self.refused("not_current_owner", commands.record, self.repo, "widget", note="after takeover")
        self.assertEqual(self.entries("widget"), committed)

    def test_resume_to_another_run_waits_for_the_checked_writer(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
            destination = orca.run_create("Other work")
            commands.open_(self.repo, text="Other work", objective="other", run=destination)
        source = orca.run_create("Widget")
        self.opened(run=source)
        before = self.entries("other")
        flock, append, current = fcntl.flock, log.Writer.append, orca.run_current
        note = "committed before leaving the Run"

        def nonblocking(fd, operation):
            flock(fd, operation | fcntl.LOCK_NB)

        def check_before_append(writer, *entries):
            if entries[0].get("note") == note:
                # Orca can retain the checked Run when the same caller creates a newer one.
                retained = orca.run_create("Newer binding")
                self.assertEqual(current()["id"], retained)
                self.assertEqual(self.orca()["runs"][source]["coordinator_handle"], "term_one")
                with (patch.object(fcntl, "flock", side_effect=nonblocking), self.assertRaises(BlockingIOError)):
                    commands.resume(self.repo, "other")
                self.assertEqual(current()["id"], retained)
                self.assertEqual(self.orca()["runs"][source]["coordinator_handle"], "term_one")
                self.assertEqual(self.entries("other"), before)
            return append(writer, *entries)

        with patch.object(log.Writer, "append", autospec=True, side_effect=check_before_append):
            commands.record(self.repo, "widget", note=note)
        retained = current()["id"]
        with (patch.object(orca, "run_current", wraps=current) as owner_read,
              patch.object(log, "run_lock", wraps=log.run_lock) as lock_run):
            commands.resume(self.repo, "other")
            owner_read.assert_called_once_with()
            self.assertEqual(lock_run.call_args_list, [call(destination), call(retained)])
        self.assertEqual(current()["id"], destination)
        self.assertIsNone(self.orca()["runs"][source]["coordinator_handle"])
        self.assertEqual(self.entries("other")[-1]["fact"], "takeover")
        committed = self.entries("widget")
        self.assertEqual(commands.status(self.repo, "widget", remote=False)["note"], note)
        self.refused("not_current_owner", commands.record, self.repo, "widget", note="after leaving the Run")
        self.assertEqual(self.entries("widget"), committed)

    def test_direct_work_without_a_run_and_read_only_commands_do_not_check_ownership(self):
        self.opened()
        self.set_orca(fail="run-current")
        with patch.object(orca, "call", wraps=orca.call) as native_call:
            commands.record(self.repo, "widget", note="direct work")
            self.opened()
            native_call.assert_not_called()
        self.set_orca(fail=None)
        self.scout()             # first dispatch creates and binds the objective's Run
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        with patch.object(orca, "run_current", wraps=orca.run_current) as owner_read:
            self.assertEqual(commands.status(self.repo, "widget", remote=False)["note"], "direct work")
            self.assertEqual(commands.listing()["objectives"][0]["objective"], "widget")
            self.assertFalse(gate.deliver(self.repo, "widget", check=True)["pass"])
            owner_read.assert_not_called()

    def test_dispatch_previews_check_ownership_before_reading_the_worker_census(self):
        self.opened()
        parent = self.scout()
        self.finish(parent["task"], {"outcome": "succeeded"})
        self.scout()
        self.write_routes(ROUTES + "max_active_workers_by_role:\n  investigate: 1\n")
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        entries = self.entries("widget")
        fresh = (self.scout, (), {})
        follow = (commands.dispatch, (self.repo, "widget"), {"follow_up": parent["assignment"], "spec": "More."})
        for command, args, kwargs in (fresh, follow):
            for dry_run in (False, True):
                with self.subTest(command=command.__name__, dry_run=dry_run), patch.object(
                        orca, "call", wraps=orca.call) as native_call:
                    self.refused("not_current_owner", command, *args, dry_run=dry_run, **kwargs)
                    native_call.assert_called_once_with("orchestration", "run-current")
        self.assertEqual(self.entries("widget"), entries)
        self.assertNotIn("capacity_reads", self.orca())

    def test_resume_can_take_over_a_completed_objective_to_retry_cleanup(self):
        self.opened(delivery=False)
        worker = self.scout()
        self.finish(worker["task"], {"outcome": "succeeded"})
        self.set_orca(release_stays="reclaimable")
        self.assertIn("next", commands.record(self.repo, "widget", met=["c1"], why="observed"))
        self.set_orca(release_stays=None)
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        self.refused("not_current_owner", gate.deliver, self.repo, "widget")
        self.assertEqual(commands.resume(self.repo, "widget")["state"], "closed")
        self.assertEqual(gate.deliver(self.repo, "widget")["cleanup"]["released"], [worker["dispatch"]])


class UnlockedExternalStepTests(CoreCase):
    def _assert_unlocked(self, path):
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def _is_locked(self, path):
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def _assert_locked(self, path):
        self.assertTrue(self._is_locked(path), f"expected {path} to be exclusively locked")

    def _checkout_lock_path(self, checkout):
        key = hashlib.sha256(os.fsencode(Path(checkout).resolve())).hexdigest()
        return paths.state_home() / "run-locks" / f"checkout-{key}.lock"

    def _fifo(self, name):
        path = self.tmp / name
        os.mkfifo(path)
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        return path, fd

    def _wait_fifo(self, fd, timeout=5.0):
        ready, _, _ = select.select([fd], [], [], timeout)
        self.assertTrue(ready, "timed out waiting on FIFO handshake")
        return os.read(fd, 4096)

    def _run_in_thread(self, fn, *args, **kwargs):
        outcome = {}

        def target():
            try:
                outcome["value"] = fn(*args, **kwargs)
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, outcome

    def _block_shell_check(self, started, release, *, exit_code=0, output=b"ok"):
        real_run = subprocess.run

        def wrapped(*args, **kwargs):
            if kwargs.get("shell") is True:
                started.set()
                self.assertTrue(release.wait(timeout=5))
                return subprocess.CompletedProcess(args[0], exit_code, output, b"")
            return real_run(*args, **kwargs)

        return patch.object(subprocess, "run", side_effect=wrapped)

    def test_open_holds_the_checkout_lock_after_the_objective_lock_and_before_the_run_locks(self):
        run = orca.run_create("Open run")
        locks = paths.state_home() / "run-locks"
        locks.mkdir(parents=True, exist_ok=True)
        run_lock = locks / f"{hashlib.sha256(run.encode()).hexdigest()}.lock"
        seen = {}
        real_checkout_lock, real_run_current = log.checkout_lock, orca.run_current

        def checkout_lock(checkout):
            seen["entered"] = (self._is_locked(log.path("acme--widgets", "widget")),
                               self._is_locked(locks / "rebind.lock"), self._is_locked(run_lock))
            return real_checkout_lock(checkout)

        def run_current():
            seen["checking"] = self._is_locked(self._checkout_lock_path(self.repo))
            return real_run_current()

        with patch.object(log, "checkout_lock", side_effect=checkout_lock), \
                patch.object(orca, "run_current", side_effect=run_current):
            self.opened(run=run)
        self.assertEqual(seen, {"entered": (True, False, False), "checking": True})
        self._assert_unlocked(self._checkout_lock_path(self.repo))

    def test_open_waits_for_a_host_step_holding_the_checkout_lock(self):
        flock = fcntl.flock

        def nonblocking(fd, op):
            flock(fd, op | fcntl.LOCK_NB)

        with log.checkout_lock(self.repo), patch.object(fcntl, "flock", side_effect=nonblocking):
            with self.assertRaises(BlockingIOError):
                self.opened()
        self.assertEqual(log.read(log.path("acme--widgets", "widget")), [])
        self.opened()
        self.assertEqual(commands.status(self.repo, "widget", remote=False)["state"], "open")

    def test_check_keeps_objective_lock_and_releases_run_and_rebind_locks(self):
        run_shared = orca.run_create("Shared run")
        self.opened(run=run_shared)
        commands.open_(self.repo, text="Sibling in same run", objective="same-run", run=run_shared)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
            run_other = orca.run_create("Other run")
            commands.open_(self.repo, text="Other run objective", objective="other-run", run=run_other)

        started, release = threading.Event(), threading.Event()
        with self._block_shell_check(started, release):
            thread, outcome = self._run_in_thread(commands.record, self.repo, "widget", check="long-test", met=["c1"])
            self.assertTrue(started.wait(timeout=5))
            try:
                # Objective and checkout locks stay held while CMD runs; rebinding and per-Run locks are released.
                self._assert_locked(log.path("acme--widgets", "widget"))
                self._assert_locked(self._checkout_lock_path(self.repo))
                self._assert_unlocked(paths.state_home() / "run-locks" / "rebind.lock")
                self._assert_unlocked(paths.state_home() / "run-locks" / f"{hashlib.sha256(run_shared.encode()).hexdigest()}.lock")

                # Other writers on the SAME Run (record without --check, dispatch, accept) succeed immediately.
                commands.record(self.repo, "same-run", note="same-run record while check blocked")
                self.assertEqual(commands.status(self.repo, "same-run", remote=False)["note"],
                                 "same-run record while check blocked")
                started_task = commands.dispatch(self.repo, "same-run", role="investigate", title="look", spec="Look.")
                self.finish(started_task["task"], {"outcome": "succeeded"})
                commands.accept(self.repo, "same-run", started_task["assignment"])

                # A record AND a resume in another objective on a DIFFERENT Run succeed immediately.
                with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
                    commands.record(self.repo, "other-run", note="other-run record while check blocked")
                    self.assertEqual(commands.status(self.repo, "other-run", remote=False)["note"],
                                     "other-run record while check blocked")
                with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_three"):
                    commands.resume(self.repo, "other-run")
                    self.assertEqual(self.entries("other-run")[-1]["fact"], "takeover")
            finally:
                release.set()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

        self._assert_unlocked(self._checkout_lock_path(self.repo))
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome["value"]["recorded"], ["check exit 0", "c1 met"])
        check_fact, crit = self.entries("widget")[-2:]
        self.assertEqual((check_fact["fact"], check_fact["exit"], check_fact["commit"], check_fact["tree"]),
                         ("check", 0, self.git(self.repo, "rev-parse", "HEAD"),
                          self.git(self.repo, "rev-parse", "HEAD^{tree}")))
        self.assertEqual((crit["id"], crit["state"], crit["facts"]), ("c1", "met", [check_fact["n"]]))

    def test_check_refuses_at_write_time_on_owner_or_binding_change(self):
        cases = (
            ("sibling_resume_away", "not_current_owner"),
            ("sibling_resume_away_and_back", "check_stale"),
            ("sibling_resume_away_and_back_failing_check", "check_stale"),
            ("binding_holder_changed", "check_stale"),
            ("owner_orca_unknown", "orca_unknown"),
        )
        for index, (case, expected_code) in enumerate(cases, 1):
            with self.subTest(case=case):
                os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"
                os.environ.pop("ORCA_PANE_KEY", None)
                self.set_orca(fail=None, pane_handles={})
                run = orca.run_create(f"Run {index}")
                obj_id = f"obj-{index}"
                sibling_id = f"sibling-{index}"
                commands.open_(self.repo, text=f"Objective {index}", objective=obj_id, run=run)
                commands.open_(self.repo, text=f"Sibling {index}", objective=sibling_id, run=run)
                if case == "binding_holder_changed":
                    os.environ["ORCA_PANE_KEY"] = "pane_widget"
                    self.set_orca(pane_handles={"pane_widget": "term_one"})

                started, release = threading.Event(), threading.Event()
                check_exit = 2 if case == "sibling_resume_away_and_back_failing_check" else 0
                target = log.path("acme--widgets", obj_id)
                with self._block_shell_check(started, release, exit_code=check_exit,
                                             output=b"fail" if check_exit else b"ok"):
                    thread, outcome = self._run_in_thread(commands.record, self.repo, obj_id, check="long-test", met=["c1"])
                    self.assertTrue(started.wait(timeout=5))
                    try:
                        if case == "sibling_resume_away":
                            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
                                commands.resume(self.repo, sibling_id)
                        elif case in ("sibling_resume_away_and_back", "sibling_resume_away_and_back_failing_check"):
                            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
                                commands.resume(self.repo, sibling_id)
                            commands.resume(self.repo, sibling_id)
                        elif case == "binding_holder_changed":
                            native = self.orca()["runs"]
                            native[run]["coordinator_handle"] = "term_reminted"
                            self.set_orca(runs=native, pane_handles={"pane_widget": "term_reminted"})
                        elif case == "owner_orca_unknown":
                            self.set_orca(fail="run-current")
                        bytes_before_write = target.read_bytes()
                    finally:
                        release.set()
                    thread.join(timeout=5)
                    self.assertFalse(thread.is_alive())

                os.environ.pop("ORCA_PANE_KEY", None)
                self.set_orca(fail=None, pane_handles={})
                self.assertIn("error", outcome)
                self.assertIsInstance(outcome["error"], PodError)
                self.assertEqual(outcome["error"].code, expected_code)
                self.assertEqual(target.read_bytes(), bytes_before_write)
                self.assertEqual(fold(self.entries(obj_id)).criteria["c1"]["state"], "open")

    def test_check_reacquire_does_not_deadlock_with_concurrent_resume(self):
        run_shared = orca.run_create("Shared run")
        self.opened(run=run_shared)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
            run_other = orca.run_create("Other run")
            commands.open_(self.repo, text="Other run objective", objective="other-run", run=run_other)

        # Case 1: resume on another objective holds rebind.lock exclusively while check finishes CMD and re-acquires.
        check_started, check_release = threading.Event(), threading.Event()
        in_run_use, resume_release = threading.Event(), threading.Event()
        reacquiring = threading.Event()
        real_run_use, real_rebind_lock = orca.run_use, log.rebind_lock

        def paused_run_use(run_id):
            in_run_use.set()
            self.assertTrue(resume_release.wait(timeout=5))
            return real_run_use(run_id)

        def traced_rebind_lock(*, shared=False):
            if shared and in_run_use.is_set():
                reacquiring.set()
            return real_rebind_lock(shared=shared)

        target = log.path("acme--widgets", "widget")
        before_bytes = target.read_bytes()
        with (self._block_shell_check(check_started, check_release),
              patch.object(orca, "run_use", side_effect=paused_run_use),
              patch.object(log, "rebind_lock", side_effect=traced_rebind_lock)):
            check_thread, check_out = self._run_in_thread(commands.record, self.repo, "widget", check="long-test")
            self.assertTrue(check_started.wait(timeout=5))
            resume_thread, resume_out = self._run_in_thread(commands.resume, self.repo, "other-run")
            try:
                self.assertTrue(in_run_use.wait(timeout=5))
                check_release.set()
                self.assertTrue(reacquiring.wait(timeout=5))
            finally:
                check_release.set()
                resume_release.set()
            resume_thread.join(timeout=5)
            check_thread.join(timeout=5)
            self.assertFalse(resume_thread.is_alive())
            self.assertFalse(check_thread.is_alive())

        self.assertNotIn("error", resume_out)
        self.assertEqual(self.entries("other-run")[-1]["fact"], "takeover")
        self.assertIsInstance(check_out.get("error"), PodError)
        self.assertEqual(check_out["error"].code, "not_current_owner")
        self.assertEqual(target.read_bytes(), before_bytes)

        # Case 2: resume on the same objective waits on the objective lock (holding no rebind.lock) while check finishes.
        commands.resume(self.repo, "widget")
        check_started, check_release = threading.Event(), threading.Event()
        resume_waiting = threading.Event()
        real_writer = log.writer

        def traced_writer(path, *, create=False):
            if check_started.is_set() and path == target:
                resume_waiting.set()
            return real_writer(path, create=create)

        with (self._block_shell_check(check_started, check_release),
              patch.object(log, "writer", side_effect=traced_writer)):
            check_thread, check_out = self._run_in_thread(commands.record, self.repo, "widget", check="long-test")
            self.assertTrue(check_started.wait(timeout=5))
            resume_thread, resume_out = self._run_in_thread(commands.resume, self.repo, "widget")
            try:
                self.assertTrue(resume_waiting.wait(timeout=5))
            finally:
                check_release.set()
            check_thread.join(timeout=5)
            resume_thread.join(timeout=5)
            self.assertFalse(check_thread.is_alive())
            self.assertFalse(resume_thread.is_alive())

        self.assertNotIn("error", check_out)
        self.assertNotIn("error", resume_out)
        self.assertEqual([entry["fact"] for entry in self.entries("widget")[-2:]], ["check", "takeover"])

    def test_same_checkout_checks_serialize_and_preserve_tested_binding(self):
        commit_a = self.commit({"README.md": "tested-by-a\n"}, "commit-a")
        tree_a = self.git(self.repo, "rev-parse", "HEAD^{tree}")
        self.git(self.repo, "switch", "-q", "-c", "other")
        self.commit({"README.md": "other-commit\n"}, "commit-b")
        self.git(self.repo, "switch", "-q", "work")

        run_shared = orca.run_create("Shared run")
        self.opened(run=run_shared)
        commands.open_(self.repo, text="Sibling on same checkout", objective="sibling", run=run_shared)

        a_started_path, a_started_fd = self._fifo("a_started.fifo")
        a_release_path, a_release_fd = self._fifo("a_release.fifo")
        events_path = self.tmp / "events.log"
        a_saw_path = self.tmp / "a_saw.txt"
        b_saw_widget_log = self.tmp / "b_saw_widget.jsonl"
        widget_log = log.path("acme--widgets", "widget")
        checkout_lock = self._checkout_lock_path(self.repo)

        cmd_a = (
            f"printf 'a:start\\n' >> {shlex.quote(str(events_path))} && "
            f"cat README.md > {shlex.quote(str(a_saw_path))} && "
            f"printf 'started\\n' > {shlex.quote(str(a_started_path))} && "
            f"read _ < {shlex.quote(str(a_release_path))} && "
            f"cat README.md >> {shlex.quote(str(a_saw_path))} && "
            f"printf 'a:end\\n' >> {shlex.quote(str(events_path))}"
        )
        cmd_b = (
            f"printf 'b:start\\n' >> {shlex.quote(str(events_path))} && "
            f"cp {shlex.quote(str(widget_log))} {shlex.quote(str(b_saw_widget_log))} && "
            f"git switch -q other && git switch -q work && "
            f"printf 'b:end\\n' >> {shlex.quote(str(events_path))}"
        )

        # Verify checkout lock is already held before commit/tree capture begins, and observe B's preflight completion.
        real_dirty = gitio.dirty
        dirty_locked = []

        def checked_dirty(cwd, *, untracked=True):
            dirty_locked.append(self._is_locked(checkout_lock))
            return real_dirty(cwd, untracked=untracked)

        real_checkout_lock = log.checkout_lock
        checkout_calls = 0
        b_preflight_done = threading.Event()

        def traced_checkout_lock(checkout):
            nonlocal checkout_calls
            checkout_calls += 1
            if checkout_calls == 2:
                b_preflight_done.set()
            return real_checkout_lock(checkout)

        real_append = log.Writer.append
        append_locked = []

        def checked_append(writer_self, *entries):
            append_locked.append(self._is_locked(checkout_lock))
            return real_append(writer_self, *entries)

        with (patch.object(gitio, "dirty", side_effect=checked_dirty),
              patch.object(log, "checkout_lock", side_effect=traced_checkout_lock),
              patch.object(log.Writer, "append", autospec=True, side_effect=checked_append)):
            thread_a, out_a = self._run_in_thread(commands.record, self.repo, "widget", check=cmd_a, met=["c1"])
            thread_b, out_b = None, {}
            try:
                self._wait_fifo(a_started_fd)
                self._assert_locked(checkout_lock)
                self._assert_unlocked(paths.state_home() / "run-locks" / "rebind.lock")
                self._assert_unlocked(paths.state_home() / "run-locks" / f"{hashlib.sha256(run_shared.encode()).hexdigest()}.lock")

                thread_b, out_b = self._run_in_thread(commands.record, self.repo, "sibling", check=cmd_b)
                self.assertTrue(b_preflight_done.wait(timeout=5))
                self.assertEqual(events_path.read_text().splitlines(), ["a:start"])
            finally:
                os.write(a_release_fd, b"go\n")
            thread_a.join(timeout=5)
            if thread_b is not None:
                thread_b.join(timeout=5)
            self.assertFalse(thread_a.is_alive())
            self.assertFalse(thread_b.is_alive())

        self.assertNotIn("error", out_a)
        self.assertNotIn("error", out_b)
        self.assertEqual(events_path.read_text().splitlines(), ["a:start", "a:end", "b:start", "b:end"])
        self.assertEqual(a_saw_path.read_text(), "tested-by-a\ntested-by-a\n")
        self.assertEqual(dirty_locked, [True, True, True, True])
        self.assertEqual(append_locked, [True, True])

        # When B's check finally started, A's check fact was already durably recorded on disk.
        widget_at_b_start = log.read(b_saw_widget_log)
        check_at_b_start = [entry for entry in widget_at_b_start if entry.get("fact") == "check"]
        self.assertEqual(len(check_at_b_start), 1)
        self.assertEqual((check_at_b_start[0]["commit"], check_at_b_start[0]["tree"]), (commit_a, tree_a))

        check_a, crit_a = self.entries("widget")[-2:]
        self.assertEqual((check_a["fact"], check_a["exit"], check_a["commit"], check_a["tree"]),
                         ("check", 0, commit_a, tree_a))
        self.assertEqual((crit_a["id"], crit_a["state"], crit_a["facts"]), ("c1", "met", [check_a["n"]]))
        check_b = self.entries("sibling")[-1]
        self.assertEqual((check_b["fact"], check_b["exit"], check_b["commit"], check_b["tree"]),
                         ("check", 0, commit_a, tree_a))
        self._assert_unlocked(checkout_lock)

    def test_queued_check_rechecks_owner_before_running_cmd(self):
        run_shared = orca.run_create("Shared run")
        self.opened(run=run_shared)
        commands.open_(self.repo, text="Sibling in same run", objective="sibling", run=run_shared)
        commands.open_(self.repo, text="Holder on same checkout", objective="holder")

        widget_log = log.path("acme--widgets", "widget")
        checkout_lock = self._checkout_lock_path(self.repo)

        for case, expected_code, resume_back in (
            ("moved_away", "not_current_owner", False),
            ("moved_away_and_back", "check_stale", True),
        ):
            with self.subTest(case=case):
                if resume_back:
                    commands.resume(self.repo, "sibling")
                before_bytes = widget_log.read_bytes()
                marker = self.tmp / f"cmd-ran-{case}.marker"
                holder_started_path, holder_started_fd = self._fifo(f"holder_started_{case}.fifo")
                holder_release_path, holder_release_fd = self._fifo(f"holder_release_{case}.fifo")
                cmd_holder = (
                    f"printf 'started\\n' > {shlex.quote(str(holder_started_path))} && "
                    f"read _ < {shlex.quote(str(holder_release_path))}"
                )
                cmd_queued = f"touch {shlex.quote(str(marker))}"

                real_checkout_lock = log.checkout_lock
                checkout_calls = 0
                queued_waiting = threading.Event()

                def traced_checkout_lock(checkout):
                    nonlocal checkout_calls
                    checkout_calls += 1
                    if checkout_calls == 2:
                        queued_waiting.set()
                    return real_checkout_lock(checkout)

                with patch.object(log, "checkout_lock", side_effect=traced_checkout_lock):
                    holder_thread, holder_out = self._run_in_thread(
                        commands.record, self.repo, "holder", check=cmd_holder
                    )
                    queued_thread, queued_out = None, {}
                    try:
                        self._wait_fifo(holder_started_fd)
                        self._assert_locked(checkout_lock)

                        queued_thread, queued_out = self._run_in_thread(
                            commands.record, self.repo, "widget", check=cmd_queued
                        )
                        self.assertTrue(queued_waiting.wait(timeout=5))

                        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
                            commands.resume(self.repo, "sibling")
                        if resume_back:
                            commands.resume(self.repo, "sibling")
                    finally:
                        os.write(holder_release_fd, b"go\n")
                    holder_thread.join(timeout=5)
                    if queued_thread is not None:
                        queued_thread.join(timeout=5)
                    self.assertFalse(holder_thread.is_alive())
                    self.assertFalse(queued_thread.is_alive())

                self.assertNotIn("error", holder_out)
                self.assertIsInstance(queued_out.get("error"), PodError)
                self.assertEqual(queued_out["error"].code, expected_code)
                self.assertFalse(marker.exists())
                self.assertEqual(widget_log.read_bytes(), before_bytes)
                self._assert_unlocked(checkout_lock)

    def test_different_checkouts_run_checks_concurrently(self):
        run_shared = orca.run_create("Shared run")
        self.opened(run=run_shared)
        other_wt = self.tmp / "other-worktree"
        self.git(self.repo, "worktree", "add", "-q", "-b", "side", str(other_wt))
        (other_wt / "SIDE.md").write_text("side checkout\n")
        self.git(other_wt, "add", "SIDE.md")
        self.git(other_wt, "commit", "-q", "-m", "side commit")
        commands.open_(other_wt, text="Second checkout in same run", objective="side", run=run_shared)

        commit_a = self.git(self.repo, "rev-parse", "HEAD")
        tree_a = self.git(self.repo, "rev-parse", "HEAD^{tree}")
        commit_b = self.git(other_wt, "rev-parse", "HEAD")
        tree_b = self.git(other_wt, "rev-parse", "HEAD^{tree}")
        self.assertNotEqual(commit_a, commit_b)

        a_entered_path, a_entered_fd = self._fifo("wt_a_entered.fifo")
        b_entered_path, b_entered_fd = self._fifo("wt_b_entered.fifo")
        a_release_path, a_release_fd = self._fifo("wt_a_release.fifo")
        b_release_path, b_release_fd = self._fifo("wt_b_release.fifo")

        cmd_a = f"printf 'a\\n' > {shlex.quote(str(a_entered_path))} && read _ < {shlex.quote(str(a_release_path))}"
        cmd_b = f"printf 'b\\n' > {shlex.quote(str(b_entered_path))} && read _ < {shlex.quote(str(b_release_path))}"

        thread_a, out_a = self._run_in_thread(commands.record, self.repo, "widget", check=cmd_a, met=["c1"])
        thread_b, out_b = self._run_in_thread(commands.record, other_wt, "side", check=cmd_b, met=["c1"])
        try:
            # Both checks must enter their CMD concurrently before either is released.
            self._wait_fifo(a_entered_fd)
            self._wait_fifo(b_entered_fd)
            self._assert_locked(self._checkout_lock_path(self.repo))
            self._assert_locked(self._checkout_lock_path(other_wt))
            self._assert_unlocked(paths.state_home() / "run-locks" / "rebind.lock")
            self._assert_unlocked(paths.state_home() / "run-locks" / f"{hashlib.sha256(run_shared.encode()).hexdigest()}.lock")
        finally:
            os.write(a_release_fd, b"go\n")
            os.write(b_release_fd, b"go\n")
        thread_a.join(timeout=5)
        thread_b.join(timeout=5)
        self.assertFalse(thread_a.is_alive())
        self.assertFalse(thread_b.is_alive())

        self.assertNotIn("error", out_a)
        self.assertNotIn("error", out_b)
        check_a = self.entries("widget")[-2]
        check_b = self.entries("side")[-2]
        self.assertEqual((check_a["commit"], check_a["tree"]), (commit_a, tree_a))
        self.assertEqual((check_b["commit"], check_b["tree"]), (commit_b, tree_b))
        self._assert_unlocked(self._checkout_lock_path(self.repo))
        self._assert_unlocked(self._checkout_lock_path(other_wt))

    def test_check_no_commit_and_non_git_behave_as_main(self):
        # Unborn HEAD with untracked file records an unbound check and releases the checkout lock; clean unborn refuses commit_unknown.
        self.opened()
        self.git(self.repo, "switch", "-q", "--orphan", "unborn-wip")
        (self.repo / "wip.txt").write_text("untracked\n")
        commands.record(self.repo, "widget", check="true")
        fact = self.entries("widget")[-1]
        self.assertEqual((fact["fact"], fact["exit"]), ("check", 0))
        self.assertNotIn("commit", fact)
        self.assertNotIn("tree", fact)
        self._assert_unlocked(self._checkout_lock_path(self.repo))

        (self.repo / "wip.txt").unlink()
        self.refused("commit_unknown", commands.record, self.repo, "widget", check="true")
        self._assert_unlocked(self._checkout_lock_path(self.repo))

        # Folder workspace (non-Git): refuses folder_no_delivery without creating any checkout lock for it.
        folder_dir = (self.tmp / "folder-ws").resolve()
        folder_dir.mkdir()
        project_id = "11111111-2222-3333-4444-555555555555"
        self.set_orca(
            folders=[{"id": "folder:f-1", "repoId": project_id, "path": str(folder_dir),
                      "address": "folder:f-1", "instanceId": "i-1"}],
            repos={project_id: "folder"},
            terminals={"term_one": "folder:f-1"},
        )
        commands.open_(folder_dir, text="Folder work", objective="notes", criteria=["done"], delivery=False)
        folder_lock = self._checkout_lock_path(folder_dir)
        self.refused("folder_no_delivery", commands.record, folder_dir, "notes", check="true")
        self.assertFalse(folder_lock.exists())
