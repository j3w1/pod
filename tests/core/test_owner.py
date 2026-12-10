import fcntl
import hashlib
import os
import threading
from unittest.mock import call, patch

from pod import commands, gate, gitio, log, orca, paths
from pod.errors import PodError
from pod.state import fold
from tests.core.support import CoreCase, ROUTES


class OwnerTests(CoreCase):
    def scout(self, **options):
        return commands.dispatch(self.repo, "widget", role="investigate", title="look", spec="Look.", **options)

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
        for name, call, args, kwargs in calls:
            for code, terminal in (("not_current_owner", "term_one"), ("orca_unknown", "term_two")):
                with self.subTest(command=name, refusal=code), patch.object(orca, "call", side_effect=check_lock) as native_call:
                    os.environ["ORCA_TERMINAL_HANDLE"] = terminal
                    if code == "orca_unknown":
                        self.set_orca(fail="run-current")
                    problem = self.refused(code, call, *args, **kwargs)
                    if code == "not_current_owner":
                        self.assertIn("pod resume --objective widget", problem.fix)
                    native_call.assert_called_once_with("orchestration", "run-current")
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

    def test_check_releases_locks_for_same_run_other_run_and_resume(self):
        run_shared = orca.run_create("Shared run")
        self.opened(run=run_shared)
        commands.open_(self.repo, text="Sibling in same run", objective="same-run", run=run_shared)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
            run_other = orca.run_create("Other run")
            commands.open_(self.repo, text="Other run objective", objective="other-run", run=run_other)

        started, release = threading.Event(), threading.Event()

        def blocked_check(root, command):
            started.set()
            self.assertTrue(release.wait(timeout=5))
            return 0, "ok"

        with patch.object(commands, "_exec_check", side_effect=blocked_check):
            thread, outcome = self._run_in_thread(commands.record, self.repo, "widget", check="long-test", met=["c1"])
            self.assertTrue(started.wait(timeout=5))
            try:
                # Zero Pod locks held while CMD runs: objective lock, rebinding lock, and per-Run lock are all free.
                self._assert_unlocked(log.path("acme--widgets", "widget"))
                self._assert_unlocked(paths.state_home() / "run-locks" / "rebind.lock")
                self._assert_unlocked(paths.state_home() / "run-locks" / f"{hashlib.sha256(run_shared.encode()).hexdigest()}.lock")

                # A record in another objective sharing the SAME Run succeeds immediately.
                commands.record(self.repo, "same-run", note="same-run record while check blocked")
                self.assertEqual(commands.status(self.repo, "same-run", remote=False)["note"],
                                 "same-run record while check blocked")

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

        self.assertNotIn("error", outcome)
        self.assertEqual(outcome["value"]["recorded"], ["check exit 0", "c1 met"])
        check_fact, crit = self.entries("widget")[-2:]
        self.assertEqual((check_fact["fact"], check_fact["exit"], check_fact["commit"]),
                         ("check", 0, self.git(self.repo, "rev-parse", "HEAD")))
        self.assertEqual((crit["id"], crit["state"], crit["facts"]), ("c1", "met", [check_fact["n"]]))

    def test_check_refuses_at_write_time_on_log_binding_commit_or_tracked_tree_change(self):
        cases = (
            ("drop_criterion", "check_stale"),
            ("drop_criterion_failing_check", "check_stale"),
            ("pr_changed", "check_stale"),
            ("accept_recorded", "check_stale"),
            ("another_record", "check_stale"),
            ("objective_dropped", "check_stale"),
            ("objective_branch_changed", "check_stale"),
            ("rebind_other_conversation", "not_current_owner"),
            ("rebind_same_conversation", "check_stale"),
            ("sibling_rebind_away_and_back", "check_stale"),
            ("owner_orca_unknown", "orca_unknown"),
            ("commit_changed", "check_stale"),
            ("tracked_clean_to_dirty", "check_stale"),
            ("tracked_different_dirty_tree", "check_stale"),
            ("tracked_staged_change", "check_stale"),
        )
        for index, (case, expected_code) in enumerate(cases, 1):
            with self.subTest(case=case):
                os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"
                self.set_orca(fail=None)
                self.git(self.repo, "checkout", "-q", "--", ".")
                self.git(self.repo, "reset", "-q")
                self.git(self.repo, "clean", "-qfd")
                run = orca.run_create(f"Run {index}")
                obj_id = f"obj-{index}"
                commands.open_(self.repo, text=f"Objective {index}", objective=obj_id, run=run)
                sibling_id = f"sibling-{index}"
                worker = None
                if case == "sibling_rebind_away_and_back":
                    commands.open_(self.repo, text=f"Sibling {index}", objective=sibling_id, run=run)
                elif case == "accept_recorded":
                    worker = commands.dispatch(self.repo, obj_id, role="investigate", title="look", spec="Look.")
                    self.finish(worker["task"], {"outcome": "succeeded"})
                elif case in ("tracked_different_dirty_tree", "tracked_staged_change"):
                    (self.repo / "README.md").write_text(f"dirty-v1-{index}\n")

                started, release = threading.Event(), threading.Event()
                check_exit = 2 if case == "drop_criterion_failing_check" else 0

                def blocked_check(root, command, _started=started, _release=release, _exit=check_exit):
                    _started.set()
                    self.assertTrue(_release.wait(timeout=5))
                    return _exit, "fail" if _exit else "ok"

                target = log.path("acme--widgets", obj_id)
                with patch.object(commands, "_exec_check", side_effect=blocked_check):
                    thread, outcome = self._run_in_thread(commands.record, self.repo, obj_id, check="long-test", met=["c1"])
                    self.assertTrue(started.wait(timeout=5))
                    try:
                        if case in ("drop_criterion", "drop_criterion_failing_check"):
                            commands.record(self.repo, obj_id, drop_criterion=["c1"], why="superseded")
                        elif case == "pr_changed":
                            commands.record(self.repo, obj_id, pr=42)
                        elif case == "accept_recorded":
                            commands.accept(self.repo, obj_id, worker["assignment"])
                        elif case == "another_record":
                            commands.record(self.repo, obj_id, note="concurrent record")
                        elif case == "objective_dropped":
                            commands.drop(self.repo, obj_id, why="cancelled")
                        elif case == "objective_branch_changed":
                            commands.record(self.repo, obj_id, branch="other-branch")
                        elif case == "rebind_other_conversation":
                            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
                                commands.resume(self.repo, obj_id)
                        elif case == "rebind_same_conversation":
                            commands.resume(self.repo, obj_id)
                        elif case == "sibling_rebind_away_and_back":
                            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_two"):
                                commands.resume(self.repo, sibling_id)
                            commands.resume(self.repo, sibling_id)
                        elif case == "owner_orca_unknown":
                            self.set_orca(fail="run-current")
                        elif case == "commit_changed":
                            self.commit({f"f{index}.txt": f"{index}\n"})
                        elif case == "tracked_clean_to_dirty":
                            (self.repo / "README.md").write_text(f"clean-to-dirty-{index}\n")
                        elif case == "tracked_different_dirty_tree":
                            (self.repo / "README.md").write_text(f"dirty-v2-{index}\n")
                        elif case == "tracked_staged_change":
                            self.git(self.repo, "add", "README.md")
                        bytes_before_write = target.read_bytes()
                    finally:
                        release.set()
                    thread.join(timeout=5)
                    self.assertFalse(thread.is_alive())

                self.set_orca(fail=None)
                self.assertIn("error", outcome)
                self.assertIsInstance(outcome["error"], PodError)
                self.assertEqual(outcome["error"].code, expected_code)
                # Nothing stale was appended: log stays byte-identical.
                self.assertEqual(target.read_bytes(), bytes_before_write)
                if case in ("drop_criterion", "drop_criterion_failing_check"):
                    self.assertEqual(fold(self.entries(obj_id)).criteria["c1"]["state"], "dropped")

    def test_check_refuses_when_head_moves_between_post_check_reads(self):
        first_commit = self.git(self.repo, "rev-parse", "HEAD")
        second_commit = self.commit({"other.txt": "other\n"})
        self.opened()
        target = log.path("acme--widgets", "widget")
        real_tracked = gitio.tracked_state

        for case in ("before_tracked_state", "after_tracked_state", "bounce_around_tracked_state"):
            with self.subTest(case=case):
                self.git(self.repo, "reset", "--hard", "-q", first_commit)
                before_bytes = target.read_bytes()
                calls = 0

                def racing_tracked_state(cwd, base="HEAD", _case=case):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        if _case in ("before_tracked_state", "bounce_around_tracked_state"):
                            self.git(self.repo, "reset", "--hard", "-q", second_commit)
                        result = real_tracked(cwd, base=base)
                        if _case == "after_tracked_state":
                            self.git(self.repo, "reset", "--hard", "-q", second_commit)
                        elif _case == "bounce_around_tracked_state":
                            self.git(self.repo, "reset", "--hard", "-q", first_commit)
                        return result
                    return real_tracked(cwd, base=base)

                with patch.object(gitio, "tracked_state", side_effect=racing_tracked_state):
                    self.refused("check_stale", commands.record, self.repo, "widget", check="true", met=["c1"])
                self.assertEqual(target.read_bytes(), before_bytes)
