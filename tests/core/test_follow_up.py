"""`pod dispatch --follow-up`: the next step of the same job goes to the same worker and is its own assignment."""

from tests.core.support import CoreCase, ROUTES


class FollowUpTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.opened()

    def started(self, role="investigate"):
        from pod import commands
        return commands.dispatch(self.repo, None, role=role, title="look", spec="Look at it.",
                                 **({"reason": "test review", "route": "codex/sol/high"} if role == "review" else {}))

    def entries_row(self, ident):
        from pod import commands
        return commands.fold(self.entries("widget")).assignments[ident]

    def follow(self, parent: str, **options):
        from pod import commands
        return commands.dispatch(self.repo, None, follow_up=parent, spec=options.pop("spec", "Now the next step."), **options)

    def assert_held(self, code, hold, *, parent="a1"):
        self.set_orca(fail="task-list")
        before = self.orca()
        entries = self.entries("widget")
        refusal = self.refused(code, self.follow, parent)
        self.assertIn(hold, str(refusal))
        self.assertIn("wait for the hold to clear or its TTL to expire", refusal.fix)
        self.assertEqual(self.entries("widget"), entries)
        self.assertEqual(self.orca(), before)

    def test_a_follow_up_refuses_a_drained_agent_even_with_a_different_pin(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        for pinned in ("null", "codex/sol/high"):
            with self.subTest(pinned=pinned):
                self.write_routes(ROUTES.replace("pinned: null", f"pinned: {pinned}")
                                  + "soft_drained_agents:\n  claude: maintenance\n")
                self.assert_held("follow_up_held", "agent claude is soft-drained in soft_drained_agents (maintenance)")

    def test_a_follow_up_checks_the_effective_routes_quota_pool(self):
        self.set_orca(effective={"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"})
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.write_routes(ROUTES + "soft_drained_agents:\n  agy-gemini: quota_low\n")
        self.assert_held("follow_up_held", "pool agy-gemini is soft-drained in soft_drained_agents (quota_low)")

    def check_follow_up_without_observed_effort(self, agent, model, effective, holds):
        self.set_orca(effective={"agent": agent, "model": model, "effort": None})
        first = self.started()
        self.assertEqual(self.entries_row("a1")["effective"], effective)
        self.finish(first["task"], {"outcome": "succeeded"})
        for kind, key in holds:
            with self.subTest(held=key):
                self.write_routes(ROUTES + f"soft_drained_agents:\n  {key}: quota_low\n")
                self.assert_held("follow_up_held", f"{kind} {key} is soft-drained in soft_drained_agents (quota_low)")
        self.set_orca(fail=None)
        self.write_routes(ROUTES)
        then = self.follow("a1")
        self.assertEqual(then["route"], first["route"])
        self.assertEqual(self.entries_row("a2")["route"], "claude/opus/high")
        self.assertEqual(self.orca()["sends"][0]["subject"], "[widget:a2] investigate · opus/high · look")

    def test_a_follow_up_checks_a_codex_launch_without_observed_effort(self):
        self.check_follow_up_without_observed_effort(
            "codex", "gpt-6.2-sol", "codex/gpt-6.2-sol/None", [("agent", "codex")])

    def test_a_follow_up_checks_an_antigravity_launch_without_observed_effort(self):
        self.check_follow_up_without_observed_effort(
            "antigravity", "gemini-4-neon", "antigravity/gemini-4-neon",
            [("agent", "antigravity"), ("pool", "agy-gemini")])

    def test_a_follow_up_checks_the_antigravity_claude_pool_without_observed_effort(self):
        self.check_follow_up_without_observed_effort(
            "antigravity", "claude-opus-5-5", "antigravity/claude-opus-5-5", [("pool", "agy-claude")])

    def check_chained_follow_up_without_observed_effort(self, agent, model, holds):
        self.set_orca(effective={"agent": agent, "model": model, "effort": None})
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        second = self.follow("a1")
        self.assertEqual(second["delivery"], "follow_up")
        self.assertEqual(second["route"], "claude/opus/high")
        self.assertNotIn("effective", self.entries_row("a2"))
        self.assertNotIn("effective_seen", self.entries_row("a2"))
        self.finish(second["task"], {"outcome": "succeeded"})
        for kind, key in holds:
            with self.subTest(held=key):
                self.write_routes(ROUTES + f"soft_drained_agents:\n  {key}: quota_low\n")
                self.assert_held("follow_up_held", f"{kind} {key} is soft-drained in soft_drained_agents (quota_low)",
                                 parent="a2")
        self.set_orca(fail=None)
        self.write_routes(ROUTES + "soft_drained_agents:\n  claude: maintenance\n")
        third = self.follow("a2")
        self.assertEqual((third["assignment"], third["follows"], third["route"]), ("a3", "a2", "claude/opus/high"))
        self.assertEqual(self.orca()["sends"][1]["subject"], "[widget:a3] investigate · opus/high · look")
        self.assertNotIn("effective", self.entries_row("a3"))
        self.assertNotIn("effective_seen", self.entries_row("a3"))

    def test_a_chained_follow_up_checks_the_inherited_codex_agent(self):
        self.check_chained_follow_up_without_observed_effort("codex", "gpt-6.2-sol", [("agent", "codex")])

    def test_a_chained_follow_up_checks_the_inherited_antigravity_gemini_pool(self):
        self.check_chained_follow_up_without_observed_effort(
            "antigravity", "gemini-4-neon", [("agent", "antigravity"), ("pool", "agy-gemini")])

    def test_a_chained_follow_up_checks_the_inherited_antigravity_claude_pool(self):
        self.check_chained_follow_up_without_observed_effort(
            "antigravity", "claude-opus-5-5", [("agent", "antigravity"), ("pool", "agy-claude")])

    def test_a_chained_follow_up_prefers_the_newest_observed_route(self):
        self.set_orca(effective={"agent": "codex", "model": "gpt-6.2-sol", "effort": None})
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(delivery="started_fresh", follow_launch={"agent": "claude", "model": "opus", "effort": "high"})
        second = self.follow("a1")
        self.assertNotIn("effective", self.entries_row("a2"))
        self.assertTrue(self.entries_row("a2")["effective_seen"])
        self.finish(second["task"], {"outcome": "succeeded"})
        self.write_routes(ROUTES + "soft_drained_agents:\n  claude: maintenance\n")
        self.assert_held("follow_up_held", "agent claude is soft-drained in soft_drained_agents (maintenance)",
                         parent="a2")

    def check_unavailable_preferences(self, contents, problem):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        target = self.write_routes(contents or "")
        if contents is None:
            target.unlink()
        self.set_orca(fail="task-list")
        before = self.orca()
        entries = self.entries("widget")
        fresh = self.refused("routes_unavailable", self.started)
        refusal = self.refused("routes_unavailable", self.follow, "a1")
        self.assertIn(problem, str(refusal))
        self.assertEqual(refusal.as_dict(), fresh.as_dict())
        self.assertEqual(self.entries("widget"), entries)
        self.assertEqual(self.orca(), before)

    def test_a_follow_up_refuses_invalid_preferences_like_fresh_dispatch(self):
        self.check_unavailable_preferences("schema: invalid\n", "expected pod/v2")

    def test_a_follow_up_refuses_absent_preferences_like_fresh_dispatch(self):
        self.check_unavailable_preferences(None, "no preference file")

    def test_a_follow_up_refuses_a_paused_agent_including_on_its_pinned_route(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        for pinned, code in (("null", "follow_up_held"), ("claude/opus/high", "pinned_agent_excluded")):
            with self.subTest(pinned=pinned):
                self.write_routes(ROUTES.replace("pinned: null", f"pinned: {pinned}")
                                  + "paused_agents:\n  claude: maintenance\n")
                self.assert_held(code, "agent claude is paused in paused_agents (maintenance)")

    def test_a_follow_up_is_admitted_once_the_hold_expires(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        hold = ROUTES + "soft_drained_agents:\n  claude: maintenance ttl=1800 until="
        self.write_routes(hold + "2099-01-01T00:00:00Z\n")
        self.assert_held("follow_up_held", "maintenance")
        self.set_orca(fail=None)
        self.write_routes(hold + "2000-01-01T00:00:00Z\n")
        self.assertEqual(self.follow("a1")["follows"], "a1")
        self.assertEqual(self.orca()["sends"][0]["to"], first["dispatch"])

    def test_an_investigate_follow_up_ignores_role_holds_for_implement_and_review(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.write_routes(ROUTES + "role_holds:\n  implement: owner=quota\n  review: owner=quota\n")
        self.assertEqual(self.follow("a1")["follows"], "a1")
        self.assertEqual(self.orca()["sends"][0]["to"], first["dispatch"])

    def test_a_follow_up_can_keep_a_route_disabled_since_the_start(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.write_routes(ROUTES.replace("claude/opus/high: enabled", "claude/opus/high: disabled")
                          .replace("preferred: claude/opus/high", "preferred: codex/sol/high"))
        self.assertEqual(self.follow("a1")["route"], "claude/opus/high")
        self.assertEqual(self.orca()["sends"][0]["to"], first["dispatch"])

    def test_a_follow_up_goes_to_the_same_dispatch_and_is_accepted_as_its_own_assignment(self):
        from pod import commands
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded", "summary": "first look"})
        commands.accept(self.repo, None, first["assignment"])
        then = self.follow(first["assignment"], title="look again")
        self.assertEqual((then["assignment"], then["follows"], then["delivery"]), ("a2", "a1", "follow_up"))
        orca = self.orca()
        self.assertEqual(orca["sends"][0]["to"], first["dispatch"])
        self.assertIn("# Assignment widget a2 (investigate)", orca["sends"][0]["body"])
        self.assertIn("[widget:a2]", orca["sends"][0]["subject"])
        self.assertNotEqual(then["dispatch"], first["dispatch"])
        self.assertEqual(orca["workers"][then["dispatch"]]["agentTerminalHandle"],
                         orca["workers"][first["dispatch"]]["agentTerminalHandle"])
        row = [entry for entry in self.entries("widget") if entry.get("id") == "a2" and entry.get("role")][0]
        self.assertEqual((row["role"], row["route"], row["follows"]), ("investigate", "claude/opus/high", "a1"))
        self.finish(then["task"], {"outcome": "succeeded", "summary": "second look"})
        done = commands.accept(self.repo, None, "a2")
        self.assertEqual((done["decision"], done["summary"]), ("read", "second look"))
        results = {entry["assignment"]: entry["summary"] for entry in self.entries("widget") if entry.get("fact") == "result"}
        self.assertEqual(results, {"a1": "first look", "a2": "second look"})
        self.assertIn("a2 investigate (follows a1) accepted (read, succeeded): look again",
                      commands.status(self.repo, None, remote=False)["assignments"])
        typed = commands.status(self.repo, None, remote=False, typed=True)["assignment_records"]
        self.assertEqual([row.get("follows") for row in typed], [None, "a1"])

    def test_a_follow_up_may_follow_a_follow_up_and_need_not_wait_for_accept(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded", "summary": "one"})
        second = self.follow(first["assignment"])
        self.finish(second["task"], {"outcome": "succeeded", "summary": "two"})
        third = self.follow("a2")
        self.assertEqual(self.orca()["sends"][1]["to"], second["dispatch"])
        self.assertEqual(third["follows"], "a2")

    def test_only_the_newest_step_is_followed_and_orca_ancestry_is_reported(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        second = self.follow("a1")
        self.finish(second["task"], {"outcome": "succeeded"})
        self.refused("follow_up_superseded", self.follow, "a1")
        self.assertEqual(len(self.orca()["sends"]), 1)
        self.follow("a2")
        self.assertIn("--follow-up a3", self.refused("follow_up_superseded", self.follow, "a1").fix)
        self.finish(self.orca()["workers"][self.entries_row("a3")["dispatch"]]["taskId"], {"outcome": "succeeded"})
        second = {"dispatch": self.entries_row("a3")["dispatch"], "task": self.entries_row("a3")["task"]}
        state = self.orca()                     # a native follow-up of a3 sent outside Pod, already finished
        state["workers"]["ctx_native"] = {**state["workers"][second["dispatch"]], "dispatchId": "ctx_native",
                                          "taskId": "task_native", "followUpOf": second["dispatch"],
                                          "workerState": "succeeded", "dispatchStatus": "completed"}
        state["tasks"]["task_native"] = {"id": "task_native", "run_id": state["tasks"][second["task"]]["run_id"],
                                         "task_title": "native", "status": "completed", "result": None}
        self.orca_file.write_text(__import__("json").dumps(state))
        later = self.follow("a3")
        self.assertIn("Orca followed up Dispatch ctx_native", later["note"])

    def test_the_observed_launch_route_is_recorded(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(follow_launch={"agent": "codex", "model": "sol", "effort": "high"})
        then = self.follow("a1")
        self.assertEqual(then["route_mismatch"], "asked for claude/opus/high, Orca started codex/sol/high")
        effective = [entry.get("effective") for entry in self.entries("widget") if entry.get("id") == "a2"]
        self.assertIn("codex/sol/high", effective)

    def test_a_review_never_follows_up_and_nothing_is_sent_or_recorded(self):
        self.commit({"a.py": "a\n"})
        review = self.started("review")
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "pass", "findings": []})
        before = self.entries("widget")
        self.refused("follow_up_review", self.follow, review["assignment"])
        self.assertEqual(self.entries("widget"), before)
        self.assertNotIn("sends", self.orca())

    def test_an_implement_step_is_dispatched_fresh_and_nothing_is_sent(self):
        from pod import commands
        first = commands.dispatch(self.repo, None, role="implement", title="write", spec="Do it.", paths_=["src"])
        one = self.commit({"src/a.py": "a\n"})
        self.finish(first["task"], {"outcome": "succeeded", "commit": one})
        commands.accept(self.repo, None, "a1", integrated=one)
        before = self.entries("widget")
        self.assertIn("fresh", self.refused("follow_up_role", self.follow, "a1").fix)
        self.assertEqual(self.entries("widget"), before)
        self.assertNotIn("sends", self.orca())

    def test_a_worker_still_working_gets_no_mail_from_pod(self):
        first = self.started()
        self.refused("follow_up_busy", self.follow, first["assignment"])
        self.assertNotIn("sends", self.orca())
        self.assertNotIn("a2", {entry.get("id") for entry in self.entries("widget")})

    def test_a_follow_up_cannot_change_the_role_profile_route_or_worktree(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        for flag in ({"role": "implement"}, {"profile": "x"}, {"route": "codex/sol/high"}, {"worktree": "new-child"},
                     {"paths_": ["src"]}):
            self.refused("follow_up_flags", self.follow, first["assignment"], **flag)
        self.refused("assignment_unknown", self.follow, "a9")
        self.assertNotIn("sends", self.orca())

    def test_an_orca_refusal_or_a_receipt_without_a_task_leaves_no_live_assignment(self):
        from pod import commands
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(send_refuses="dispatch_inactive")
        refusal = self.refused("dispatch_inactive", self.follow, first["assignment"])
        self.assertIn("fresh", refusal.fix)
        self.set_orca(send_refuses=None)
        state = self.orca()                               # Orca raced: the worker took the mail into a live turn
        state["tasks"][first["task"]]["status"] = "completed"
        self.orca_file.write_text(__import__("json").dumps(state))
        self.set_orca(send_as_mail=True)
        self.assertIn("fresh", self.refused("follow_up_not_started", self.follow, first["assignment"]).fix)
        self.assertEqual(len(self.orca()["sends"]), 1)
        listed = commands.listing()["objectives"][0]["unaccepted"]
        self.assertEqual([row["assignment"] for row in listed], ["a1"])
        self.refused("assignment_unknown", commands.accept, self.repo, None, "a2")
        self.refused("assignment_unknown", commands.accept, self.repo, None, "a3")

    def test_a_lost_reply_is_settled_from_orca_and_never_sent_twice(self):
        from pod import commands
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.follow, first["assignment"])
        self.write_routes(ROUTES + "paused_agents:\n  claude: maintenance\n")
        settled = commands.dispatch(self.repo, None, retry="a2")
        self.assertEqual(len(self.orca()["sends"]), 1)
        self.assertEqual(settled["task"], [key for key, row in self.orca()["tasks"].items()
                                           if row["task_title"].startswith("[widget:a2]")][0])
        self.finish(settled["task"], {"outcome": "succeeded", "summary": "after the lost reply"})
        self.assertEqual(commands.accept(self.repo, None, "a2")["summary"], "after the lost reply")

    def test_a_retry_never_binds_a_task_by_its_title_and_keeps_the_follow_up_unknown(self):
        from pod import commands
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(fail="send")                  # the send never reached Orca
        self.refused("orca_unknown", self.follow, "a1")
        commands.dispatch(self.repo, None, role="investigate", title="[widget:a2] quoted", spec="Other.")
        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a2")
        row = [entry for entry in self.entries("widget") if entry.get("id") == "a2"]
        self.assertFalse(any(entry.get("task") for entry in row))

    def test_a_retry_settles_mail_and_fresh_starts_as_the_first_reply_does(self):
        from pod import commands
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(send_as_mail=True, lose_reply=True)
        self.refused("orca_unknown", self.follow, "a1")
        self.refused("follow_up_not_started", commands.dispatch, self.repo, None, retry="a2")
        self.assertTrue(commands.fold(self.entries("widget")).assignments["a2"]["void"])
        self.set_orca(send_as_mail=False, lose_reply=True, delivery="started_fresh")
        self.refused("orca_unknown", self.follow, "a1")
        settled = commands.dispatch(self.repo, None, retry="a3")
        self.assertEqual(settled["delivery"], "started_fresh")
        self.assertIn("conversation is gone", settled["note"])

    def test_a_retry_keeps_an_unknown_receipt_unknown_and_a_void_follow_up_void(self):
        from pod import commands
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(send_as_mail=True)
        self.refused("follow_up_not_started", self.follow, "a1")
        rows = len(self.entries("widget"))
        self.assertTrue(commands.dispatch(self.repo, None, retry="a2")["void"])
        self.assertEqual(len(self.entries("widget")), rows)
        self.set_orca(send_as_mail=False, lose_reply=True)
        self.refused("orca_unknown", self.follow, "a1")
        state = self.orca()
        request = [entry for entry in self.entries("widget") if entry.get("id") == "a3"][0]["request"]
        state["requests"][request]["receipt"]["state"] = "outcome_unknown"
        self.orca_file.write_text(__import__("json").dumps(state))
        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a3")
        self.assertFalse(commands.fold(self.entries("widget")).assignments["a3"].get("void"))

    def test_an_answer_that_proves_neither_a_task_nor_mail_keeps_the_follow_up_unknown(self):
        from pod import commands
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(send_empty=True)
        self.refused("start_unknown", self.follow, "a1")
        state = self.orca()
        request = commands.fold(self.entries("widget")).assignments["a2"]["request"]
        state["requests"][request] = {"spec": "", "receipt": {}}
        self.orca_file.write_text(__import__("json").dumps(state))
        self.refused("start_unknown", commands.dispatch, self.repo, None, retry="a2")
        self.assertFalse(commands.fold(self.entries("widget")).assignments["a2"].get("void"))

    def test_a_parent_orca_marked_failed_without_a_report_has_not_reported(self):
        first = self.started()
        state = self.orca()
        state["tasks"][first["task"]]["status"] = "failed"
        self.orca_file.write_text(__import__("json").dumps(state))
        self.refused("follow_up_busy", self.follow, "a1")
        self.assertNotIn("sends", self.orca())
        self.finish(first["task"], {"outcome": "failed"}, outcome="failed")      # a worker_done that reports failure
        self.assertEqual(self.follow("a1")["follows"], "a1")

    def test_the_cli_follows_up_and_refuses_an_explicit_worktree(self):
        from pod import cli, commands
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        args = cli.parser().parse_args(["dispatch", "--follow-up", "a1", "--worktree", "current", "--spec", "Next."])
        self.refused("follow_up_flags", cli.execute, args, self.repo)
        for empty in (["--worktree="], ["--paths="], ["--context=,,"]):
            args = cli.parser().parse_args(["dispatch", "--follow-up", "a1", *empty, "--spec", "Next."])
            self.refused("follow_up_flags", cli.execute, args, self.repo)
        self.assertNotIn("sends", self.orca())
        fresh = cli.parser().parse_args(["dispatch", "--role", "investigate", "--title", "t", "--worktree=", "--spec", "x"])
        self.refused("worktree_invalid", cli.execute, fresh, self.repo)
        args = cli.parser().parse_args(["dispatch", "--follow-up", "a1", "--spec", "Next."])
        self.assertEqual(cli.execute(args, self.repo)["follows"], "a1")
        listed = commands.listing()["objectives"][0]["unaccepted"]
        self.assertEqual([sorted(row) for row in listed], [["assignment", "browser_scope", "dispatch", "task"]] * 2)

    def test_a_fresh_start_is_recorded_and_says_the_context_is_gone(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(delivery="started_fresh")
        then = self.follow(first["assignment"])
        self.assertEqual(then["delivery"], "started_fresh")
        self.assertIn("conversation is gone", then["note"])

    def test_a_partial_receipt_stays_unknown_unless_orca_reports_failure(self):
        from pod import commands
        for partial, code in (({"delivery": "follow_up"}, "start_unknown"),
                              ({"delivery": "follow_up", "taskId": "task_9"}, "start_unknown"),
                              ({"message": {}}, "start_unknown"), ({"state": "ready"}, "start_unknown"),
                              ({"state": "failed"}, "follow_up_not_started")):
            with self.subTest(partial=partial):
                self.set_orca(send_reply=None)
                parent = self.started()
                self.finish(parent["task"], {"outcome": "succeeded"})
                self.set_orca(send_reply=partial)
                refusal = self.refused(code, self.follow, parent["assignment"])
                self.assertNotIn("delivered it as mail", str(refusal))
                rows = commands.fold(self.entries("widget")).assignments
                child = [row for row in rows.values() if row.get("follows") == parent["assignment"]][0]
                self.assertEqual(bool(child.get("void")), code == "follow_up_not_started")

    def test_a_reopened_follow_up_with_humanized_title_is_renamed_on_reply_and_retry(self):
        from pod import commands
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        # First reply: Orca reopens into a new terminal with its humanized form of a2's subject.
        self.set_orca(delivery="reopened", follow_new_terminal=True,
                      follow_title="Widget a2 investigate opus high look",
                      follow_effects=[{"kind": "terminal", "role": "agent", "action": "created", "id": "term_ctx_2"}])
        second = self.follow("a1", title="look again")
        handle = self.orca()["workers"][second["dispatch"]]["agentTerminalHandle"]
        self.assertNotEqual(handle, self.orca()["workers"][first["dispatch"]]["agentTerminalHandle"])
        self.assertEqual(self.orca()["titles"][handle], "Scout │ opus/high │ look again")
        self.assertNotIn("note", second)

        # --retry settlement: same guarded rename for started_fresh, using effective route when Orca reports one.
        self.finish(second["task"], {"outcome": "succeeded"})
        self.set_orca(delivery="started_fresh", follow_new_terminal=True, lose_reply=True,
                      follow_title="Widget a3 investigate opus high third",
                      follow_effects=[{"kind": "terminal", "role": "agent", "action": "created", "id": "term_ctx_3"}],
                      follow_launch={"agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"})
        self.refused("orca_unknown", self.follow, "a2", title="third step")
        third = commands.dispatch(self.repo, None, retry="a3")
        handle3 = self.orca()["workers"][third["dispatch"]]["agentTerminalHandle"]
        self.assertEqual(self.orca()["titles"][handle3], "Scout │ sol/med │ third step")
        self.assertIn("conversation is gone", third["note"])

    def test_an_untitled_follow_up_shows_its_parents_title_once(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(delivery="reopened", follow_new_terminal=True, follow_title="Widget a2 investigate opus high look",
                      follow_effects=[{"kind": "terminal", "role": "agent", "action": "created", "id": "term_ctx_2"}])
        second = commands.dispatch(self.repo, None, follow_up="a1", spec="Go on.")
        handle = self.orca()["workers"][second["dispatch"]]["agentTerminalHandle"]
        self.assertEqual(self.orca()["titles"][handle], "Scout │ opus/high │ look")

    def test_a_follow_up_reusing_terminal_or_unknown_delivery_never_renames_even_default_tab(self):
        from pod import commands, orca
        created = [{"kind": "terminal", "role": "agent", "action": "created", "id": "term_1"}]
        self.assertFalse(orca.follow_up_receipt({"delivery": "follow_up", "taskId": "t", "dispatchId": "d", "effects": created})["new_terminal"])
        self.assertFalse(orca.follow_up_receipt({"delivery": "queued_unknown", "taskId": "t", "dispatchId": "d", "effects": created})["new_terminal"])
        for delivery in ("reopened", "started_fresh"):
            self.assertTrue(orca.follow_up_receipt({"delivery": delivery, "taskId": "t", "dispatchId": "d", "effects": created})["new_terminal"])
            self.assertTrue(orca.follow_up_receipt({"delivery": delivery, "taskId": "t", "dispatchId": "d",
                                                    "effects": [{"kind": "worktree", "action": "reused", "id": "wt_1"},
                                                                {"kind": "terminal", "role": "recovery_shell", "action": "created", "id": "term_r"},
                                                                *created]})["new_terminal"])
            self.assertFalse(orca.follow_up_receipt({"delivery": delivery, "taskId": "t", "dispatchId": "d"})["new_terminal"])
            self.assertFalse(orca.follow_up_receipt({"delivery": delivery, "taskId": "t", "dispatchId": "d", "effects": []})["new_terminal"])
            self.assertFalse(orca.follow_up_receipt({"delivery": delivery, "taskId": "t", "dispatchId": "d",
                                                     "effects": [{"kind": "terminal", "role": "agent", "id": "term_1"}]})["new_terminal"])
            self.assertFalse(orca.follow_up_receipt({"delivery": delivery, "taskId": "t", "dispatchId": "d",
                                                     "effects": [*created, {"kind": "terminal", "role": "agent", "action": "reused", "id": "term_2"}]})["new_terminal"])
            self.assertFalse(orca.follow_up_receipt({"delivery": delivery, "taskId": "t", "dispatchId": "d",
                                                     "effects": [*created, {"kind": "terminal", "role": "agent", "action": "created", "id": "term_2"}]})["new_terminal"])
        # Even when a1 has a blank or default tab title, delivery="follow_up" reuses that terminal and must not rename.
        first = self.started()
        first_handle = self.orca()["workers"][first["dispatch"]]["agentTerminalHandle"]
        self.finish(first["task"], {"outcome": "succeeded"})
        for blank_or_default, effects in (
            ("", None),
            (f"worker-{first['task']}", [{"kind": "terminal", "role": "agent", "action": "reused", "id": first_handle}]),
        ):
            self.set_orca(titles={**self.orca()["titles"], first_handle: blank_or_default},
                          delivery="follow_up", follow_new_terminal=False, follow_title=None,
                          follow_effects=effects)
            renames_before = len(self.orca().get("rename_calls", []))
            joined = self.follow(first["assignment"], title="same tab")
            self.assertEqual(len(self.orca().get("rename_calls", [])), renames_before)
            self.assertEqual(self.orca()["titles"][first_handle], blank_or_default)
            self.finish(joined["task"], {"outcome": "succeeded"})
            first = joined

        # Receipt recovery (--retry) for delivery="follow_up" on a blank tab also does not rename.
        renames_before = len(self.orca().get("rename_calls", []))
        self.set_orca(delivery="follow_up", follow_new_terminal=False, follow_title="", lose_reply=True,
                      follow_effects=[{"kind": "terminal", "role": "agent", "action": "reused", "id": first_handle}])
        self.refused("orca_unknown", self.follow, first["assignment"], title="retry same tab")
        retried = commands.dispatch(self.repo, None, retry=f"a{int(first['assignment'][1:]) + 1}")
        self.assertEqual(len(self.orca().get("rename_calls", [])), renames_before)
        self.assertEqual(self.orca()["titles"][first_handle], "")
        self.finish(retried["task"], {"outcome": "succeeded"})

        # Unknown delivery value never renames, even with a new terminal and blank title.
        renames_before = len(self.orca().get("rename_calls", []))
        self.set_orca(delivery="queued_unknown", follow_new_terminal=True, follow_title="", follow_effects=created)
        unknown = self.follow(retried["assignment"], title="unknown delivery")
        unknown_handle = self.orca()["workers"][unknown["dispatch"]]["agentTerminalHandle"]
        self.assertEqual(len(self.orca().get("rename_calls", [])), renames_before)
        self.assertEqual(self.orca()["titles"][unknown_handle], "")
        self.finish(unknown["task"], {"outcome": "succeeded"})

        # delivery="reopened" whose receipt effects are reused, missing action, created-then-reused, or absent never renames.
        prev = unknown
        for label, bad_effects in (
            ("reopened chat", [{"kind": "terminal", "role": "agent", "action": "reused", "id": "term_chat"}]),
            ("missing action", [{"kind": "terminal", "role": "agent", "id": "term_no_action"}]),
            ("created then reused", [{"kind": "terminal", "role": "agent", "action": "created", "id": "term_new"},
                                     {"kind": "terminal", "role": "agent", "action": "reused", "id": "term_old"}]),
            ("no effects", None),
        ):
            renames_before = len(self.orca().get("rename_calls", []))
            self.set_orca(delivery="reopened", follow_new_terminal=True, follow_title="", follow_effects=bad_effects)
            step = self.follow(prev["assignment"], title=label)
            step_handle = self.orca()["workers"][step["dispatch"]]["agentTerminalHandle"]
            self.assertEqual(len(self.orca().get("rename_calls", [])), renames_before, label)
            self.assertEqual(self.orca()["titles"][step_handle], "", label)
            self.finish(step["task"], {"outcome": "succeeded"})
            prev = step

    def test_a_follow_up_keeps_custom_and_other_assignment_titles_and_never_renames_mail_or_live(self):
        from pod import commands
        created = [{"kind": "terminal", "role": "agent", "action": "created", "id": "term_new"}]
        first = self.started()
        first_handle = self.orca()["workers"][first["dispatch"]]["agentTerminalHandle"]
        renames_after_first = len(self.orca().get("rename_calls", []))
        # Live worker (follow_up_busy): no rename.
        self.refused("follow_up_busy", self.follow, "a1")
        self.assertEqual(len(self.orca().get("rename_calls", [])), renames_after_first)
        self.assertEqual(self.orca()["titles"][first_handle], "Scout │ opus/high │ look")

        # Mail delivery (no follow-up Task): no rename.
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(send_as_mail=True)
        self.refused("follow_up_not_started", self.follow, "a1")
        self.assertEqual(len(self.orca().get("rename_calls", [])), renames_after_first)
        self.assertEqual(self.orca()["titles"][first_handle], "Scout │ opus/high │ look")

        # Follow-up joining the existing worker's terminal keeps its existing title.
        self.set_orca(send_as_mail=False, delivery="follow_up", follow_new_terminal=False, follow_title=None)
        joined = self.follow("a1", title="same tab")
        self.assertEqual(len(self.orca().get("rename_calls", [])), renames_after_first)
        self.assertEqual(self.orca()["titles"][first_handle], "Scout │ opus/high │ look")

        # Custom title on a new terminal is kept.
        self.finish(joined["task"], {"outcome": "succeeded"})
        self.set_orca(delivery="reopened", follow_new_terminal=True, follow_title="My custom tab", follow_effects=created)
        custom = self.follow(joined["assignment"], title="keep custom")
        custom_handle = self.orca()["workers"][custom["dispatch"]]["agentTerminalHandle"]
        self.assertEqual(self.orca()["titles"][custom_handle], "My custom tab")
        self.assertEqual(len(self.orca().get("rename_calls", [])), renames_after_first)

        # Humanized subject of another assignment or objective is kept.
        self.finish(custom["task"], {"outcome": "succeeded"})
        self.set_orca(delivery="reopened", follow_new_terminal=True,
                      follow_title="Widget a1 investigate opus high look", follow_effects=created)
        other_id = self.follow(custom["assignment"], title="other assignment")
        other_handle = self.orca()["workers"][other_id["dispatch"]]["agentTerminalHandle"]
        self.assertEqual(self.orca()["titles"][other_handle], "Widget a1 investigate opus high look")
        self.assertEqual(len(self.orca().get("rename_calls", [])), renames_after_first)

        self.finish(other_id["task"], {"outcome": "succeeded"})
        self.set_orca(delivery="reopened", follow_new_terminal=True,
                      follow_title="Other a6 investigate opus high look", follow_effects=created)
        other_obj = self.follow(other_id["assignment"], title="other objective")
        other_obj_handle = self.orca()["workers"][other_obj["dispatch"]]["agentTerminalHandle"]
        self.assertEqual(self.orca()["titles"][other_obj_handle], "Other a6 investigate opus high look")
        self.assertEqual(len(self.orca().get("rename_calls", [])), renames_after_first)

    def test_a_follow_up_rename_failure_is_only_a_note(self):
        first = self.started()
        self.finish(first["task"], {"outcome": "succeeded"})
        self.set_orca(delivery="started_fresh", follow_new_terminal=True, rename_fails=True,
                      follow_title="Widget a2 investigate opus high look",
                      follow_effects=[{"kind": "terminal", "role": "agent", "action": "created", "id": "term_ctx_2"}])
        second = self.follow("a1")
        self.assertIn("conversation is gone", second["note"])
        self.assertIn("rename: terminal_not_found", second["note"])

    def test_follow_up_refuses_when_active_overlay_drops_parent_route_and_dry_run_agrees(self):
        from pod import commands
        base_cfg = (
            "schema: pod/v2\nroutes:\n"
            "  antigravity/gemini-4-neon/low: enabled\n"
            "  codex/gpt-6.2-sol/low: enabled\n"
            "preferred: null\npinned: null\n"
            "profiles:\n"
            "  scout: investigate antigravity/gemini-4-neon/low codex/gpt-6.2-sol/low\n"
        )
        self.write_routes(base_cfg)
        first = commands.dispatch(self.repo, None, profile="scout", title="look", spec="Look at it.")
        self.assertEqual(first["route"], "antigravity/gemini-4-neon/low")
        self.finish(first["task"], {"outcome": "succeeded"})

        # Set a Codex-only overlay on scout: parent's Gemini route is no longer in effective list.
        codex_only = base_cfg + (
            "overlays:\n"
            "  - name: codex-scout\n"
            "    kind: profile\n"
            "    scope: host\n"
            "    until: manual\n"
            '    words: "codex only for scout"\n'
            "    set_by: alice\n"
            "    set_at: 2026-12-02T22:00:00Z\n"
            "    change:\n"
            "      scout: codex/gpt-6.2-sol/low\n"
        )
        self.write_routes(codex_only)
        before_entries = self.entries("widget")
        before_orca = self.orca()
        dry = commands.dispatch(self.repo, None, follow_up="a1", spec="Next step.", dry_run=True)
        self.assertFalse(dry["ok"])
        self.assertEqual(dry["refused"]["code"], "overlay_route_changed")
        self.assertIn("fresh dispatch", dry["refused"]["fix"])
        refusal = self.refused("overlay_route_changed", self.follow, "a1")
        self.assertIn("fresh dispatch", refusal.fix)
        self.assertEqual(self.entries("widget"), before_entries)
        self.assertEqual(self.orca(), before_orca)

        # When the overlay still includes the parent's route as a fallback, follow-up behaves as today.
        with_fallback = codex_only.replace(
            "      scout: codex/gpt-6.2-sol/low\n",
            "      scout: codex/gpt-6.2-sol/low antigravity/gemini-4-neon/low\n",
        )
        self.write_routes(with_fallback)
        dry_ok = commands.dispatch(self.repo, None, follow_up="a1", spec="Next step.", dry_run=True)
        self.assertTrue(dry_ok["ok"], dry_ok)
        self.assertEqual(dry_ok["route"], "antigravity/gemini-4-neon/low")
        # Lose reply on follow-up, then switch to codex-only overlay: --retry stays receipt-only and settles cleanly.
        self.set_orca(lose_reply=True)
        self.refused("orca_unknown", self.follow, "a1")
        self.write_routes(codex_only)
        settled = commands.dispatch(self.repo, None, retry="a2")
        self.assertEqual((settled["assignment"], settled["follows"]), ("a2", "a1"))


if __name__ == "__main__":
    import unittest
    unittest.main()
