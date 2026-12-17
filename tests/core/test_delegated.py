"""Host-verified answers to a pending review-cap decision."""

import json
import os
from unittest.mock import patch

from pod import cli, commands, gate, log
from tests.core.support import CoreCase, ROUTES, SLUG


WINDOW = {"id": "night-1", "started_at": "2026-12-14T20:00:00+08:00", "start_words": "Away until morning."}
REQUEST = {"schema": "pod-authorization/v1", "action": "delegated", "repository": SLUG,
           "objective": "widget", "kind": "one-more-round"}


class DelegatedTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.seen = self.tmp / "request.json"
        self.answer = self.tmp / "answer.json"
        verifier = self.script("verifier", f"#!/bin/sh\ncat > {self.seen}\ncat {self.answer}\n")
        self.routes = ROUTES + f"review_cap: 1\nauthorization_verifier:\n- {verifier}\n"
        self.write_routes(self.routes)

    def verify(self, kind="one-more-round", **changes):
        self.answer.write_text(json.dumps({**REQUEST, "kind": kind, "verified": True, "window": WINDOW, **changes}))

    def fail_review(self, text):
        self.commit({"a.py": text})
        self.review("fail", [{"path": "a.py", "required": True, "text": "Correct this."}])

    def capped(self, **options):
        self.opened(**options)
        self.fail_review("first")
        commands.record(self.repo, None, scope="Cut the optional work.")
        self.fail_review("second")

    def run_cli(self, *args):
        return cli.execute(cli.parser().parse_args(args), self.repo)

    def status(self):
        return self.run_cli("status", "--local", "--json")

    def test_verified_reset_and_later_words_in_both_status_formats(self):
        self.capped()
        self.assertIn("--delegated", self.refused("review_cap", self.review).fix)
        self.verify(words="Never copy verdict extras.", window={**WINDOW, "words": "Unexpected."})
        self.run_cli("record", "--delegated", "one-more-round")
        self.assertEqual(json.loads(self.seen.read_text()), REQUEST)
        entries = self.entries("widget")
        failure = next(row for row in reversed(entries) if row.get("fact") == "review")
        fact = entries[-1]
        self.assertEqual(fact["fact"], "delegated")
        self.assertNotIn("words", fact)
        self.assertEqual(fact["window"], WINDOW)
        self.assertEqual(fact["cleared"], [f"acme--widgets/widget#{failure['n']}"])
        self.assertEqual(self.status()["review_rounds"]["failed"], 0)
        self.assertEqual(self.status()["pending_decisions"], [])
        self.review()
        delegated = {"by": "delegated", "kind": "one-more-round", "window": WINDOW, "superseded": False}
        for words in (None, "   "):
            commands.record(self.repo, None, decision="Consider stopping.", words=words)
            self.assertEqual(self.status()["decisions"], [delegated])
        self.run_cli("record", "--decision", "Stop.", "--words", "Please stop.")
        self.assertEqual(self.status()["decisions"], [
            {**delegated, "superseded": True}, {"by": "person", "text": "Stop.", "words": "Please stop."}])
        plain = cli.render(self.run_cli("status", "--local"))
        self.assertIn("Delegated: one-more-round (window night-1) [superseded]", plain)
        self.assertIn("Person: Stop. (words: Please stop.)", plain)
        self.assertNotIn(WINDOW["start_words"], plain)
        self.assertEqual(self.entries("widget")[fact["n"]], fact)

    def test_verification_is_required_and_fails_closed_without_an_append(self):
        self.capped()
        before = self.entries("widget")

        def refused():
            self.refused("delegation_unverified", commands.record, self.repo, None, delegated="one-more-round")
            self.assertEqual(self.entries("widget"), before)

        self.write_routes(ROUTES + "review_cap: 1\nmerge_authorization: coordinator\n")
        refused()
        self.write_routes(self.routes)
        self.answer.write_text("not JSON")
        refused()
        self.verify()
        valid = self.answer.read_text()
        for prefix in ('"verified": false,', '"invalid": NaN,'):
            self.answer.write_text("{" + prefix + valid[1:])
            refused()
        for bad in ({"verified": False}, {"verified": 1}, {"objective": "other"}, {"repository": "other/widgets"},
                    {"kind": "park"}, {"action": "merge"}, {"schema": "v2"}, {"window": None}, {"window": {}},
                    {"window": {**WINDOW, "started_at": "yesterday"}}, {"window": {**WINDOW, "id": 1}}):
            with self.subTest(bad=bad):
                self.verify(**bad)
                refused()
        for field in WINDOW:
            self.verify(window={**WINDOW, field: " "})
            refused()
        self.verify()
        self.script("verifier", f"#!/bin/sh\ncat {self.answer}\nexit 1\n")
        refused()
        (self.bin / "verifier").unlink()
        refused()

    def test_exclusive_kinds_owner_and_no_authority_for_other_actions(self):
        self.capped(delivery=False, seat=True)
        before = self.entries("widget")
        self.verify("park")
        for kind in ("merge", "authorize", "standing", "scope", "scope-growth", "waive", "seat", "close", ""):
            self.refused("delegated_kind", commands.record, self.repo, None, delegated=kind)
        for extra in ({"authorize": True}, {"standing": True}, {"scope": "more"}, {"waive": "a2.1"},
                      {"met": ["c1"]}, {"words": "mine"}, {"words": ""}, {"decision": "go"},
                      {"recommend": "park"}, {"wait": ["parked:here"]}, {"drop_criterion": ["c1"]}):
            self.refused("decision_exclusive", commands.record, self.repo, None, delegated="park", **extra)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_other"):
            self.refused("not_current_owner", commands.record, self.repo, None, delegated="park")
        self.assertFalse(self.seen.exists())
        self.assertEqual(self.entries("widget"), before)
        commands.record(self.repo, None, delegated="park")
        self.assertEqual(self.status()["decisions"][0]["kind"], "park")
        self.assertEqual(self.status()["pending_decisions"], [])
        self.refused("review_cap", self.review)
        self.refused("person_decides", commands.record, self.repo, None, authorize=True, standing=True)
        self.refused("person_decides", commands.record, self.repo, None, waive="a2.1", why="parked")
        self.refused("seat_words_required", commands.record, self.repo, None, met=["c1"], why="parked")
        self.refused("seat_words_required", commands.drop, self.repo, None, why="parked")
        self.assertTrue(self.status()["open_required_findings"])
        self.assertFalse(gate.deliver(self.repo, None, check=True)["authorized"])

    def test_recommendation_is_explicit_and_specific_to_the_pending_question(self):
        self.capped()
        commands.record(self.repo, None, decision="No words.")
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap"}])
        self.assertIn("pending_decisions: review_cap\n", cli.render(self.run_cli("status", "--local")))
        self.refused("recommendation_invalid", commands.record, self.repo, None, recommend=" ")
        self.run_cli("record", "--recommend", "Park.")
        self.run_cli("record", "--recommend", "Split\nthe work.")
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "recommendation": "Split\nthe work."}])
        self.assertIn("pending_decisions: review_cap (recommendation: Split the work.)",
                      cli.render(self.run_cli("status", "--local")))
        self.assertEqual(self.status()["decisions"], [])
        self.refused("review_cap", self.review)
        self.verify("split")
        self.run_cli("record", "--delegated", "split")
        self.assertEqual(self.status()["pending_decisions"], [])
        self.assertEqual(self.status()["decisions"][0]["kind"], "split")
        self.refused("review_cap", self.review)
        self.refused("decision_not_pending", commands.record, self.repo, None, delegated="split")
        commands.record(self.repo, None, decision="Resume.", words="Continue.")
        self.fail_review("third")
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap"}])
        commands.record(self.repo, None, decision="Done.", words="Enough.")
        self.assertEqual(self.status()["pending_decisions"], [])

    def test_one_per_window_even_after_person_supersedes_and_another_cap_hit(self):
        self.capped()
        self.verify()
        commands.record(self.repo, None, delegated="one-more-round")
        commands.record(self.repo, None, decision="Continue.", words="Go on.")
        self.fail_review("third")
        before = self.entries("widget")
        self.verify("park")
        self.refused("delegation_used", commands.record, self.repo, None, delegated="park")
        self.assertEqual(self.entries("widget"), before)
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap"}])
        self.verify("park", window={**WINDOW, "id": "night-2"})
        commands.record(self.repo, None, delegated="park")
        self.assertFalse(self.status()["decisions"][-1]["superseded"])

    def test_window_limit_is_local_but_resets_follow_the_line_of_work(self):
        self.capped()
        self.verify()
        commands.record(self.repo, None, delegated="one-more-round")
        self.fail_review("third")
        commands.open_(self.repo, objective="next", text="Continue", continues="widget")
        self.verify(objective="next")
        commands.record(self.repo, "next", delegated="one-more-round")
        self.assertEqual(commands.status(self.repo, "widget", remote=False)["review_rounds"]["failed"], 0)
        commands.record(self.repo, "next", decision="Finish.", words="Done.")
        original = commands.status(self.repo, "widget", remote=False, typed=True)
        self.assertFalse(original["decisions"][0]["superseded"])

    def test_no_delegation_before_rescope_or_while_auto_round_is_available_or_running(self):
        self.write_routes(self.routes + "review_auto_round: true\n")
        self.opened()
        self.verify()

        def unavailable():
            self.assertEqual(self.status()["pending_decisions"], [])
            self.refused("decision_not_pending", commands.record, self.repo, None, delegated="one-more-round")
            self.assertFalse(self.seen.exists())

        unavailable()
        self.fail_review("a")
        unavailable()
        commands.record(self.repo, None, scope="Cut.")
        self.fail_review("b")
        unavailable()
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        unavailable()
        review = commands.dispatch(self.repo, None, role="review", title="review", spec="Look.", route="codex/sol/high",
                                   reason="test review")
        unavailable()
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "fail", "findings": []})
        commands.accept(self.repo, None, review["assignment"])
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap"}])
        commands.record(self.repo, None, delegated="one-more-round")
        self.assertEqual(self.status()["review_rounds"]["failed"], 0)
        self.fail_review("c")
        commands.drop(self.repo, None, why="Done.")
        self.assertEqual(commands.status(self.repo, "widget", remote=False, typed=True)["pending_decisions"], [])
        self.refused("objective_closed", commands.record, self.repo, "widget", delegated="one-more-round")

    def test_routine_person_decisions_stay_out_of_status_and_rows_are_bounded(self):
        self.opened()
        quiet = len(json.dumps(self.status()))
        for number in range(9):
            commands.record(self.repo, None, decision=f"{number} " + "x" * 200_000, words="w" * 5000)
        self.assertEqual(self.status()["decisions"], [])
        self.assertEqual(len(json.dumps(self.status())), quiet)
        self.assertEqual(len(self.entries("widget")[-1]["text"]), 2000)

        self.fail_review("first")
        commands.record(self.repo, None, scope="Cut the optional work.")
        self.fail_review("second")
        self.verify(window={**WINDOW, "start_words": "s" * 5000})
        commands.record(self.repo, None, delegated="one-more-round")
        commands.record(self.repo, None, decision="y" * 200_000, words="w" * 5000)
        commands.record(self.repo, None, decision="Later routine decision.", words="Fine.")
        delegated, person = self.status()["decisions"]
        self.assertEqual((delegated["superseded"], len(delegated["window"]["start_words"])), (True, 1000))
        self.assertEqual((person["by"], len(person["text"]), len(person["words"])), ("person", 600, 1000))
        self.assertLess(len(json.dumps(self.status()["decisions"])), 3000)

    def test_an_oversized_window_id_is_not_verified(self):
        self.capped()
        self.verify(window={**WINDOW, "id": "n" * 201})
        before = self.entries("widget")
        self.refused("delegation_unverified", commands.record, self.repo, None, delegated="one-more-round")
        self.assertEqual(self.entries("widget"), before)

    def test_recorded_oversized_windows_are_bounded_and_one_person_decision_supersedes_several(self):
        self.capped()
        self.verify()
        commands.record(self.repo, None, delegated="one-more-round")
        self.fail_review("third")
        entries = self.entries("widget")
        for entry in entries:
            if entry.get("fact") == "delegated":
                entry["window"] = {"id": "i" * 300_000, "started_at": "2026-12-14T20:00:00." + "0" * 300_000 + "+08:00",
                                   "start_words": "s" * 300_000}
        log.path("acme--widgets", "widget").write_bytes(b"".join(
            json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            for entry in entries))
        self.verify("split", window={**WINDOW, "id": "night-2"})
        commands.record(self.repo, None, delegated="split")
        commands.record(self.repo, None, decision="Stop.", words="Please stop.")
        legacy, second, person = self.status()["decisions"]
        self.assertEqual([len(legacy["window"][key]) for key in ("id", "started_at", "start_words")], [200, 64, 1000])
        self.assertEqual((legacy["superseded"], second["superseded"], person["by"]), (True, True, "person"))
