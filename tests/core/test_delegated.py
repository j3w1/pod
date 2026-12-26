"""Host-verified answers to review-cap and scope decisions."""

import json
import os
import sys
from unittest.mock import patch

from pod import cli, commands, gate, log
from tests.core.support import CoreCase, ROUTES, SLUG


WINDOW = {"id": "night-1", "started_at": "2026-12-14T20:00:00+08:00", "start_words": "Away until morning."}
REQUEST = {"schema": "pod-authorization/v1", "action": "delegated", "repository": SLUG,
           "objective": "widget", "kind": "one-more-round"}


class DelegatedTests(CoreCase):
    card = "card-1"

    def setUp(self):
        super().setUp()
        self.seen = self.tmp / "request.json"
        self.answer = self.tmp / "answer.json"
        verifier = self.script("verifier", f"""#!{sys.executable}
import json
from pathlib import Path
import sys

request = sys.stdin.read()
Path({str(self.seen)!r}).write_text(request)
answer = Path({str(self.answer)!r}).read_text()
def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result

try:
    overrides = json.loads(answer, object_pairs_hook=unique_fields)
except ValueError:
    print(answer)
else:
    print(json.dumps({{**json.loads(request), **overrides}}))
""")
        self.routes = ROUTES + f"review_cap: 1\nauthorization_verifier:\n- {verifier}\n"
        self.write_routes(self.routes)

    def verify(self, kind="one-more-round", **changes):
        self.answer.write_text(json.dumps({**REQUEST, "kind": kind, "verified": True, "window": WINDOW, **changes}))

    def delegate(self, kind="one-more-round", *, card=None, objective=None, **options):
        return commands.record(self.repo, objective, delegated=kind, card=card or self.card, **options)

    def fail_review(self, text):
        self.commit({"a.py": text})
        self.review("fail", [{"path": "a.py", "required": True, "text": "Correct this."}])
        failure = next(row for row in reversed(self.entries("widget")) if row.get("fact") == "review")
        return f"acme--widgets/widget#{failure['n']}"

    def capped(self, **options):
        self.opened(**options)
        self.fail_review("first")
        commands.record(self.repo, None, scope="Cut the optional work.")
        return self.fail_review("second")

    def run_cli(self, *args):
        return cli.execute(cli.parser().parse_args(args), self.repo)

    def status(self):
        return self.run_cli("status", "--local", "--json")

    def test_verified_reset_and_later_words_in_both_status_formats(self):
        self.capped()
        self.assertIn("--delegated", self.refused("review_cap", self.review).fix)
        self.verify(words="Never copy verdict extras.", window={**WINDOW, "words": "Unexpected."})
        self.run_cli("record", "--delegated", "one-more-round", "--card", self.card)
        entries = self.entries("widget")
        failure = next(row for row in reversed(entries) if row.get("fact") == "review")
        request = {**REQUEST, "card": self.card, "failed_reviews": [f"acme--widgets/widget#{failure['n']}"]}
        self.assertEqual(json.loads(self.seen.read_text()), request)
        fact = entries[-1]
        self.assertEqual(fact["card"], self.card)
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
            self.refused("delegation_unverified", self.delegate)
            self.assertEqual(self.entries("widget"), before)

        self.write_routes(ROUTES + "review_cap: 1\nmerge_authorization: coordinator\n")
        refused()
        self.write_routes(self.routes)
        self.answer.write_text("not JSON")
        refused()
        self.verify()
        request = json.loads(self.seen.read_text())
        valid = json.dumps({**request, **json.loads(self.answer.read_text())})
        for prefix in ('"verified": false,', '"invalid": NaN,'):
            self.answer.write_text("{" + prefix + valid[1:])
            refused()
        for bad in ({"verified": False}, {"verified": 1}, {"objective": "other"}, {"repository": "other/widgets"},
                    {"kind": "park"}, {"card": "other"}, {"failed_reviews": []}, {"action": "merge"}, {"schema": "v2"}, {"window": None}, {"window": {}},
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
        self.verify("split")
        for kind in ("park", "drop", "hold", "stop", "merge", "authorize", "standing", "scope-growth", "waive",
                     "seat", "close", ""):
            self.refused("delegated_kind", self.delegate, kind)
            self.assertFalse(self.seen.exists())
        for extra in ({"authorize": True}, {"standing": True}, {"scope": "more"}, {"waive": "a2.1"},
                      {"met": ["c1"]}, {"words": "mine"}, {"words": ""}, {"decision": "go"},
                      {"recommend": "park"}, {"wait": ["parked:here"]}, {"drop_criterion": ["c1"]}):
            self.refused("decision_exclusive", self.delegate, "split", **extra)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_other"):
            self.refused("not_current_owner", self.delegate, "split")
        self.assertFalse(self.seen.exists())
        self.assertEqual(self.entries("widget"), before)
        self.delegate("split")
        self.assertEqual(self.status()["decisions"][0]["kind"], "split")
        self.assertEqual(self.status()["pending_decisions"], [])
        self.refused("review_cap", self.review)
        self.refused("person_decides", commands.record, self.repo, None, authorize=True, standing=True)
        self.refused("person_decides", commands.record, self.repo, None, waive="a2.1", why="parked")
        self.refused("seat_words_required", commands.record, self.repo, None, met=["c1"], why="parked")
        self.refused("seat_words_required", commands.drop, self.repo, None, why="parked")
        self.assertTrue(self.status()["open_required_findings"])
        self.assertFalse(gate.deliver(self.repo, None, check=True)["authorized"])

    def test_recommendation_is_explicit_and_specific_to_the_pending_question(self):
        second = self.capped()
        commands.record(self.repo, None, decision="No words.")
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [second]}])
        self.assertIn("pending_decisions: review_cap\n", cli.render(self.run_cli("status", "--local")))
        self.refused("recommendation_invalid", commands.record, self.repo, None, recommend=" ")
        self.run_cli("record", "--recommend", "Park.")
        self.run_cli("record", "--recommend", "Split\nthe work.")
        self.assertEqual(self.status()["pending_decisions"],
                         [{"kind": "review_cap", "failed_reviews": [second], "recommendation": "Split\nthe work."}])
        self.assertIn("pending_decisions: review_cap (recommendation: Split the work.)",
                      cli.render(self.run_cli("status", "--local")))
        self.assertEqual(self.status()["decisions"], [])
        self.refused("review_cap", self.review)
        self.verify("split")
        receipt = self.run_cli("record", "--delegated", "split", "--card", self.card)
        self.assertEqual(self.status()["pending_decisions"], [])
        self.assertEqual(self.status()["decisions"][0]["kind"], "split")
        self.refused("review_cap", self.review)
        before = self.entries("widget")
        self.answer.unlink()
        self.assertEqual(self.delegate("split")["entries"], receipt["entries"])
        self.assertEqual(self.entries("widget"), before)
        self.refused("decision_not_pending", self.delegate, "split", card="another-card")
        commands.record(self.repo, None, decision="Resume.", words="Continue.")
        third = self.fail_review("third")
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [third]}])
        commands.record(self.repo, None, decision="Done.", words="Enough.")
        self.assertEqual(self.status()["pending_decisions"], [])

    def test_distinct_cards_in_one_window_and_replay_cannot_clear_a_later_cap(self):
        self.capped()
        self.verify()
        first = self.delegate()
        commands.record(self.repo, None, decision="Continue.", words="Go on.")
        third = self.fail_review("third")
        before = self.entries("widget")
        self.assertEqual(self.delegate()["entries"], first["entries"])
        self.assertEqual(self.entries("widget"), before)
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [third]}])
        second = self.delegate(card="card-2")
        self.assertNotEqual(first["entries"], second["entries"])
        self.assertFalse(self.status()["decisions"][-1]["superseded"])
        self.assertEqual(self.status()["pending_decisions"], [])

    def test_scope_card_records_the_exact_change_and_clears_the_owner_decision_gate(self):
        self.capped()
        self.verify()
        self.delegate()
        self.fail_review("third")
        scope = "Keep the existing interface and fix the parser."
        self.verify("scope", scope="Different scope")
        before = self.entries("widget")
        self.refused("delegation_unverified", self.delegate, "scope", card="scope-card", scope=scope)
        self.assertEqual(self.entries("widget"), before)
        self.verify("scope", words="Never copy these words.")
        receipt = self.run_cli("record", "--delegated", "scope", "--card", "scope-card", "--scope", scope)
        self.assertEqual(json.loads(self.seen.read_text()),
                         {**REQUEST, "kind": "scope", "card": "scope-card", "scope": scope})
        fact = self.entries("widget")[-1]
        self.assertEqual((fact["fact"], fact["answer"], fact["card"], fact["text"]),
                         ("delegated", "scope", "scope-card", scope))
        self.assertNotIn("words", fact)
        self.assertEqual(self.status()["review_rounds"]["failed"], 0)
        self.assertEqual(self.status()["pending_decisions"], [])
        self.assertEqual(self.status()["decisions"][-1],
                         {"by": "delegated", "kind": "scope", "window": WINDOW, "superseded": False})
        self.review()
        self.answer.unlink()
        self.assertEqual(self.delegate("scope", card="scope-card", scope=scope)["entries"], receipt["entries"])
        self.refused("delegation_used", self.delegate, "scope", card="scope-card", scope="Changed.")
        self.refused("delegation_used", self.delegate, "split", card="scope-card")

    def test_scope_can_be_verified_without_a_review_cap_and_requires_a_card_and_text(self):
        self.opened()
        self.verify("scope")
        self.refused("delegation_card", commands.record, self.repo, None, delegated="scope", scope="Cut.")
        self.refused("delegation_card", self.delegate, "scope", card="a" * 201, scope="Cut.")
        for invalid in (None, " ", "a" * 2001):
            self.refused("delegation_scope", self.delegate, "scope", scope=invalid)
        self.assertFalse(self.seen.exists())
        self.delegate("scope", scope="Cut.")
        self.assertEqual(self.status()["review_rounds"]["rescope_left"], 1)

    def test_historical_park_still_answers_only_its_original_cap(self):
        self.capped()
        self.verify("split")
        self.delegate("split")
        entries = self.entries("widget")
        fact = entries[-1]
        fact["answer"] = "park"
        del fact["card"]
        log.path("acme--widgets", "widget").write_text(
            "".join(json.dumps(entry) + "\n" for entry in entries))
        self.assertEqual(self.status()["decisions"][-1]["kind"], "park")
        self.assertEqual(self.status()["pending_decisions"], [])
        self.assertEqual(self.status()["review_rounds"]["failed"], 1)
        self.refused("review_cap", self.review)

    def test_card_identity_is_local_but_resets_follow_the_line_of_work(self):
        self.capped()
        self.verify()
        self.delegate()
        self.fail_review("third")
        commands.open_(self.repo, objective="next", text="Continue", continues="widget")
        self.verify(objective="next")
        self.delegate(objective="next")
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
            self.refused("decision_not_pending", self.delegate)
            self.assertFalse(self.seen.exists())

        unavailable()
        self.fail_review("a")
        unavailable()
        commands.record(self.repo, None, scope="Cut.")
        b_failure = self.fail_review("b")
        unavailable()
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        unavailable()
        review = commands.dispatch(self.repo, None, role="review", title="review", spec="Look.", route="codex/sol/high",
                                   reason="test review")
        unavailable()
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "fail", "findings": []})
        commands.accept(self.repo, None, review["assignment"])
        auto_failure = next(row for row in reversed(self.entries("widget")) if row.get("fact") == "review")
        expected_failures = sorted([b_failure, f"acme--widgets/widget#{auto_failure['n']}"])
        self.assertEqual(self.status()["pending_decisions"],
                         [{"kind": "review_cap", "failed_reviews": expected_failures}])
        self.delegate()
        self.assertEqual(self.status()["review_rounds"]["failed"], 0)
        self.fail_review("c")
        commands.drop(self.repo, None, why="Done.")
        self.assertEqual(commands.status(self.repo, "widget", remote=False, typed=True)["pending_decisions"], [])
        self.refused("objective_closed", self.delegate, objective="widget")

    def test_a_statement_that_nothing_can_be_cut_opens_the_decision_and_clears_nothing(self):
        self.opened()
        first = self.fail_review("first")
        self.verify()
        self.assertEqual(self.status()["pending_decisions"], [])
        self.refused("decision_not_pending", self.delegate)
        fix = self.refused("review_cap", self.review).fix
        self.assertIn("pod record --scope", fix)
        self.assertIn("pod record --nothing-to-cut", fix)
        self.assertIn("--revision", fix)
        shape = self.status().keys()

        self.run_cli("record", "--nothing-to-cut", "  Every part is needed.  ")
        self.assertEqual(self.entries("widget")[-1]["text"], "Every part is needed.")
        status = self.status()
        self.assertEqual(status.keys(), shape)
        self.assertEqual(status["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [first]}])
        self.assertEqual(status["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        fix = self.refused("review_cap", self.review).fix
        self.assertIn("--delegated", fix)
        self.assertNotIn("--nothing-to-cut", fix)

        self.verify(verified=False)                  # the host refuses a protected card, statement or not
        self.refused("delegation_unverified", self.delegate)
        self.verify()
        self.delegate()
        self.assertEqual(json.loads(self.seen.read_text())["failed_reviews"], [first])
        status = self.status()
        self.assertEqual((status["pending_decisions"], status["review_rounds"]["failed"]), ([], 0))
        self.assertTrue(status["open_required_findings"])
        self.refused("person_decides", commands.record, self.repo, None, waive="a1.1", why="Delegated.")
        verdict = gate.deliver(self.repo, None, check=True)
        self.assertFalse(verdict["pass"])
        self.assertTrue([need for need in verdict["needs"] if need.startswith("finding a1.1 resolved by a review")], verdict["needs"])
        self.commit({"a.py": "corrected"})
        self.review()
        self.assertNotIn("open_required_findings", self.status())

    def test_after_the_statement_split_answers_the_same_failed_reviews(self):
        self.opened()
        first = self.fail_review("first")
        commands.record(self.repo, None, nothing_to_cut="Every part is needed.")
        self.verify("split")
        self.delegate("split")
        self.assertEqual(json.loads(self.seen.read_text())["failed_reviews"], [first])
        self.assertEqual(self.status()["pending_decisions"], [])
        self.assertEqual(self.status()["review_rounds"]["failed"], 1)

    def unavailable(self, code="nothing_to_cut_unavailable", why="Every part is needed.", **extra):
        before = self.entries("widget")
        self.refused(code, commands.record, self.repo, "widget", nothing_to_cut=why, **extra)
        self.assertEqual(self.entries("widget"), before)

    def test_the_statement_needs_the_cap_a_reason_and_the_unused_re_scope(self):
        self.opened()
        self.unavailable()
        first = self.fail_review("first")
        for blank in ("", "  "):
            self.unavailable("reason_required", why=blank)
        self.unavailable("nothing_to_cut_exclusive", note="And a note.")
        commands.record(self.repo, None, nothing_to_cut="Every part is needed.")
        self.unavailable()
        commands.record(self.repo, None, scope="Cut it after all.")          # the one re-scope is given up
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [first]}])
        commands.drop(self.repo, None, why="Done.")
        self.unavailable("objective_closed")

    def test_the_statement_is_refused_after_a_re_scope(self):
        self.capped()
        self.unavailable()

    def test_the_statement_waits_until_the_automatic_round_is_spent(self):
        self.write_routes(self.routes + "review_auto_round: true\n")
        self.opened()
        first = self.fail_review("first")
        self.assertNotIn("--nothing-to-cut", self.refused("review_cap", self.review).fix)
        self.unavailable()                                                   # available
        commands.record(self.repo, None, auto_round=True, why="Narrow fix.")
        self.unavailable()                                                   # granted
        review = commands.dispatch(self.repo, None, role="review", title="review", spec="Look.", route="codex/sol/high",
                                   reason="test review")
        self.unavailable()                                                   # running
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "fail", "findings": []})
        commands.accept(self.repo, None, review["assignment"])
        second = next(row for row in reversed(self.entries("widget")) if row.get("fact") == "review")
        expected = sorted([first, f"acme--widgets/widget#{second['n']}"])
        self.verify()
        self.assertEqual(self.status()["pending_decisions"], [])
        self.refused("decision_not_pending", self.delegate)
        self.assertIn("--nothing-to-cut", self.refused("review_cap", self.review).fix)
        commands.record(self.repo, None, nothing_to_cut="Every part is needed.")
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": expected}])
        self.delegate()
        self.assertEqual(json.loads(self.seen.read_text())["failed_reviews"], expected)
        self.assertEqual(self.status()["review_rounds"]["failed"], 0)

    def test_with_more_than_two_open_findings_the_statement_opens_the_decision(self):
        self.write_routes(self.routes + "review_auto_round: true\n")
        self.opened()
        self.commit({"a.py": "first"})
        self.review("fail", [{"path": "a.py", "required": True, "text": f"Problem {n}."} for n in range(3)])
        self.assertEqual(self.status()["pending_decisions"], [])
        commands.record(self.repo, None, nothing_to_cut="Every part is needed.")
        pending = self.status()["pending_decisions"]
        self.assertEqual([(row["kind"], len(row["failed_reviews"])) for row in pending], [("review_cap", 1)])
        self.verify()
        self.delegate()
        self.assertEqual(json.loads(self.seen.read_text())["failed_reviews"], pending[0]["failed_reviews"])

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
        self.delegate()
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
        self.refused("delegation_unverified", self.delegate)
        self.assertEqual(self.entries("widget"), before)

    def test_recorded_oversized_windows_are_bounded_and_one_person_decision_supersedes_several(self):
        self.capped()
        self.verify()
        self.delegate()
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
        self.delegate("split", card="card-2")
        commands.record(self.repo, None, decision="Stop.", words="Please stop.")
        older, second, person = self.status()["decisions"]
        self.assertEqual([len(older["window"][key]) for key in ("id", "started_at", "start_words")], [200, 64, 1000])
        self.assertEqual((older["superseded"], second["superseded"], person["by"]), (True, True, "person"))

    def test_status_pending_decision_failed_reviews_matches_verifier_request(self):
        self.write_routes(self.routes.replace("review_cap: 1\n", "review_cap: 2\n"))
        self.opened()
        self.assertEqual(self.status()["pending_decisions"], [])
        self.fail_review("first")
        self.fail_review("second")
        commands.record(self.repo, None, scope="Cut the optional work.")
        third = self.fail_review("third")
        fourth = self.fail_review("fourth")
        expected = sorted([third, fourth])
        first_read = self.status()["pending_decisions"]
        second_read = self.status()["pending_decisions"]
        self.assertEqual(first_read, [{"kind": "review_cap", "failed_reviews": expected}])
        self.assertEqual(first_read, second_read)
        self.assertEqual(first_read[0]["failed_reviews"], sorted(first_read[0]["failed_reviews"]))
        self.run_cli("record", "--recommend", "One more round.")
        self.assertEqual(
            self.status()["pending_decisions"],
            [{"kind": "review_cap", "failed_reviews": expected, "recommendation": "One more round."}],
        )
        self.assertNotIn("pending_decisions", self.run_cli("status", "--all", "--json"))
        self.verify()
        self.delegate()
        self.assertEqual(json.loads(self.seen.read_text())["failed_reviews"], first_read[0]["failed_reviews"])
        self.assertEqual(self.status()["pending_decisions"], [])

    def test_auto_round_not_allowed_opens_decision_when_rescope_used_and_keeps_json_shapes(self):
        self.write_routes(self.routes + "review_auto_round: true\n")
        second = self.capped()
        status_keys = set(self.status().keys())
        config_keys = set(self.run_cli("config", "--json").keys())
        self.assertEqual(self.status()["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 1})
        self.assertEqual(self.status()["pending_decisions"], [])
        self.refused("decision_not_pending", self.delegate)
        before_fix = self.refused("review_cap", self.review).fix
        self.assertIn("pod record --auto-round", before_fix)
        self.assertIn("pod record --auto-round-not-allowed", before_fix)

        self.run_cli("record", "--auto-round-not-allowed", "  Project forbids the automatic round on auth paths.  ")
        fact = self.entries("widget")[-1]
        self.assertEqual((fact["fact"], fact["not_allowed"], fact["why"]),
                         ("auto_round", True, "Project forbids the automatic round on auth paths."))
        status = self.status()
        self.assertEqual(set(status.keys()), status_keys)
        self.assertEqual(set(self.run_cli("config", "--json").keys()), config_keys)
        self.assertEqual(status["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        self.assertEqual(status["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [second]}])
        plain = cli.render(self.run_cli("status", "--local"))
        self.assertIn("auto_round: not allowed: Project forbids the automatic round on auth paths.", plain)
        after_fix = self.refused("review_cap", self.review).fix
        self.assertNotIn("--auto-round", after_fix)
        self.assertIn("--delegated", after_fix)
        self.write_routes(ROUTES + "review_cap: 1\nreview_auto_round: true\n")
        no_verifier_fix = self.refused("review_cap", self.review).fix
        self.assertIn("automatic extra round is not allowed here", no_verifier_fix)
        self.write_routes(self.routes + "review_auto_round: true\n")

        # A verified delegated answer works.
        self.verify("one-more-round")
        self.delegate("one-more-round")
        self.assertEqual(json.loads(self.seen.read_text())["failed_reviews"], [second])
        self.assertEqual(self.status()["review_rounds"]["failed"], 0)
        self.assertEqual(self.status()["pending_decisions"], [])

        # After the count is cleared and the cap is reached again, auto_round stays unavailable and a person's decision works.
        third = self.fail_review("third")
        self.assertEqual(self.status()["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [third]}])
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Narrow fix.")
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round_not_allowed="Still forbidden.")
        self.refused("review_cap", self.review)
        commands.record(self.repo, None, decision="One more round.", words="Take one more round.")
        self.assertEqual(self.status()["review_rounds"]["failed"], 0)
        self.assertEqual(self.status()["pending_decisions"], [])

        # Reaching the cap again after a person's decision still gives no automatic round.
        fourth = self.fail_review("fourth")
        self.assertEqual(self.status()["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [fourth]}])
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Still no.")
        self.refused("review_cap", self.review)

    def test_auto_round_not_allowed_with_rescope_left_waits_for_scope_or_nothing_to_cut(self):
        self.write_routes(self.routes + "review_auto_round: true\n")
        self.opened()
        first = self.fail_review("first")
        before_fix = self.refused("review_cap", self.review).fix
        self.assertIn("pod record --auto-round", before_fix)
        self.assertIn("pod record --auto-round-not-allowed", before_fix)
        self.assertNotIn("--nothing-to-cut", before_fix)
        ntc_fix = self.refused("nothing_to_cut_unavailable", commands.record, self.repo, None, nothing_to_cut="All needed.").fix
        self.assertIn("pod record --auto-round-not-allowed", ntc_fix)

        commands.record(self.repo, None, auto_round_not_allowed="Touched a risk path.")
        self.assertEqual(self.status()["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 1, "auto_round_left": 0})
        self.assertEqual(self.status()["pending_decisions"], [])
        self.refused("decision_not_pending", self.delegate)
        self.refused("review_cap", self.review)
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Narrow fix.")
        after_fix = self.refused("review_cap", self.review).fix
        self.assertNotIn("--auto-round", after_fix)
        self.assertIn("pod record --nothing-to-cut", after_fix)

        commands.record(self.repo, None, nothing_to_cut="Every part is needed.")
        self.assertEqual(self.status()["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [first]}])
        self.verify()
        self.delegate()
        self.assertEqual(self.status()["review_rounds"]["failed"], 0)

    def test_auto_round_not_allowed_then_rescope_and_cap_again_gives_no_automatic_round(self):
        self.write_routes(self.routes + "review_auto_round: true\n")
        self.opened()
        self.fail_review("first")
        commands.record(self.repo, None, auto_round_not_allowed="Touched a risk path.")
        commands.record(self.repo, None, scope="Cut the optional part.")
        self.assertEqual(self.status()["review_rounds"], {"failed": 0, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        second = self.fail_review("second")
        self.assertEqual(self.status()["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [second]}])
        self.refused("auto_round_unavailable", commands.record, self.repo, None, auto_round=True, why="Narrow fix.")
        self.refused("review_cap", self.review)

    def test_auto_round_not_allowed_refusals(self):
        self.write_routes(self.routes + "review_auto_round: true\n")
        self.opened()

        def refused(code, reason="Risk path.", **extra):
            before = self.entries("widget")
            self.refused(code, commands.record, self.repo, "widget", auto_round_not_allowed=reason, **extra)
            self.assertEqual(self.entries("widget"), before)

        # Below the cap.
        refused("auto_round_unavailable")

        # At the cap with 0 open required findings.
        self.commit({"a.py": "no-findings"})
        self.review("fail", [])
        refused("auto_round_unavailable")

        # At the cap with >2 open required findings.
        commands.record(self.repo, "widget", scope="Reset for >2 findings check.")
        self.commit({"a.py": "three-findings"})
        self.review("fail", [{"path": "a.py", "required": True, "text": f"Problem {n}."} for n in range(3)])
        refused("auto_round_unavailable")

        # Fresh objective with 1 open required finding at the cap.
        commands.drop(self.repo, "widget", why="next")
        commands.open_(self.repo, text="widget2", objective="widget2", criteria=["it works"])
        self.commit({"a.py": "one-finding"})
        self.review("fail", [{"path": "a.py", "required": True, "text": "Fix this."}])

        def refused2(code, reason="Risk path.", **extra):
            before = self.entries("widget2")
            self.refused(code, commands.record, self.repo, "widget2", auto_round_not_allowed=reason, **extra)
            self.assertEqual(self.entries("widget2"), before)

        # Without a reason.
        for blank in ("", "   "):
            refused2("reason_required", reason=blank)

        # Combined with another action.
        for extra in ({"note": "Also a note."}, {"why": "Extra why."}, {"wait": ["parked:here"]}, {"scope": "Cut."}):
            refused2("auto_round_exclusive", **extra)
        self.refused("auto_round_exclusive", commands.record, self.repo, "widget2",
                     auto_round=True, auto_round_not_allowed="Both.")

        # From a session that does not own it.
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_other"):
            refused2("not_current_owner")

        # With preference off.
        self.write_routes(self.routes + "review_auto_round: false\n")
        refused2("auto_round_unavailable")
        self.write_routes(self.routes + "review_auto_round: true\n")

        # When already granted, and when already used.
        commands.record(self.repo, "widget2", auto_round=True, why="Narrow fix.")
        refused2("auto_round_unavailable")
        review = commands.dispatch(self.repo, "widget2", role="review", title="review", spec="Look.",
                                   route="codex/sol/high", reason="test review")
        self.finish(review["task"], {"outcome": "succeeded", "verdict": "fail", "findings": []})
        commands.accept(self.repo, "widget2", review["assignment"])
        refused2("auto_round_unavailable")

        # On an ended objective.
        commands.drop(self.repo, "widget2", why="Done.")
        refused2("objective_closed")

    def test_after_a_delegated_split_recording_scope_reopens_the_decision(self):
        second = self.capped()
        self.verify("split")
        self.delegate("split")
        self.assertEqual(self.status()["pending_decisions"], [])
        self.assertEqual(self.status()["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        self.refused("review_cap", self.review)
        self.refused("decision_not_pending", self.delegate, "one-more-round", card="card-2")

        # Carrying out the split via --scope reopens the decision with the same failed reviews, count unchanged, no review allowed.
        self.run_cli("record", "--scope", "Split off part B into a follow-up issue.")
        self.assertEqual(self.status()["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [second]}])
        self.refused("review_cap", self.review)

        # Repeating --scope after the split also clears nothing, renews no re-scope, and allows no review.
        self.run_cli("record", "--scope", "Clarify the split boundary.")
        self.assertEqual(self.status()["review_rounds"], {"failed": 1, "cap": 1, "rescope_left": 0, "auto_round_left": 0})
        self.assertEqual(self.status()["pending_decisions"], [{"kind": "review_cap", "failed_reviews": [second]}])
        self.refused("review_cap", self.review)

        # A delegated one-more-round now works and clears the count.
        self.verify("one-more-round")
        self.delegate("one-more-round", card="card-2")
        self.assertEqual(json.loads(self.seen.read_text())["failed_reviews"], [second])
        self.assertEqual(self.status()["review_rounds"]["failed"], 0)
        self.assertEqual(self.status()["pending_decisions"], [])
        self.review()

    def test_after_a_historical_park_recording_scope_does_not_reopen_the_decision(self):
        self.capped()
        self.verify("split")
        self.delegate("split", card="card-3")
        entries = self.entries("widget")
        entries[-1]["answer"] = "park"
        del entries[-1]["card"]
        log.path("acme--widgets", "widget").write_text("".join(json.dumps(entry) + "\n" for entry in entries))
        self.assertEqual(self.status()["pending_decisions"], [])
        commands.record(self.repo, None, scope="Tried to scope after park.")
        self.assertEqual(self.status()["pending_decisions"], [])
        self.assertEqual(self.status()["review_rounds"]["failed"], 1)
        self.refused("review_cap", self.review)
