"""Orca typed a worker's task and did not submit it: Pod says so and never calls the worker started."""

import re

from pod import commands, state
from tests.core.support import CoreCase

# The row states an outside reader accepts for an unsettled worker with a Dispatch ("start unknown" means it has
# none); the message follows the title.
ROW = re.compile(r"(a[1-9][0-9]*) (implement|review|investigate) (running|finished, not accepted|not read): (.*)")


class WithheldTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.opened()
        self.commit({"src/a.py": "a\n"})

    def start(self, role="implement", **options):
        if role == "implement":
            options.setdefault("paths_", ["src"])
        if role == "review":
            options.update(route="codex/sol/high", reason="r")
        return commands.dispatch(self.repo, None, role=role, title="work", spec="Do it.", **options)

    def says_not_submitted(self, problem, ident="a1"):
        self.assertIn("did not submit it", str(problem))
        self.assertIn("has not begun", str(problem))
        for step in ("worker's screen", "no dialog", f"pod accept {ident} --discarded", "dispatch the work again", "its owner"):
            self.assertIn(step, problem.fix)
        self.assertNotIn("--retry", problem.fix)

    def row(self, ident="a1"):
        return state.fold(self.entries("widget")).assignments[ident]

    def shown(self):
        return commands.status(self.repo, None)["assignments"]

    def test_dispatch_says_so_whatever_state_the_start_reply_gave(self):
        for number, receipt in enumerate((None, "ready", "start_unknown", "outcome_unknown"), 1):
            with self.subTest(receipt=receipt):
                self.withheld(receipt)
                self.says_not_submitted(self.refused("task_not_submitted", self.start), f"a{number}")
                self.assertEqual(self.row(f"a{number}")["dispatch"], f"ctx_{number}")
                commands.accept(self.repo, None, f"a{number}", discarded=True)

    def test_retry_says_so_until_the_worker_begins(self):
        self.withheld("outcome_unknown")
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.start)
        for _ in range(2):                                  # the read that binds the start, then a repeat
            self.says_not_submitted(self.refused("task_not_submitted", commands.dispatch, self.repo, None, retry="a1"))
        workers = self.orca()["workers"]
        workers["ctx_1"].update(workerState="ready", dispatchStatus="dispatched", stage="input_accepted")
        self.set_orca(workers=workers)
        self.assertTrue(commands.dispatch(self.repo, None, retry="a1")["already"])
        self.assertEqual(self.orca()["starts"], 1)

    def test_status_says_so_in_a_row_of_the_known_shape(self):
        self.withheld()
        self.refused("task_not_submitted", self.start)
        for typed in (False, True):
            line, = commands.status(self.repo, None, typed=typed)["assignments"]
            _, _, shown, text = ROW.fullmatch(line).groups()
            self.assertEqual(shown, "not read")                 # neither running nor finished
            self.assertTrue(text.startswith("work ("), text)
            for part in ("typed but not submitted", "no dialog", "pod accept a1 --discarded", "its owner"):
                self.assertIn(part, text)

    def test_a_follow_up_in_this_stage_says_so_and_can_be_settled(self):
        for number, lost in enumerate((False, True)):
            with self.subTest(lost=lost):
                self.set_orca(start_withheld=None)
                first = self.start(role="investigate")
                self.finish(first["task"], {"outcome": "succeeded", "summary": "read"})
                commands.accept(self.repo, None, first["assignment"])
                self.withheld("outcome_unknown")
                self.set_orca(lose_reply=lost)
                ident = f"a{number * 2 + 2}"
                step = {"follow_up": first["assignment"], "title": "next", "spec": "Go on."}
                if lost:
                    self.refused("orca_unknown", commands.dispatch, self.repo, None, **step)
                    step = {"retry": ident}
                self.says_not_submitted(self.refused("task_not_submitted", commands.dispatch, self.repo, None, **step), ident)
                self.assertEqual(commands.accept(self.repo, None, ident, discarded=True)["decision"], "discarded")

    def test_a_normal_start_and_an_unknown_stage_answer_as_before(self):
        started = self.start(role="investigate")
        self.assertIn("Orca wakes you", started["next"])
        self.assertEqual(self.shown(), ["a1 investigate running: work"])
        self.withheld("start_unknown", stage="some_new_stage")
        self.assertEqual(self.start(role="investigate")["start_state"], "start_unknown")
        self.assertEqual(self.shown()[1], "a2 investigate running: work")
        self.withheld("outcome_unknown", stage="some_new_stage")
        problem = self.refused("orca_unknown", self.start, role="investigate")
        self.assertIn("pod dispatch --retry a3", problem.fix)
        self.refused("not_finished", commands.accept, self.repo, None, "a2", discarded=True)
        self.assertNotIn("stop_calls", self.orca())

    def test_an_unreadable_worker_answers_as_before(self):
        self.withheld("ready")
        self.set_orca(worker_show_error={"code": "runtime_unavailable", "message": "down"})
        self.assertEqual(self.start()["assignment"], "a1")
        self.assertEqual(self.shown(), ["a1 implement running: work"])

    def test_a_second_worker_waits_until_the_first_is_settled(self):
        self.withheld()
        self.refused("task_not_submitted", self.start)
        self.assertNotIn("running", str(self.refused("paths_overlap", self.start)))
        self.assertNotIn("implementing", str(self.refused("worktree_busy", self.start, paths_=["docs"])))
        self.assertEqual(self.orca()["starts"], 1)
        unfinished = self.refused("not_finished", commands.accept, self.repo, None, "a1")
        self.assertIn("read the worker's screen; no dialog", unfinished.fix)
        self.assertNotIn("still works", unfinished.fix)
        settled = commands.accept(self.repo, None, "a1", discarded=True)
        self.assertEqual(settled["runtime_ended"]["proof"], "worker_stopped")
        self.assertEqual(self.orca()["stop_calls"], ["ctx_1"])
        self.set_orca(start_withheld=None)
        self.assertEqual(self.start()["assignment"], "a2")

    def test_retry_after_settlement_repeats_no_step(self):
        self.withheld()
        self.refused("task_not_submitted", self.start)
        commands.accept(self.repo, None, "a1", discarded=True)
        workers = self.orca()["workers"]
        workers["ctx_1"]["stage"] = "submit_withheld"        # Orca kept the stage
        self.set_orca(workers=workers)
        self.assertTrue(commands.dispatch(self.repo, None, retry="a1")["already"])

    def test_an_unconfirmed_stop_keeps_it_unsettled(self):
        self.withheld()
        self.refused("task_not_submitted", self.start)
        self.set_orca(worker_stop_after_state="stop_unknown")
        self.refused("not_finished", commands.accept, self.repo, None, "a1", discarded=True)
        self.refused("paths_overlap", self.start)

    def test_a_review_discarded_in_this_stage_is_no_failed_round(self):
        self.review("fail", [{"path": "src/a.py", "required": True, "text": "no"}])
        self.commit({"src/a.py": "b\n"})
        before = commands.status(self.repo, None, remote=False)["review_rounds"]
        self.assertEqual(before["failed"], 1)
        self.withheld()
        self.refused("task_not_submitted", self.start, role="review")
        commands.accept(self.repo, None, "a2", discarded=True)
        self.assertEqual(commands.status(self.repo, None, remote=False)["review_rounds"], before)
