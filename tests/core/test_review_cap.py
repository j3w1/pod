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
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 1})
        self.change("a\n")
        self.failed_review()
        self.failed_review()                                  # a second reviewer failing the same commit is the same round
        self.assertEqual(self.rounds()["failed"], 1)
        self.change("b\n")
        self.review("pass")
        self.assertEqual(self.rounds()["failed"], 1)
        self.change("c\n")
        self.failed_review()
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 1})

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
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 1})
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
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 0})
        for text in ("c\n", "d\n"):
            self.change(text)
            self.failed_review()
        commands.record(self.repo, None, scope="Cut again.")                     # the one re-scope is used
        commands.record(self.repo, None, decision="Keep going.")                 # no words: not j3w1's decision
        refusal = self.refused("review_cap", self.review)
        self.assertNotIn("--scope", refusal.fix)
        self.assertIn("only j3w1", refusal.fix)
        commands.record(self.repo, None, decision="Ship the smaller cut.", words=WORDS)
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 0})
        self.assertEqual(self.review()["verdict"], "pass")

    def test_a_scope_before_the_cap_neither_resets_nor_uses_the_re_scope(self):
        self.change("a\n")
        self.failed_review()
        commands.record(self.repo, None, scope="Narrower.")
        self.assertEqual(self.rounds(), {"failed": 1, "cap": 2, "rescope_left": 1})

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
                                 {"failed": 0, "cap": 2, "rescope_left": 0})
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
                         {"failed": 2, "cap": 2, "rescope_left": 0})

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
                             {"failed": 0, "cap": 2, "rescope_left": 0})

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
        self.assertEqual(self.rounds(), {"failed": 0, "cap": 2, "rescope_left": 0})

    def test_a_scope_keeps_the_meaning_it_had_when_recorded(self):
        self.write_routes(ROUTES + "review_cap: 3\n")
        for text in ("a\n", "b\n"):
            self.change(text)
            self.failed_review()
        commands.record(self.repo, None, scope="Narrower.")                     # 2 of 3: no reset
        self.write_routes(ROUTES)                                                # the cap goes back to 2
        self.assertEqual(self.rounds(), {"failed": 2, "cap": 2, "rescope_left": 1})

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
        self.assertEqual(self.rounds("item-b"), {"failed": 1, "cap": 2, "rescope_left": 1})
        commands.resume(self.repo, "item-a")
        commands.record(self.repo, "item-a", scope="Cut it.")                 # item-a's own re-scope
        self.assertEqual(self.rounds("item-a"), {"failed": 0, "cap": 2, "rescope_left": 0})
        self.assertEqual(self.rounds("item-b"), {"failed": 1, "cap": 2, "rescope_left": 1})
        commands.drop(self.repo, "item-a", why="done")                          # ended after item-b opened: not its past
        self.assertEqual(self.rounds("item-b"), {"failed": 1, "cap": 2, "rescope_left": 1})

    def test_a_decision_in_one_line_of_work_leaves_another_alone_with_or_without_cleared(self):
        from pod import log
        commands.open_(self.repo, source="8", objective="item-a")
        commands.open_(self.repo, source="8", objective="item-b")
        for text in ("a\n", "b\n"):
            self.reviewed("item-a", "fail", text)
        self.reviewed("item-b", "fail", "c\n")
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
        self.assertTrue(self.orca()["rename_calls"][-1]["title"].startswith("⚑ Reviewer"))
        commands.dispatch(self.repo, None, role="implement", title="write", spec="Do it.")
        self.assertFalse(self.orca()["rename_calls"][-1]["title"].startswith("⚑"))
