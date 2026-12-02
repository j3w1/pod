import fcntl
import os
from unittest.mock import patch

from pod import commands, gate, log, orca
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

    def test_binding_must_name_this_run_and_agree_with_reported_handle_and_latest_takeover(self):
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
                             ({"coordinator_handle": "term_one"}, "not_current_owner"),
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

    def test_direct_work_without_a_run_and_read_only_commands_do_not_check_ownership(self):
        self.opened()
        self.set_orca(fail="run-current")
        with patch.object(orca, "call", wraps=orca.call) as native_call:
            commands.record(self.repo, "widget", note="direct work")
            self.opened()
            native_call.assert_not_called()
        self.scout()             # first dispatch creates and binds the objective's Run
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_two"
        with patch.object(orca, "run_current", wraps=orca.run_current) as owner_read:
            self.assertEqual(commands.status(self.repo, "widget", remote=False)["note"], "direct work")
            self.assertEqual(commands.listing()["objectives"][0]["objective"], "widget")
            self.assertFalse(gate.deliver(self.repo, "widget", check=True)["pass"])
            owner_read.assert_not_called()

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
