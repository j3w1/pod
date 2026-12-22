import json
from unittest.mock import patch

from pod import commands, log, results
from tests.core.support import CoreCase
from tests.support import PodCase

OPUS, SOL = "claude/claude-opus-5-6", "codex/sol"
FAIL = [{"path": "src/a.py", "required": True, "text": "wrong"}]


class ResultsTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.minute = 0                                   # the log's clock moves only when a test moves it
        clock = patch.object(log, "now", side_effect=lambda: "2026-01-01T{0[0]:02}:{0[1]:02}:00Z".format(divmod(self.minute, 60)))
        clock.start()
        self.addCleanup(clock.stop)

    def job(self, name: str, *verdicts: str, worker: str | None = None, coordinator: str | None = OPUS) -> None:
        """One objective in this worktree, then dropped. A worker takes 5 minutes, and each verdict,
        on a new commit, 10; what follows the last one takes no part in the result."""
        self.coordinator.return_value = coordinator
        commands.open_(self.repo, text=name, objective=name, criteria=["x"])
        if worker:
            started = commands.dispatch(self.repo, None, role="implement", title="write", spec="Do it.", route=worker, reason="test")
            commit = self.commit({"src/a.py": f"{name}\n"})
            self.finish(started["task"], {"outcome": "succeeded", "commit": commit})
            self.minute += 5
            commands.accept(self.repo, None, started["assignment"], integrated=commit)
        for index, verdict in enumerate(verdicts):
            self.commit({"src/a.py": f"{name} {index}\n"})
            self.minute += 10
            self.review(verdict, FAIL if verdict == "fail" else None)
        self.minute += 60
        commands.drop(self.repo, None, why="done")

    def table(self, part: str) -> dict:
        return {row.pop("model"): row for row in results.per_model(typed=True)[part]}

    def test_rate_rounds_and_minutes_for_coordinator_worker_and_unknown_models(self):
        self.job("by-coordinator", "pass")
        self.job("by-coordinator-slowly", "fail", "pass")
        self.job("by-worker", "fail", "pass", worker="codex/sol/high")
        self.job("by-someone", "pass", coordinator=None)
        wrote = self.table("wrote")
        self.assertEqual(wrote[OPUS], {"jobs": 2, "first_pass": 1, "first_pass_rate": 0.5, "rounds": 1.5, "minutes": 15})
        self.assertEqual(wrote[SOL], {"jobs": 1, "first_pass": 0, "first_pass_rate": 0.0, "rounds": 2, "minutes": 25})
        self.assertEqual(wrote["unknown"], {"jobs": 1, "first_pass": 1, "first_pass_rate": 1.0, "rounds": 1, "minutes": 10})
        self.assertEqual({model: row["jobs"] for model, row in self.table("coordinated").items()}, {OPUS: 3, "unknown": 1})

    def test_a_worker_whose_launch_orca_did_not_report_is_unknown_not_its_requested_route(self):
        real = commands.orca.start
        with patch.object(commands.orca, "start", side_effect=lambda **given: {**real(**given), "effective": None}):
            self.job("unseen", "pass", worker="codex/sol/high")
        self.assertEqual(set(self.table("wrote")), {"unknown"})

    def test_a_job_is_credited_as_its_first_review_found_it(self):
        self.coordinator.return_value = OPUS
        self.opened()
        self.commit({"src/a.py": "a\n"})
        self.review("fail", FAIL)
        self.coordinator.return_value = "codex/later"
        self.implement({"src/a.py": "b\n"})
        self.review("pass")
        self.assertEqual((set(self.table("wrote")), set(self.table("coordinated"))), ({OPUS}, {OPUS}))

    def worker(self, name: str, route: str = "codex/sol/high", **options) -> dict:
        return commands.dispatch(self.repo, None, role="implement", title=name, spec="Do it.", route=route, reason="test",
                                 paths_=[f"src/{name}.py"], worktree="new-child", **options)

    def integrate(self, started: dict, commit: str, at: str | None = None) -> None:
        self.finish(started["task"], {"outcome": "succeeded", "commit": commit})
        commands.accept(self.repo, None, started["assignment"], integrated=at or commit)

    def wrote(self, before, after=lambda *_: None) -> set[str]:
        """Who wrote a job: `before` runs up to the first review's dispatch, `after` while that review is out."""
        self.coordinator.return_value = OPUS
        self.opened()
        self.commit({"src/start.py": "start\n"})
        kept = before()
        review = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.", route="codex/sol/high", reason="r")
        after(*kept)
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, review["assignment"])
        return set(self.table("wrote"))

    def one(self) -> tuple:
        return self.worker("a"), self.commit({"src/a.py": "a\n"})

    def two(self) -> tuple:
        """Two workers, the second's commit on top of the first's."""
        first, second = self.worker("a"), self.worker("b", "claude/opus/high")
        return first, self.commit({"src/a.py": "a\n"}), second, self.commit({"src/b.py": "b\n"})

    def test_a_worker_accepted_after_the_review_of_its_commit_was_dispatched_wrote_it(self):
        self.assertEqual(self.wrote(self.one, self.integrate), {SOL})

    def test_it_also_wrote_it_when_a_later_commit_integrated_it(self):
        self.assertEqual(self.wrote(self.one, lambda started, commit: self.integrate(
            started, commit, at=self.commit({"src/b.py": "b\n"}))), {SOL})

    def test_a_scout_still_out_and_a_worker_dispatched_after_the_review_wrote_none_of_it(self):
        def scouted():
            commands.dispatch(self.repo, None, role="investigate", title="look", spec="Look.", route="codex/sol/high", reason="r")
            self.commit({"src/a.py": "a\n"})
            return ()

        def later():
            self.commit({"src/b.py": "b\n"})
            self.integrate(self.worker("c"), self.commit({"src/c.py": "c\n"}))
        self.assertEqual(self.wrote(scouted, later), {OPUS})

    def test_a_worker_never_accepted_leaves_the_writer_unknown_also_once_the_job_ended(self):
        self.assertEqual(self.wrote(self.one), {"unknown"})
        commands.drop(self.repo, None, why="done")
        self.assertEqual(set(self.table("wrote")), {"unknown"})

    def test_a_second_worker_accepted_late_is_unknown_beside_the_one_that_is_known(self):
        self.assertEqual(self.wrote(self.two, lambda first, a, second, b: (self.integrate(first, a), self.integrate(second, b))),
                         {"claude/opus", "unknown"})

    def test_workers_accepted_before_the_review_both_wrote_it(self):
        def both():
            first, a, second, b = self.two()
            self.integrate(first, a)
            self.integrate(second, b)
            return ()
        self.assertEqual(self.wrote(both), {SOL, "claude/opus"})

    def test_a_discarded_worker_wrote_nothing(self):
        self.assertEqual(self.wrote(self.one, lambda started, commit: (
            self.finish(started["task"], {"outcome": "succeeded", "commit": commit}),
            commands.accept(self.repo, None, started["assignment"], discarded=True))), {OPUS})

    def test_a_worker_that_started_from_the_reviewed_commit_or_changed_nothing_wrote_none_of_it(self):
        head = lambda: self.git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.wrote(lambda: (self.worker("a"),),
                                    lambda started: self.integrate(started, self.commit({"src/a.py": "a\n"}))), {OPUS})
        commands.drop(self.repo, None, why="done")

        def idle():
            self.integrate(self.worker("a"), head())
            self.commit({"src/c.py": "c\n"})
            return ()
        commands.open_(self.repo, text="Another", objective="another", criteria=["x"])
        idle()
        self.review("pass")
        self.assertEqual(self.table("wrote"), {OPUS: {"jobs": 2, "first_pass": 2, "first_pass_rate": 1.0, "rounds": 1, "minutes": 0}})

    def test_a_result_the_reviewed_commit_does_not_hold_is_unknown_and_one_it_holds_is_known(self):
        def copied(started, commit, reviewed):
            self.integrate(started, commit, at=reviewed)
        def beside(text):
            def before():
                started = self.worker("a")
                self.git(self.repo, "switch", "-q", "-c", f"child{len(text)}")
                commit = self.commit({"src/a.py": "a\n"})
                self.git(self.repo, "switch", "-q", "work")
                return started, commit, self.commit({"src/a.py": text, "src/more.py": "more\n"})
            return before
        self.assertEqual(self.wrote(beside("a\n"), copied), {SOL})
        commands.drop(self.repo, None, why="done")
        self.commit({"src/a.py": None, "src/more.py": None})
        commands.open_(self.repo, text="Another", objective="another", criteria=["x"])
        started, commit, reviewed = beside("other\n")()
        task = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.", route="codex/sol/high", reason="r")
        copied(started, commit, reviewed)
        self.finish(task["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, None, task["assignment"])
        self.assertEqual({model: row["jobs"] for model, row in self.table("wrote").items()}, {SOL: 1, "unknown": 1})

    def test_the_review_dispatched_first_is_the_first_whichever_is_accepted_first(self):
        self.opened()
        ask = dict(role="review", title="r", spec="Review.", route="codex/sol/high", reason="r")
        started = []
        for model in (OPUS, "codex/later"):
            self.coordinator.return_value = model
            self.commit({"src/a.py": f"{model}\n"})
            started.append(commands.dispatch(self.repo, None, **ask)["task"])
        self.minute = 10
        for ident, task, verdict in (("a2", started[1], "pass"), ("a1", started[0], "fail")):
            self.finish(task, {"outcome": "succeeded", "verdict": verdict, "findings": FAIL if verdict == "fail" else []})
            commands.accept(self.repo, None, ident)
            self.minute = 30
        self.assertEqual(self.table("coordinated"),
                         {OPUS: {"jobs": 1, "first_pass": 0, "first_pass_rate": 0.0, "rounds": 2, "minutes": 10}})

    def test_minutes_are_the_median_so_one_long_wait_does_not_speak_for_a_model(self):
        for name, wait in (("one", 0), ("two", 0), ("slow", 600)):
            commands.open_(self.repo, text=name, objective=name, criteria=["x"])
            self.commit({"src/a.py": f"{name}\n"})
            self.minute += 10 + wait
            self.review("pass")
            commands.drop(self.repo, None, why="done")
        self.assertEqual(self.table("wrote")["unknown"]["minutes"], 10)

    def test_two_reviews_of_one_commit_are_one_round_and_one_failure_fails_it(self):
        self.opened()
        self.commit({"src/a.py": "a\n", "src/b.py": "b\n"})
        self.review("fail", FAIL, paths_=["src/a.py"])
        self.review("pass", paths_=["src/b.py"])
        self.assertEqual(self.table("wrote")["unknown"],
                         {"jobs": 1, "first_pass": 0, "first_pass_rate": 0.0, "rounds": 1, "minutes": None})

    def test_unreviewed_jobs_are_left_out_and_an_unreadable_log_is_named(self):
        self.opened()
        broken = log.path("acme--widgets", "broken")
        broken.write_text("not json\n")
        document = results.per_model(typed=True)
        self.assertEqual((document["jobs"], document["wrote"], document["unreadable"]), (0, [], ["acme--widgets/broken"]))

    def test_the_status_command_prints_them_and_the_host_read_rows_do_not_change(self):
        from tests.core.test_cli import CliTests
        self.job("one", "pass")
        code, out, _ = CliTests.run_pod(self, "status", "--results")
        self.assertEqual(code, 0)
        self.assertIn(f"- {OPUS}: 1 jobs, first pass 1 (100%), 1 rounds, 10 minutes", out)
        self.assertEqual(json.loads(CliTests.run_pod(self, "status", "--results", "--json")[1])["schema"], "pod-results/v1")
        with self.assertRaises(SystemExit):
            CliTests.run_pod(self, "status", "--results", "--all")
        self.opened()
        self.commit({"src/a.py": "two\n"})
        self.review("pass")
        for argv in (("status", "--local", "--json"), ("status", "--all", "--json")):
            self.assertNotIn(OPUS, CliTests.run_pod(self, *argv)[1])


class ObservedCoordinatorTests(PodCase):
    """The agent's own command line names its model; anything less is unknown."""

    def observed(self, *argvs: list[str]) -> str | None:
        """Processes from this one upward, each the child of the next."""
        for number, argv in enumerate(argvs, 10):
            place = self.tmp / "proc" / str(number)
            place.mkdir(parents=True, exist_ok=True)
            (place / "cmdline").write_bytes(b"".join(item.encode() + b"\0" for item in argv))
            (place / "status").write_text(f"Name:\tx\nPPid:\t{number + 1 if number < 9 + len(argvs) else 1}\n")
        return results.observed_coordinator(proc=self.tmp / "proc", pid="10")

    def test_the_nearest_agent_above_pod_names_the_model(self):
        shell = ["/bin/zsh", "-c", "pod dispatch --model not-this"]
        for argv, model in ((["claude", "--model", "claude-opus-5-6", "--effort", "high"], OPUS),
                            (["/usr/bin/claude", "--model=claude-opus-5-6[1m]"], OPUS),
                            (["/opt/codex", "-m", "gpt-6.3-astra", "-c", "x=1"], "codex/gpt-6.3-astra"),
                            (["agy", "--model", "gemini-4-neon-high"], "antigravity/gemini-4-neon"),
                            (["claude", "--resume", "1234"], None),
                            (["claude", "--model"], None),
                            (["claude", "--model", "a", "--model", "b"], None),
                            (["claude", "--model", "../x y"], None)):
            with self.subTest(argv=argv):
                self.assertEqual(self.observed(["python3", "pod"], shell, argv, ["codex", "--model", "outer"]), model)

    def test_no_agent_or_an_unreadable_process_is_unknown(self):
        self.assertIsNone(self.observed(["python3", "pod"], ["/bin/zsh"]))
        self.assertIsNone(results.observed_coordinator(proc=self.tmp / "absent"))
