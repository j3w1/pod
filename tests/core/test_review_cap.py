"""j3w1's two-round rule: after two failed review rounds, a third waits for a re-scope or j3w1's decision."""

from pod import cli, commands
from tests.core.support import CoreCase, ROUTES

WORDS = "Ship the smaller cut."


class ReviewCapTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.opened()

    def rounds(self):
        return commands.status(self.repo, None, remote=False)["review_rounds"]

    def failed_review(self, **result):
        return self.review("fail", [{"path": "a.py", "required": True, "text": "no"}], **result)

    def change(self, text):
        self.commit({"a.py": text})

    def test_distinct_failed_targets_count_and_a_pass_does_not_reset(self):
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        self.change("a\n")
        self.failed_review()
        self.failed_review()                                  # a second reviewer failing the same commit is the same round
        self.assertEqual(self.rounds()["failed"], 1)
        self.change("b\n")
        self.review("pass")
        self.assertEqual(self.rounds()["failed"], 1)
        self.change("c\n")
        self.failed_review()
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 0})

    def test_reviews_that_cover_nothing_never_count(self):
        self.change("a\n")
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.", route="codex/sol/high",
                                    reason="r")
        self.finish(started["task"], {"outcome": "failed", "verdict": "fail", "findings": []}, outcome="failed")
        commands.accept(self.repo, None, started["assignment"])                  # did not complete
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.", route="codex/sol/high",
                                    reason="r")
        wrote = self.commit({"b.py": "b\n"})
        self.finish(started["task"], {"outcome": "succeeded", "verdict": "fail", "commit": wrote, "findings": []})
        commands.accept(self.repo, None, started["assignment"])                  # the reviewer changed files
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.", route="codex/sol/high",
                                    reason="r")
        self.finish(started["task"], {"outcome": "succeeded", "summary": "no verdict"})
        commands.accept(self.repo, None, started["assignment"])
        self.assertEqual(self.rounds()["failed"], 0)

    def test_a_refused_review_is_void_and_never_counts_toward_the_review_cap(self):
        import json
        self.change("a\n")
        for idx in range(3):
            started = commands.dispatch(self.repo, None, role="review", title=f"refused {idx}", spec="Review.",
                                        route="codex/sol/high", reason="r")
            native = self.orca()
            native["tasks"][started["task"]]["status"] = "blocked"
            native["workers"][started["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
            self.orca_file.write_text(json.dumps(native))
            settled = commands.accept(self.repo, None, started["assignment"], refused=True)
            self.assertTrue(settled["void"])
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        # Two real failed rounds still fit before hitting the cap.
        self.failed_review()
        self.change("b\n")
        self.failed_review()
        self.assertEqual(self.rounds()["failed"], 2)
        self.refused("review_cap", self.review)

    def test_at_the_cap_a_review_waits_for_one_re_scope_then_only_for_j3w1s_words(self):
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        before = self.entries("widget")
        refusal = self.refused("review_cap", self.review)
        self.assertIn("--scope", refusal.fix)
        self.assertIn("--words", refusal.fix)
        self.assertEqual(self.entries("widget"), before)
        commands.record(self.repo, None, scope="Cut it to the parser change.")
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
        for text in ("c\n", "d\n"):
            self.change(text)
            self.failed_review()
        commands.record(self.repo, None, scope="Cut again.")                     # the one re-scope is used
        commands.record(self.repo, None, decision="Keep going.")                 # no words: not j3w1's decision
        refusal = self.refused("review_cap", self.review)
        self.assertNotIn("--scope", refusal.fix)
        self.assertIn("only j3w1", refusal.fix)
        commands.record(self.repo, None, decision="Ship the smaller cut.", words=WORDS)
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
        self.assertEqual(self.review()["verdict"], "pass")

    def test_a_scope_before_the_cap_neither_resets_nor_uses_the_re_scope(self):
        self.change("a\n")
        self.failed_review()
        commands.record(self.repo, None, scope="Narrower.")
        self.assertEqual(self.rounds(), {"failed": 1, "cap": 2, "rescope_left": 1, "auto_round_left": 0})

    def test_the_count_follows_the_source_issue_across_objectives(self):
        self.issue(5, "Make the widget", "## Done when\n- it works\n")
        commands.drop(self.repo, None, why="replaced by the issue objective")
        commands.open_(self.repo, source="5", objective="first")
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        commands.drop(self.repo, "first", why="reopen it")
        commands.open_(self.repo, source="5", objective="second")
        self.assertEqual(commands.status(self.repo, "second", remote=False)["review_rounds"]["failed"], 2)
        self.refused("review_cap", commands.dispatch, self.repo, "second", role="review", title="r", spec="Review.",
                     route="codex/sol/high", reason="r")

    def test_a_failed_review_in_the_implementers_session_never_counts(self):
        import json
        first = commands.dispatch(self.repo, None, role="implement", title="write", spec="Do it.")
        one = self.commit({"a.py": "a\n"})
        self.finish(first["task"], {"outcome": "succeeded", "commit": one})
        commands.accept(self.repo, None, "a1", integrated=one)
        review = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.", route="codex/sol/high",
                                   reason="r")
        state = self.orca()
        state["workers"][review["dispatch"]]["agentTerminalHandle"] = state["workers"][first["dispatch"]]["agentTerminalHandle"]
        self.orca_file.write_text(json.dumps(state))
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "fail", "findings": []})
        commands.accept(self.repo, None, review["assignment"])
        self.assertEqual(self.rounds()["failed"], 0)

    def test_facts_in_the_same_second_replay_in_objective_order_across_a_reopen(self):
        from unittest import mock
        from pod import log
        commands.drop(self.repo, None, why="replaced by the issue objective")
        for number, first, second in ((5, "first", "second"), (6, "z-first", "a-second")):   # names never decide
            self.issue(number, "Make the widget", "## Done when\n- it works\n")
            with self.subTest(first=first), mock.patch.object(log, "now", return_value="2026-11-29T01:00:00Z"):
                commands.open_(self.repo, source=str(number), objective=first)
                for text in ("a\n", "b\n"):
                    self.change(text + first)
                    self.failed_review()
                commands.drop(self.repo, first, why="reopen it")
                commands.open_(self.repo, source=f"acme/Widgets#{number}", objective=second)  # same issue, other case
                commands.record(self.repo, second, scope="Cut it.")
                self.assertEqual(commands.status(self.repo, second, remote=False)["review_rounds"]["failed"], 0)
                commands.drop(self.repo, second, why="next case")                # closing both keeps the reset
                commands.open_(self.repo, source=str(number), objective=f"{first}-third")
                self.assertEqual(commands.status(self.repo, f"{first}-third", remote=False)["review_rounds"],
                                 {"failed": 0, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
                commands.drop(self.repo, f"{first}-third", why="next case")

    def test_a_decision_recorded_before_cleared_lists_clears_what_came_before_it(self):
        from pod import log
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        target, *_ = commands.locate(self.repo, None)
        with log.writer(target) as writer:          # as Pod 0.23.15 wrote it: words, no `cleared`
            writer.append({"kind": "fact", "fact": "decision", "text": "Go on.", "words": WORDS})
        self.assertEqual(self.rounds()["failed"], 0)
        self.change("c\n")
        self.failed_review()
        self.assertEqual(self.rounds()["failed"], 1)
        self.change("d\n")
        self.failed_review()
        commands.record(self.repo, None, decision="Again.", words=WORDS)
        self.assertEqual(self.rounds()["failed"], 0)

    def test_j3w1s_decision_in_a_reopened_objective_clears_failures_from_the_same_second(self):
        from unittest import mock
        from pod import log
        self.issue(7, "Make the widget", "## Done when\n- it works\n")
        commands.drop(self.repo, None, why="replaced by the issue objective")
        with mock.patch.object(log, "now", return_value="2026-11-29T01:00:00Z"):
            commands.open_(self.repo, source="7", objective="z-old")
            for text in ("a\n", "b\n"):
                self.change(text)
                self.failed_review()
            commands.drop(self.repo, "z-old", why="reopen it")
            commands.open_(self.repo, source="7", objective="a-new")
            commands.record(self.repo, "a-new", decision="Carry on.", words=WORDS)
        self.assertEqual(commands.status(self.repo, "a-new", remote=False)["review_rounds"]["failed"], 0)

    def test_a_fork_with_the_same_objective_id_keeps_its_own_failed_reviews(self):
        self.issue(5, "Make the widget", "## Done when\n- it works\n")
        commands.drop(self.repo, None, why="replaced by the issue objective")
        upstream, fork = self.repo, self.tmp / "fork"
        self.git(self.tmp, "clone", "-q", str(self.bare), str(fork))
        url = "https://github.com/someone/widgets.git"                 # another log namespace, the same issue
        self.git(fork, "config", f"url.{self.bare}.insteadOf", url)
        self.git(fork, "remote", "set-url", "origin", url)
        self.git(fork, "switch", "-q", "-c", "work")
        for where in (upstream, fork):                                  # the same entries, so the same numbers
            self.repo = where
            commands.open_(where, source="acme/widgets#5", objective="first")
            for text in ("a\n", "b\n"):
                self.change(text + where.name)
                self.failed_review()
            if where is upstream:
                commands.record(where, "first", scope="Cut it.")          # clears upstream's two only
                commands.drop(where, "first", why="carried on in the fork")
        self.assertEqual(commands.status(fork, "first", remote=False)["review_rounds"],
                         {"failed": 2, "cap": 2, "rescope_left": 0, "auto_round_left": 0})

    def test_an_objective_keeps_its_reset_when_the_host_listing_cannot_see_its_log(self):
        from unittest import mock
        from pod import log
        self.issue(5, "Make the widget", "## Done when\n- it works\n")
        commands.drop(self.repo, None, why="replaced by the issue objective")
        commands.open_(self.repo, source="5", objective="first")
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        commands.record(self.repo, "first", scope="Cut it.")
        with mock.patch.object(log, "every", return_value=[]):          # its directory cannot be listed
            self.assertEqual(commands.status(self.repo, "first", remote=False)["review_rounds"],
                             {"failed": 0, "cap": 2, "rescope_left": 0, "auto_round_left": 0})

    def test_a_host_listing_that_cannot_be_read_never_breaks_a_count(self):
        from unittest import mock
        from pod import log
        self.change("a\n")
        self.failed_review()
        with mock.patch.object(log, "every", side_effect=PermissionError("another log")):
            self.assertEqual(commands.status(self.repo, "widget", remote=False)["review_rounds"]["failed"], 1)

    def test_a_scope_sees_a_failed_review_recorded_in_the_same_call(self):
        self.change("a\n")
        self.failed_review()
        two = self.commit({"a.py": "b\n"})
        commands.record(self.repo, None, carried="an earlier review", commit=two, paths=["a.py"], verdict="fail",
                        scope="Cut it.")
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 0, "auto_round_left": 0})

    def test_a_scope_keeps_the_meaning_it_had_when_recorded(self):
        self.write_routes(ROUTES + "review_cap: 3\n")
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        commands.record(self.repo, None, scope="Narrower.")                     # 2 of 3: no reset
        self.write_routes(ROUTES)                                                # the cap goes back to 2
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 0})

    def test_a_configured_cap_refuses_at_its_own_limit(self):
        self.write_routes(ROUTES + "review_cap: 3\n")
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        self.change("c\n")
        self.failed_review()                                                     # the third round still runs
        self.refused("review_cap", self.review)

    def test_blank_words_are_not_j3w1s_decision(self):
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        commands.record(self.repo, None, decision="Go on.", words="   ")
        self.assertEqual(self.rounds()["failed"], 2)

    def test_j3w1s_decision_clears_failed_reviews_only_at_the_cap(self):
        self.change("a\n")
        self.failed_review()
        commands.record(self.repo, None, decision="Use the blue icon.", words=WORDS)      # about something else
        self.assertEqual(self.entries("widget")[-1]["cleared"], [])      # with no list it would read as an old record
        self.assertEqual(self.rounds(), {"failed": 1, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        self.change("b\n")
        self.failed_review()
        self.assertEqual(self.rounds()["failed"], 2)
        self.refused("review_cap", self.review)
        commands.record(self.repo, None, decision="One more round.", words=WORDS)
        self.assertEqual(self.rounds()["failed"], 0)

    def test_a_dropped_objective_still_shows_its_rounds(self):
        self.change("a\n")
        self.failed_review()
        commands.drop(self.repo, None, why="done with it")
        self.assertEqual(self.rounds()["failed"], 1)

    def test_the_cap_is_j3w1s_config_value_shown_by_pod_config(self):
        self.assertEqual(cli._config(False)["review_cap"], 2)
        self.write_routes(ROUTES + "review_cap: 3\n")
        self.assertEqual(cli._config(False)["review_cap"], 3)
        self.assertEqual(self.rounds()["cap"], 3)
        for bad in ("0", "21", "two", "true"):
            self.write_routes(ROUTES + f"review_cap: {bad}\n")
            self.assertEqual(cli._config(False)["status"], "invalid", bad)
            self.assertEqual(cli._config(False)["review_cap"], 2)


class LineageTests(CoreCase):
    """The count belongs to a line of work: an objective and what it continues, not every objective of an issue."""

    def setUp(self):
        super().setUp()
        import itertools
        from unittest import mock
        from pod import log
        seconds = itertools.count()                 # every entry a second apart, so "ended before it opened" is exact
        self.frozen = None                          # or one second for every entry, while a test holds it
        clock = mock.patch.object(log, "now", side_effect=lambda: self.frozen or f"2026-11-29T{(n := next(seconds)) // 3600:02d}:"
                                  f"{n // 60 % 60:02d}:{n % 60:02d}Z")
        clock.start()
        self.addCleanup(clock.stop)
        for number in (8, 9):
            self.issue(number, "Make the widget", "## Done when\n- it works\n")

    def rounds(self, objective):
        return commands.status(self.repo, objective, remote=False)["review_rounds"]

    def reviewed(self, objective, verdict, text):
        self.commit({"a.py": text})
        started = commands.dispatch(self.repo, objective, role="review", title="r", spec="Review.", route="codex/sol/high",
                                    reason="r")
        self.finish(started["task"], {"outcome": "succeeded", "verdict": verdict, "summary": "read",
                                      "findings": [{"path": "a.py", "required": True, "text": "no"}] if verdict == "fail" else []})
        commands.accept(self.repo, objective, started["assignment"])

    def test_objectives_open_at_once_on_one_issue_keep_separate_counts_resets_and_re_scopes(self):
        commands.open_(self.repo, source="8", objective="item-a")
        commands.open_(self.repo, source="8", objective="item-b")
        for text in ("a\n", "b\n"):
            self.reviewed("item-a", "fail", text)
        self.reviewed("item-b", "fail", "c\n")
        self.assertEqual(self.rounds("item-a")["failed"], 2)
        self.assertEqual(self.rounds("item-b"), {"failed": 1, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        commands.resume(self.repo, "item-a")
        commands.record(self.repo, "item-a", scope="Cut it.")                 # item-a's own re-scope
        self.assertEqual(self.rounds("item-a"), {"failed": 0, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
        self.assertEqual(self.rounds("item-b"), {"failed": 1, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        commands.drop(self.repo, "item-a", why="done")                          # ended after item-b opened: not its past
        self.assertEqual(self.rounds("item-b"), {"failed": 1, "cap": 2, "rescope_left": 1, "auto_round_left": 0})

    def test_a_decision_in_one_line_of_work_leaves_another_alone_with_or_without_cleared(self):
        from pod import log
        commands.open_(self.repo, source="8", objective="item-a")
        commands.open_(self.repo, source="8", objective="item-b")
        for text in ("a\n", "b\n"):
            self.reviewed("item-a", "fail", text)
        self.reviewed("item-b", "fail", "c\n")
        self.reviewed("item-b", "fail", "c2\n")
        commands.record(self.repo, "item-b", decision="Go on.", words=WORDS)
        self.assertEqual((self.rounds("item-a")["failed"], self.rounds("item-b")["failed"]), (2, 0))
        self.reviewed("item-b", "fail", "d\n")
        with log.writer(log.path("acme--widgets", "item-b")) as writer:      # as Pod 0.23.16 wrote it: no `cleared`
            writer.append({"kind": "fact", "fact": "decision", "text": "Go on.", "words": WORDS})
        self.assertEqual((self.rounds("item-a")["failed"], self.rounds("item-b")["failed"]), (2, 0))

    def test_continues_carries_the_count_through_every_objective_it_names(self):
        commands.open_(self.repo, text="Make the widget", objective="line-a")
        self.reviewed("line-a", "fail", "a\n")
        commands.drop(self.repo, "line-a", why="reopen")
        commands.open_(self.repo, text="Make the widget again", objective="line-b", continues="line-a")
        self.reviewed("line-b", "fail", "b\n")
        commands.drop(self.repo, "line-b", why="reopen")
        commands.open_(self.repo, text="Make the widget once more", objective="line-c", continues="line-b")
        self.assertEqual(self.rounds("line-c")["failed"], 2)
        self.refused("review_cap", commands.dispatch, self.repo, "line-c", role="review", title="r", spec="Review.",
                     route="codex/sol/high", reason="r")

    def test_a_pass_in_a_reopened_objective_opens_the_next_review_only_when_it_closes_the_lines_findings(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        for number, paths, opens in ((8, None, True), (9, ["ok.py"], False)):
            with self.subTest(paths=paths):
                first, second = f"first-{number}", f"second-{number}"
                commands.open_(self.repo, source=str(number), objective=first)
                self.commit({"ok.py": f"{number}\n"})
                for text in ("a\n", "b\n"):
                    self.reviewed(first, "fail", f"{number} {text}")
                commands.drop(self.repo, first, why="reopen")
                commands.open_(self.repo, source=str(number), objective=second)
                commands.record(self.repo, second, auto_round=True, why="Narrow fix.")
                self.commit({"a.py": f"{number} c\n"})
                ask = dict(role="review", title="r", spec="Review.", route="codex/sol/high", reason="r")
                started = commands.dispatch(self.repo, second, paths_=paths, **ask)
                self.finish(started["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
                commands.accept(self.repo, second, started["assignment"])
                if opens:
                    self.reviewed(second, "fail", f"{number} d\n")
                self.refused("review_cap", commands.dispatch, self.repo, second, **ask)
                commands.drop(self.repo, second, why="next case")

    def test_in_a_reopened_objective_a_narrow_pass_keeps_the_way_open_and_a_waiver_counts(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        commands.open_(self.repo, source="8", objective="first")
        for text in ("a\n", "b\n"):
            self.reviewed("first", "fail", text)
        commands.drop(self.repo, "first", why="reopen")
        commands.open_(self.repo, source="8", objective="second")
        commands.record(self.repo, "second", auto_round=True, why="Narrow fix.")

        def passes(files, findings=(), **options):
            self.commit(files)
            started = commands.dispatch(self.repo, "second", role="review", title="r", spec="Review.",
                                        route="codex/sol/high", reason="r", **options)
            self.finish(started["task"], {"outcome": "succeeded", "verdict": "pass", "findings": list(findings)})
            commands.accept(self.repo, "second", started["assignment"])
        passes({"a.py": "c\n", "other.py": "0\n"}, [{"path": "other.py", "required": True, "basis": "a", "text": "odd"}])
        self.refused("review_cap", passes, {"other.py": "still\n"})
        commands.record(self.repo, "second", waive="a1.1", why="accepted", words=WORDS)
        passes({"other.py": "1\n"}, paths_=["other.py"])                # it never looks at a.py, which is unchanged
        passes({"other.py": "2\n"}, paths_=["other.py"])
        self.reviewed("second", "fail", "d\n")
        self.refused("review_cap", passes, {"other.py": "3\n"})

    def test_a_failure_in_another_log_dispatched_after_the_pass_keeps_the_way_closed(self):
        ask = dict(role="review", title="r", spec="Review.", route="codex/sol/high", reason="r")
        commands.open_(self.repo, text="Make the widget", objective="parent")
        self.reviewed("parent", "fail", "1\n")
        commands.open_(self.repo, text="Continue it", objective="child", continues="parent")
        self.commit({"a.py": "2\n"})
        passed = commands.dispatch(self.repo, "child", **ask)
        commands.resume(self.repo, "parent")
        self.reviewed("parent", "fail", "3\n")                          # dispatched later, recorded earlier
        commands.resume(self.repo, "child")
        self.finish(passed["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        commands.accept(self.repo, "child", passed["assignment"])
        self.assertEqual(self.rounds("child")["failed"], 2)
        self.refused("review_cap", commands.dispatch, self.repo, "child", **ask)

    def test_every_objective_of_a_line_sees_the_same_count_while_the_one_it_continues_is_open(self):
        commands.open_(self.repo, source="8", objective="parent")
        self.reviewed("parent", "fail", "a\n")
        commands.open_(self.repo, source="8", objective="child", continues="parent")   # the parent stays open
        self.reviewed("child", "fail", "b\n")
        self.assertEqual((self.rounds("parent")["failed"], self.rounds("child")["failed"]), (2, 2))
        commands.resume(self.repo, "parent")
        self.refused("review_cap", commands.dispatch, self.repo, "parent", role="review", title="r", spec="Review.",
                     route="codex/sol/high", reason="r")
        commands.resume(self.repo, "child")
        commands.record(self.repo, "child", decision="Go on.", words=WORDS)       # j3w1's words downstream
        self.assertEqual((self.rounds("parent")["failed"], self.rounds("child")["failed"]), (0, 0))
        commands.open_(self.repo, source="8", objective="sibling", continues="parent")  # continuing it joins the line
        self.reviewed("sibling", "fail", "c\n")
        self.assertEqual(self.rounds("child")["failed"], 1)

    def test_an_ended_objective_with_no_review_that_carried_nothing_joins_no_later_item(self):
        commands.open_(self.repo, source="9", objective="umbrella")
        commands.open_(self.repo, source="9", objective="item", continues="umbrella")
        for text in ("a\n", "b\n"):
            self.reviewed("item", "fail", text)
        commands.drop(self.repo, "umbrella", why="split into items")               # never reviewed itself
        commands.open_(self.repo, source="9", objective="other-item")
        self.assertEqual(self.rounds("other-item")["failed"], 0)

    def job(self, objective, problems, continues=None, *, issue=None, outcome="succeeded", ends=True):
        """An objective with one failed review and this many open problems, or no review when it is None."""
        work = {"source": issue} if issue else {"text": "Make the widget", "criteria": ["it works"]}
        commands.open_(self.repo, objective=objective, continues=continues, **work)
        if problems is not None:
            self.commit({"a.py": f"{objective}\n"})
            started = commands.dispatch(self.repo, objective, role="review", title="r", spec="Review.",
                                        route="codex/sol/high", reason="r")
            self.finish(started["task"], {"outcome": outcome, "verdict": "fail", "summary": "read", "findings": [
                {"path": "a.py", "required": True, "text": f"problem {number}"} for number in range(problems)]},
                outcome=outcome)
            commands.accept(self.repo, objective, started["assignment"])
        if ends:
            commands.drop(self.repo, objective, why="reopen")

    def test_a_continued_objective_counts_only_the_problems_of_the_one_it_continues(self):
        self.write_routes(ROUTES + "review_auto_round: true\nreview_cap: 3\n")
        self.job("oldest", 5)
        self.job("older", 4, continues="oldest")
        self.job("parent", 1, continues="older")
        commands.open_(self.repo, text="Finish the widget", objective="child", continues="parent")
        self.assertEqual(self.rounds("child"), {"failed": 3, "cap": 3, "rescope_left": 1, "auto_round_left": 1})
        commands.record(self.repo, "child", auto_round=True, why="One narrow problem is left.")
        self.assertEqual(self.rounds("child"), {"failed": 3, "cap": 3, "rescope_left": 1, "auto_round_left": 0})
        self.refused("auto_round_unavailable", commands.record, self.repo, "child", auto_round=True, why="twice")

    def test_an_objective_without_a_review_is_walked_past_to_the_nearest_reviewed_one(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.job("oldest", 5)
        self.job("parent", 2, continues="oldest")
        self.job("between", None, continues="parent")
        commands.open_(self.repo, text="Finish the widget", objective="child", continues="between")
        self.assertEqual(self.rounds("child")["auto_round_left"], 1)
        commands.record(self.repo, "child", auto_round=True, why="Two narrow problems are left.")

    def test_a_review_that_does_not_count_leaves_the_answer_with_the_continued_objective(self):
        routes = ROUTES + "review_auto_round: true\n"
        self.write_routes(routes + "review_cap: 3\n")
        self.job("oldest", 5)
        self.job("parent", 1, continues="oldest")
        commands.open_(self.repo, text="Finish the widget", objective="child", continues="parent")
        started = commands.dispatch(self.repo, "child", role="review", title="r", spec="Review.", route="codex/sol/high",
                                    reason="r")
        self.finish(started["task"], {"outcome": "failed", "verdict": "fail", "summary": "stopped", "findings": []},
                    outcome="failed")
        commands.accept(self.repo, "child", started["assignment"])
        self.write_routes(routes)
        self.assertEqual(self.rounds("child"), {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 1})

    def test_what_a_review_that_does_not_count_left_open_is_counted_and_named(self):
        routes = ROUTES + "review_auto_round: true\n"
        self.write_routes(routes + "review_cap: 3\n")
        self.job("oldest", 5)
        self.job("parent", 1, continues="oldest")
        self.job("between", 3, continues="parent", outcome="failed")
        commands.open_(self.repo, text="Finish the widget", objective="child", continues="between")
        self.write_routes(routes)
        self.assertEqual(self.rounds("child"), {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        refusal = self.refused("auto_round_unavailable", commands.record, self.repo, "child", auto_round=True, why="x")
        self.assertIn("4 are open (from between, parent, on the same line of work).", str(refusal))
        commands.drop(self.repo, "child", why="next case")
        self.write_routes(routes + "review_cap: 3\n")
        self.job("own", 3, continues="parent", outcome="failed", ends=False)
        self.write_routes(routes)
        refusal = self.refused("auto_round_unavailable", commands.record, self.repo, "own", auto_round=True, why="x")
        self.assertIn("4 are open (from own, parent, on the same line of work).", str(refusal))

    def test_a_reopened_issue_counts_only_the_problems_of_its_latest_objective(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.job("first", 5, issue="8")
        self.job("second", 1, issue="8")
        commands.open_(self.repo, source="8", objective="third")
        self.assertEqual(self.rounds("third"), {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 1})

    def test_an_objective_that_continues_no_reviewed_one_still_answers_for_its_whole_line(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        commands.open_(self.repo, text="Make the widget", objective="umbrella")
        self.job("one", 1, continues="umbrella")
        self.job("two", 1, continues="umbrella")
        self.assertEqual(self.rounds("umbrella"), {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 1})

    def test_too_many_or_no_problems_in_the_continued_objective_refuse_the_automatic_round_and_name_it(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        for problems, words in ((3, "3 are open"), (0, "none is open")):
            with self.subTest(problems=problems):
                self.job(f"old-{problems}", 1)
                self.job(f"parent-{problems}", problems, continues=f"old-{problems}")
                child = f"child-{problems}"
                commands.open_(self.repo, text="Finish the widget", objective=child, continues=f"parent-{problems}")
                self.assertEqual(self.rounds(child)["auto_round_left"], 0)
                refusal = self.refused("auto_round_unavailable", commands.record, self.repo, child, auto_round=True, why="x")
                self.assertIn(f"{words} (from parent-{problems}, on the same line of work).", str(refusal))
                commands.drop(self.repo, child, why="next case")

    def test_the_problems_of_an_objective_with_its_own_review_name_no_other_objective(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.job("parent", 1)
        commands.open_(self.repo, text="Finish the widget", objective="child", continues="parent")
        self.commit({"a.py": "child\n"})
        started = commands.dispatch(self.repo, "child", role="review", title="r", spec="Review.", route="codex/sol/high",
                                    reason="r")
        self.finish(started["task"], {"outcome": "succeeded", "verdict": "fail", "summary": "read", "findings": [
            {"path": "a.py", "required": True, "text": f"problem {number}"} for number in range(3)]})
        commands.accept(self.repo, "child", started["assignment"])
        refusal = self.refused("auto_round_unavailable", commands.record, self.repo, "child", auto_round=True, why="x")
        self.assertIn("3 are open.", str(refusal))

    def test_a_granted_round_withheld_for_the_continued_objectives_problems_names_it(self):
        from pod import log
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.job("oldest", 1)
        self.job("parent", 1, continues="oldest")
        commands.open_(self.repo, text="Finish the widget", objective="child", continues="parent")
        commands.record(self.repo, "child", auto_round=True, why="One narrow problem is left.")
        review = next(row for row in self.entries("parent") if row.get("fact") == "review")
        with log.writer(log.path("acme--widgets", "parent")) as writer:         # a late review of the earlier objective
            writer.append({**{key: value for key, value in review.items() if key not in ("n", "at")}, "reviewer": "a9",
                           "findings": [{**review["findings"][0], "id": f"a9.{number}"} for number in (1, 2)]})
        commands.record(self.repo, "child", nothing_to_cut="Every part is needed.")
        refusal = self.refused("review_cap", commands.dispatch, self.repo, "child", role="review", title="r",
                               spec="Review.", route="codex/sol/high", reason="r")
        self.assertIn("3 are open (from parent, on the same line of work)", refusal.fix)

    def test_a_named_objective_with_no_log_joins_nothing_and_nothing_is_inferred(self):
        commands.open_(self.repo, source="8", objective="failed-end")
        self.reviewed("failed-end", "fail", "a\n")
        commands.drop(self.repo, "failed-end", why="reopen")
        commands.open_(self.repo, source="8", objective="renamed", continues="no-such-objective")
        self.assertEqual(self.rounds("renamed")["failed"], 0)

    def test_a_link_is_judged_as_the_earlier_objective_stood_when_the_later_one_opened(self):
        commands.open_(self.repo, source="8", objective="parent", criteria=["it works"])
        self.reviewed("parent", "fail", "a\n")
        commands.drop(self.repo, "parent", why="reopen")
        commands.open_(self.repo, source="8", objective="child")
        commands.record(self.repo, "parent", carried="a later look", commit=self.commit({"a.py": "b\n"}), paths=["a.py"],
                        verdict="pass")                                         # recorded on the parent afterwards
        self.assertEqual(self.rounds("child")["failed"], 1)

    def test_records_in_the_opening_second_after_an_end_never_undo_the_link(self):
        self.frozen = "2026-11-28T22:00:00Z"
        commands.open_(self.repo, source="8", objective="parent", criteria=["it works"])
        self.reviewed("parent", "fail", "a\n")
        commands.drop(self.repo, "parent", why="reopen")
        commands.open_(self.repo, source="8", objective="child")
        commands.record(self.repo, "parent", carried="a later look", commit=self.commit({"a.py": "b\n"}), paths=["a.py"],
                        verdict="pass")                                         # the same second, after the child opened
        self.frozen = None
        self.assertEqual(self.rounds("child")["failed"], 1)

    def test_a_history_that_cannot_be_replayed_joins_nothing(self):
        import json
        from pod import paths
        damaged = paths.objectives_home() / "acme--widgets" / "damaged.jsonl"
        damaged.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"kind": "objective", "id": "damaged", "target": "main", "n": 0, "at": "2026-11-28T00:00:00Z",
                 "source": {"kind": "issue", "repository": "acme/widgets", "number": 8, "title": "Damaged"}},
                {"kind": "criterion", "id": "c1", "text": "x", "n": 1, "at": "2026-11-28T00:00:01Z"},   # no state yet
                {"kind": "criterion", "id": "c1", "state": "met", "n": 2, "at": "2026-11-28T00:00:02Z"}]
        damaged.write_text("".join(json.dumps(row) + "\n" for row in rows))
        commands.open_(self.repo, source="8", objective="healthy")
        self.assertEqual(self.rounds("healthy")["failed"], 0)
        self.reviewed("healthy", "fail", "a\n")
        commands.drop(self.repo, "healthy", why="reopen")
        rows[0]["at"] = rows[1]["at"] = rows[2]["at"] = "2026-11-29T23:00:00Z"          # now it opens after healthy ended
        rows.append({"kind": "fact", "fact": "review", "verdict": "fail", "commit": "f" * 40, "paths": ["a.py"],
                     "reviewer": "a1", "findings": [], "n": 3, "at": "2026-11-29T23:00:01Z"})
        damaged.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertEqual(self.rounds("healthy")["failed"], 1)                  # it never joins as a child either
        self.assertEqual(self.rounds("damaged")["failed"], 1)                  # and viewed itself, it counts alone

    def test_an_objective_never_continues_one_that_continues_it(self):
        self.frozen = "2026-11-28T23:00:00Z"          # before the running clock
        commands.open_(self.repo, source="9", objective="umbrella")
        commands.open_(self.repo, source="9", objective="item", continues="umbrella")
        self.reviewed("item", "fail", "a\n")
        commands.drop(self.repo, "item", why="done")
        self.frozen = "2026-11-28T23:00:01Z"
        commands.drop(self.repo, "umbrella", why="split")                     # its line is only what it continued
        self.frozen = None
        commands.open_(self.repo, source="9", objective="other-item")
        self.assertEqual(self.rounds("other-item")["failed"], 0)

    def test_a_damaged_log_of_another_objective_never_breaks_a_count(self):
        import json
        from pod import paths
        commands.open_(self.repo, source="8", objective="healthy")
        damaged = paths.objectives_home() / "acme--widgets" / "damaged.jsonl"
        damaged.write_text(json.dumps({"kind": "objective", "id": "damaged", "n": 0, "at": "2026-11-28T00:00:00Z",
                                       "source": {"kind": "issue", "repository": "acme/widgets", "number": 8}}) + "\n"
                           + json.dumps({"kind": "criterion", "n": 1, "at": "2026-11-28T00:00:01Z"}) + "\n")
        self.assertEqual(self.rounds("healthy")["failed"], 0)

    def test_a_long_line_of_reopens_resolves_without_recursion(self):
        import json
        from pod import paths
        home = paths.objectives_home() / "acme--widgets"
        home.mkdir(parents=True, exist_ok=True)
        source = {"kind": "issue", "repository": "acme/widgets", "number": 9}
        for step in range(1050):                    # one failure, then 1,049 reopens that are never reviewed
            at = f"2026-11-28T{step // 3600:02d}:{step // 60 % 60:02d}:{step % 60:02d}Z"
            rows = [{"kind": "objective", "id": f"r{step}", "source": source, "target": "main", "n": 0, "at": at}]
            if step == 0:
                rows.append({"kind": "fact", "fact": "review", "verdict": "fail", "commit": "f" * 40, "paths": ["a.py"],
                             "reviewer": "a1", "findings": [], "n": 1, "at": at})
            rows.append({"kind": "objective", "dropped": True, "why": "reopen", "n": len(rows), "at": at})
            (home / f"r{step}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        commands.open_(self.repo, source="9", objective="latest")
        self.assertEqual(self.rounds("latest")["failed"], 1)

    def test_a_reopen_carries_a_failed_end_and_nothing_after_a_pass(self):
        commands.open_(self.repo, source="8", objective="failed-end")
        self.reviewed("failed-end", "fail", "a\n")
        commands.drop(self.repo, "failed-end", why="reopen")
        commands.open_(self.repo, source="8", objective="reopened")
        self.assertEqual(self.rounds("reopened")["failed"], 1)
        commands.open_(self.repo, source="9", objective="passed-end")
        self.reviewed("passed-end", "fail", "b\n")
        self.reviewed("passed-end", "pass", "c\n")
        commands.drop(self.repo, "passed-end", why="next item")
        commands.open_(self.repo, source="9", objective="next-item")
        self.assertEqual(self.rounds("next-item")["failed"], 0)


class ExceptionMarkerTests(CoreCase):
    def test_a_review_under_a_recorded_exception_shows_a_flag_on_its_tab(self):
        self.opened()
        self.commit({"src/a.py": "a\n"})
        self.write_routes(ROUTES + "review_agents: [codex]\n")
        args = cli.parser().parse_args(["dispatch", "--role", "review", "--title", "review", "--spec", "Review.",
                                       "--words", "Please use Claude for this review."])
        cli.execute(args, self.repo)
        self.assertTrue(self.orca()["titles"]["term_ctx_1"].startswith("⚑ Reviewer"))
        impl = commands.dispatch(self.repo, None, role="implement", title="write", spec="Do it.")
        self.assertFalse(self.orca()["titles"][f"term_{impl['dispatch']}"].startswith("⚑"))


class AutoRoundTests(CoreCase):
    """pod#417: one automatic extra review round at the review cap, once per objective, under a person-set preference."""

    def setUp(self):
        super().setUp()
        self.opened()

    def rounds(self, objective=None):
        return commands.status(self.repo, objective, remote=False)["review_rounds"]

    def failed_review(self, **result):
        return self.review("fail", [{"path": "a.py", "required": True, "text": "no"}], **result)

    def change(self, text):
        return self.commit({"a.py": text})

    def run_pod(self, *argv):
        import contextlib
        import io
        import os
        out, err = io.StringIO(), io.StringIO()
        here = os.getcwd()
        os.chdir(self.repo)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(list(argv))
        finally:
            os.chdir(here)
        return code, out.getvalue(), err.getvalue()

    def reach_person_decides(self):
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        commands.record(self.repo, None, scope="Cut it to the smallest fix.")
        for text in ("c\n", "d\n"):
            self.change(text)
            self.failed_review()

    def test_preference_parsing_valid_and_invalid_and_config_surface(self):
        from pod import routefile
        self.assertFalse(routefile.load().review_auto_round)
        self.assertFalse(cli._config(False)["review_auto_round"])

        for setting, expected in (("true", True), ("True", True), ("false", False), ("False", False)):
            with self.subTest(setting=setting):
                self.write_routes(ROUTES + f"review_auto_round: {setting}\n")
                loaded = routefile.load()
                self.assertEqual((loaded.status, loaded.review_auto_round), ("ok", expected))
                self.assertIs(cli._config(False)["review_auto_round"], expected)

        for bad in ("1", "0", '"true"', '"false"', "yes", "no", "null", "[true]", "\n  - true"):
            with self.subTest(bad=bad):
                self.write_routes(ROUTES + f"review_auto_round: {bad}\n")
                loaded = routefile.load()
                self.assertEqual((loaded.status, loaded.review_auto_round), ("invalid", False))
                self.assertIn("review_auto_round", loaded.problem)
                cfg = cli._config(False)
                self.assertEqual((cfg["status"], cfg["review_auto_round"]), ("invalid", False))

    def test_pod1_and_pod2_auto_round_allows_strictly_one_extra_round_then_requires_words(self):
        from pod import state
        self.assertIn("auto_round", state.FACTS)
        self.write_routes(ROUTES + "review_auto_round: true\n")
        # No required finding is open yet, so no automatic round is on offer.
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 1, "auto_round_left": 0})

        # Not at the cap yet: 0 failures, 1 failure.
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="too early")
        self.change("a\n")
        self.failed_review()
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="still 1 of 2")
        self.change("b\n")
        self.failed_review()
        first_hit = self.refused("review_cap", self.review)
        self.assertIn("--scope", first_hit.fix)
        self.assertIn("--auto-round", first_hit.fix)

        # After re-scope, still below cap -> refused.
        commands.record(self.repo, None, scope="Cut it.")
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="0 after rescope")
        self.change("c\n")
        self.failed_review()
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="1 after rescope")

        # Second cap hit (person-decides point): refusal fix mentions pod record --auto-round.
        self.change("d\n")
        self.failed_review()
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 0, "auto_round_left": 1})
        second_hit = self.refused("review_cap", self.review)
        self.assertNotIn("--scope", second_hit.fix)
        self.assertIn("pod record --auto-round", second_hit.fix)
        self.assertIn("--words", second_hit.fix)

        # Record --auto-round once: appends exact fact shape (no `prior`) and allows one extra review assignment.
        recorded = commands.record(self.repo, None, auto_round=True, why="  Narrow error-text fix; no external risk.  ")
        self.assertEqual(len(recorded["entries"]), 1)
        fact = self.entries("widget")[recorded["entries"][0]]
        self.assertEqual(fact["kind"], "fact")
        self.assertEqual(fact["fact"], "auto_round")
        self.assertEqual(fact["why"], "Narrow error-text fix; no external risk.")
        self.assertEqual(fact["authority"], "review_auto_round preference")
        self.assertNotIn("prior", fact)
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 0, "auto_round_left": 0})

        # A second --auto-round is refused immediately.
        before = self.entries("widget")
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="second try")
        self.assertEqual(self.entries("widget"), before)

        # One extra review dispatch is allowed; if it fails, the VERY NEXT review hits review_cap (strictly 1 round).
        self.change("e\n")
        self.failed_review()
        self.assertEqual(self.rounds(), {"failed": 3, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
        after_auto = self.refused("review_cap", self.review)
        self.assertNotIn("--auto-round", after_auto.fix)
        self.assertNotIn("--scope", after_auto.fix)
        self.assertIn("only j3w1", after_auto.fix)
        self.assertIn("--words", after_auto.fix)
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="after fail")

        # Person's --decision --words resets count to 0; next cap hit still refuses at cap (2, not 3).
        commands.record(self.repo, None, decision="Try one more fix.", words=WORDS)
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
        self.change("f\n")
        self.failed_review()
        self.change("g\n")
        self.failed_review()
        third_hit = self.refused("review_cap", self.review)
        self.assertNotIn("--auto-round", third_hit.fix)
        self.assertIn("only j3w1", third_hit.fix)
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="still spent")

    def test_auto_round_passing_review_and_void_review_handling(self):
        import json
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.reach_person_decides()
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")

        # A provider-refused (void) review does not burn the one automatic extra round.
        self.change("e\n")
        started = commands.dispatch(self.repo, None, role="review", title="refused", spec="Review.",
                                    route="codex/sol/high", reason="r")
        native = self.orca()
        native["tasks"][started["task"]]["status"] = "blocked"
        native["workers"][started["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(json.dumps(native))
        commands.accept(self.repo, None, started["assignment"], refused=True)

        # Even if preference is turned off afterwards, the recorded auto_round keeps its meaning for its one round.
        self.write_routes(ROUTES + "review_auto_round: false\n")
        self.assertEqual(self.review()["verdict"], "pass")
        # Once the bound assignment settles with a counting verdict (even pass), the allowance is spent.
        self.change("f\n")
        self.failed_review()
        after_pass = self.refused("review_cap", self.review)
        self.assertIn("only j3w1", after_pass.fix)
        self.assertNotIn("--auto-round", after_pass.fix)

    def test_auto_round_binds_one_assignment_blocks_while_pending_and_frees_on_void_discarded_or_refused(self):
        import json
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.reach_person_decides()
        recorded = commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        fact_key = f"acme--widgets/widget#{recorded['entries'][0]}"

        # 1) Start failed voids the assignment -> allowance stays free for retry.
        self.change("e1\n")
        self.set_orca(start_fails="provider unavailable")
        self.refused("start_failed", commands.dispatch, self.repo, None, role="review", title="start fail",
                     spec="Review.", route="codex/sol/high", reason="r")
        self.set_orca(start_fails=None)
        entries = self.entries("widget")
        failed_start = next(e for e in entries if e.get("kind") == "assignment" and e.get("title") == "start fail")
        self.assertEqual(failed_start.get("auto_round"), fact_key)

        # 2) Next dispatch claims the allowance; while pending, another review dispatch is refused as still running.
        started = commands.dispatch(self.repo, None, role="review", title="bound 1", spec="Review.",
                                    route="codex/sol/high", reason="r")
        bound_entry = next(e for e in self.entries("widget")
                           if e.get("kind") == "assignment" and e.get("id") == started["assignment"]
                           and "auto_round" in e)
        self.assertEqual(bound_entry["auto_round"], fact_key)
        pending_refusal = self.refused("review_cap", commands.dispatch, self.repo, None, role="review",
                                       title="concurrent", spec="Review.", route="codex/sol/high", reason="r")
        self.assertIn("still running", pending_refusal.fix)
        self.assertIn(started["assignment"], pending_refusal.fix)

        # 3) Provider refusal frees the allowance for a retry.
        native = self.orca()
        native["tasks"][started["task"]]["status"] = "blocked"
        native["workers"][started["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(json.dumps(native))
        commands.accept(self.repo, None, started["assignment"], refused=True)

        # 4) Discarded frees the allowance for a retry.
        discarded_run = commands.dispatch(self.repo, None, role="review", title="bound 2", spec="Review.",
                                          route="codex/sol/high", reason="r")
        self.refused("review_cap", commands.dispatch, self.repo, None, role="review",
                     title="while bound 2 runs", spec="Review.", route="codex/sol/high", reason="r")
        self.finish(discarded_run["task"], {"outcome": "succeeded", "verdict": "fail", "findings": []})
        commands.accept(self.repo, None, discarded_run["assignment"], discarded=True)

        # 5) Settling with a pass spends the allowance; normal counting applies with no automatic round left.
        final_run = commands.dispatch(self.repo, None, role="review", title="bound 3", spec="Review.",
                                      route="codex/sol/high", reason="r")
        self.finish(final_run["task"], {"outcome": "succeeded", "verdict": "pass", "findings": [], "summary": "clean"})
        commands.accept(self.repo, None, final_run["assignment"])
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
        self.change("f\n")
        self.failed_review()
        spent_refusal = self.refused("review_cap", commands.dispatch, self.repo, None, role="review",
                                     title="after pass", spec="Review.", route="codex/sol/high", reason="r")
        self.assertNotIn("still running", spent_refusal.fix)
        self.assertIn("only j3w1", spent_refusal.fix)

    def test_auto_round_recorded_result_spends_allowance_even_without_review_fact(self):
        from pod import log
        self.write_routes(ROUTES + "review_auto_round: true\n")

        # (1) Reviewer accepted with no verdict (writes result with decision="read", no review fact) -> spent.
        self.reach_person_decides()
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        self.change("e1\n")
        no_verdict = commands.dispatch(self.repo, None, role="review", title="no verdict", spec="Review.",
                                       route="codex/sol/high", reason="r")
        self.finish(no_verdict["task"], {"outcome": "succeeded", "summary": "no verdict"})
        commands.accept(self.repo, None, no_verdict["assignment"])
        self.assertFalse([e for e in self.entries("widget")
                          if e.get("fact") == "review" and e.get("reviewer") == no_verdict["assignment"]])
        spent = self.refused("review_cap", commands.dispatch, self.repo, None, role="review",
                             title="after no verdict", spec="Review.", route="codex/sol/high", reason="r")
        self.assertNotIn("still running", spent.fix)
        self.assertIn("only j3w1", spent.fix)

        # (2) Non-counting review (outcome="failed", result decision="read") -> spent.
        commands.drop(self.repo, None, why="next case")
        commands.open_(self.repo, text="Case 2", objective="case2", criteria=["it works"])
        self.reach_person_decides()
        commands.record(self.repo, "case2", auto_round=True, why="Narrow fix.")
        self.change("e2\n")
        incomplete = commands.dispatch(self.repo, "case2", role="review", title="incomplete", spec="Review.",
                                       route="codex/sol/high", reason="r")
        self.finish(incomplete["task"], {"outcome": "failed", "verdict": "fail", "findings": []}, outcome="failed")
        commands.accept(self.repo, "case2", incomplete["assignment"])
        spent2 = self.refused("review_cap", commands.dispatch, self.repo, "case2", role="review",
                              title="after incomplete", spec="Review.", route="codex/sol/high", reason="r")
        self.assertNotIn("still running", spent2.fix)
        self.assertIn("only j3w1", spent2.fix)

        # (3) Result fact recorded on disk before any review fact is written (partial write) -> spent.
        commands.drop(self.repo, "case2", why="next case")
        commands.open_(self.repo, text="Case 3", objective="case3", criteria=["it works"])
        self.reach_person_decides()
        commands.record(self.repo, "case3", auto_round=True, why="Narrow fix.")
        self.change("e3\n")
        partial = commands.dispatch(self.repo, "case3", role="review", title="partial", spec="Review.",
                                    route="codex/sol/high", reason="r")
        target, _, _, _ = commands.locate(self.repo, "case3")
        with log.writer(target) as writer:
            writer.append({
                "kind": "fact", "fact": "result", "assignment": partial["assignment"],
                "role": "review", "outcome": "succeeded", "commit": None,
                "decision": "read", "summary": "interrupted before review fact",
            })
        spent3 = self.refused("review_cap", commands.dispatch, self.repo, "case3", role="review",
                              title="after partial result", spec="Review.", route="codex/sol/high", reason="r")
        self.assertNotIn("still running", spent3.fix)
        self.assertIn("only j3w1", spent3.fix)

    def test_late_failure_from_pre_grant_review_never_spends_or_blocks_auto_round(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        commands.record(self.repo, None, scope="Cut it to the smallest fix.")
        self.change("c\n")
        self.failed_review()
        self.assertEqual(self.rounds()["failed"], 1)

        # Reviewer sequence: review A starts below the cap, review B of the same commit hits the cap,
        # --auto-round is recorded, then A's late failure is accepted -> first post-grant dispatch is still allowed.
        self.change("d\n")
        review_a = commands.dispatch(self.repo, None, role="review", title="review A", spec="Review.",
                                     route="codex/sol/high", reason="r")
        review_b = commands.dispatch(self.repo, None, role="review", title="review B", spec="Review.",
                                     route="codex/sol/high", reason="r")
        self.finish(review_b["task"], {"outcome": "succeeded", "verdict": "fail", "summary": "bad",
                                       "findings": [{"path": "a.py", "required": True, "text": "no"}]})
        commands.accept(self.repo, None, review_b["assignment"])
        self.assertEqual(self.rounds()["failed"], 2)

        recorded = commands.record(self.repo, None, auto_round=True, why="Narrow fix after B.")
        fact_key = f"acme--widgets/widget#{recorded['entries'][0]}"

        # Late failure from A (dispatched before auto_round) counts ordinarily and never spends the allowance.
        self.finish(review_a["task"], {"outcome": "succeeded", "verdict": "fail", "summary": "late bad",
                                       "findings": [{"path": "a.py", "required": True, "text": "late"}]})
        commands.accept(self.repo, None, review_a["assignment"])
        self.assertEqual(self.rounds()["failed"], 2)

        # First post-grant dispatch is allowed and bound to auto_round.
        self.change("e\n")
        post_grant = commands.dispatch(self.repo, None, role="review", title="post-grant", spec="Review.",
                                       route="codex/sol/high", reason="r")
        bound = next(e for e in self.entries("widget")
                     if e.get("kind") == "assignment" and e.get("id") == post_grant["assignment"] and "auto_round" in e)
        self.assertEqual(bound["auto_round"], fact_key)
        # While post-grant is pending, a second review is refused.
        pending = self.refused("review_cap", commands.dispatch, self.repo, None, role="review", title="extra",
                               spec="Review.", route="codex/sol/high", reason="r")
        self.assertIn("still running", pending.fix)
        # Once post-grant settles with fail, the allowance is spent.
        self.finish(post_grant["task"], {"outcome": "succeeded", "verdict": "fail", "summary": "still bad",
                                         "findings": [{"path": "a.py", "required": True, "text": "no"}]})
        commands.accept(self.repo, None, post_grant["assignment"])
        self.assertEqual(self.rounds()["failed"], 3)
        spent = self.refused("review_cap", self.review)
        self.assertIn("only j3w1", spent.fix)

    def test_late_failure_on_distinct_commit_raises_count_without_spending_auto_round(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        commands.record(self.repo, None, scope="Cut it.")
        self.change("c\n")
        self.failed_review()

        # Review A starts below cap on commit d1; review B on commit d2 hits cap; --auto-round; A fails late (failed=3).
        self.change("d1\n")
        review_a = commands.dispatch(self.repo, None, role="review", title="review A", spec="Review.",
                                     route="codex/sol/high", reason="r")
        self.change("d2\n")
        review_b = commands.dispatch(self.repo, None, role="review", title="review B", spec="Review.",
                                     route="codex/sol/high", reason="r")
        self.finish(review_b["task"], {"outcome": "succeeded", "verdict": "fail", "summary": "bad",
                                       "findings": [{"path": "a.py", "required": True, "text": "no"}]})
        commands.accept(self.repo, None, review_b["assignment"])
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")

        self.finish(review_a["task"], {"outcome": "succeeded", "verdict": "fail", "summary": "late bad",
                                       "findings": [{"path": "a.py", "required": True, "text": "late"}]})
        commands.accept(self.repo, None, review_a["assignment"])
        self.assertEqual(self.rounds()["failed"], 3)

        # First post-grant dispatch is still allowed even though failed rose to 3.
        self.change("e\n")
        self.assertEqual(self.review("pass")["verdict"], "pass")
        self.change("f\n")
        self.failed_review()
        self.refused("review_cap", self.review)

    def test_auto_round_same_commit_failure_still_consumes_the_extra_round(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.reach_person_decides()
        commands.record(self.repo, None, auto_round=True, why="Re-check fix.")
        # Failing again without even advancing the commit consumes the one extra round.
        self.failed_review()
        self.refused("review_cap", self.review)

    def test_preference_false_or_absent_leaves_behaviour_unchanged(self):
        for suffix in ("", "review_auto_round: false\n"):
            with self.subTest(suffix=suffix):
                self.write_routes(ROUTES + suffix)
                commands.drop(self.repo, None, why="fresh")
                commands.open_(self.repo, text="Make widget", objective=f"obj-{len(suffix)}", criteria=["it works"])
                self.reach_person_decides()
                self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
                refusal = self.refused("review_cap", self.review)
                self.assertNotIn("--auto-round", refusal.fix)
                self.assertIn("only j3w1", refusal.fix)
                self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True,
                             why="disabled")

    def test_pod3_status_text_and_json_and_all_json_contracts(self):
        import json
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.reach_person_decides()

        # Before --auto-round: plain text does not show auto_round used; JSON review_rounds has auto_round_left=1.
        code, text_before, err = self.run_pod("status", "--local")
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("auto_round:", text_before)
        code, json_before, err = self.run_pod("status", "--local", "--json")
        self.assertEqual((code, err), (0, ""))
        parsed_before = json.loads(json_before)
        self.assertEqual(parsed_before["review_rounds"],
                         {"failed": 2, "cap": 2, "rescope_left": 0, "auto_round_left": 1})
        self.assertNotIn("auto_round", parsed_before)
        before_json_keys = set(parsed_before.keys())

        # Capture --all --json row keys before using --auto-round.
        started = commands.dispatch(self.repo, None, role="investigate", title="check", spec="Check.")
        code, all_before_out, err = self.run_pod("status", "--all", "--json")
        self.assertEqual((code, err), (0, ""))
        all_before = json.loads(all_before_out)
        row_before = all_before["objectives"][0]
        row_keys_before = set(row_before.keys())
        unaccepted_keys_before = set(row_before["unaccepted"][0].keys())

        # Record via CLI `pod record --auto-round --why ...`.
        code, out, err = self.run_pod("record", "--auto-round", "--why", "Narrow typo fix, no risk.")
        self.assertEqual((code, err), (0, ""), out + err)

        # Plain-text status shows auto_round used and its why.
        code, text_after, err = self.run_pod("status", "--local")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("auto_round: used (review_auto_round preference): Narrow typo fix, no risk.", text_after)

        # --json top-level keys are unchanged; only review_rounds.auto_round_left flips 1 -> 0.
        code, json_after, err = self.run_pod("status", "--local", "--json")
        self.assertEqual((code, err), (0, ""))
        parsed_after = json.loads(json_after)
        self.assertEqual(set(parsed_after.keys()), before_json_keys)
        self.assertNotIn("auto_round", parsed_after)
        self.assertEqual(parsed_after["review_rounds"],
                         {"failed": 2, "cap": 2, "rescope_left": 0, "auto_round_left": 0})

        # --all --json objective rows and unaccepted[] keys are unchanged.
        code, all_after_out, err = self.run_pod("status", "--all", "--json")
        self.assertEqual((code, err), (0, ""))
        row_after = json.loads(all_after_out)["objectives"][0]
        self.assertEqual(set(row_after.keys()), row_keys_before)
        self.assertEqual(set(row_after["unaccepted"][0].keys()), unaccepted_keys_before)
        self.assertEqual(row_after["unaccepted"][0]["assignment"], started["assignment"])

    def test_record_auto_round_exclusivity_why_bounds_owner_and_closed(self):
        import os
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.reach_person_decides()
        before = self.entries("widget")

        # Non-owner refused with not_current_owner.
        prev = os.environ.get("ORCA_TERMINAL_HANDLE")
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_other"
        try:
            self.refused("not_current_owner", commands.record, self.repo, None, auto_round=True, why="nope")
        finally:
            if prev is None:
                os.environ.pop("ORCA_TERMINAL_HANDLE", None)
            else:
                os.environ["ORCA_TERMINAL_HANDLE"] = prev
        self.assertEqual(self.entries("widget"), before)

        # Cannot combine --auto-round with any other record action.
        for extra in (
            {"note": "hi"},
            {"scope": "cut"},
            {"decision": "go"},
            {"words": "yes"},
            {"met": ["c1"]},
            {"authorize": True},
            {"pr": 0},
            {"branch": ""},
            {"run": "run_1"},
        ):
            with self.subTest(extra=extra):
                self.refused("auto_round_exclusive", commands.record, self.repo, None,
                             auto_round=True, why="narrow fix", **extra)
                self.assertEqual(self.entries("widget"), before)

        # Missing or blank --why refused.
        for bad_why in (None, "", "   \n\t  "):
            with self.subTest(bad_why=bad_why):
                self.refused("reason_required", commands.record, self.repo, None, auto_round=True, why=bad_why)
                self.assertEqual(self.entries("widget"), before)

        # Long --why is stripped and capped at 600 chars.
        long_why = "  " + ("x" * 700) + "  "
        recorded = commands.record(self.repo, None, auto_round=True, why=long_why)
        stored = self.entries("widget")[recorded["entries"][0]]
        self.assertEqual(stored["why"], "x" * 600)

        # Closed/dropped objective refuses --auto-round.
        commands.drop(self.repo, None, why="done")
        self.refused("objective_closed", commands.record, self.repo, "widget", auto_round=True, why="after drop")

    def test_continuation_and_reopen_each_get_own_auto_round_and_dropped_pending_does_not_block(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        self.issue(12, "Make the widget", "## Done when\n- it works\n")
        commands.drop(self.repo, None, why="switch to issue")
        commands.open_(self.repo, source="12", objective="first")
        self.reach_person_decides()
        commands.record(self.repo, "first", auto_round=True, why="Narrow fix in parent.")
        self.change("e\n")
        self.failed_review()
        commands.drop(self.repo, "first", why="reopen")

        # Reopened objective keeps lineage failure/rescope counts, but gets its own automatic round.
        commands.open_(self.repo, source="12", objective="second")
        self.assertEqual(self.rounds("second"), {"failed": 3, "cap": 2, "rescope_left": 0, "auto_round_left": 1})
        plain_before = commands.status(self.repo, "second", remote=False, typed=False)
        self.assertNotIn("auto_round", plain_before)
        refusal = self.refused("review_cap", commands.dispatch, self.repo, "second", role="review", title="r",
                               spec="Review.", route="codex/sol/high", reason="r")
        self.assertIn("pod record --auto-round", refusal.fix)

        commands.record(self.repo, "second", auto_round=True, why="Narrow fix in second.")
        self.assertEqual(self.rounds("second"), {"failed": 3, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
        plain_after = commands.status(self.repo, "second", remote=False, typed=False)
        self.assertIn("Narrow fix in second.", plain_after["auto_round"])
        self.change("f\n")
        self.failed_review()
        self.assertEqual(self.rounds("second"), {"failed": 4, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
        after_second = self.refused("review_cap", commands.dispatch, self.repo, "second", role="review", title="r",
                                    spec="Review.", route="codex/sol/high", reason="r")
        self.assertNotIn("--auto-round", after_second.fix)
        self.assertIn("only j3w1", after_second.fix)
        self.refused("auto_round_unavailable", commands.record, self.repo, "second", auto_round=True, why="twice")
        commands.drop(self.repo, "second", why="switch to continuation")

        # Dropped parent with a pending bound review does not block or spend a continuation's own automatic round.
        commands.open_(self.repo, text="Make widget", objective="parent", criteria=["it works"])
        self.reach_person_decides()
        commands.record(self.repo, "parent", auto_round=True, why="Narrow fix before drop.")
        self.change("g\n")
        commands.dispatch(self.repo, "parent", role="review", title="pending in parent", spec="Review.",
                          route="codex/sol/high", reason="r")
        commands.drop(self.repo, "parent", why="dropped with pending bound review")

        commands.open_(self.repo, text="Continue widget", objective="child", continues="parent", criteria=["it works"])
        self.assertEqual(self.rounds("child"), {"failed": 2, "cap": 2, "rescope_left": 0, "auto_round_left": 1})
        before_grant = self.refused("review_cap", commands.dispatch, self.repo, "child", role="review", title="r",
                                    spec="Review.", route="codex/sol/high", reason="r")
        self.assertNotIn("still running", before_grant.fix)
        self.assertIn("pod record --auto-round", before_grant.fix)

        commands.record(self.repo, "child", auto_round=True, why="Narrow fix in child.")
        self.change("h\n")
        self.assertEqual(self.review("pass")["verdict"], "pass")
        self.refused("auto_round_unavailable", commands.record, self.repo, "child", auto_round=True, why="twice")

    def test_overlay_auto_end_preserves_review_auto_round(self):
        from pod import overlays, routefile
        self.write_routes(
            ROUTES
            + "review_auto_round: true\n"
            + "profiles:\n"
            + "  build-fast: implement codex/sol/high\n"
            + "overlays:\n"
            + "  - name: temp-ov\n"
            + "    kind: profile\n"
            + "    scope: objective:widget\n"
            + "    until: closed:objective:widget\n"
            + "    words: j3w1 temporary route\n"
            + "    set_by: tester\n"
            + "    set_at: 2026-12-01T00:00:00Z\n"
            + "    change:\n"
            + "      build-fast: claude/opus/high\n"
        )
        commands.drop(self.repo, None, why="close objective to auto-end overlay")
        prefs = overlays.evaluate()
        self.assertEqual(prefs.status, "ok")
        self.assertTrue(prefs.review_auto_round)
        self.assertEqual(prefs.overlays, [])
        self.assertTrue(routefile.load().review_auto_round)


class AfterTwoFailuresTests(CoreCase):
    """pod#476 R3: at the cap, split or cut; the automatic round is only for one or two open findings."""

    def setUp(self):
        super().setUp()
        self.opened()
        self.write_routes(ROUTES + "review_auto_round: true\n")

    def at_person_decides(self, first):
        """Fail four rounds; the first raises `first` on a.py, every later one repeats its first problem."""
        self.commit({"a.py": "0\n", "ok.py": "fine\n"})
        self.review("fail", first)
        repeat = [{"path": "a.py", "required": True, "basis": "a1.1", "text": "still wrong"}]
        self.commit({"a.py": "1\n"})
        self.review("fail", repeat)
        commands.record(self.repo, None, scope="Cut it.")
        for text in ("2\n", "3\n"):
            self.commit({"a.py": text})
            self.review("fail", repeat)

    def findings(self, count):
        return [{"path": "a.py", "required": True, "text": f"problem {index}"} for index in range(count)]

    def rounds(self):
        return commands.status(self.repo, None, remote=False)["review_rounds"]

    def test_the_cap_names_splitting_and_cutting_to_the_paths_that_passed(self):
        for text in ("a\n", "b\n"):
            self.commit({"a.py": text, "ok.py": "fine\n"})
            self.review("fail", [{"path": "a.py", "required": True, "basis": "a", "text": "no"}])
        fix = self.refused("review_cap", self.review).fix
        self.assertIn("split the job into smaller ones, or cut it to the parts that passed (ok.py)", fix)
        self.assertIn("--scope", fix)

    def test_a_path_a_later_review_blocks_is_not_listed_as_passed(self):
        self.commit({"a.py": "a\n", "ok.py": "fine\n"})
        self.review("fail", [{"path": "a.py", "required": True, "text": "no"}])          # ok.py is covered here
        self.commit({"a.py": "b\n"})
        started = commands.dispatch(self.repo, None, role="review", title="r", spec="Review.", route="codex/sol/high",
                                    reason="r")
        self.finish(started["task"], {"outcome": "succeeded", "verdict": "fail", "findings": [
            {"path": "ok.py", "required": True, "basis": "a", "text": "wrong too"}]})
        commands.accept(self.repo, None, started["assignment"])
        fix = self.refused("review_cap", self.review).fix
        self.assertIn("the parts that passed (a.py)", fix)

    def test_a_finding_whose_location_is_not_a_reviewed_file_leaves_no_path_that_passed(self):
        self.write_routes(ROUTES + "review_cap: 1\n")
        for index, path in enumerate(("src", "src/", "./src/a.py", "src/a.py: pay()", "src/a.py#L3", "src/a.py, src/b.py")):
            with self.subTest(path=path):
                commands.drop(self.repo, None, why="next case")
                commands.open_(self.repo, text="Next", objective=f"case{index}", criteria=["it works"])
                self.commit({"src/a.py": f"{index}\n", "src/b.py": "b\n", "ok.py": "ok\n"})
                self.review("fail", [{"path": path, "required": True, "text": "no"}])
                self.assertIn("no path has passed in this objective yet", self.refused("review_cap", self.review).fix)

    def test_a_finding_on_a_file_outside_its_reviews_paths_never_leaves_that_file_listed_as_passed(self):
        self.write_routes(ROUTES + "review_cap: 2\n")
        for index, (path, passed) in enumerate((("src/c.py", "ok.py"), ("src/c.py:1", "ok.py"),
                                                ("src/", None), ("src/c.py: pay()", None))):
            with self.subTest(path=path):
                commands.drop(self.repo, None, why="next case")
                commands.open_(self.repo, text="Next", objective=f"case{index}", criteria=["it works"])
                self.commit({"src/a.py": f"{index}\n", "src/c.py": "c\n", "ok.py": "ok\n"})
                self.review("fail", [{"path": "src/a.py", "required": True, "text": "no"}])
                self.commit({"src/a.py": f"{index} fixed\n"})
                self.review("fail", [{"path": path, "required": True, "basis": "a", "text": "the caller breaks"}],
                            paths_=["src/a.py"])
                fix = self.refused("review_cap", self.review).fix
                self.assertNotIn("src/c.py", fix)
                self.assertIn(passed or "no path has passed in this objective yet", fix)

    def test_a_finding_on_a_changed_file_no_review_covered_leaves_the_other_paths_passed(self):
        self.write_routes(ROUTES + "review_cap: 1\n")
        self.commit({"src/a.py": "a\n", "src/c.py": "c\n", "ok.py": "ok\n"})
        self.review("pass", paths_=["ok.py"])
        self.review("fail", [{"path": "src/c.py", "required": True, "text": "the caller breaks"}], paths_=["src/a.py"])
        self.assertIn("the parts that passed (ok.py, src/a.py)", self.refused("review_cap", self.review).fix)

    def test_a_pathless_finding_leaves_no_path_that_passed(self):
        for text in ("a\n", "b\n"):
            self.commit({"a.py": text})
            self.review("fail", [{"path": None, "required": True, "basis": "b", "text": "no"}])
        self.assertIn("no path has passed in this objective yet", self.refused("review_cap", self.review).fix)

    def test_one_or_two_open_problems_offer_the_automatic_round_however_often_they_were_repeated(self):
        for count in (1, 2):
            with self.subTest(count=count):
                if count == 2:
                    commands.drop(self.repo, None, why="next case")
                    commands.open_(self.repo, text="Second", objective="second", criteria=["it works"])
                self.at_person_decides(self.findings(count))
                self.assertEqual(len(commands.status(self.repo, None, remote=False)["open_required_findings"]), count + 3)
                self.assertEqual(self.rounds()["auto_round_left"], 1)
                fix = self.refused("review_cap", self.review).fix
                self.assertIn("split the job", fix)
                self.assertIn("--auto-round", fix)
                commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
                self.commit({"a.py": f"fixed {count}\n"})
                self.assertEqual(self.review("pass")["verdict"], "pass")

    def test_more_than_two_open_problems_go_to_the_person(self):
        self.at_person_decides(self.findings(3))
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
        fix = self.refused("review_cap", self.review).fix
        self.assertIn("split the job", fix)
        self.assertIn("only j3w1", fix)
        self.assertNotIn("--auto-round", fix)
        refusal = self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Narrow.")
        self.assertIn("3 are open", str(refusal))
        pending = commands.status(self.repo, None, remote=False, typed=True)["pending_decisions"]
        self.assertEqual([row["kind"] for row in pending], ["review_cap"])
        # The person's own word for one more round works whatever the number of findings.
        commands.record(self.repo, None, decision="One more round.", words=WORDS)
        self.assertEqual(self.review("pass")["verdict"], "pass")

    def test_no_open_problem_goes_to_the_person(self):
        self.at_person_decides(self.findings(1))
        ids = [row.split()[0] for row in commands.status(self.repo, None, remote=False)["open_required_findings"]]
        for ident in ids:
            commands.record(self.repo, None, waive=ident, why="accepted", words=WORDS)
        self.assertEqual(self.rounds()["auto_round_left"], 0)
        refusal = self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Narrow.")
        self.assertIn("none is open", str(refusal))

    def test_a_granted_round_does_not_run_once_more_problems_are_open(self):
        self.commit({"a.py": "0\n"})
        self.review("fail", self.findings(1))
        self.commit({"a.py": "1\n"})
        self.review("fail", [{"path": "a.py", "required": True, "basis": "a1.1", "text": "still"}])
        commands.record(self.repo, None, scope="Cut it.")
        self.commit({"a.py": "2\n"})
        self.review("fail", [{"path": "a.py", "required": True, "basis": "a1.1", "text": "still"}])
        self.commit({"a.py": "3\n"})
        late, last = (commands.dispatch(self.repo, None, role="review", title=title, spec="Review.",
                                        route="codex/sol/high", reason="r") for title in ("late", "last"))
        self.finish(last["task"], {"outcome": "succeeded", "verdict": "fail", "findings": [
            {"path": "a.py", "required": True, "basis": "a1.1", "text": "still"}]})
        commands.accept(self.repo, None, last["assignment"])
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        self.finish(late["task"], {"outcome": "succeeded", "verdict": "fail", "findings": [
            {"path": "a.py", "required": True, "basis": "a", "text": f"new {index}"} for index in range(2)]})
        commands.accept(self.repo, None, late["assignment"])
        fix = self.refused("review_cap", self.review).fix
        self.assertIn("only while one or two required findings are open", fix)
        self.assertIn("only j3w1", fix)
        pending = commands.status(self.repo, None, remote=False, typed=True)["pending_decisions"]
        self.assertEqual([row["kind"] for row in pending], ["review_cap"])

    def test_a_reopened_objective_counts_the_open_problems_of_its_line_until_it_has_its_own_review(self):
        self.at_person_decides(self.findings(3))
        commands.drop(self.repo, None, why="reopen")
        commands.open_(self.repo, text="Continue", objective="child", continues="widget", criteria=["it works"])
        self.assertEqual(self.rounds()["auto_round_left"], 0)
        commands.record(self.repo, None, decision="One more round.", words=WORDS)
        self.commit({"a.py": "4\n"})
        self.review("fail", self.findings(1))
        self.assertEqual(self.rounds()["auto_round_left"], 0)
        self.commit({"a.py": "5\n"})
        self.review("fail", [{"path": "a.py", "required": True, "basis": "a1.1", "text": "still wrong"}])
        self.assertEqual(self.rounds()["auto_round_left"], 1)

    def fail_twice(self, count=1):
        """Fail two rounds with `count` open problems on a.py and the re-scope unused."""
        self.commit({"a.py": "0\n", "ok.py": "fine\n"})
        self.review("fail", self.findings(count))
        self.fail_again("1\n")

    def fail_again(self, text):
        self.commit({"a.py": text})
        self.review("fail", [{"path": "a.py", "required": True, "basis": "a1.1", "text": "still wrong"}])

    def test_the_automatic_round_needs_no_re_scope_and_starts_exactly_one_review(self):
        self.fail_twice()
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 1})
        fix = self.refused("review_cap", self.review).fix
        self.assertIn("pod record --scope", fix)
        self.assertIn("pod record --auto-round", fix)
        self.assertIn("--words", fix)
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Again.")
        self.commit({"a.py": "2\n"})
        started = commands.dispatch(self.repo, None, role="review", title="extra", spec="Review.",
                                    route="codex/sol/high", reason="r")
        running = self.refused("review_cap", self.review).fix
        self.assertIn("still running", running)
        self.assertIn("pod record --scope", running)
        self.assertNotIn("--auto-round", running)
        self.finish(started["task"], {"outcome": "succeeded", "verdict": "fail", "findings": [
            {"path": "a.py", "required": True, "basis": "a1.1", "text": "still wrong"}]})
        commands.accept(self.repo, None, started["assignment"])
        self.assertEqual(self.rounds(), {"failed": 3, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        spent = self.refused("review_cap", self.review).fix
        self.assertIn("pod record --scope", spent)
        self.assertNotIn("--auto-round", spent)
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Again.")

    def test_every_order_of_the_re_scope_and_the_automatic_round_allows_five_rounds(self):
        def scope():
            commands.record(self.repo, None, scope="Cut it.")

        def auto():
            commands.record(self.repo, None, auto_round=True, why="Narrow fix.")

        def scope_while_it_runs():
            auto()
            self.commit({"a.py": "running\n"})
            started = commands.dispatch(self.repo, None, role="review", title="extra", spec="Review.",
                                        route="codex/sol/high", reason="r")
            scope()
            self.finish(started["task"], {"outcome": "succeeded", "verdict": "fail", "findings": [
                {"path": "a.py", "required": True, "basis": "a1.1", "text": "still wrong"}]})
            commands.accept(self.repo, None, started["assignment"])
            self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 0, "auto_round_left": 0})
            found = commands.status(self.repo, None, remote=False)["open_required_findings"]
            self.assertTrue([row for row in found if row.startswith(started["assignment"] + ".")], found)

        # Each step is a way on, then the failed rounds it allows before the next refusal.
        for name, steps in (("auto first", ((auto, 1), (scope, 2))), ("re-scope first", ((scope, 2), (auto, 1))),
                            ("re-scope while it runs", ((scope_while_it_runs, 2),)),
                            ("re-scope before it starts", ((lambda: (auto(), scope()), 3),))):
            with self.subTest(order=name):
                commands.drop(self.repo, None, why="next order")
                commands.open_(self.repo, text=name, objective=name.replace(" ", "-"), criteria=["it works"])
                self.fail_twice()
                for index, (way, allowed) in enumerate(steps):
                    self.refused("review_cap", self.review)
                    way()
                    for number in range(allowed):
                        self.fail_again(f"{name} {index} {number}\n")
                fix = self.refused("review_cap", self.review).fix
                self.assertIn("only j3w1", fix)
                self.assertNotIn("--scope", fix)
                self.assertNotIn("--auto-round", fix)
                failed = [row for row in self.entries(name.replace(" ", "-"))
                          if row.get("fact") == "review" and row["verdict"] == "fail"]
                self.assertEqual(len({row["commit"] for row in failed}), 5)
                self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Again.")

    def test_with_the_re_scope_left_the_automatic_round_keeps_its_other_limits(self):
        def unavailable(rescope_left=1):
            rounds = self.rounds()
            self.assertEqual((rounds["rescope_left"], rounds["auto_round_left"]), (rescope_left, 0))
            self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Narrow.")

        self.commit({"a.py": "0\n"})
        self.review("fail", self.findings(1))
        unavailable()                                                       # one finding, but below the cap
        self.fail_again("1\n")
        self.assertEqual(self.rounds()["auto_round_left"], 1)
        self.write_routes(ROUTES + "review_auto_round: false\n")
        unavailable()
        self.write_routes(ROUTES + "review_auto_round: true\n")
        for row in commands.status(self.repo, None, remote=False)["open_required_findings"]:
            commands.record(self.repo, None, waive=row.split()[0], why="accepted", words=WORDS)
        unavailable()                                                       # nothing is open
        commands.drop(self.repo, None, why="next case")
        commands.open_(self.repo, text="Three", objective="three", criteria=["it works"])
        self.fail_twice(3)
        unavailable()
        fix = self.refused("review_cap", self.review).fix
        self.assertIn("--scope", fix)
        self.assertNotIn("--auto-round", fix)

    def test_an_ordinary_review_that_fails_after_the_re_scope_still_counts(self):
        self.commit({"a.py": "early\n"})
        late = commands.dispatch(self.repo, None, role="review", title="late", spec="Review.",
                                 route="codex/sol/high", reason="r")
        for text in ("0\n", "1\n"):
            self.commit({"a.py": text})
            self.review("fail", [{"path": "a.py", "required": True, "basis": "a", "text": "no"}])
        commands.record(self.repo, None, scope="Cut it.")
        self.assertEqual(self.rounds()["failed"], 0)
        self.finish(late["task"], {"outcome": "succeeded", "verdict": "fail", "findings": self.findings(1)})
        commands.accept(self.repo, None, late["assignment"])
        self.assertEqual(self.rounds()["failed"], 1)


class AfterAPassTests(CoreCase):
    """pod#509: at the cap the next review may start after a pass that came last and left nothing open."""

    def setUp(self):
        super().setUp()
        self.opened()

    def status(self):
        return commands.status(self.repo, None, remote=False, typed=True)

    def start(self, **options):
        return commands.dispatch(self.repo, None, role="review", title="review", spec="Review.", route="codex/sol/high",
                                 reason="r", **options)

    def settle(self, started, verdict, findings=None, *, outcome="succeeded", **result):
        if findings is None:
            findings = [{"path": "a.py", "required": True, "basis": "a1.1", "text": "no"}] if verdict == "fail" else []
        self.finish(started["task"], {"outcome": outcome, "verdict": verdict, "findings": findings, **result}, outcome=outcome)
        commands.accept(self.repo, None, started["assignment"])

    def two_running(self, name, **options):
        """One failed round, then a review of each of the next two commits, both still running."""
        commands.drop(self.repo, None, why="next case")
        commands.open_(self.repo, text=name, objective=name, criteria=["it works"])
        self.commit({"a.py": f"{name} 1\n", "ok.py": f"{name}\n"})
        self.settle(self.start(), "fail")
        self.commit({"a.py": f"{name} 2\n"})
        earlier = self.start()
        self.commit({"a.py": f"{name} 3\n"})
        return earlier, self.start(**options)

    def merge(self, text):
        """Merge a side branch that changes a.py, the file every finding here is on."""
        branch = self.git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
        self.git(self.repo, "checkout", "-q", "-b", "side")
        self.commit({"a.py": text})
        self.git(self.repo, "checkout", "-q", branch)
        self.commit({"other.py": text})
        self.git(self.repo, "merge", "-q", "--no-ff", "-m", "merge", "side")
        self.git(self.repo, "branch", "-q", "-D", "side")

    def test_after_a_pass_and_a_merge_one_review_starts_and_its_failure_is_back_at_the_cap(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        for text in ("a\n", "b\n"):
            self.commit({"a.py": text})
            self.settle(self.start(), "fail")
        self.refused("review_cap", self.start)
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        self.commit({"a.py": "c\n"})
        self.settle(self.start(), "pass")
        self.merge("merged\n")
        self.assertTrue(self.status()["open_required_findings"])       # the merge changed the corrected file again
        self.assertEqual(self.status()["review_rounds"], {"failed": 2, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        self.settle(self.start(), "fail")
        self.assertEqual(self.status()["review_rounds"], {"failed": 3, "cap": 2, "rescope_left": 1, "auto_round_left": 0})
        fix = self.refused("review_cap", self.start).fix
        self.assertIn("pod record --scope", fix)
        self.assertNotIn("--auto-round", fix)

    def test_a_pass_keeps_the_way_open(self):
        failed, passed = self.two_running("open")
        self.settle(failed, "fail")
        self.refused("review_cap", self.start)
        self.settle(passed, "pass")
        for number in range(3):
            self.commit({"a.py": f"more {number}\n"})
            self.settle(self.start(), "pass")
        self.assertEqual(self.status()["review_rounds"]["failed"], 2)

    def test_meanwhile_no_decision_is_pending_and_nothing_is_used_up(self):
        self.write_routes(ROUTES + "review_auto_round: true\n")
        failed, passed = self.two_running("unused")
        self.settle(failed, "fail")
        self.settle(passed, "pass")
        self.commit({"a.py": "merged\n"})
        self.refused("nothing_to_cut_unavailable", commands.record, self.repo, None, nothing_to_cut="Every part is needed.")
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        started = self.start()
        self.settle(started, "fail")
        self.assertEqual(self.status()["review_rounds"]["rescope_left"], 1)
        self.commit({"a.py": "after\n"})
        extra = self.start()                                            # the granted round is still there to use
        bound = [row["id"] for row in self.entries("unused") if row.get("kind") == "assignment" and row.get("auto_round")]
        self.assertEqual(bound, [extra["assignment"]])

        self.write_routes(ROUTES)
        self.settle(extra, "fail")
        failed, passed = self.two_running("pending")
        self.settle(failed, "fail")
        commands.record(self.repo, None, nothing_to_cut="Every part is needed.")
        self.assertEqual([row["kind"] for row in self.status()["pending_decisions"]], ["review_cap"])
        self.settle(passed, "pass")
        self.assertEqual(self.status()["pending_decisions"], [])

    def test_it_stays_refused_when_the_pass_left_a_required_finding_open(self):
        failed, passed = self.two_running("own-finding")
        self.settle(failed, "fail")
        self.settle(passed, "pass", [{"path": "a.py", "required": True, "basis": "a", "text": "still"}])
        self.refused("review_cap", self.start)
        failed, passed = self.two_running("other-file", paths_=["ok.py"])
        self.settle(failed, "fail")
        self.settle(passed, "pass")                                     # it never looked at a.py
        self.refused("review_cap", self.start)

    def test_it_stays_refused_when_a_failed_review_came_after_the_pass(self):
        failed, passed = self.two_running("recorded-after")
        self.settle(passed, "pass")
        self.settle(failed, "fail")
        self.refused("review_cap", self.start)
        passed, failed = self.two_running("dispatched-after")
        self.settle(failed, "fail")
        self.settle(passed, "pass")                                     # of the commit before the one that failed
        self.refused("review_cap", self.start)

    def test_it_stays_refused_when_the_passing_review_does_not_count(self):
        failed, passed = self.two_running("wrote")
        self.settle(failed, "fail")
        self.settle(passed, "pass", commit=self.commit({"b.py": "the reviewer's\n"}))
        self.refused("review_cap", self.start)
        failed, passed = self.two_running("incomplete")
        self.settle(failed, "fail")
        self.settle(passed, "pass", outcome="failed")
        self.refused("review_cap", self.start)

    def test_a_reviewed_commit_that_is_gone_stays_refused_and_status_still_answers(self):
        import json
        from pod import log
        failed, passed = self.two_running("gone")
        self.settle(failed, "fail")
        self.settle(passed, "pass")
        entries = self.entries("gone")
        next(row for row in entries if row.get("fact") == "review")["commit"] = "0" * 40
        log.path("acme--widgets", "gone").write_text("".join(json.dumps(row) + "\n" for row in entries))
        self.assertEqual(self.status()["review_rounds"]["failed"], 2)
        self.refused("review_cap", self.start)

    def pass_on_a_second_branch(self, name, findings=()):
        """Two failed rounds on a.py and ok.py, then a pass of ok.py alone on a branch where a.py has other content.

        On the first branch the second failed review marks the finding on a.py fixed. Returns that branch's commit."""
        commands.drop(self.repo, None, why="next case")
        commands.open_(self.repo, text=name, objective=name, criteria=["it works"])
        self.git(self.repo, "checkout", "-q", "-B", f"{name}-one")
        self.commit({"a.py": f"{name} bad\n", "ok.py": f"{name} bad\n"})
        self.settle(self.start(), "fail", [{"path": "a.py", "required": True, "basis": "a", "text": "no"}])
        self.commit({"a.py": f"{name} good\n"})
        self.settle(self.start(), "fail", [{"path": "ok.py", "required": True, "basis": "a", "text": "no"}],
                    marks=[{"finding": "a1.1", "fixed": True, "files": ["a.py"]}])
        first = self.commit({"ok.py": f"{name} good\n"})
        self.git(self.repo, "checkout", "-q", "-b", f"{name}-two")
        self.commit({"a.py": f"{name} rewritten elsewhere\n"})
        self.write_routes(ROUTES + "review_auto_round: true\n")
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        self.settle(self.start(paths_=["ok.py"]), "pass", list(findings))
        return first

    def test_a_pass_on_a_second_branch_opens_the_review_of_the_first(self):
        first = self.pass_on_a_second_branch("named")
        self.assertEqual([row.split()[0] for row in self.status()["open_required_findings"]], ["a1.1"])
        self.refused("review_cap", self.start)                          # here the finding is open on both commits
        self.settle(self.start(commit=first, paths_=["a.py"]), "pass")    # the second branch is checked out
        self.pass_on_a_second_branch("head")
        commands.record(self.repo, None, nothing_to_cut="Every part is needed.")
        self.assertEqual([row["kind"] for row in self.status()["pending_decisions"]], ["review_cap"])
        self.git(self.repo, "checkout", "-q", "head-one")
        self.assertEqual(self.status()["pending_decisions"], [])        # status judges what is checked out
        self.assertNotIn("open_required_findings", self.status())
        self.settle(self.start(paths_=["a.py"]), "fail")
        self.assertEqual(self.status()["review_rounds"]["failed"], 3)
        self.refused("review_cap", self.start)                          # a failure after the pass

    def test_it_stays_refused_when_a_required_finding_is_open_on_both_branches(self):
        first = self.pass_on_a_second_branch("both", [{"path": "ok.py", "required": True, "basis": "a", "text": "still"}])
        self.refused("review_cap", self.start, commit=first, paths_=["a.py"])
        self.git(self.repo, "checkout", "-q", "both-one")
        self.refused("review_cap", self.start)

    def test_a_carried_pass_opens_nothing(self):
        for text in ("a\n", "b\n"):
            self.commit({"a.py": text})
            self.settle(self.start(), "fail", [])                       # no finding is open to hold it back
        commands.record(self.repo, None, carried="an earlier record", commit="HEAD", paths=["a.py"], verdict="pass")
        self.refused("review_cap", self.start)

    def test_a_refusal_that_names_the_question_to_the_person_names_the_wait_to_record(self):
        def asks(*also):
            fix = self.refused("review_cap", self.start).fix
            for text in ("send it to j3w1", "pod record --wait owner:", *also):
                self.assertIn(text, fix)

        def fail(*texts):
            for text in texts:
                self.commit({"a.py": text})
                self.settle(self.start(), "fail")
        fail("a\n", "b\n")
        asks("--scope")
        commands.record(self.repo, None, scope="Cut it.")
        fail("c\n", "d\n")
        asks("only j3w1")
        self.write_routes(ROUTES + "authorization_verifier:\n- /bin/true\n")
        asks("--delegated")
        self.write_routes(ROUTES + "review_auto_round: true\n")
        asks("--auto-round")
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        fail("e\n")
        asks("automatic extra round were used")
