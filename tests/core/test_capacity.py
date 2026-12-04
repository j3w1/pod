"""Run mail from host cap refusals through the fake Orca."""

from contextlib import redirect_stderr
import io
import json
import os
from unittest.mock import patch

from pod import capacity, commands, orca, paths
from tests.core.support import CoreCase, ROUTES


class WorkerCapWakeTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.opened()
        self.queue = paths.state_home() / "worker-cap-waiting.json"

    def start(self, objective="widget", role="implement", **options):
        return commands.dispatch(self.repo, objective, role=role, title="Worker", spec="Do the work.", **options)

    def waiting(self):
        return json.loads(self.queue.read_text())["waiting"] if self.queue.exists() else {}

    def objective_run(self, objective):
        return next(row["run"] for row in reversed(self.entries(objective)) if row.get("run"))

    def wait(self, objective, role="implement"):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=f"term_{objective}"):
            commands.open_(self.repo, objective=objective, text="Separate work")
            self.refused("worker_cap", self.start, objective, role)
        return self.objective_run(objective)

    def finish_and_accept(self, worker):
        self.finish(worker["task"], {"outcome": "succeeded"})
        return commands.accept(self.repo, "widget", worker["assignment"], discarded=True)

    def mail(self):
        return self.orca().get("run_mail", [])

    def test_dry_run_never_binds_or_queues_and_real_refusals_wait_once_per_run(self):
        self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_waiter"):
            commands.open_(self.repo, objective="waiter", text="Wait for a slot")
            self.assertEqual(self.start("waiter", dry_run=True)["refused"]["code"], "worker_cap")
            self.assertFalse(self.queue.exists())
            self.assertEqual(len(self.orca()["runs"]), 1)
            with patch.object(capacity, "time", return_value=100):
                self.refused("worker_cap", self.start, "waiter")
            with patch.object(capacity, "time", return_value=200):
                self.refused("worker_cap", self.start, "waiter", "review", route="codex/sol/high", reason="test review")
        run = self.objective_run("waiter")
        self.assertEqual(len(self.orca()["runs"]), 2)
        self.assertEqual(list(self.waiting()), [run])
        self.assertEqual(self.waiting()[run]["at"], 100)
        self.assertEqual(self.waiting()[run]["role"], "review")
        self.assertEqual(self.orca()["starts"], 1)

    def test_accept_wakes_only_the_oldest_waiter_and_a_repeat_sends_nothing(self):
        worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        first = self.wait("first")
        second = self.wait("second")
        self.finish_and_accept(worker)
        self.assertEqual(self.mail(), [{"to": f"run:{first}", "subject": "Worker slot available",
                                        "body": "a worker slot is free; retry your dispatch"}])
        self.assertEqual(list(self.waiting()), [second])
        commands.accept(self.repo, "widget", worker["assignment"], discarded=True)
        self.assertEqual(len(self.mail()), 1)

    def test_accept_before_any_waiter_does_not_wake_a_later_waiter_on_repeat(self):
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        worker = self.start()
        self.assertFalse(self.queue.exists())
        reads = self.orca()["capacity_reads"]
        self.finish_and_accept(worker)
        self.assertEqual(self.orca()["capacity_reads"], reads)

        replacement = self.start()
        waiting = self.wait("waiter")
        self.finish(replacement["task"], {"outcome": "succeeded"})
        commands.accept(self.repo, "widget", worker["assignment"], discarded=True)
        self.assertEqual(self.mail(), [])
        self.assertEqual(list(self.waiting()), [waiting])

    def test_accept_without_caps_leaves_the_waiting_list_absent(self):
        worker = self.start()
        self.finish_and_accept(worker)
        self.assertEqual(self.orca().get("capacity_reads", 0), 0)
        self.assertFalse(self.queue.exists())
        self.assertFalse(self.queue.with_suffix(".lock").exists())

    def nested_coordinator(self):
        commands.open_(self.repo, objective="parent", text="Parent Run")
        parent = self.start("parent", "investigate")
        return self.orca()["workers"][parent["dispatch"]]["agentTerminalHandle"]

    def test_dispatched_coordinator_wakes_the_waiting_run_after_its_handle_changes(self):
        sender = self.nested_coordinator()
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=sender):
            worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        waiting = self.wait("waiter")
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_reminted"):
            orca.run_use(waiting)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=sender):
            self.refused("dispatch_run_mismatch", orca.call, "orchestration", "send",
                         "--environment", "local", "--to", f"run:{waiting}", "--type", "handoff",
                         "--retry-request", "explicit-run", "--subject", "Capacity", "--body", "Test")
            self.finish_and_accept(worker)
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{waiting}"])
        self.assertEqual(self.waiting(), {})

    def test_dispatched_coordinator_reports_an_unreachable_waiter_and_can_wake_the_next(self):
        sender = self.nested_coordinator()
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=sender):
            worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        unreachable = self.wait("unreachable")
        waiting = self.wait("waiter")
        runs = self.orca()["runs"]
        runs[unreachable]["coordinator_handle"] = None
        self.set_orca(runs=runs)
        diagnostic = io.StringIO()
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=sender), redirect_stderr(diagnostic):
            self.finish_and_accept(worker)
        self.assertIn("dispatch_run_mismatch", diagnostic.getvalue())
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{waiting}"])
        self.assertEqual(list(self.waiting()), [unreachable])

    def test_misdirected_wake_keeps_the_waiter_and_resolves_its_new_coordinator_on_repeat(self):
        worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        waiting = self.wait("waiter")
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_other"):
            other = orca.run_create("Other Run")
        resolve = orca.capacity_recipient

        def resolve_before_takeover(run):
            recipient = resolve(run)
            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_new"):
                orca.run_use(run)
            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=recipient):
                orca.run_use(other)
            return recipient

        diagnostic = io.StringIO()
        with patch.object(orca, "capacity_recipient", side_effect=resolve_before_takeover), redirect_stderr(diagnostic):
            self.finish_and_accept(worker)
        self.assertIn("wake_misdirected", diagnostic.getvalue())
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{other}"])
        self.assertEqual(list(self.waiting()), [waiting])
        self.assertNotIn("recipient", self.waiting()[waiting])
        self.assertNotIn("request", self.waiting()[waiting])

        commands.accept(self.repo, "widget", worker["assignment"], discarded=True)
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{other}", f"run:{waiting}"])
        self.assertEqual(self.waiting(), {})

    def test_a_full_role_is_skipped_for_the_oldest_eligible_role(self):
        self.start()
        scout = self.start(role="investigate")
        self.write_routes(ROUTES + "max_active_workers_by_role:\n  implement: 1\n  investigate: 1\n")
        blocked = self.wait("blocked")
        eligible = self.wait("eligible", "investigate")
        later = self.wait("later", "investigate")
        self.finish_and_accept(scout)
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{eligible}"])
        self.assertEqual(list(self.waiting()), [blocked, later])

    def test_failed_send_leaves_the_first_waiter_for_the_next_observation(self):
        first_worker = self.start()
        second_worker = self.start(role="investigate")
        self.write_routes(ROUTES + "max_active_workers: 2\nmax_active_workers_by_role:\n  investigate: 2\n")
        first = self.wait("first")
        second = self.wait("second")
        self.set_orca(wake_refuses=True)
        self.finish_and_accept(first_worker)
        self.assertEqual(self.orca()["wake_attempts"], 1)
        self.assertEqual(self.mail(), [])
        self.assertEqual(list(self.waiting()), [first, second])
        self.set_orca(wake_refuses=False)
        self.finish_and_accept(second_worker)
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{first}"])
        self.assertEqual(list(self.waiting()), [second])

    def test_cleanup_retries_a_failed_wake_after_releasing_the_worker(self):
        worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        waiting = self.wait("waiter")
        self.finish(worker["task"], {"outcome": "succeeded"})
        self.set_orca(wake_refuses=True)
        with redirect_stderr(io.StringIO()):
            commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual(self.orca()["wake_attempts"], 1)
        self.assertEqual(self.orca()["workers"][worker["dispatch"]]["terminalState"], "released")
        self.assertEqual(self.mail(), [])
        self.assertEqual(list(self.waiting()), [waiting])

        self.set_orca(wake_refuses=False)
        commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{waiting}"])
        self.assertEqual(self.waiting(), {})

    def test_accept_retries_a_wake_after_an_incomplete_census(self):
        worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        waiting = self.wait("waiter")
        reads = self.orca()["capacity_reads"]
        self.set_orca(capacity_scope="bound")
        self.finish_and_accept(worker)
        self.assertEqual(self.orca()["capacity_reads"], reads + 1)
        self.assertEqual(self.mail(), [])
        self.assertEqual(list(self.waiting()), [waiting])

        self.set_orca(capacity_scope=None)
        output = commands.accept(self.repo, "widget", worker["assignment"], discarded=True)
        self.assertTrue(output["already"])
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{waiting}"])
        self.assertEqual(self.waiting(), {})

    def test_lost_send_receipt_is_read_back_by_a_different_coordinator(self):
        first_worker = self.start()
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_another"):
            commands.open_(self.repo, objective="another", text="Another worker")
            second_worker = self.start("another")
        self.write_routes(ROUTES + "max_active_workers: 2\n")
        waiting = self.wait("waiter")
        self.set_orca(lose_wake_reply=True)
        self.finish_and_accept(first_worker)
        self.assertEqual(list(self.waiting()), [waiting])
        self.finish(second_worker["task"], {"outcome": "succeeded"})
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_another"):
            commands.accept(self.repo, "another", second_worker["assignment"], discarded=True)
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{waiting}"])
        self.assertEqual(self.orca()["wake_attempts"], 1)
        self.assertEqual(self.waiting(), {})

    def test_pending_send_is_replayed_under_the_same_request_and_clears_its_waiter(self):
        first_worker = self.start()
        second_worker = self.start(role="investigate")
        self.write_routes(ROUTES + "max_active_workers: 2\nmax_active_workers_by_role:\n  investigate: 2\n")
        waiting = self.wait("waiter")
        self.set_orca(lose_pending_wake_reply=True)
        with redirect_stderr(io.StringIO()):
            self.finish_and_accept(first_worker)
        request = self.waiting()[waiting]["request"]
        self.assertEqual(orca.call("orchestration", "request-show", "--request", request)["state"], "pending")
        self.assertEqual(self.mail(), [])
        self.finish_and_accept(second_worker)
        self.assertEqual(self.orca()["wake_requests"], [request, request])
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{waiting}"])
        self.assertEqual(self.waiting(), {})

    def test_orca_refusing_a_pending_replay_leaves_its_waiter_and_wakes_the_next(self):
        first_worker = self.start()
        second_worker = self.start(role="investigate")
        self.write_routes(ROUTES + "max_active_workers: 2\nmax_active_workers_by_role:\n  investigate: 2\n")
        waiting = self.wait("waiter")
        later = self.wait("later")
        self.set_orca(lose_pending_wake_reply=True, wake_pending_stays=True)
        diagnostic = io.StringIO()
        with redirect_stderr(diagnostic):
            self.finish_and_accept(first_worker)
            request = self.waiting()[waiting]["request"]
            self.finish_and_accept(second_worker)
        self.assertIn("operation_unknown", diagnostic.getvalue())
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{later}"])
        self.assertEqual(list(self.waiting()), [waiting])
        self.assertEqual(self.waiting()[waiting]["request"], request)

    def test_success_clears_own_wait_and_accounts_for_its_new_worker(self):
        worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        self.wait("first")
        second = self.wait("second")
        self.finish(worker["task"], {"outcome": "succeeded"})
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_first"):
            self.start("first")
        self.assertEqual(list(self.waiting()), [second])
        self.assertEqual(self.mail(), [])

    def test_success_catches_up_using_the_admission_census(self):
        worker = self.start()
        scout = self.start(role="investigate")
        self.write_routes(ROUTES + "max_active_workers: 2\nmax_active_workers_by_role:\n  investigate: 2\n")
        self.wait("first")
        second = self.wait("second")
        for item in (worker, scout):
            self.finish(item["task"], {"outcome": "succeeded"})
        reads = self.orca()["capacity_reads"]
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_first"):
            self.start("first")
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{second}"])
        self.assertEqual(self.waiting(), {})
        self.assertEqual(self.orca()["capacity_reads"], reads + 2)  # one active/retained census

    def test_wake_prunes_expired_closed_and_missing_runs(self):
        worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        with patch.object(capacity, "time", return_value=100):
            self.wait("expired")
        now = 101 + capacity.WAIT_SECONDS
        with patch.object(capacity, "time", return_value=now):
            self.wait("closed")
            missing = self.wait("missing")
            eligible = self.wait("eligible")
            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_closed"):
                commands.drop(self.repo, "closed", why="Stopped")
            runs = self.orca()["runs"]
            del runs[missing]
            self.set_orca(runs=runs)
            self.finish_and_accept(worker)
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{eligible}"])
        self.assertEqual(self.orca()["wake_attempts"], 1)
        self.assertEqual(self.waiting(), {})

    def test_drop_cleanup_observes_a_settlement_without_an_accept(self):
        worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        waiting = self.wait("waiter")
        later = self.wait("later")
        self.finish(worker["task"], {"outcome": "succeeded"})
        commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{waiting}"])
        commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual(list(self.waiting()), [later])
        self.assertEqual(len(self.mail()), 1)

    def test_cleanup_retries_and_later_accept_observe_a_retained_dispatch_once(self):
        worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        first = self.wait("first")
        second = self.wait("second")
        third = self.wait("third")
        self.finish(worker["task"], {"outcome": "succeeded"})
        state = self.orca()
        state["workers"][worker["dispatch"]].update(terminalState="retained",
                                                     projection={"liveness": {"verdict": "exited"}})
        self.set_orca(workers=state["workers"])
        commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{first}"])
        commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{first}"])
        commands.accept(self.repo, "widget", worker["assignment"], discarded=True)
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{first}"])
        self.assertEqual(list(self.waiting()), [second, third])

    def test_cleanup_wakes_one_run_per_new_settlement_and_repeating_wakes_no_more(self):
        workers = [self.start(), self.start(role="investigate")]
        self.write_routes(ROUTES + "max_active_workers: 2\nmax_active_workers_by_role:\n  investigate: 2\n")
        first = self.wait("first")
        second = self.wait("second")
        third = self.wait("third")
        for worker in workers:
            self.finish(worker["task"], {"outcome": "succeeded"})
        commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{first}", f"run:{second}"])
        self.assertEqual(list(self.waiting()), [third])
        commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual(len(self.mail()), 2)

    def test_cleanup_limits_a_batch_of_settlements_to_room_under_the_role_cap(self):
        workers = [self.start(role="investigate"), self.start(role="investigate")]
        self.start(role="investigate")
        self.write_routes(ROUTES + "max_active_workers_by_role:\n  investigate: 2\n")
        first = self.wait("first", "investigate")
        second = self.wait("second", "investigate")
        for worker in workers:
            self.finish(worker["task"], {"outcome": "succeeded"})
        commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{first}"])
        self.assertEqual(list(self.waiting()), [second])
        commands.drop(self.repo, "widget", why="Stopped")
        self.assertEqual(len(self.mail()), 1)

    def test_retry_observes_a_failed_start_receipt_with_a_dispatch(self):
        self.set_orca(start_fails="Launch failed", lose_reply=True)
        self.refused("orca_unknown", self.start)
        self.set_orca(workers={"held": {
            "dispatchId": "held", "runId": "other", "terminalState": "active",
        }})
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        waiting = self.wait("waiter")
        self.set_orca(workers={})
        self.assertTrue(commands.dispatch(self.repo, "widget", retry="a1")["void"])
        self.assertEqual([row["to"] for row in self.mail()], [f"run:{waiting}"])

    def test_disabling_the_caps_skips_the_census_and_clears_a_successful_runs_wait(self):
        worker = self.start()
        self.write_routes(ROUTES + "max_active_workers: 1\n")
        self.wait("first")
        second = self.wait("second")
        reads = self.orca()["capacity_reads"]
        self.write_routes(ROUTES)
        self.finish_and_accept(worker)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_first"):
            self.start("first")
        self.assertEqual(list(self.waiting()), [second])
        self.assertEqual(self.orca()["capacity_reads"], reads)

    def test_follow_up_queues_and_clears_its_runs_wait(self):
        parent = self.start(role="investigate")
        self.finish(parent["task"], {"outcome": "succeeded"})
        live = self.start(role="investigate")
        self.write_routes(ROUTES + "max_active_workers_by_role:\n  investigate: 1\n")
        options = {"follow_up": parent["assignment"], "spec": "Next step"}
        self.refused("worker_cap", commands.dispatch, self.repo, "widget", **options)
        self.assertEqual(list(self.waiting()), [self.objective_run("widget")])
        self.finish(live["task"], {"outcome": "succeeded"})
        self.assertEqual(commands.dispatch(self.repo, "widget", **options)["follows"], parent["assignment"])
        self.assertEqual(self.waiting(), {})
