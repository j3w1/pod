"""End-to-end replay tests for temporary route overlays (Slices a, b, c & d) through the fake Orca."""

import contextlib
from datetime import datetime, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch

from pod import cli, commands, gate, log, maintenance, orca, overlays, paths, routefile, state, yamlsubset
from pod.errors import PodError
from pod.models import cli as models_cli, edit as models_edit, view as models_view
from tests.core.support import CoreCase
from tests.support import PodCase

REPLAY_CONFIG = """schema: pod/v2
routes:
  antigravity/gemini-4-neon/medium: enabled
  antigravity/gemini-4-neon/high: enabled
  antigravity/claude-sonnet-5-5/high: enabled
  antigravity/claude-opus-5-5/high: enabled
  codex/gpt-6.1-terra/high: enabled
  codex/gpt-6.2-sol/medium: enabled
  codex/gpt-6.2-sol/high: enabled
  codex/gpt-6.2-astra/high: enabled
  claude/claude-sonnet-5-5/high: enabled
  claude/claude-opus-5-5/high: enabled
preferred: null
pinned: null
review_agents: [codex, antigravity, claude]
default_profiles:
  implement: build-fast
  review: review-fast
profiles:
  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.2-sol/medium antigravity/claude-sonnet-5-5/high  # base fast
  build-deep: implement antigravity/gemini-4-neon/high codex/gpt-6.2-sol/high antigravity/claude-opus-5-5/high
  ui-light: implement antigravity/claude-sonnet-5-5/high claude/claude-sonnet-5-5/high
  ui-design: implement antigravity/claude-opus-5-5/high claude/claude-opus-5-5/high
  review-fast: review codex/gpt-6.1-terra/high codex/gpt-6.2-sol/high antigravity/gemini-4-neon/high claude/claude-sonnet-5-5/high
"""


def _strip_overlay_blocks(text: str) -> str:
    """Return `text` with only the top-level `overlays:` and `ended_overlays:` blocks removed."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    for line in lines:
        if not skipping and line.startswith(("overlays:", "ended_overlays:")):
            skipping = True
            continue
        if skipping:
            if line and not line[0].isspace() and not line.startswith("-"):
                if line.startswith(("overlays:", "ended_overlays:")):
                    continue
                skipping = False
            else:
                continue
        out.append(line)
    return "".join(out)


class OverlayReplayTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.config_path = self.write_routes(REPLAY_CONFIG)
        self.opened("overlays replay works")

    def run_models(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = models_cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def models_json(self) -> dict:
        code, out, err = self.run_models("--json")
        self.assertEqual((code, err), (0, ""), out)
        return json.loads(out)

    def overlay_list_json(self) -> dict:
        code, out, err = self.run_models("overlay", "list", "--json")
        self.assertEqual((code, err), (0, ""), out)
        return json.loads(out)

    def assert_orca_received(self, dispatch_id: str, expected_route: str) -> None:
        """Assert the wire route fake Orca actually received on worker-start matches `expected_route`."""
        expected_agent, expected_model, expected_effort = routefile.wire_route(expected_route)
        requests = self.orca()["requests"]
        receipt = next(
            (entry["receipt"] for entry in requests.values()
             if isinstance(entry.get("receipt"), dict) and entry["receipt"].get("dispatchId") == dispatch_id),
            None,
        )
        self.assertIsNotNone(receipt, f"no fake Orca receipt for {dispatch_id}")
        expected_wire = {"agent": expected_agent, "model": expected_model, "effort": expected_effort}
        self.assertEqual(receipt["launch"]["requested"], expected_wire)
        self.assertEqual(receipt["launch"]["effective"], expected_wire)

    def dispatch_implement(self, profile: str, title: str, path: str, expected_route: str,
                           *, objective: str | None = None) -> str:
        """Dispatch an implement worker through fake Orca, verify the route Orca actually received, and finish it."""
        dry = commands.dispatch(self.repo, objective, profile=profile, title=title, spec="Implement it.", dry_run=True)
        self.assertTrue(dry["ok"], dry)
        self.assertEqual(dry["route"], expected_route)
        started = commands.dispatch(self.repo, objective, profile=profile, title=title, spec="Implement it.", paths_=[path])
        self.assertEqual(started["route"], expected_route)
        self.assert_orca_received(started["dispatch"], expected_route)
        commit = self.commit({path: f"{title}\n"}, title)
        self.finish(started["task"], {"outcome": "succeeded", "commit": commit, "summary": "done"})
        commands.accept(self.repo, objective, started["assignment"], integrated=commit)
        return started["route"]

    def test_slice_a_full_replay_through_fake_orca(self):
        base_bytes = self.config_path.read_bytes()

        # Baseline: no active overlays, base routes dispatch.
        self.assertEqual(self.overlay_list_json()["overlays"], [])
        self.assertEqual(self.models_json()["profiles"], self.models_json()["base_profiles"])
        self.dispatch_implement("build-fast", "base fast", "src/f0.py", "antigravity/gemini-4-neon/medium")
        self.dispatch_implement("ui-light", "base ui", "src/u0.py", "antigravity/claude-sonnet-5-5/high")

        # 1. Codex-first for build-fast and build-deep (routes only).
        code, out, err = self.run_models(
            "overlay", "set", "codex-first",
            "--profile", "build-fast=codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium",
            "--profile", "build-deep=codex/gpt-6.2-sol/high codex/gpt-6.2-astra/high antigravity/gemini-4-neon/high",
            "--words", "Codex first until the reset",
            "--reason", "quota switch",
            "--source", "card-101",
        )
        self.assertEqual((code, err), (0, ""), out)
        listed = self.overlay_list_json()
        self.assertEqual([ov["name"] for ov in listed["overlays"]], ["codex-first"])
        self.assertEqual([item["kind"] for item in listed["temporary"]], ["overlay"])
        doc = self.models_json()
        self.assertEqual(doc["profiles"]["build-fast"],
                         "implement codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium")
        self.assertTrue(doc["base_profiles"]["build-fast"].startswith("implement antigravity/gemini-4-neon/medium "))
        self.assertEqual(doc["routing"]["profiles"]["build-deep"]["routes"][0], "codex/gpt-6.2-sol/high")
        # a2.6 / a2.13: pod config --json keeps BASE profiles and adds no overlay/temporary/base_profiles keys.
        cfg_doc = cli.execute(cli.parser().parse_args(["config", "--json"]), self.repo)
        self.assertEqual(cfg_doc["profiles"]["build-fast"], doc["base_profiles"]["build-fast"])
        for forbidden in ("base_profiles", "overlays", "temporary"):
            self.assertNotIn(forbidden, cfg_doc)
            self.assertNotIn(forbidden, doc["routing"])
        self.dispatch_implement("build-fast", "bf1", "src/f1.py", "codex/gpt-6.2-sol/medium")
        self.dispatch_implement("build-deep", "bd1", "src/d1.py", "codex/gpt-6.2-sol/high")
        self.dispatch_implement("ui-light", "ui1", "src/u1.py", "antigravity/claude-sonnet-5-5/high")

        # 2. Add UI builders on Codex.
        code, out, err = self.run_models(
            "overlay", "set", "ui-codex",
            "--profile", "ui-light=codex/gpt-6.2-sol/high claude/claude-sonnet-5-5/high",
            "--profile", "ui-design=codex/gpt-6.2-astra/high claude/claude-opus-5-5/high",
            "--words", "UI builders onto Codex",
        )
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual([ov["name"] for ov in self.overlay_list_json()["overlays"]], ["codex-first", "ui-codex"])
        doc = self.models_json()
        self.assertEqual(doc["routing"]["profiles"]["ui-light"]["routes"][0], "codex/gpt-6.2-sol/high")
        self.assertEqual(doc["routing"]["profiles"]["ui-design"]["routes"][0], "codex/gpt-6.2-astra/high")
        self.dispatch_implement("ui-light", "ui2", "src/u2.py", "codex/gpt-6.2-sol/high")
        self.dispatch_implement("ui-design", "ud2", "src/ud2.py", "codex/gpt-6.2-astra/high")

        # 3. End ONLY ui-codex: UI builders return to base AGY Claude; build-fast stays Codex.
        code, out, err = self.run_models(
            "overlay", "end", "ui-codex", "--words", "UI back to Claude", "--json"
        )
        self.assertEqual((code, err), (0, ""), out)
        end_doc = json.loads(out)
        self.assertEqual(len(end_doc["ended"]), 1)
        self.assertEqual((end_doc["ended"][0]["name"], end_doc["ended"][0]["ended_words"]),
                         ("ui-codex", "UI back to Claude"))
        self.assertTrue(end_doc["ended"][0]["ended_by"])
        self.assertEqual([ov["name"] for ov in self.overlay_list_json()["overlays"]], ["codex-first"])
        doc = self.models_json()
        self.assertEqual(doc["routing"]["profiles"]["ui-light"]["routes"][0], "antigravity/claude-sonnet-5-5/high")
        self.assertEqual(doc["routing"]["profiles"]["build-fast"]["routes"][0], "codex/gpt-6.2-sol/medium")
        self.dispatch_implement("ui-light", "ui3", "src/u3.py", "antigravity/claude-sonnet-5-5/high")
        self.dispatch_implement("build-fast", "bf3", "src/f3.py", "codex/gpt-6.2-sol/medium")

        # 4. Set ui-codex again (manual).
        code, out, err = self.run_models(
            "overlay", "set", "ui-codex",
            "--profile", "ui-light=codex/gpt-6.2-sol/high",
            "--profile", "ui-design=codex/gpt-6.2-astra/high",
            "--words", "UI back onto Codex again",
        )
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual([ov["name"] for ov in self.overlay_list_json()["overlays"]], ["codex-first", "ui-codex"])
        self.assertEqual(self.models_json()["routing"]["profiles"]["ui-light"]["routes"], ["codex/gpt-6.2-sol/high"])
        self.dispatch_implement("ui-light", "ui4", "src/u4.py", "codex/gpt-6.2-sol/high")

        # 4b. Manual-reset step (item 10): a reset passes (--when reset:codex succeeds with nothing ended; manual overlays stay untouched).
        before_reset = self.config_path.read_bytes()
        code, out, err = self.run_models(
            "overlay", "end", "--when", "reset:codex", "--at", "2026-12-31T00:00:00Z", "--source", "reading-reset-1", "--json"
        )
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(json.loads(out)["ended"], [])
        self.assertEqual(self.config_path.read_bytes(), before_reset)
        # List, JSON and fake-Orca dispatch all continue using the manual overlays unchanged.
        listed_after_reset = self.overlay_list_json()
        self.assertEqual([(ov["name"], ov["until"]) for ov in listed_after_reset["overlays"]],
                         [("codex-first", "manual"), ("ui-codex", "manual")])
        doc_after_reset = self.models_json()
        self.assertEqual(doc_after_reset["routing"]["profiles"]["build-fast"]["routes"][0], "codex/gpt-6.2-sol/medium")
        self.assertEqual(doc_after_reset["routing"]["profiles"]["ui-light"]["routes"], ["codex/gpt-6.2-sol/high"])
        self.dispatch_implement("build-fast", "bf4r", "src/f4r.py", "codex/gpt-6.2-sol/medium")
        self.dispatch_implement("ui-light", "ui4r", "src/u4r.py", "codex/gpt-6.2-sol/high")

        # 5. end --all: base returns byte-identical (outside overlays/ended_overlays) and all dispatches return to base.
        code, out, err = self.run_models(
            "overlay", "end", "--all",
            "--words", "bring everything back to normal standards",
            "--json",
        )
        self.assertEqual((code, err), (0, ""), out)
        ended_all = json.loads(out)["ended"]
        self.assertEqual([item["name"] for item in ended_all], ["codex-first", "ui-codex"])
        self.assertEqual(self.overlay_list_json()["overlays"], [])
        self.assertEqual(self.overlay_list_json()["temporary"], [])
        doc = self.models_json()
        self.assertEqual(doc["overlays"], [])
        self.assertEqual(doc["profiles"], doc["base_profiles"])
        # Ended overlays moved to ended_overlays; active overlays is empty.
        loaded = routefile.load_raw(self.config_path)
        self.assertEqual(loaded.overlays, [])
        self.assertEqual([ov.name for ov in loaded.ended_overlays], ["ui-codex", "codex-first", "ui-codex"])
        self.assertEqual(_strip_overlay_blocks(self.config_path.read_text()).encode(), base_bytes)
        self.dispatch_implement("build-fast", "bf5", "src/f5.py", "antigravity/gemini-4-neon/medium")
        self.dispatch_implement("build-deep", "bd5", "src/d5.py", "antigravity/gemini-4-neon/high")
        self.dispatch_implement("ui-light", "ui5", "src/u5.py", "antigravity/claude-sonnet-5-5/high")

    def test_agy_claude_drain_beside_overlay_still_blocks(self):
        # Drain agy-claude pool while an overlay puts an agy-claude route first on ui-light.
        self.assertEqual(self.run_models(
            "--drain", "agy-claude", "--owner", "quota-mon", "--reason", "keep_bonus_pool", "--ttl", "2h"
        )[0], 0)
        self.assertEqual(self.run_models(
            "overlay", "set", "ui-fallback",
            "--profile", "ui-light=antigravity/claude-sonnet-5-5/high codex/gpt-6.2-sol/high",
            "--words", "try agy-claude then codex",
        )[0], 0)
        listed = self.overlay_list_json()
        self.assertEqual([item["kind"] for item in listed["temporary"]], ["overlay", "drain"])
        self.assertEqual(listed["temporary"][1]["what"], "drain agy-claude")
        self.assertIsNotNone(listed["temporary"][1]["since"])
        doc = self.models_json()
        self.assertEqual(doc["temporary"], listed["temporary"])
        # Dispatch skips drained agy-claude and falls back to codex (verified at fake Orca).
        self.dispatch_implement("ui-light", "drained fallback", "src/dr1.py", "codex/gpt-6.2-sol/high")

        # When the overlay only lists agy-claude routes, the drain blocks dispatch cleanly.
        self.assertEqual(self.run_models(
            "overlay", "set", "ui-agy-only",
            "--profile", "ui-design=antigravity/claude-opus-5-5/high",
            "--words", "agy claude only",
        )[0], 0)
        self.refused("no_eligible_route", commands.dispatch, self.repo, None,
                     profile="ui-design", title="blocked", spec="Blocked.", paths_=["src/dr2.py"])

    def test_profile_edit_under_overlay_updates_base_only_until_overlay_ends(self):
        self.assertEqual(self.run_models(
            "overlay", "set", "codex-first",
            "--profile", "build-fast=codex/gpt-6.2-sol/medium",
            "--words", "Codex first",
        )[0], 0)
        code, out, err = self.run_models(
            "--profile", "build-fast=implement claude/claude-sonnet-5-5/high antigravity/gemini-4-neon/medium"
        )
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("codex-first", out)
        self.assertIn("masks", out)
        self.assertEqual([ov["name"] for ov in self.overlay_list_json()["overlays"]], ["codex-first"])
        doc = self.models_json()
        self.assertEqual(doc["profiles"]["build-fast"], "implement codex/gpt-6.2-sol/medium")
        self.assertEqual(doc["base_profiles"]["build-fast"],
                         "implement claude/claude-sonnet-5-5/high antigravity/gemini-4-neon/medium")
        # Dispatch still uses the overlay route while active (verified at fake Orca).
        self.dispatch_implement("build-fast", "masked", "src/m1.py", "codex/gpt-6.2-sol/medium")
        # After end, the edited base takes effect immediately (verified at fake Orca).
        self.assertEqual(self.run_models("overlay", "end", "codex-first", "--words", "revert")[0], 0)
        self.assertEqual(self.overlay_list_json()["overlays"], [])
        self.assertEqual(self.models_json()["profiles"]["build-fast"],
                         "implement claude/claude-sonnet-5-5/high antigravity/gemini-4-neon/medium")
        self.dispatch_implement("build-fast", "unmasked", "src/m2.py", "claude/claude-sonnet-5-5/high")

    def test_refusal_routing_under_profile_overlay(self):
        # Author the diff with Google so OpenAI (Codex) is an independent primary reviewer.
        self.dispatch_implement("build-fast", "google change", "src/cg.py", "antigravity/gemini-4-neon/medium")
        # Limit review_agents to [codex, antigravity] and set a profile with on-refusal Claude + Gemini,
        # then overlay review-fast's normal route to Codex Sol only (refusal_routes stay preserved from base).
        self.assertEqual(self.run_models(
            "--review-agents", "codex,antigravity",
            "--profile", "review-fast=review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high "
                         "on-refusal claude/claude-sonnet-5-5/high antigravity/gemini-4-neon/high",
        )[0], 0)
        self.assertEqual(self.run_models(
            "overlay", "set", "review-sol-first",
            "--profile", "review-fast=codex/gpt-6.2-sol/high",
            "--words", "use sol first for reviews",
        )[0], 0)
        self.assertEqual([ov["name"] for ov in self.overlay_list_json()["overlays"]], ["review-sol-first"])
        self.assertEqual(self.models_json()["routing"]["profiles"]["review-fast"]["routes"],
                         ["codex/gpt-6.2-sol/high"])
        self.assertEqual(self.models_json()["routing"]["profiles"]["review-fast"]["refusal_routes"],
                         ["claude/claude-sonnet-5-5/high", "antigravity/gemini-4-neon/high"])

        # First review dispatches on the overlay's normal route (verified at fake Orca).
        prior = commands.dispatch(self.repo, None, profile="review-fast", title="review 1", spec="Review it.")
        self.assertEqual(prior["route"], "codex/gpt-6.2-sol/high")
        self.assert_orca_received(prior["dispatch"], "codex/gpt-6.2-sol/high")
        # Provider refuses without a report; Orca stops the worker and Pod settles with --refused.
        orca_state = self.orca()
        orca_state["tasks"][prior["task"]]["status"] = "blocked"
        orca_state["workers"][prior["dispatch"]].update(workerState="stopped", dispatchStatus="failed")
        self.orca_file.write_text(json.dumps(orca_state))
        settled = commands.accept(self.repo, None, prior["assignment"], refused=True)
        self.assertEqual((settled["decision"], settled["void"], settled["refusal"]), ("refused", True, "provider_refusal"))

        # Next dispatch of that review routes automatically to the preserved refusal route with no exception flags.
        hop = commands.dispatch(self.repo, None, profile="review-fast", title="review 2", spec="Review after refusal.")
        self.assertEqual(hop["route"], "claude/claude-sonnet-5-5/high")
        self.assertEqual(hop["refusal_of"], {
            "assignment": prior["assignment"], "task": prior["task"], "dispatch": prior["dispatch"],
        })
        self.assert_orca_received(hop["dispatch"], "claude/claude-sonnet-5-5/high")

    def test_slice_b_review_family_overlay_replay_through_fake_orca(self):
        # 1. Put builders and reviews on Codex (item 10's "builders and reviews should also be on codex" step).
        self.assertEqual(self.run_models(
            "overlay", "set", "codex-only",
            "--profile", "build-fast=codex/gpt-6.2-sol/medium",
            "--profile", "review-fast=codex/gpt-6.1-terra/high codex/gpt-6.2-sol/high",
            "--words", "builders and reviews should also be on codex",
        )[0], 0)
        # Author the diff with Codex (OpenAI).
        self.dispatch_implement("build-fast", "codex change", "src/rf1.py", "codex/gpt-6.2-sol/medium")

        # Unpinned automatic review falls back to same-family without needing a review-family overlay.
        auto_dry = commands.dispatch(self.repo, None, role="review", dry_run=True)
        self.assertEqual((auto_dry["ok"], auto_dry["route"], auto_dry["review_independence"]),
                         (True, "codex/gpt-6.1-terra/high", "same_family_fallback"))

        # With a manual Pin on the author's family and no review-family overlay, review is refused with reviewer_same_family.
        self.assertEqual(self.run_models("--pin", "codex/gpt-6.1-terra/high")[0], 0)
        dry_refused = commands.dispatch(self.repo, None, role="review", dry_run=True)
        self.assertEqual((dry_refused["ok"], dry_refused["refused"]["code"]), (False, "reviewer_same_family"))
        self.refused("reviewer_same_family", commands.dispatch, self.repo, None,
                     role="review", title="blocked before overlay", spec="Review it.")

        # 2. Set review-family overlay for codex (the author's agent).
        ov_words = "builders and reviews should also be on codex"
        code, out, err = self.run_models(
            "overlay", "set", "codex-reviews",
            "--allow-same-family", "codex",
            "--words", ov_words,
            "--reason", "codex same-family window",
            "--source", "card-202",
        )
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("review-family", out)
        self.assertIn("codex", out)

        # Verify list, temporary block and --json show the review-family overlay with what, why, who, since, until.
        code, list_text, err = self.run_models("overlay", "list")
        self.assertEqual((code, err), (0, ""), list_text)
        self.assertIn("codex-reviews (review-family): allow same-family codex", list_text)
        self.assertIn(f"codex same-family window ({ov_words})", list_text)
        listed = self.overlay_list_json()
        rf_ov = next(ov for ov in listed["overlays"] if ov["name"] == "codex-reviews")
        self.assertEqual((rf_ov["kind"], rf_ov["change"], rf_ov["words"], rf_ov["reason"], rf_ov["source"],
                          rf_ov["scope"], rf_ov["until"]),
                         ("review-family", ["codex"], ov_words, "codex same-family window", "card-202", "host", "manual"))
        rf_temp = next(item for item in listed["temporary"] if item.get("name") == "codex-reviews")
        self.assertEqual(rf_temp["what"], "overlay codex-reviews (review-family): allow same-family codex")
        self.assertEqual(rf_temp["why"], f"codex same-family window ({ov_words})")
        self.assertTrue(rf_temp["who"])
        self.assertTrue(rf_temp["since"])
        self.assertEqual(rf_temp["until"], "manual")
        self.assertEqual(self.models_json()["temporary"], listed["temporary"])

        # 3. Review dispatches with NO per-dispatch --words; dry-run and real dispatch both pass and tag it.
        dry_ok = commands.dispatch(self.repo, None, role="review", dry_run=True)
        self.assertEqual((dry_ok["ok"], dry_ok["route"], dry_ok["review_independence"], dry_ok["review_family_overlay"]),
                         (True, "codex/gpt-6.1-terra/high", "same_provider", "codex-reviews"))

        rev = commands.dispatch(self.repo, None, role="review", title="review under overlay", spec="Review it.")
        self.assertEqual((rev["route"], rev["review_independence"], rev["review_family_overlay"]),
                         ("codex/gpt-6.1-terra/high", "same_provider", "codex-reviews"))
        self.assert_orca_received(rev["dispatch"], "codex/gpt-6.1-terra/high")
        # Tab title carries the exception flag `⚑ `, just like a --words exception.
        handle = self.orca()["workers"][rev["dispatch"]]["agentTerminalHandle"]
        title = self.orca()["titles"][handle]
        self.assertTrue(title.startswith("⚑ Reviewer (fast) │ "), title)

        # Recorded assignment carries review_family_overlay and review_exception shaped like --words.
        folded = state.fold(self.entries("widget"))
        row = folded.assignments[rev["assignment"]]
        self.assertEqual(row["review_family_overlay"], "codex-reviews")
        self.assertEqual(row["review_exception"], {
            "kind": "words",
            "words": ov_words,
            "review_family_overlay": "codex-reviews",
        })
        # pod status --json exposes review_family_overlay additively on assignment_records.
        st_doc = commands.status(self.repo, None, remote=False, typed=True)
        rec = next(item for item in st_doc["assignment_records"] if item["assignment"] == rev["assignment"])
        self.assertEqual(rec["review_family_overlay"], "codex-reviews")

        # End the review-family overlay BEFORE accept: accepted review fact STILL preserves review_family_overlay,
        # while any new review dispatch is refused again immediately.
        code, out, err = self.run_models("overlay", "end", "codex-reviews", "--words", "back to independent reviews")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("Same-family review refusal restored for codex", out)

        self.finish(rev["task"], {
            "outcome": "succeeded",
            "verdict": "fail",
            "findings": [{"path": "src/rf1.py", "required": True, "text": "needs fix"}],
            "summary": "found one issue",
        })
        accepted = commands.accept(self.repo, None, rev["assignment"])
        self.assertEqual((accepted["verdict"], accepted["review_independence"], accepted["review_family_overlay"]),
                         ("fail", "same_provider", "codex-reviews"))
        review_fact = [e for e in self.entries("widget") if e.get("fact") == "review"][-1]
        self.assertEqual(review_fact["review_family_overlay"], "codex-reviews")
        self.assertEqual(review_fact["review_independence"], "same_provider")

        # 4. After ending the overlay, the exact same review dispatch is refused again immediately.
        dry_after_end = commands.dispatch(self.repo, None, role="review", dry_run=True)
        self.assertEqual((dry_after_end["ok"], dry_after_end["refused"]["code"]), (False, "reviewer_same_family"))
        self.refused("reviewer_same_family", commands.dispatch, self.repo, None,
                     role="review", title="refused after end", spec="Review it.")

        # 5. Per-dispatch --words still works with NO review-family overlay (and records no review_family_overlay).
        manual_words = "Run this one review on Codex."
        manual_rev = commands.dispatch(self.repo, None, role="review", title="manual words review",
                                       spec="Review it.", words=manual_words)
        self.assertEqual((manual_rev["route"], manual_rev["review_independence"]),
                         ("codex/gpt-6.1-terra/high", "same_provider"))
        self.assertNotIn("review_family_overlay", manual_rev)
        self.assert_orca_received(manual_rev["dispatch"], "codex/gpt-6.1-terra/high")
        manual_row = state.fold(self.entries("widget")).assignments[manual_rev["assignment"]]
        self.assertEqual(manual_row["review_exception"], {"kind": "words", "words": manual_words})
        self.assertNotIn("review_family_overlay", manual_row)
        self.finish(manual_rev["task"], {"outcome": "succeeded", "verdict": "pass", "findings": [], "summary": "ok"})
        manual_acc = commands.accept(self.repo, None, manual_rev["assignment"])
        self.assertNotIn("review_family_overlay", manual_acc)
        manual_fact = [e for e in self.entries("widget") if e.get("fact") == "review"][-1]
        self.assertNotIn("review_family_overlay", manual_fact)

        # 6. Re-enable review-family overlay and verify review_cap, waivers and merge authorization are unaffected.
        self.assertEqual(self.run_models(
            "overlay", "set", "codex-reviews", "--allow-same-family", "codex", "--words", ov_words
        )[0], 0)
        # Waivers still require the person's --words (person_decides) even with review-family overlay active.
        self.refused("person_decides", commands.record, self.repo, None,
                     waive=f"{rev['assignment']}.1", why="tried to waive under overlay")
        # Merge authorization still requires the person's --words (person_decides) even with review-family overlay active.
        self.refused("person_decides", commands.record, self.repo, None, authorize=True)
        # Review cap (default 2) is unaffected: round 1 failed on first commit; fail round 2 on a second commit -> 3rd refuses with review_cap.
        self.dispatch_implement("build-fast", "second commit", "src/rf2.py", "codex/gpt-6.1-terra/high")
        rev2 = commands.dispatch(self.repo, None, role="review", title="round 2 under overlay", spec="Review round 2.")
        self.assertEqual(rev2["review_family_overlay"], "codex-reviews")
        self.finish(rev2["task"], {
            "outcome": "succeeded",
            "verdict": "fail",
            "findings": [{"path": "src/rf2.py", "required": True, "text": "still wrong"}],
            "summary": "round 2 fail",
        })
        commands.accept(self.repo, None, rev2["assignment"])
        self.refused("review_cap", commands.dispatch, self.repo, None,
                     role="review", title="round 3 blocked by cap", spec="Review round 3.")

    def test_review_family_overlay_lost_reply_retry_and_per_dispatch_words_coexistence(self):
        self.assertEqual(self.run_models(
            "overlay", "set", "codex-only",
            "--profile", "build-fast=codex/gpt-6.2-sol/medium",
            "--profile", "review-fast=codex/gpt-6.1-terra/high",
            "--words", "codex only",
        )[0], 0)
        self.dispatch_implement("build-fast", "codex change", "src/retry_rf.py", "codex/gpt-6.2-sol/medium")
        self.assertEqual(self.run_models("--pin", "codex/gpt-6.1-terra/high")[0], 0)
        self.assertEqual(self.run_models(
            "overlay", "set", "codex-reviews",
            "--allow-same-family", "codex",
            "--words", "codex may review codex",
        )[0], 0)

        # Per-dispatch --words still works even while a review-family overlay is active (records per-dispatch words).
        explicit = commands.dispatch(self.repo, None, role="review", title="explicit words",
                                     spec="Review.", words="Explicit override words.")
        self.assertNotIn("review_family_overlay", explicit)
        explicit_row = state.fold(self.entries("widget")).assignments[explicit["assignment"]]
        self.assertEqual(explicit_row["review_exception"], {"kind": "words", "words": "Explicit override words."})
        self.assertNotIn("review_family_overlay", explicit_row)

        # Lost start reply + --retry preserves review_family_overlay and `⚑ ` tab flag even after overlay ends.
        self.set_orca(lose_reply=True)
        err = self.refused("orca_unknown", commands.dispatch, self.repo, None,
                           role="review", title="lost reply review", spec="Review.")
        self.assertIn("--retry ", err.fix)
        ident = err.fix.split("--retry ", 1)[1].split(";")[0].strip().strip("`")
        self.set_orca(lose_reply=False)
        self.assertEqual(self.run_models("overlay", "end", "codex-reviews", "--words", "end before retry")[0], 0)
        recovered = commands.dispatch(self.repo, None, retry=ident)
        self.assertEqual(recovered["review_family_overlay"], "codex-reviews")
        self.assertEqual(recovered["review_independence"], "same_provider")
        handle = self.orca()["workers"][recovered["dispatch"]]["agentTerminalHandle"]
        title = self.orca()["titles"][handle]
        self.assertTrue(title.startswith("⚑ Reviewer (fast) │ "), title)

    def test_slice_c_objective_exception_beats_host_and_ends_on_deliver_with_one_notice(self):
        # Director has a Run on term_director; two open objectives run in parallel.
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        commands.open_(self.repo, text="Lane 686", objective="issue-686", criteria=["lane 686 done"])
        commands.open_(self.repo, text="Other lane", objective="other-lane", criteria=["other done"])

        # Host overlay: codex-first on build-fast; objective overlay: issue-686 builders on Claude Sonnet.
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            self.assertEqual(self.run_models(
                "overlay", "set", "codex-first",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium",
                "--words", "Codex first host-wide",
            )[0], 0)
            code, out, err = self.run_models(
                "overlay", "set", "fix-686",
                "--profile", "build-fast=claude/claude-sonnet-5-5/high",
                "--scope", "objective:issue-686",
                "--words", "issue 686 builders on Claude Sonnet",
                "--json",
            )
        self.assertEqual((code, err), (0, ""), out)
        ov_doc = json.loads(out)["overlay"]
        self.assertEqual(
            (ov_doc["scope"], ov_doc["until"], ov_doc["set_run"], ov_doc["set_handle"]),
            ("objective:issue-686", "closed:objective:issue-686", director_run, "term_director"),
        )

        # Host-scope views stay host-effective, while overlays & temporary show fix-686 with its objective scope.
        models_doc = self.models_json()
        self.assertEqual(models_doc["profiles"]["build-fast"],
                         "implement codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium")
        self.assertEqual(models_doc["routing"]["profiles"]["build-fast"]["routes"][0], "codex/gpt-6.2-sol/medium")
        self.assertEqual(
            [(ov["name"], ov["scope"]) for ov in models_doc["overlays"]],
            [("codex-first", "host"), ("fix-686", "objective:issue-686")],
        )
        self.assertEqual(
            [(item["name"], item["scope"], item["until"]) for item in models_doc["temporary"]],
            [("codex-first", "host", "manual"), ("fix-686", "objective:issue-686", "closed:objective:issue-686")],
        )

        # While active: issue-686 beats host overlay (uses Claude Sonnet); other-lane uses host overlay (Codex).
        dry_686 = commands.dispatch(self.repo, "issue-686", profile="build-fast", dry_run=True)
        dry_other = commands.dispatch(self.repo, "other-lane", profile="build-fast", dry_run=True)
        self.assertEqual((dry_686["ok"], dry_686["route"]), (True, "claude/claude-sonnet-5-5/high"))
        self.assertEqual((dry_other["ok"], dry_other["route"]), (True, "codex/gpt-6.2-sol/medium"))

        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_686"):
            w686 = commands.dispatch(self.repo, "issue-686", profile="build-fast",
                                     title="build 686", spec="Build 686.", paths_=["src/s686.py"])
            self.assertEqual(w686["route"], "claude/claude-sonnet-5-5/high")
            self.assert_orca_received(w686["dispatch"], "claude/claude-sonnet-5-5/high")
            c686 = self.commit({"src/s686.py": "686\n"}, "686 change")
            self.finish(w686["task"], {"outcome": "succeeded", "commit": c686, "summary": "done"})
            acc686 = commands.accept(self.repo, "issue-686", w686["assignment"], integrated=c686)

        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_other"):
            wother = commands.dispatch(self.repo, "other-lane", profile="build-fast",
                                       title="build other", spec="Build other.", paths_=["src/other.py"])
            self.assertEqual(wother["route"], "codex/gpt-6.2-sol/medium")
            self.assert_orca_received(wother["dispatch"], "codex/gpt-6.2-sol/medium")
            cother = self.commit({"src/other.py": "other\n"}, "other change")
            self.finish(wother["task"], {"outcome": "succeeded", "commit": cother, "summary": "done"})
            commands.accept(self.repo, "other-lane", wother["assignment"], integrated=cother)

        # Deliver issue-686 (after reminting Director's handle via run-use to verify #393 terminal-addressed routing).
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director_new"):
            orca.run_use(director_run)
        self.pull_request(number=686, head=cother)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_686"):
            commands.record(self.repo, "issue-686", pr=686, met=["c1"], facts=[str(acc686["facts"][0])],
                            authorize=True, words="ship 686")
            delivered = gate.deliver(self.repo, "issue-686")
        self.assertEqual(delivered["state"], "closed")

        # fix-686 is removed, recorded in ended_overlays with ended_by="pod", and ONE notice went to Director's Run.
        loaded = routefile.load_raw(self.config_path)
        self.assertEqual([ov.name for ov in loaded.overlays], ["codex-first"])
        self.assertEqual(len(loaded.ended_overlays), 1)
        ended = loaded.ended_overlays[0]
        self.assertEqual(
            (ended.name, ended.ended_by, ended.ended_reason, ended.ended_words),
            ("fix-686", "pod", "objective issue-686 closed", "auto: closed:objective:issue-686"),
        )
        mail = self.orca().get("run_mail", [])
        self.assertEqual(mail, [{
            "to": f"run:{director_run}",
            "subject": "Overlay fix-686 ended",
            "body": "overlay fix-686 ended (objective issue-686 closed); overlay codex-first applies",
        }])

        # Follow-up commands see codex-first still active and send NO duplicate notice.
        self.assertEqual([ov["name"] for ov in self.models_json()["overlays"]], ["codex-first"])
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_other"):
            dry_after = commands.dispatch(self.repo, "other-lane", profile="build-fast", dry_run=True)
        self.assertEqual((dry_after["ok"], dry_after["route"]), (True, "codex/gpt-6.2-sol/medium"))
        self.assertEqual(len(self.orca().get("run_mail", [])), 1)
        self.assertEqual(self.orca().get("wake_attempts"), 1)

        # Now end host overlay codex-first and test an objective overlay returning to base routes on delivery.
        self.assertEqual(self.run_models("overlay", "end", "codex-first", "--words", "back to base")[0], 0)
        commands.open_(self.repo, text="Lane 687", objective="issue-687", criteria=["lane 687 done"])
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director_new"):
            self.assertEqual(self.run_models(
                "overlay", "set", "fix-687",
                "--profile", "build-fast=claude/claude-sonnet-5-5/high",
                "--scope", "objective:issue-687",
                "--words", "687 on sonnet",
            )[0], 0)
        self.assertEqual(commands.dispatch(self.repo, "issue-687", profile="build-fast", dry_run=True)["route"],
                         "claude/claude-sonnet-5-5/high")
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_other"):
            self.assertEqual(commands.dispatch(self.repo, "other-lane", profile="build-fast", dry_run=True)["route"],
                             "antigravity/gemini-4-neon/medium")
        c687 = self.commit({"src/s687.py": "687\n"}, "687 change")
        self.pull_request(number=687, head=c687)
        commands.record(self.repo, "issue-687", pr=687, met=["c1"], why="verified", authorize=True, words="ship 687")
        self.assertEqual(gate.deliver(self.repo, "issue-687")["state"], "closed")
        self.assertEqual(self.overlay_list_json()["overlays"], [])
        self.assertEqual(self.orca()["run_mail"][-1], {
            "to": f"run:{director_run}",
            "subject": "Overlay fix-687 ended",
            "body": "overlay fix-687 ended (objective issue-687 closed); base routes apply",
        })
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_other"):
            self.assertEqual(commands.dispatch(self.repo, "other-lane", profile="build-fast", dry_run=True)["route"],
                             "antigravity/gemini-4-neon/medium")

    def test_slice_c_racing_commands_end_and_notify_once(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        commands.open_(self.repo, text="Race obj", objective="race-obj", criteria=["done"], delivery=False)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            self.assertEqual(self.run_models(
                "overlay", "set", "race-ov",
                "--profile", "build-fast=claude/claude-sonnet-5-5/high",
                "--scope", "objective:race-obj",
                "--words", "race test",
            )[0], 0)
        # Close race-obj directly in its log so race-ov is still active when two commands race to evaluate it.
        with log.writer(log.path("acme--widgets", "race-obj")) as writer:
            writer.append({"kind": "criterion", "id": "c1", "state": "met", "facts": []})

        barrier = threading.Barrier(2)
        real_end_locked = overlays._end_due_locked

        def synchronized_end_locked(path, *, now=None):
            barrier.wait(timeout=5)
            return real_end_locked(path, now=now)

        results: list[routefile.Preferences] = []
        errors: list[BaseException] = []

        def worker():
            try:
                results.append(overlays.evaluate(path=self.config_path))
            except BaseException as exc:
                errors.append(exc)

        with patch.object(overlays, "_end_due_locked", side_effect=synchronized_end_locked):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        for prefs in results:
            self.assertEqual(prefs.overlays, [])
        reloaded = routefile.load_raw(self.config_path)
        self.assertEqual(reloaded.overlays, [])
        self.assertEqual(len(reloaded.ended_overlays), 1)
        self.assertEqual(reloaded.ended_overlays[0].name, "race-ov")
        self.assertEqual(reloaded.ended_overlays[0].ended_by, "pod")
        self.assertEqual(reloaded.ended_overlays[0].ended_reason, "objective race-obj closed")
        self.assertEqual(reloaded.ended_overlays[0].ended_words, "auto: closed:objective:race-obj")
        self.assertEqual(self.orca().get("run_mail", []), [{
            "to": f"run:{director_run}",
            "subject": "Overlay race-ov ended",
            "body": "overlay race-ov ended (objective race-obj closed); base routes apply",
        }])
        self.assertEqual(self.orca().get("wake_attempts"), 1)
        self.assertEqual(len(self.orca().get("wake_requests", [])), 1)

    def test_slice_c_objective_scoped_review_family_overlay_works_only_in_its_objective_and_ends_on_drop(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        commands.open_(self.repo, text="RF one", objective="obj-rf", criteria=["done"])
        commands.open_(self.repo, text="RF two", objective="obj-other", criteria=["done"])

        # Host puts build-fast and review-fast on Codex; objective-scoped review-family allows Codex ONLY for obj-rf.
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            self.assertEqual(self.run_models(
                "overlay", "set", "codex-only",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--profile", "review-fast=codex/gpt-6.1-terra/high",
                "--words", "codex profiles",
            )[0], 0)
            code, out, err = self.run_models(
                "overlay", "set", "rf-only",
                "--allow-same-family", "codex",
                "--scope", "objective:obj-rf",
                "--words", "allow codex reviews on obj-rf",
                "--json",
            )
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(json.loads(out)["overlay"]["until"], "closed:objective:obj-rf")

        # Author Codex commits on both objectives, then Pin Codex so review-family overlay governs same-family Pin.
        for obj_id, handle, path in (("obj-rf", "term_rf", "src/rf_a.py"), ("obj-other", "term_rf_b", "src/rf_b.py")):
            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=handle):
                w = commands.dispatch(self.repo, obj_id, profile="build-fast", title=f"impl {obj_id}",
                                      spec="Implement.", paths_=[path])
                commit = self.commit({path: f"{obj_id}\n"}, obj_id)
                self.finish(w["task"], {"outcome": "succeeded", "commit": commit, "summary": "done"})
                commands.accept(self.repo, obj_id, w["assignment"], integrated=commit)
        self.assertEqual(self.run_models("--pin", "codex/gpt-6.1-terra/high")[0], 0)

        # obj-rf review passes without per-dispatch --words; obj-other review is refused with reviewer_same_family.
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_rf"):
            rev = commands.dispatch(self.repo, "obj-rf", role="review", title="review obj-rf", spec="Review it.")
            self.assertEqual((rev["route"], rev["review_independence"], rev["review_family_overlay"]),
                             ("codex/gpt-6.1-terra/high", "same_provider", "rf-only"))
            self.assert_orca_received(rev["dispatch"], "codex/gpt-6.1-terra/high")
            handle = self.orca()["workers"][rev["dispatch"]]["agentTerminalHandle"]
            self.assertTrue(self.orca()["titles"][handle].startswith("⚑ Reviewer (fast) │ "))

        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_rf_b"):
            dry_other = commands.dispatch(self.repo, "obj-other", role="review", dry_run=True)
            self.assertEqual((dry_other["ok"], dry_other["refused"]["code"]), (False, "reviewer_same_family"))
            self.refused("reviewer_same_family", commands.dispatch, self.repo, "obj-other",
                         role="review", title="blocked other", spec="Review it.")

        # Dropping obj-rf immediately auto-ends rf-only with one notice.
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_rf"):
            commands.drop(self.repo, "obj-rf", why="cancelled")
        loaded = routefile.load_raw(self.config_path)
        self.assertEqual([ov.name for ov in loaded.overlays], ["codex-only"])
        self.assertEqual(loaded.ended_overlays[-1].name, "rf-only")
        self.assertEqual(loaded.ended_overlays[-1].ended_by, "pod")
        self.assertEqual(loaded.ended_overlays[-1].ended_reason, "objective obj-rf closed")
        self.assertEqual(self.orca().get("run_mail", []), [{
            "to": f"run:{director_run}",
            "subject": "Overlay rf-only ended",
            "body": "overlay rf-only ended (objective obj-rf closed); base routes apply",
        }])

    def test_slice_c_evaluation_points_and_dispatched_coordinator_notice(self):
        # Verify each read/closure evaluation point (dispatch, accept, status, models, record) ends a closed overlay once,
        # including when triggered from a dispatched worker in a different Run (the #393 terminal-addressed path).
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        # Create a nested worker terminal in widget's Run to prove cross-run terminal-addressed notification works.
        parent = commands.dispatch(self.repo, "widget", profile="build-fast", title="parent",
                                   spec="Work.", paths_=["src/ev0.py"])
        nested_sender = self.orca()["workers"][parent["dispatch"]]["agentTerminalHandle"]

        def setup_closed(obj_id: str, ov_name: str, *, close_directly: bool = True) -> None:
            commands.open_(self.repo, text=obj_id, objective=obj_id, criteria=["done"], delivery=False)
            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
                self.assertEqual(self.run_models(
                    "overlay", "set", ov_name,
                    "--profile", "build-fast=claude/claude-sonnet-5-5/high",
                    "--scope", f"objective:{obj_id}",
                    "--words", f"for {obj_id}",
                )[0], 0)
            if close_directly:
                with log.writer(log.path("acme--widgets", obj_id)) as writer:
                    writer.append({"kind": "criterion", "id": "c1", "state": "met", "facts": []})

        # 1. Trigger via `pod dispatch --dry-run` from nested_sender (a dispatched worker coordinating its own objective).
        commands.open_(self.repo, text="Nested obj", objective="nested-obj", criteria=["done"])
        setup_closed("ev-dispatch", "ov-dispatch")
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=nested_sender):
            # Prove direct run: send would fail with dispatch_run_mismatch, whereas #393 terminal-addressed succeeds.
            self.refused("dispatch_run_mismatch", orca.call, "orchestration", "send",
                         "--environment", "local", "--to", f"run:{director_run}", "--type", "handoff",
                         "--retry-request", "direct-run-check", "--subject", "Direct", "--body", "Check")
            dry = commands.dispatch(self.repo, "nested-obj", profile="build-fast", dry_run=True)
        self.assertEqual(dry["route"], "antigravity/gemini-4-neon/medium")
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 1)
        self.assertEqual(self.orca()["run_mail"][-1]["to"], f"run:{director_run}")
        self.assertIn("overlay ov-dispatch ended (objective ev-dispatch closed); base routes apply",
                      self.orca()["run_mail"][-1]["body"])

        # 2. Trigger via `pod accept` (for an implement assignment on widget).
        setup_closed("ev-accept", "ov-accept")
        c1 = self.commit({"src/ev0.py": "done\n"}, "ev0")
        self.finish(parent["task"], {"outcome": "succeeded", "commit": c1, "summary": "done"})
        commands.accept(self.repo, "widget", parent["assignment"], integrated=c1)
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 2)
        self.assertIn("overlay ov-accept ended (objective ev-accept closed); base routes apply",
                      self.orca()["run_mail"][-1]["body"])

        # 3. Trigger via `pod status`.
        setup_closed("ev-status", "ov-status")
        commands.status(self.repo, "widget", remote=False)
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 3)
        self.assertIn("overlay ov-status ended (objective ev-status closed); base routes apply",
                      self.orca()["run_mail"][-1]["body"])

        # 4. Trigger via `pod models --json`.
        setup_closed("ev-models", "ov-models")
        self.assertEqual(self.models_json()["overlays"], [])
        self.assertEqual(len(self.orca()["run_mail"]), 4)
        self.assertIn("overlay ov-models ended (objective ev-models closed); base routes apply",
                      self.orca()["run_mail"][-1]["body"])

        # 5. Trigger via `pod record --met` closing a --no-delivery objective.
        setup_closed("ev-record", "ov-record", close_directly=False)
        commands.record(self.repo, "ev-record", met=["c1"], why="verified")
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 5)
        self.assertIn("overlay ov-record ended (objective ev-record closed); base routes apply",
                      self.orca()["run_mail"][-1]["body"])

        # 6. Setter had no Run yet at set time (set_run=None, set_handle recorded), then later bound a Run:
        # auto-end still notifies that Run via set_handle.
        commands.open_(self.repo, text="Late run obj", objective="late-run", criteria=["done"], delivery=False)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_late"):
            code, out, err = self.run_models(
                "overlay", "set", "ov-late",
                "--profile", "build-fast=claude/claude-sonnet-5-5/high",
                "--scope", "objective:late-run",
                "--words", "before run exists",
                "--json",
            )
            self.assertEqual((code, err), (0, ""), out)
            ov_late = json.loads(out)["overlay"]
            self.assertEqual((ov_late["set_run"], ov_late["set_handle"]), (None, "term_late"))
            late_run = orca.run_create("Late Run")
        commands.record(self.repo, "late-run", met=["c1"], why="done")
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 6)
        self.assertEqual(self.orca()["run_mail"][-1], {
            "to": f"run:{late_run}",
            "subject": "Overlay ov-late ended",
            "body": "overlay ov-late ended (objective late-run closed); base routes apply",
        })

    def test_pending_notice_survives_crash_retries_on_failure_and_recovers_without_duplicate(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")

        def setup_closed(obj_id: str, ov_name: str) -> None:
            commands.open_(self.repo, text=obj_id, objective=obj_id, criteria=["done"], delivery=False)
            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
                self.assertEqual(self.run_models(
                    "overlay", "set", ov_name,
                    "--profile", "build-fast=claude/claude-sonnet-5-5/high",
                    "--scope", f"objective:{obj_id}",
                    "--words", f"for {obj_id}",
                )[0], 0)
            with log.writer(log.path("acme--widgets", obj_id)) as writer:
                writer.append({"kind": "criterion", "id": "c1", "state": "met", "facts": []})

        # 1. Simulated crash right after ending in config.yaml (before flush runs): notice is persisted in state home,
        # not config.yaml, and a later command delivers it exactly once with recover=True.
        setup_closed("crash-obj", "ov-crash")
        result, ended = overlays._end_due_locked(self.config_path)
        self.assertEqual(result.overlays, [])
        self.assertEqual(len(ended), 1)
        self.assertEqual(self.orca().get("run_mail", []), [])
        notice_path = overlays.notice_file()
        self.assertTrue(notice_path.is_file())
        stored = json.loads(notice_path.read_text())["pending"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(
            (stored[0]["name"], stored[0]["set_run"], stored[0]["set_handle"], stored[0]["reason"]),
            ("ov-crash", director_run, "term_director", "objective crash-obj closed"),
        )
        self.assertTrue(stored[0]["request"])
        self.assertNotIn("overlay-end-notices", self.config_path.read_text())

        # Later read command flushes the persisted pending notice with recover=True, delivers once, and clears it.
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            cli.execute(cli.parser().parse_args(["config", "--json"]), self.repo)
        self.assertEqual(err_buf.getvalue(), "")
        self.assertEqual(self.orca().get("run_mail", []), [{
            "to": f"run:{director_run}",
            "subject": "Overlay ov-crash ended",
            "body": "overlay ov-crash ended (objective crash-obj closed); base routes apply",
        }])
        self.assertEqual(json.loads(notice_path.read_text())["pending"], [])

        # With nothing pending, a subsequent evaluation makes ZERO Orca calls.
        with patch.object(orca, "call", wraps=orca.call) as native_call:
            overlays.evaluate(path=self.config_path)
            native_call.assert_not_called()

        # 2. Failed send (wake_refuses=True) keeps the notice pending silently; next command retries and succeeds.
        setup_closed("fail-obj", "ov-fail")
        self.set_orca(wake_refuses=True)
        code, out, err = self.run_models("overlay", "list", "--json")
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(json.loads(out)["overlays"], [])
        self.assertEqual(len(self.orca().get("run_mail", [])), 1)
        self.assertEqual([row["name"] for row in json.loads(notice_path.read_text())["pending"]], ["ov-fail"])

        self.set_orca(wake_refuses=False)
        code, out, err = self.run_models("--json")
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(len(self.orca().get("run_mail", [])), 2)
        self.assertIn("ov-fail", self.orca()["run_mail"][-1]["body"])
        self.assertEqual(json.loads(notice_path.read_text())["pending"], [])

        # 3. Lost send reply (lose_wake_reply=True): notice stays pending; next command reads Orca's completed
        # receipt via recover=True without sending a duplicate message.
        setup_closed("lost-obj", "ov-lost")
        attempts_before = self.orca().get("wake_attempts", 0)
        self.set_orca(lose_wake_reply=True)
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            overlays.evaluate(path=self.config_path)
        self.assertEqual(err_buf.getvalue(), "")
        self.assertEqual(self.orca().get("wake_attempts"), attempts_before + 1)
        self.assertEqual(len(self.orca().get("run_mail", [])), 3)
        self.assertEqual([row["name"] for row in json.loads(notice_path.read_text())["pending"]], ["ov-lost"])

        with contextlib.redirect_stderr(err_buf):
            overlays.evaluate(path=self.config_path)
        self.assertEqual(err_buf.getvalue(), "")
        self.assertEqual(self.orca().get("wake_attempts"), attempts_before + 1)
        self.assertEqual(len(self.orca().get("run_mail", [])), 3)
        self.assertEqual(json.loads(notice_path.read_text())["pending"], [])

        # 4. Vanished Run (run_not_found) drops the pending notice without stderr; next evaluate makes no Orca calls.
        overlays._record_pending_notices([{
            "at": time.time(),
            "body": "overlay ov-gone ended (objective gone-obj closed); base routes apply",
            "name": "ov-gone",
            "reason": "objective gone-obj closed",
            "request": "req-gone-1",
            "set_handle": "term_gone",
            "set_run": "run_does_not_exist",
            "subject": "Overlay ov-gone ended",
        }])
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            overlays.evaluate(path=self.config_path)
        self.assertEqual(err_buf.getvalue(), "")
        self.assertEqual(json.loads(notice_path.read_text())["pending"], [])
        with patch.object(orca, "call", wraps=orca.call) as native_call:
            overlays.evaluate(path=self.config_path)
            native_call.assert_not_called()

        # 5. TTL pruning (>24h) removes stale entries without calling Orca, and >100 committed notices are NOT dropped.
        stale = {
            "at": time.time() - overlays.NOTICE_TTL_SECONDS - 10,
            "body": "stale",
            "name": "ov-stale",
            "reason": "objective stale closed",
            "request": "req-stale",
            "set_handle": "term_director",
            "set_run": director_run,
            "subject": "Overlay ov-stale ended",
        }
        notice_path.write_text(json.dumps({"pending": [stale]}))
        with patch.object(orca, "call", wraps=orca.call) as native_call:
            overlays.evaluate(path=self.config_path)
            native_call.assert_not_called()
        self.assertEqual(json.loads(notice_path.read_text())["pending"], [])

        now = time.time()
        many = [{
            "at": now,
            "body": f"body {i}",
            "name": f"ov-{i}",
            "reason": f"objective o-{i} closed",
            "request": f"req-bound-{i}",
            "set_handle": "term_director",
            "set_run": director_run,
            "subject": f"Overlay ov-{i} ended",
        } for i in range(115)]
        overlays._record_pending_notices(many)
        kept = json.loads(notice_path.read_text())["pending"]
        self.assertEqual(len(kept), 115)
        self.assertEqual(kept[0]["request"], "req-bound-0")
        self.assertEqual(kept[-1]["request"], "req-bound-114")
        notice_path.write_text(json.dumps({"pending": []}))

    def test_unwritable_config_dir_derives_ended_in_memory_without_stderr_until_writable(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        commands.open_(self.repo, text="RO obj", objective="ro-obj", criteria=["done"], delivery=False)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            self.assertEqual(self.run_models(
                "overlay", "set", "fix-ro",
                "--profile", "build-fast=claude/claude-sonnet-5-5/high",
                "--scope", "objective:ro-obj",
                "--until", "closed:objective:ro-obj",
                "--words", "ro test",
            )[0], 0)
        # Close ro-obj directly so fix-ro is due to end.
        with log.writer(log.path("acme--widgets", "ro-obj")) as writer:
            writer.append({"kind": "criterion", "id": "c1", "state": "met", "facts": []})
        before_bytes = self.config_path.read_bytes()

        config_dir = self.config_path.parent
        lock_path = config_dir / ".config.lock"
        if lock_path.exists():
            lock_path.chmod(0o400)
        config_dir.chmod(0o500)
        try:
            # 1. Routing (dispatch dry-run) derives fix-ro as ended and uses base route, with zero stderr.
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                dry = commands.dispatch(self.repo, "ro-obj", profile="build-fast", dry_run=True)
            self.assertEqual(err_buf.getvalue(), "")
            self.assertEqual((dry["ok"], dry["route"]), (True, "antigravity/gemini-4-neon/medium"))

            # 2. pod models --json treats fix-ro as ended, surfaces a note, and writes nothing to stderr.
            code, out, err = self.run_models("--json")
            self.assertEqual((code, err), (0, ""), out)
            models_doc = json.loads(out)
            self.assertEqual(models_doc["overlays"], [])
            self.assertEqual(models_doc["temporary"], [])
            self.assertTrue(any("fix-ro" in note for note in models_doc.get("notes", [])))

            # 3. pod models overlay list --json treats fix-ro as ended, zero stderr.
            code, out, err = self.run_models("overlay", "list", "--json")
            self.assertEqual((code, err), (0, ""), out)
            list_doc = json.loads(out)
            self.assertEqual(list_doc["overlays"], [])
            self.assertEqual(list_doc["temporary"], [])
            self.assertTrue(any("fix-ro" in note for note in list_doc.get("notes", [])))

            # 4. view.build() (used by curses TUI) writes zero stderr and sees fix-ro ended in memory.
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                built = models_view.build()
            self.assertEqual(err_buf.getvalue(), "")
            self.assertEqual(built.preferences.overlays, [])
            self.assertTrue(any("fix-ro" in note for note in built.notes))
            self.assertTrue(any("fix-ro" in line for line in built.header()))

            # 5. pod models status --json and pod config --json stay free of stderr and keep their schemas.
            code, out, err = self.run_models("status", "--json")
            self.assertEqual((code, err), (0, ""), out)
            self.assertNotIn("notes", json.loads(out)["status"]["preferences"])
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                cfg_doc = cli.execute(cli.parser().parse_args(["config", "--json"]), self.repo)
            self.assertEqual(err_buf.getvalue(), "")
            self.assertNotIn("notes", cfg_doc)

            # Config file was not modified and no notice was sent yet.
            self.assertEqual(self.config_path.read_bytes(), before_bytes)
            self.assertEqual(self.orca().get("run_mail", []), [])
        finally:
            config_dir.chmod(0o700)
            if lock_path.exists():
                lock_path.chmod(0o600)

        # Lock failure also derives ended in memory without stderr or writing.
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf), patch.object(fcntl, "flock", side_effect=OSError("lock busy")):
            lock_notes: list[str] = []
            derived = overlays.evaluate(path=self.config_path, notes=lock_notes)
        self.assertEqual(err_buf.getvalue(), "")
        self.assertEqual(derived.overlays, [])
        self.assertTrue(any("fix-ro" in note for note in lock_notes))
        self.assertEqual(self.config_path.read_bytes(), before_bytes)

        # A later writable command performs the real end and delivers ONE notice.
        code, out, err = self.run_models("overlay", "list", "--json")
        self.assertEqual((code, err), (0, ""), out)
        after_doc = json.loads(out)
        self.assertEqual(after_doc["overlays"], [])
        self.assertNotIn("notes", after_doc)
        reloaded = routefile.load_raw(self.config_path)
        self.assertEqual(reloaded.overlays, [])
        self.assertEqual(reloaded.ended_overlays[-1].name, "fix-ro")
        self.assertEqual(reloaded.ended_overlays[-1].ended_by, "pod")
        self.assertEqual(self.orca().get("run_mail", []), [{
            "to": f"run:{director_run}",
            "subject": "Overlay fix-ro ended",
            "body": "overlay fix-ro ended (objective ro-obj closed); base routes apply",
        }])

    def test_setter_identity_ignores_fake_orca_state_and_delivery_fallbacks_and_run_current_shape(self):
        # a8.1: run_current() passes no timeout kwarg unless explicitly supplied.
        with patch.object(orca, "call", wraps=orca.call) as native_call:
            orca.run_current()
            native_call.assert_called_once_with("orchestration", "run-current")
        with patch.object(orca, "call", wraps=orca.call) as native_call:
            orca.run_current(timeout=15)
            native_call.assert_called_once_with("orchestration", "run-current", timeout=15)

        # a8.4: production code does not inspect FAKE_ORCA_STATE; plain non-Orca caller skips run_current().
        self.assertNotIn("FAKE_ORCA_STATE", overlays._ORCA_CALLER_ENV)
        self.assertTrue(os.environ.get("FAKE_ORCA_STATE"))
        with (patch.dict(os.environ, {}, clear=False),
              patch.object(orca, "run_current", wraps=orca.run_current) as rc):
            for var in ("ORCA_TERMINAL_HANDLE", "ORCA_AGENT_SESSION_ID", "ORCA_PANE_KEY"):
                os.environ.pop(var, None)
            self.assertEqual(overlays.setter_orca_identity(), (None, None))
            rc.assert_not_called()

        # a8.5 (1): when capacity_recipient returns run:ID, try set_handle first before run:ID.
        entry = {
            "at": time.time(),
            "body": "overlay ov-fb ended (objective fb-obj closed); base routes apply",
            "name": "ov-fb",
            "reason": "objective fb-obj closed",
            "request": "req-fb-1",
            "set_handle": "term_recorded",
            "set_run": "run_fb",
            "subject": "Overlay ov-fb ended",
        }
        seen_recipients: list[str] = []

        def fake_notify_succeeds_on_handle(run, recipient, request, *, subject, body, recover=False):
            self.assertTrue(recover)
            seen_recipients.append(recipient)
            return True

        with (patch.object(orca, "capacity_recipient", return_value="run:run_fb"),
              patch.object(orca, "notify_run", side_effect=fake_notify_succeeds_on_handle)):
            self.assertEqual(overlays._deliver_notice(entry), "done")
        self.assertEqual(seen_recipients, ["term_recorded"])

        # If set_handle fails with terminal_not_found, fall back to run:ID.
        seen_recipients.clear()

        def fake_notify_falls_back_to_run(run, recipient, request, *, subject, body, recover=False):
            self.assertTrue(recover)
            seen_recipients.append(recipient)
            if recipient == "term_recorded":
                raise PodError("terminal_not_found", "no such terminal")
            return True

        with (patch.object(orca, "capacity_recipient", return_value="run:run_fb"),
              patch.object(orca, "notify_run", side_effect=fake_notify_falls_back_to_run)):
            self.assertEqual(overlays._deliver_notice(entry), "done")
        self.assertEqual(seen_recipients, ["term_recorded", "run:run_fb"])

        # a8.5 (2): when capacity_recipient fails with orca_unavailable, do NOT call notify_run at all.
        overlays._record_pending_notices([entry])
        err_buf = io.StringIO()
        with (contextlib.redirect_stderr(err_buf),
              patch.object(orca, "capacity_recipient", side_effect=PodError("orca_unavailable", "no orca")),
              patch.object(orca, "notify_run") as notify_mock):
            overlays.evaluate(path=self.config_path)
            notify_mock.assert_not_called()
        self.assertEqual(err_buf.getvalue(), "")
        self.assertEqual([row["request"] for row in json.loads(overlays.notice_file().read_text())["pending"]],
                         ["req-fb-1"])
        overlays.notice_file().write_text(json.dumps({"pending": []}))

    def test_slice_d_time_expiry_routes_then_expires_once_with_one_notice(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        t_before = datetime(2026, 12, 11, 13, 59, 59, tzinfo=timezone.utc)
        t_expired = datetime(2026, 12, 11, 14, 0, 0, tzinfo=timezone.utc)
        t_after = datetime(2026, 12, 11, 14, 5, 0, tzinfo=timezone.utc)

        # Set a timed overlay with a non-UTC offset; stored normalized as UTC Z.
        with patch.object(overlays, "now_utc", return_value=t0), patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            code, out, err = self.run_models(
                "overlay", "set", "timed-codex",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium",
                "--until", "time:2026-12-11T22:00:00+08:00",
                "--words", "Codex until 22:00 China time",
                "--reason", "peak window",
                "--json",
            )
        self.assertEqual((code, err), (0, ""), out)
        ov_doc = json.loads(out)["overlay"]
        self.assertEqual(ov_doc["until"], "time:2026-12-11T14:00:00Z")
        self.assertEqual((ov_doc["set_run"], ov_doc["set_handle"]), (director_run, "term_director"))

        # Before expiry: routes via overlay and sends no notice.
        with patch.object(overlays, "now_utc", return_value=t_before):
            models_doc = self.models_json()
            self.assertEqual([ov["name"] for ov in models_doc["overlays"]], ["timed-codex"])
            self.assertEqual(models_doc["overlays"][0]["until"], "time:2026-12-11T14:00:00Z")
            self.assertEqual(models_doc["temporary"][0]["until"], "time:2026-12-11T14:00:00Z")
            self.dispatch_implement("build-fast", "before expiry", "src/t1.py", "codex/gpt-6.2-sol/medium")
            self.assertEqual(self.orca().get("run_mail", []), [])

        # Clock reaches/passes expiry: first config-reading command ends it once, base routes apply, ONE notice.
        with patch.object(overlays, "now_utc", return_value=t_expired):
            self.dispatch_implement("build-fast", "after expiry", "src/t2.py", "antigravity/gemini-4-neon/medium")
        loaded = routefile.load_raw(self.config_path)
        self.assertEqual(loaded.overlays, [])
        self.assertEqual(len(loaded.ended_overlays), 1)
        ended = loaded.ended_overlays[0]
        self.assertEqual(
            (ended.name, ended.ended_by, ended.ended_at, ended.ended_words, ended.ended_reason, ended.ended_source),
            ("timed-codex", "pod", "2026-12-11T14:00:00Z", "auto: time:2026-12-11T14:00:00Z",
             "time 2026-12-11T14:00:00Z", None),
        )
        self.assertEqual(self.orca().get("run_mail", []), [{
            "to": f"run:{director_run}",
            "subject": "Overlay timed-codex ended",
            "body": "overlay timed-codex ended (time 2026-12-11T14:00:00Z); base routes apply",
        }])
        self.assertEqual(self.orca().get("wake_attempts"), 1)

        # Second command does nothing more and sends no duplicate notice.
        with patch.object(overlays, "now_utc", return_value=t_after):
            self.assertEqual(self.models_json()["overlays"], [])
            commands.status(self.repo, "widget", remote=False)
            cli.execute(cli.parser().parse_args(["config", "--json"]), self.repo)
        self.assertEqual(len(self.orca().get("run_mail", [])), 1)
        self.assertEqual(self.orca().get("wake_attempts"), 1)

        # Verify remaining evaluation points (status, models, config, accept) also expire due time: overlays.
        for idx, (ov_name, trigger) in enumerate((
            ("time-status", lambda: commands.status(self.repo, "widget", remote=False)),
            ("time-models", lambda: self.models_json()),
            ("time-config", lambda: cli.execute(cli.parser().parse_args(["config", "--json"]), self.repo)),
        ), start=2):
            with patch.object(overlays, "now_utc", return_value=t0), patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
                self.assertEqual(self.run_models(
                    "overlay", "set", ov_name,
                    "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                    "--until", "time:2026-12-11T14:00:00Z",
                    "--words", f"trigger {ov_name}",
                )[0], 0)
            with patch.object(overlays, "now_utc", return_value=t_after):
                trigger()
            self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
            self.assertEqual(len(self.orca().get("run_mail", [])), idx)
            self.assertEqual(self.orca()["run_mail"][-1]["body"],
                             f"overlay {ov_name} ended (time 2026-12-11T14:00:00Z); base routes apply")

        # Unwritable config dir derives expired time: overlay as ended in memory with zero stderr until writable.
        with patch.object(overlays, "now_utc", return_value=t0), patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            self.assertEqual(self.run_models(
                "overlay", "set", "time-ro",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "time:2026-12-11T14:00:00Z",
                "--words", "ro timed",
            )[0], 0)
        config_dir = self.config_path.parent
        lock_path = config_dir / ".config.lock"
        if lock_path.exists():
            lock_path.chmod(0o400)
        config_dir.chmod(0o500)
        try:
            with patch.object(overlays, "now_utc", return_value=t_after):
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    dry = commands.dispatch(self.repo, "widget", profile="build-fast", dry_run=True)
                self.assertEqual(err_buf.getvalue(), "")
                self.assertEqual((dry["ok"], dry["route"]), (True, "antigravity/gemini-4-neon/medium"))
        finally:
            config_dir.chmod(0o700)
            if lock_path.exists():
                lock_path.chmod(0o600)
        with patch.object(overlays, "now_utc", return_value=t_after):
            self.assertEqual(self.overlay_list_json()["overlays"], [])
        self.assertEqual(len(self.orca().get("run_mail", [])), 5)
        self.assertEqual(self.orca()["run_mail"][-1]["body"],
                         "overlay time-ro ended (time 2026-12-11T14:00:00Z); base routes apply")

    def test_slice_d_racing_time_evaluations_end_and_notify_once(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        t_after = datetime(2026, 12, 11, 15, 0, 0, tzinfo=timezone.utc)
        with patch.object(overlays, "now_utc", return_value=t0), patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            self.assertEqual(self.run_models(
                "overlay", "set", "race-time",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "time:2026-12-11T14:00:00Z",
                "--words", "race timed overlay",
            )[0], 0)

        barrier = threading.Barrier(2)
        real_end_locked = overlays._end_due_locked

        def synchronized_end_locked(path, *, now=None):
            barrier.wait(timeout=5)
            return real_end_locked(path, now=now)

        results: list[routefile.Preferences] = []
        errors: list[BaseException] = []

        def worker():
            try:
                results.append(overlays.evaluate(path=self.config_path, now=t_after))
            except BaseException as exc:
                errors.append(exc)

        with patch.object(overlays, "_end_due_locked", side_effect=synchronized_end_locked):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        for prefs in results:
            self.assertEqual(prefs.overlays, [])
        reloaded = routefile.load_raw(self.config_path)
        self.assertEqual(reloaded.overlays, [])
        self.assertEqual(len(reloaded.ended_overlays), 1)
        self.assertEqual(reloaded.ended_overlays[0].name, "race-time")
        self.assertEqual(reloaded.ended_overlays[0].ended_by, "pod")
        self.assertEqual(reloaded.ended_overlays[0].ended_words, "auto: time:2026-12-11T14:00:00Z")
        self.assertEqual(reloaded.ended_overlays[0].ended_reason, "time 2026-12-11T14:00:00Z")
        self.assertEqual(self.orca().get("run_mail", []), [{
            "to": f"run:{director_run}",
            "subject": "Overlay race-time ended",
            "body": "overlay race-time ended (time 2026-12-11T14:00:00Z); base routes apply",
        }])
        self.assertEqual(self.orca().get("wake_attempts"), 1)

    def test_slice_d_reset_pool_hook_selective_idempotent_and_race_safe(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        commands.open_(self.repo, text="Open lane", objective="open-lane", criteria=["done"])
        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        t_mid = datetime(2026, 12, 11, 13, 0, 0, tzinfo=timezone.utc)

        with patch.object(overlays, "now_utc", return_value=t0), patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            # 1. manual overlay (default until)
            self.assertEqual(self.run_models(
                "overlay", "set", "manual-ui",
                "--profile", "ui-light=codex/gpt-6.2-sol/high",
                "--words", "keep UI on codex manually",
            )[0], 0)
            # 2. reset:codex profile overlay
            self.assertEqual(self.run_models(
                "overlay", "set", "codex-first",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium antigravity/gemini-4-neon/medium",
                "--until", "reset:codex",
                "--words", "codex first until codex resets",
            )[0], 0)
            # 3. reset:codex review-family overlay
            self.assertEqual(self.run_models(
                "overlay", "set", "codex-rf",
                "--allow-same-family", "codex",
                "--until", "reset:codex",
                "--words", "codex reviews until codex resets",
            )[0], 0)
            # 4. reset:claude-max overlay (different pool)
            self.assertEqual(self.run_models(
                "overlay", "set", "claude-reset",
                "--profile", "ui-design=codex/gpt-6.2-astra/high",
                "--until", "reset:claude-max",
                "--words", "ui-design until claude resets",
            )[0], 0)

        # Fast-path check: with only manual and reset:* overlays active, evaluate() never locks or scans objective logs.
        with (patch.object(overlays, "config_lock", side_effect=AssertionError("fast path must not lock")),
              patch.object(log, "every", side_effect=AssertionError("fast path must not scan objective logs")),
              patch.object(orca, "call", side_effect=AssertionError("fast path must not call Orca"))):
            checked = overlays.evaluate(path=self.config_path)
            self.assertEqual(len(checked.overlays), 4)

        # Also add a closed: and a future time: overlay to verify --when reset:codex leaves them untouched.
        with patch.object(overlays, "now_utc", return_value=t0), patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            self.assertEqual(self.run_models(
                "overlay", "set", "open-exc",
                "--profile", "build-deep=claude/claude-opus-5-5/high",
                "--scope", "objective:open-lane",
                "--words", "open lane on opus",
            )[0], 0)
            self.assertEqual(self.run_models(
                "overlay", "set", "timed-deep",
                "--profile", "build-deep=codex/gpt-6.2-sol/high",
                "--until", "time:2026-12-11T18:00:00Z",
                "--words", "deep on sol until 18:00",
            )[0], 0)

        # reset:codex survives ordinary config reads and dispatches.
        with patch.object(overlays, "now_utc", return_value=t_mid):
            self.dispatch_implement("build-fast", "before reset", "src/r1.py", "codex/gpt-6.2-sol/medium", objective="widget")
            self.assertEqual(len(self.models_json()["overlays"]), 6)
            self.assertEqual(self.orca().get("run_mail", []), [])

        # Host hook ends ONLY the two reset:codex overlays, WITHOUT --words, recording --at in ended_reason and sending 1 notice each.
        with patch.object(overlays, "now_utc", return_value=t_mid):
            code, out, err = self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T13:00:00Z", "--source", "quota-reading-42", "--json"
            )
        self.assertEqual((code, err), (0, ""), out)
        end_doc = json.loads(out)
        self.assertEqual([item["name"] for item in end_doc["ended"]], ["codex-first", "codex-rf"])
        for item in end_doc["ended"]:
            self.assertEqual(item["ended_by"], "host")
            self.assertEqual(item["ended_at"], "2026-12-11T13:00:00Z")
            self.assertEqual(item["ended_words"], "auto: reset:codex")
            self.assertEqual(item["ended_reason"], "pool codex reset at 2026-12-11T13:00:00Z")
            self.assertEqual(item["ended_source"], "quota-reading-42")
        # manual, closed:, time:, and reset:claude-max overlays remain untouched.
        self.assertEqual(
            [(ov["name"], ov["until"]) for ov in end_doc["overlays"]],
            [
                ("manual-ui", "manual"),
                ("claude-reset", "reset:claude-max"),
                ("open-exc", "closed:objective:open-lane"),
                ("timed-deep", "time:2026-12-11T18:00:00Z"),
            ],
        )
        # Base routes apply for build-fast; manual-ui and claude-reset still apply.
        with patch.object(overlays, "now_utc", return_value=t_mid):
            self.dispatch_implement("build-fast", "after reset", "src/r2.py", "antigravity/gemini-4-neon/medium", objective="widget")
            self.dispatch_implement("ui-light", "manual stays", "src/r3.py", "codex/gpt-6.2-sol/high", objective="widget")
            self.dispatch_implement("ui-design", "claude-reset stays", "src/r4.py", "codex/gpt-6.2-astra/high", objective="widget")
        self.assertEqual(self.orca().get("run_mail", []), [
            {
                "to": f"run:{director_run}",
                "subject": "Overlay codex-first ended",
                "body": "overlay codex-first ended (pool codex reset at 2026-12-11T13:00:00Z); base routes apply",
            },
            {
                "to": f"run:{director_run}",
                "subject": "Overlay codex-rf ended",
                "body": "overlay codex-rf ended (pool codex reset at 2026-12-11T13:00:00Z); base routes apply",
            },
        ])
        self.assertEqual(self.orca().get("wake_attempts"), 2)

        # Second identical host hook call is idempotent: exits 0, ends nothing, leaves file untouched, sends no notice.
        before_retry = self.config_path.read_bytes()
        with patch.object(overlays, "now_utc", return_value=t_mid):
            code, out, err = self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T13:00:00Z", "--source", "quota-reading-42", "--json"
            )
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(json.loads(out)["ended"], [])
        self.assertEqual(self.config_path.read_bytes(), before_retry)
        self.assertEqual(len(self.orca().get("run_mail", [])), 2)
        self.assertEqual(self.orca().get("wake_attempts"), 2)

        # Two racing --when reset:claude-max calls end claude-reset once and notify once.
        barrier = threading.Barrier(2)
        real_apply_locked = overlays._apply_ended_locked

        def synchronized_apply(*args, **kwargs):
            barrier.wait(timeout=5)
            return real_apply_locked(*args, **kwargs)

        race_ended: list[list[routefile.Overlay]] = []
        race_errors: list[BaseException] = []

        def reset_worker():
            try:
                _, ended = overlays.end_when(
                    "reset:claude-max", source="quota-reading-43", at="2026-12-11T13:00:00Z", path=self.config_path
                )
                race_ended.append(ended)
            except BaseException as exc:
                race_errors.append(exc)

        with patch.object(overlays, "_apply_ended_locked", side_effect=synchronized_apply):
            t1 = threading.Thread(target=reset_worker)
            t2 = threading.Thread(target=reset_worker)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

        self.assertEqual(race_errors, [])
        self.assertEqual(sorted(len(batch) for batch in race_ended), [0, 1])
        self.assertEqual(len(self.orca().get("run_mail", [])), 3)
        self.assertEqual(self.orca()["run_mail"][-1], {
            "to": f"run:{director_run}",
            "subject": "Overlay claude-reset ended",
            "body": "overlay claude-reset ended (pool claude-max reset at 2026-12-11T13:00:00Z); base routes apply",
        })
        self.assertEqual(self.orca().get("wake_attempts"), 3)

    def test_slice_d_json_field_sets_unchanged(self):
        # Explicit expected key sets pinned from main (no new or renamed JSON fields).
        expected_models_keys = {
            "schema", "header", "rows", "routing", "default_profiles", "review_agents",
            "paused_agents", "paused_meta", "soft_drained_agents", "soft_drained_meta",
            "profiles", "base_profiles", "overlays", "temporary",
        }
        expected_routing_keys = {
            "schema", "status", "preferred", "pinned", "default_profiles", "review_agents", "profiles", "pauses",
        }
        expected_routing_profile_keys = {"role", "mcp", "routes", "refusal_routes", "spec"}
        expected_routing_pauses_keys = {"paused_agents", "soft_drained_agents"}
        expected_models_status_keys = {
            "snapshot", "last_attempt", "registry", "adapters", "preferences", "rows_by_state", "cache",
        }
        expected_models_status_prefs_keys = {
            "path", "status", "problem", "enabled", "preferred", "pinned",
            "paused_agents", "paused_meta", "soft_drained_agents", "soft_drained_meta",
            "role_holds", "max_active_workers", "max_active_workers_by_role",
            "review_agents", "default_profiles", "profiles",
        }
        expected_config_keys = {
            "path", "capabilities", "status", "enabled", "preferred", "pinned",
            "merge_authorization", "review_cap", "review_auto_round", "review_agents",
            "paused_agents", "soft_drained_agents", "role_holds",
            "max_active_workers", "max_active_workers_by_role",
            "default_profiles", "profiles", "authorization_verifier",
        }
        expected_status_keys = {
            "objective", "state", "source", "target", "branch", "run", "pr",
            "criteria", "review_rounds", "candidate", "gate",
            "assignment_records", "events", "coordinator_refusals", "waits",
        }
        expected_overlay_keys = {
            "name", "kind", "change", "scope", "until", "reason", "words", "source",
            "set_by", "set_at", "set_run", "set_handle",
        }
        expected_ended_overlay_keys = expected_overlay_keys | {
            "ended_by", "ended_at", "ended_words", "ended_reason", "ended_source",
        }
        expected_temp_keys = {"kind", "name", "what", "scope", "why", "who", "since", "until"}

        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        with patch.object(overlays, "now_utc", return_value=t0):
            self.assertEqual(self.run_models(
                "overlay", "set", "base-manual",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--words", "manual baseline",
            )[0], 0)
            self.assertEqual(self.run_models(
                "overlay", "set", "timed-ov",
                "--profile", "build-deep=codex/gpt-6.2-sol/high",
                "--until", "time:2026-12-11T16:00:00Z",
                "--words", "timed overlay",
            )[0], 0)
            self.assertEqual(self.run_models(
                "overlay", "set", "reset-ov",
                "--profile", "ui-light=codex/gpt-6.2-sol/high",
                "--until", "reset:codex",
                "--words", "reset overlay",
            )[0], 0)

            after_models = self.models_json()
            code, status_out, err = self.run_models("status", "--json")
            self.assertEqual((code, err), (0, ""), status_out)
            models_status = json.loads(status_out)
            after_config = cli.execute(cli.parser().parse_args(["config", "--json"]), self.repo)
            after_status = commands.status(self.repo, "widget", remote=False, typed=True)

            self.assertEqual(set(after_models), expected_models_keys)
            self.assertEqual(set(after_models["routing"]), expected_routing_keys)
            self.assertEqual(set(after_models["routing"]["pauses"]), expected_routing_pauses_keys)
            for prof_doc in after_models["routing"]["profiles"].values():
                self.assertEqual(set(prof_doc), expected_routing_profile_keys)
            self.assertEqual(set(models_status), {"schema", "status"})
            self.assertEqual(set(models_status["status"]), expected_models_status_keys)
            self.assertEqual(set(models_status["status"]["preferences"]), expected_models_status_prefs_keys)
            self.assertEqual(set(after_config), expected_config_keys)
            self.assertEqual(set(after_status), expected_status_keys)

            for row in after_models["overlays"]:
                self.assertEqual(set(row), expected_overlay_keys)
            for row in after_models["temporary"]:
                self.assertEqual(set(row), expected_temp_keys)

            # Ended overlay row from --when reset:codex --at ISO keeps the exact ended overlay field set.
            code, out, err = self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T12:00:01Z", "--source", "reading-7", "--json"
            )
            self.assertEqual((code, err), (0, ""), out)
            end_doc = json.loads(out)
            self.assertEqual(set(end_doc), {"schema", "ended", "overlays", "temporary"})
            self.assertEqual(set(end_doc["ended"][0]), expected_ended_overlay_keys)

    def test_live_config_reads_evaluate_and_doctor_stays_read_only(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        t_after = datetime(2026, 12, 11, 15, 0, 0, tzinfo=timezone.utc)

        def set_timed(name: str) -> None:
            with patch.object(overlays, "now_utc", return_value=t0), patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
                code, out, err = self.run_models(
                    "overlay", "set", name,
                    "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                    "--until", "time:2026-12-11T14:00:00Z",
                    "--words", f"timed {name}",
                )
                self.assertEqual((code, err), (0, ""), out)

        # 1. pod config edit evaluates even when the editor makes no changes.
        set_timed("ev-cfg-edit")
        noop_editor = self.script("noop-editor", "#!/bin/sh\nexit 0\n")
        with patch.object(overlays, "now_utc", return_value=t_after), patch.dict(os.environ, VISUAL=str(noop_editor)):
            cli.execute(cli.parser().parse_args(["config", "edit", "--json"]), self.repo)
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca().get("run_mail", [])), 1)
        self.assertIn("ev-cfg-edit", self.orca()["run_mail"][-1]["body"])

        # 2. pod record --scope evaluates.
        set_timed("ev-scope")
        with patch.object(overlays, "now_utc", return_value=t_after):
            commands.record(self.repo, "widget", scope="narrow scope")
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 2)
        self.assertIn("ev-scope", self.orca()["run_mail"][-1]["body"])

        # 3. pod record --authorize (without --words) evaluates via _may_decide.
        set_timed("ev-auth")
        with patch.object(overlays, "now_utc", return_value=t_after):
            self.refused("person_decides", commands.record, self.repo, "widget", authorize=True)
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 3)
        self.assertIn("ev-auth", self.orca()["run_mail"][-1]["body"])

        # 4. pod record --auto-round evaluates.
        set_timed("ev-auto-round")
        with patch.object(overlays, "now_utc", return_value=t_after):
            self.refused("auto_round_unavailable", commands.record, self.repo, "widget",
                         auto_round=True, why="narrow risk-free fix")
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 4)
        self.assertIn("ev-auto-round", self.orca()["run_mail"][-1]["body"])

        # 5. pod deliver evaluates during _authorize even when authorization is refused (not closing).
        c1 = self.commit({"src/deliv.py": "x\n"}, "deliv")
        self.pull_request(number=701, head=c1)
        commands.record(self.repo, "widget", pr=701, met=["c1"], why="verified")
        set_timed("ev-deliver")
        with patch.object(overlays, "now_utc", return_value=t_after):
            self.refused("authorization_required", gate.deliver, self.repo, "widget")
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 5)
        self.assertIn("ev-deliver", self.orca()["run_mail"][-1]["body"])

        # 6. pod doctor remains strictly read-only: does not mutate config.yaml or call Orca even when an overlay is due.
        set_timed("ev-doctor-ro")
        before_doctor = self.config_path.read_bytes()
        with (patch.object(overlays, "now_utc", return_value=t_after),
              patch.object(orca, "call", side_effect=AssertionError("doctor must not call Orca"))):
            doc = maintenance.doctor()
        self.assertEqual(doc["preferences"]["status"], "ok")
        self.assertEqual(self.config_path.read_bytes(), before_doctor)
        self.assertEqual([ov.name for ov in routefile.load_raw(self.config_path).overlays], ["ev-doctor-ro"])
        self.assertEqual(len(self.orca()["run_mail"]), 5)

        # 7. Calling routefile.load() directly evaluates it; then fast path makes no lock/scan/Orca calls.
        with patch.object(overlays, "now_utc", return_value=t_after):
            evaluated = routefile.load(self.config_path)
        self.assertEqual(evaluated.overlays, [])
        self.assertEqual(len(self.orca()["run_mail"]), 6)
        self.assertEqual(self.orca()["run_mail"][-1]["to"], f"run:{director_run}")
        with (patch.object(overlays, "config_lock", side_effect=AssertionError("fast path must not lock")),
              patch.object(log, "every", side_effect=AssertionError("fast path must not scan logs")),
              patch.object(orca, "call", side_effect=AssertionError("fast path must not call Orca"))):
            self.assertEqual(routefile.load(self.config_path).status, "ok")

    def test_reset_hook_replay_protection_and_preflight_response_separation(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        t_old = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        t_reset = datetime(2026, 12, 11, 13, 0, 0, tzinfo=timezone.utc)
        t_new = datetime(2026, 12, 11, 13, 5, 0, tzinfo=timezone.utc)

        # Set an older reset:codex overlay at 12:00:00Z, an equal-time overlay at 13:00:00Z,
        # a newer overlay at 13:05:00Z, and a time: overlay expiring at 12:30:00Z.
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            with patch.object(overlays, "now_utc", return_value=t_old):
                self.assertEqual(self.run_models(
                    "overlay", "set", "old-reset",
                    "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                    "--until", "reset:codex",
                    "--words", "old reset",
                )[0], 0)
                self.assertEqual(self.run_models(
                    "overlay", "set", "due-timed",
                    "--profile", "build-deep=codex/gpt-6.2-sol/high",
                    "--until", "time:2026-12-11T12:30:00Z",
                    "--words", "expires before hook",
                )[0], 0)
            with patch.object(overlays, "now_utc", return_value=t_reset):
                self.assertEqual(self.run_models(
                    "overlay", "set", "equal-reset",
                    "--profile", "ui-light=codex/gpt-6.2-sol/high",
                    "--until", "reset:codex",
                    "--words", "set at exact reset instant",
                )[0], 0)
            with patch.object(overlays, "now_utc", return_value=t_new):
                self.assertEqual(self.run_models(
                    "overlay", "set", "newer-reset",
                    "--profile", "ui-design=codex/gpt-6.2-astra/high",
                    "--until", "reset:codex",
                    "--words", "set after reset",
                )[0], 0)

        # Notice due-timed expired before t_new, so setting equal-reset/newer-reset already ended due-timed;
        # add a fresh timed overlay expiring at 13:04:00Z right before running the hook at 13:05:00Z.
        with (patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"),
              patch.object(overlays, "now_utc", return_value=t_reset)):
            self.assertEqual(self.run_models(
                "overlay", "set", "preflight-timed",
                "--profile", "build-deep=codex/gpt-6.2-sol/high",
                "--until", "time:2026-12-11T13:04:00Z",
                "--words", "due at preflight",
            )[0], 0)

        # Call hook at 13:05:00Z with --at 2026-12-11T21:00:00+08:00 (= 13:00:00Z) and custom --reason:
        # - preflight ends preflight-timed (ended_by="pod"), NOT listed in hook's `ended` response
        # - hook ends ONLY old-reset (set_at 12:00:00Z < 13:00:00Z)
        # - equal-reset (set_at == 13:00:00Z) and newer-reset (set_at > 13:00:00Z) STAY ACTIVE!
        with patch.object(overlays, "now_utc", return_value=t_new):
            code, out, err = self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T21:00:00+08:00",
                "--source", "reading-old-1",
                "--reason", "quota window rolled",
                "--json",
            )
        self.assertEqual((code, err), (0, ""), out)
        doc = json.loads(out)
        self.assertEqual([item["name"] for item in doc["ended"]], ["old-reset"])
        self.assertEqual(doc["ended"][0]["ended_reason"], "quota window rolled (reset at 2026-12-11T13:00:00Z)")
        self.assertEqual(doc["ended"][0]["ended_source"], "reading-old-1")
        self.assertEqual([ov["name"] for ov in doc["overlays"]], ["equal-reset", "newer-reset"])
        loaded = routefile.load_raw(self.config_path)
        self.assertEqual([ov.name for ov in loaded.overlays], ["equal-reset", "newer-reset"])
        ended_by_name = {ov.name: ov for ov in loaded.ended_overlays}
        self.assertEqual(ended_by_name["preflight-timed"].ended_by, "pod")
        self.assertEqual(ended_by_name["old-reset"].ended_by, "host")
        self.assertIn(f"run:{director_run}", [m["to"] for m in self.orca()["run_mail"]])

        # Replaying the exact same old reading again ends neither equal-reset nor newer-reset.
        before_replay = self.config_path.read_bytes()
        with patch.object(overlays, "now_utc", return_value=t_new):
            code, out, err = self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T13:00:00Z",
                "--source", "reading-old-1",
                "--json",
            )
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(json.loads(out)["ended"], [])
        self.assertEqual(self.config_path.read_bytes(), before_replay)

    def test_failed_replace_enqueues_no_notice_and_leaves_overlay_active(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        # First end gen-1 of `same-gen` at t0 so its identical audit row already sits in ended_overlays.
        with patch.object(overlays, "now_utc", return_value=t0), patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            self.assertEqual(self.run_models(
                "overlay", "set", "same-gen",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "reset:codex",
                "--words", "gen 1",
            )[0], 0)
            self.assertEqual(self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T12:00:01Z", "--source", "r-1",
            )[0], 0)
            self.assertEqual(len(self.orca().get("run_mail", [])), 1)
            # Re-set gen-2 with the exact same name/set_at/until in the same second.
            self.assertEqual(self.run_models(
                "overlay", "set", "same-gen",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "reset:codex",
                "--words", "gen 2",
            )[0], 0)

        paused = threading.Event()
        resume_replace = threading.Event()
        real_replace = os.replace

        def failing_replace(src, dst):
            if str(dst) == str(self.config_path):
                paused.set()
                resume_replace.wait(timeout=5)
                raise OSError("simulated replace failure")
            return real_replace(src, dst)

        writer_errors: list[BaseException] = []

        def writer_thread():
            try:
                with patch.object(os, "replace", side_effect=failing_replace), patch.object(overlays, "now_utc", return_value=t0):
                    overlays.end_when(
                        "reset:codex", source="r-1", at="2026-12-11T12:00:01Z", path=self.config_path
                    )
            except BaseException as exc:
                writer_errors.append(exc)

        t = threading.Thread(target=writer_thread)
        t.start()
        self.assertTrue(paused.wait(timeout=5), "writer did not reach os.replace")
        try:
            # While writer is paused at os.replace: nothing has been enqueued yet, so a concurrent flush sends nothing.
            overlays._flush_pending_notices()
            self.assertEqual(len(self.orca().get("run_mail", [])), 1)
            self.assertEqual(json.loads(overlays.notice_file().read_text())["pending"], [])
        finally:
            resume_replace.set()
            t.join(timeout=5)

        # Failed replace enqueued nothing, sent no notice, and left gen-2 active on disk.
        self.assertEqual(len(writer_errors), 1)
        self.assertIsInstance(writer_errors[0], OSError)
        self.assertEqual([ov.name for ov in routefile.load_raw(self.config_path).overlays], ["same-gen"])
        self.assertEqual(json.loads(overlays.notice_file().read_text())["pending"], [])
        overlays._flush_pending_notices()
        self.assertEqual(len(self.orca().get("run_mail", [])), 1)
        self.assertEqual(self.orca()["run_mail"][0]["to"], f"run:{director_run}")

    def test_21_ends_with_deferred_flush_and_recreated_name_deliver_all_21(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        # Defer delivery while ending 21 overlays so ended_overlays (cap 20) prunes ov-00's audit row.
        self.set_orca(wake_refuses=True)
        with patch.object(overlays, "now_utc", return_value=t0), patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            for i in range(21):
                name = f"ov-{i:02d}"
                self.assertEqual(self.run_models(
                    "overlay", "set", name,
                    "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                    "--until", "reset:codex",
                    "--words", f"end {name}",
                )[0], 0)
                self.assertEqual(self.run_models(
                    "overlay", "end", "--when", "reset:codex",
                    "--at", "2026-12-11T12:00:01Z", "--source", f"r-{i}",
                )[0], 0)
            loaded = routefile.load_raw(self.config_path)
            self.assertEqual(len(loaded.ended_overlays), routefile.MAX_ENDED_OVERLAYS)
            self.assertNotIn("ov-00", [ev.name for ev in loaded.ended_overlays])
            # Re-create ov-00 with the same name/until/set_at before flushing the 21 queued notices.
            self.assertEqual(self.run_models(
                "overlay", "set", "ov-00",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "reset:codex",
                "--words", "recreated ov-00",
            )[0], 0)
        self.assertEqual(self.orca().get("run_mail", []), [])

        self.set_orca(wake_refuses=False)
        overlays.evaluate(path=self.config_path)
        mail = self.orca().get("run_mail", [])
        self.assertEqual(len(mail), 21)
        self.assertEqual({m["subject"] for m in mail}, {f"Overlay ov-{i:02d} ended" for i in range(21)})
        self.assertEqual({m["to"] for m in mail}, {f"run:{director_run}"})
        self.assertEqual(json.loads(overlays.notice_file().read_text())["pending"], [])
        self.assertEqual([ov.name for ov in routefile.load_raw(self.config_path).overlays], ["ov-00"])

    def test_same_second_overlay_generations_get_distinct_request_ids(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
        seen_requests: list[str] = []
        real_notify = orca.notify_run

        def record_notify(run, recipient, request, *, subject, body, recover=False):
            seen_requests.append(request)
            return real_notify(run, recipient, request, subject=subject, body=body, recover=recover)

        with (patch.object(overlays, "now_utc", return_value=t0),
              patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"),
              patch.object(orca, "notify_run", side_effect=record_notify)):
            # Generation 1: set and end within t0.
            self.assertEqual(self.run_models(
                "overlay", "set", "same-gen",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "reset:codex",
                "--words", "gen 1",
            )[0], 0)
            self.assertEqual(self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T12:00:01Z", "--source", "r-1",
            )[0], 0)

            # Generation 2: set and end the exact same name and until within the EXACT SAME second t0!
            self.assertEqual(self.run_models(
                "overlay", "set", "same-gen",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "reset:codex",
                "--words", "gen 2",
            )[0], 0)
            self.assertEqual(self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T12:00:01Z", "--source", "r-2",
            )[0], 0)

        self.assertEqual(len(seen_requests), 2)
        self.assertNotEqual(seen_requests[0], seen_requests[1])
        self.assertEqual(len(self.orca().get("run_mail", [])), 2)
        self.assertEqual([m["to"] for m in self.orca()["run_mail"]], [f"run:{director_run}", f"run:{director_run}"])

        # Verify a retry of ONE persisted notice keeps its exact persisted request id.
        seen_requests.clear()
        self.set_orca(wake_refuses=True)
        with (patch.object(overlays, "now_utc", return_value=t0),
              patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"),
              patch.object(orca, "notify_run", side_effect=record_notify)):
            self.assertEqual(self.run_models(
                "overlay", "set", "retry-gen",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "reset:codex",
                "--words", "retry test",
            )[0], 0)
            self.assertEqual(self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T12:00:01Z", "--source", "r-3",
            )[0], 0)
            self.set_orca(wake_refuses=False)
            overlays.evaluate(path=self.config_path)
        self.assertEqual(len(seen_requests), 2)
        self.assertEqual(seen_requests[0], seen_requests[1])
        self.assertEqual(len(self.orca()["run_mail"]), 3)

    def test_101_reset_matches_end_and_deliver_all_101_notices(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
        # Write 101 active reset:codex overlays directly to config.yaml, all set at 12:00:00Z.
        entries = []
        for i in range(101):
            entries.append(
                f"  - name: r-{i:03d}\n"
                f"    kind: profile\n"
                f"    scope: host\n"
                f"    until: reset:codex\n"
                f'    words: "w{i}"\n'
                f"    set_by: tester\n"
                f"    set_at: 2026-12-11T12:00:00Z\n"
                f"    set_run: {director_run}\n"
                f"    set_handle: term_director\n"
                f"    change:\n"
                f"      build-fast: codex/gpt-6.2-sol/medium\n"
            )
        self.write_routes(REPLAY_CONFIG + "overlays:\n" + "".join(entries))
        self.assertEqual(len(routefile.load_raw(self.config_path).overlays), 101)

        t_reset = datetime(2026, 12, 11, 13, 0, 0, tzinfo=timezone.utc)
        with patch.object(overlays, "now_utc", return_value=t_reset):
            code, out, err = self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T13:00:00Z", "--source", "bulk-reset-1", "--json",
            )
        self.assertEqual((code, err), (0, ""), out)
        doc = json.loads(out)
        self.assertEqual(len(doc["ended"]), 101)
        self.assertEqual(doc["overlays"], [])
        self.assertEqual(routefile.load_raw(self.config_path).overlays, [])
        mail = self.orca().get("run_mail", [])
        self.assertEqual(len(mail), 101)
        self.assertEqual({m["subject"] for m in mail}, {f"Overlay r-{i:03d} ended" for i in range(101)})
        self.assertEqual(json.loads(overlays.notice_file().read_text())["pending"], [])

    def test_trailing_cr_byte_preserved_when_earlier_overlay_ends(self):
        t_after = datetime(2026, 12, 11, 15, 0, 0, tzinfo=timezone.utc)
        commands.open_(self.repo, text="Closed CR", objective="closed-cr", criteria=["done"], delivery=False)
        with log.writer(log.path("acme--widgets", "closed-cr")) as writer:
            writer.append({"kind": "criterion", "id": "c1", "state": "met", "facts": []})

        def make_config(until: str, *, include_ended_block: bool) -> bytes:
            lines = REPLAY_CONFIG.rstrip("\n").split("\n")
            if include_ended_block:
                lines.append("ended_overlays: []")
            lines += [
                "overlays:",
                "  - name: cr-ov",
                "    kind: profile",
                "    scope: host",
                f"    until: {until}",
                '    words: "cr byte test"',
                "    set_by: tester",
                "    set_at: 2026-12-11T12:00:00Z",
                "    change:",
                "      build-fast: codex/gpt-6.2-sol/medium",
                "extra_key: untouched\r",
            ]
            return "\n".join(lines).encode("utf-8")

        triggers = (
            ("manual", "manual", lambda: self.assertEqual(
                self.run_models("overlay", "end", "cr-ov", "--words", "done")[0], 0)),
            ("time", "time:2026-12-11T14:00:00Z", lambda: overlays.evaluate(path=self.config_path, now=t_after)),
            ("closed", "closed:objective:closed-cr", lambda: overlays.evaluate(path=self.config_path, now=t_after)),
            ("reset", "reset:codex", lambda: self.assertEqual(
                self.run_models("overlay", "end", "--when", "reset:codex",
                                "--at", "2026-12-11T13:00:00Z", "--source", "r-cr")[0], 0)),
        )

        for include_ended_block in (True, False):
            for mode, until, trigger in triggers:
                with self.subTest(include_ended_block=include_ended_block, mode=mode):
                    raw = make_config(until, include_ended_block=include_ended_block)
                    self.assertTrue(raw.endswith(b"\nextra_key: untouched\r"))
                    self.config_path.write_bytes(raw)
                    trigger()
                    after = self.config_path.read_bytes()
                    if include_ended_block:
                        self.assertTrue(
                            after.endswith(b"\nextra_key: untouched\r"),
                            f"{mode}: must keep trailing CR byte on unrelated last line",
                        )
                    else:
                        self.assertIn(
                            b"\nextra_key: untouched\r\nended_overlays:\n",
                            after,
                            f"{mode}: must keep CR byte on extra_key when appending ended_overlays (matching main)",
                        )
                    loaded = routefile.load_raw(self.config_path)
                    self.assertEqual((loaded.status, loaded.overlays, len(loaded.ended_overlays)), ("ok", [], 1))

        # Standard CRLF file ending with CRLF keeps CRLF line endings with no bare LF.
        crlf_lines = REPLAY_CONFIG.rstrip("\n").split("\n") + [
            "overlays:",
            "  - name: crlf-ov",
            "    kind: profile",
            "    scope: host",
            "    until: time:2026-12-11T14:00:00Z",
            '    words: "crlf test"',
            "    set_by: tester",
            "    set_at: 2026-12-11T12:00:00Z",
            "    change:",
            "      build-fast: codex/gpt-6.2-sol/medium",
            "extra_key: untouched",
        ]
        self.config_path.write_bytes(("\r\n".join(crlf_lines) + "\r\n").encode("utf-8"))
        overlays.evaluate(path=self.config_path, now=t_after)
        after_crlf = self.config_path.read_bytes()
        self.assertTrue(after_crlf.endswith(b"\r\n"))
        self.assertNotIn(b"\n", after_crlf.replace(b"\r\n", b""))
        self.assertIn(b"\r\nextra_key: untouched\r\n", after_crlf)
        loaded_crlf = routefile.load_raw(self.config_path)
        self.assertEqual((loaded_crlf.status, loaded_crlf.overlays, len(loaded_crlf.ended_overlays)), ("ok", [], 1))

    def test_old_notice_file_row_with_active_overlay_is_never_sent(self):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE="term_director"):
            director_run = orca.run_create("Director Run")
            code, out, err = self.run_models(
                "overlay", "set", "still-active",
                "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                "--until", "manual",
                "--words", "keep active",
            )
            self.assertEqual((code, err), (0, ""), out)

        old_queue = paths.state_home() / "overlay-end-notices.json"
        old_queue.parent.mkdir(parents=True, exist_ok=True)
        old_payload = json.dumps({
            "pending": [{
                "at": time.time(),
                "body": "overlay still-active ended (manual); base routes apply",
                "name": "still-active",
                "reason": "manual",
                "request": "old-queue-req-1",
                "set_handle": "term_director",
                "set_run": director_run,
                "subject": "Overlay still-active ended",
            }]
        })
        old_queue.write_text(old_payload, encoding="utf-8")

        overlays._flush_pending_notices()
        with patch.object(orca, "call", side_effect=AssertionError("old notice file must never trigger Orca")):
            loaded_eval = overlays.evaluate(path=self.config_path)
            loaded_route = routefile.load(self.config_path)

        self.assertEqual(self.orca().get("run_mail", []), [])
        self.assertNotEqual(overlays.notice_file(), old_queue)
        self.assertEqual(overlays.notice_file().name, "overlay-end-notices-v2.json")
        self.assertEqual([ov.name for ov in loaded_eval.overlays], ["still-active"])
        self.assertEqual([ov.name for ov in loaded_route.overlays], ["still-active"])
        self.assertEqual(old_queue.read_text(encoding="utf-8"), old_payload)


def _overlay_block_ranges(text: str) -> dict[str, tuple[int, int]]:
    """Return exact `(start, end)` character offsets for `overlays` and `ended_overlays` blocks."""
    raw_lines = text.split("\n")
    starts: list[int] = []
    ends: list[int] = []
    pos = 0
    last = len(raw_lines) - 1
    for idx, raw in enumerate(raw_lines):
        starts.append(pos)
        pos += len(raw)
        if idx < last:
            pos += 1
        ends.append(pos)
    blocks = yamlsubset.parse(text)
    return {
        key: (starts[blocks[key].start], ends[blocks[key].end - 1])
        for key in ("overlays", "ended_overlays")
        if key in blocks
    }


def _outside_ranges(text: str, ranges: list[tuple[int, int]]) -> str:
    """Return `text` with all non-overlapping `(start, end)` spans removed."""
    parts: list[str] = []
    cursor = 0
    for start, end in sorted(ranges):
        parts.append(text[cursor:start])
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


class OverlayExactRestoreTests(PodCase):
    """Matrix verifying exact-restore byte splicing across all overlay rewrite paths (pod#430)."""

    T_NOW = datetime(2026, 12, 11, 15, 0, 0, tzinfo=timezone.utc)

    def setUp(self):
        super().setUp()
        self.config_path = paths.route_file()
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        # Create one closed objective log for `closed:objective:closed-exact` auto-ends.
        with log.writer(log.path("acme--widgets", "closed-exact"), create=True) as writer:
            writer.append({
                "kind": "objective", "id": "closed-exact", "repository": "acme/widgets",
                "text": "Closed objective for exact-restore matrix", "delivery": "none",
            })
            writer.append({"kind": "criterion", "id": "c1", "text": "done", "state": "met", "facts": []})
        self.assertTrue(overlays.is_objective_closed("closed-exact"))

    def run_models(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = models_cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def _record_lines(name: str, until: str, *, profile: str = "build-fast",
                      route: str = "codex/gpt-6.2-sol/medium", ended: bool = False) -> list[str]:
        lines = [
            f"  - name: {name}",
            "    kind: profile",
            "    scope: host",
            f"    until: {until}",
            f'    words: "words for {name}"',
            "    set_by: tester",
            "    set_at: 2026-12-11T12:00:00Z",
        ]
        if ended:
            lines += [
                "    ended_by: tester",
                "    ended_at: 2026-12-11T12:30:00Z",
                '    ended_words: "earlier end"',
            ]
        lines += [
            "    change:",
            f"      {profile}: {route}",
        ]
        return lines

    def _build_config(
        self,
        *,
        eol: str,
        final_newline: bool,
        active_records: list[tuple[str, str]] | None = None,
        overlays_inline: str | None = None,
        blank_before_record: bool = False,
        ended_mode: str = "absent",
        ended_position: str = "below",
        tail_lines: list[str] | None = None,
    ) -> bytes:
        """Build a synthetic config.yaml byte payload with exact line endings and layout."""
        lines = REPLAY_CONFIG.rstrip("\n").split("\n")
        ended_block: list[str] = []
        if ended_mode == "inline_empty":
            ended_block = ["ended_overlays: []"]
        elif ended_mode == "existing":
            ended_block = ["ended_overlays:", *self._record_lines("prior-ended", "manual", ended=True)]

        overlay_block: list[str] = []
        if overlays_inline is not None:
            overlay_block = [f"overlays: {overlays_inline}"]
        elif active_records is not None:
            overlay_block = ["overlays:"]
            if blank_before_record:
                overlay_block.append("")
            for idx, (name, until) in enumerate(active_records):
                prof = ("build-fast", "build-deep", "ui-light")[idx % 3]
                route = (
                    "codex/gpt-6.2-sol/medium",
                    "codex/gpt-6.2-sol/high",
                    "codex/gpt-6.2-sol/high",
                )[idx % 3]
                overlay_block.extend(self._record_lines(name, until, profile=prof, route=route))

        if ended_block and ended_position == "above":
            lines.extend(ended_block)
        lines.extend(overlay_block)
        if ended_block and ended_position == "below":
            lines.extend(ended_block)
        if tail_lines:
            lines.extend(tail_lines)

        text = eol.join(lines) + (eol if final_newline else "")
        return text.encode("utf-8")

    def _trigger_end(self, mode: str, target_name: str = "target-ov") -> None:
        if mode == "manual":
            code, out, err = self.run_models("overlay", "end", target_name, "--words", "done")
            self.assertEqual((code, err), (0, ""), out)
        elif mode == "all":
            code, out, err = self.run_models("overlay", "end", "--all", "--words", "done all")
            self.assertEqual((code, err), (0, ""), out)
        elif mode == "time":
            overlays.evaluate(path=self.config_path, now=self.T_NOW)
        elif mode == "closed":
            overlays.evaluate(path=self.config_path, now=self.T_NOW)
        elif mode == "reset":
            code, out, err = self.run_models(
                "overlay", "end", "--when", "reset:codex",
                "--at", "2026-12-11T13:00:00Z", "--source", "exact-reset",
            )
            self.assertEqual((code, err), (0, ""), out)
        else:
            raise AssertionError(f"unknown end mode: {mode}")

    @staticmethod
    def _until_for_mode(mode: str) -> str:
        return {
            "manual": "manual",
            "all": "manual",
            "time": "time:2026-12-11T14:00:00Z",
            "closed": "closed:objective:closed-exact",
            "reset": "reset:codex",
        }[mode]

    def _assert_exact_restore(
        self,
        before_bytes: bytes,
        after_bytes: bytes,
        *,
        eol: str,
        expected_active: list[str],
        expected_ended: list[str],
        before_prefs: routefile.Preferences,
    ) -> None:
        before_text = before_bytes.decode("utf-8")
        after_text = after_bytes.decode("utf-8")

        # 1. Final-newline state must be preserved verbatim.
        self.assertEqual(
            after_bytes.endswith(b"\n"),
            before_bytes.endswith(b"\n"),
            f"final newline state changed: before={before_bytes[-24:]!r} after={after_bytes[-24:]!r}",
        )

        # 2. Everything outside `overlays` and `ended_overlays` must be byte-identical.
        before_ranges = _overlay_block_ranges(before_text)
        after_ranges = _overlay_block_ranges(after_text)
        adjusted_after = dict(after_ranges)
        for key in ("overlays", "ended_overlays"):
            if key not in before_ranges and key in adjusted_after and not before_text.endswith("\n"):
                start, end = adjusted_after[key]
                other_ends = [e for k, (_, e) in after_ranges.items() if k != key]
                if start >= len(eol) and start not in other_ends and end == len(after_text):
                    self.assertEqual(
                        after_text[start - len(eol):start],
                        eol,
                        f"expected {eol!r} separator before appended {key} block",
                    )
                    adjusted_after[key] = (start - len(eol), end)
        outside_before = _outside_ranges(before_text, list(before_ranges.values()))
        outside_after = _outside_ranges(after_text, list(adjusted_after.values()))
        self.assertEqual(
            outside_after.encode("utf-8"),
            outside_before.encode("utf-8"),
            "bytes outside overlays/ended_overlays blocks changed",
        )

        # 3. Rendered overlay blocks must use the block/file line ending with no mismatched CR/LF.
        for key, (start, end) in after_ranges.items():
            segment = after_text[start:end]
            if eol == "\r\n":
                self.assertNotIn(
                    "\n",
                    segment.replace("\r\n", ""),
                    f"bare LF inside CRLF {key} block: {segment!r}",
                )
                self.assertFalse(
                    segment.endswith("\r"),
                    f"dangling CR at end of CRLF {key} block: {segment!r}",
                )
            else:
                self.assertNotIn(
                    "\r\n",
                    segment,
                    f"unexpected CRLF inside LF {key} block: {segment!r}",
                )

        # 4. Resulting file must parse cleanly to the expected preferences.
        loaded = routefile.load_raw(self.config_path)
        self.assertEqual(loaded.status, "ok", loaded.problem)
        self.assertEqual([ov.name for ov in loaded.overlays], expected_active)
        self.assertEqual([ov.name for ov in loaded.ended_overlays], expected_ended)
        self.assertEqual(loaded.routes, before_prefs.routes)
        self.assertEqual(loaded.profiles, before_prefs.profiles)
        self.assertEqual(loaded.default_profiles, before_prefs.default_profiles)
        self.assertEqual(loaded.preferred, before_prefs.preferred)
        self.assertEqual(loaded.pinned, before_prefs.pinned)
        self.assertEqual(loaded.review_agents, before_prefs.review_agents)

    def test_exact_restore_lf_and_crlf_with_and_without_final_newline(self):
        for eol_name, eol in (("lf", "\n"), ("crlf", "\r\n")):
            for final_newline in (True, False):
                for mode in ("manual", "all", "time", "closed", "reset"):
                    with self.subTest(eol=eol_name, final_newline=final_newline, mode=mode):
                        raw = self._build_config(
                            eol=eol,
                            final_newline=final_newline,
                            active_records=[("target-ov", self._until_for_mode(mode))],
                        )
                        self.config_path.write_bytes(raw)
                        before_prefs = routefile.load_raw(self.config_path)
                        self._trigger_end(mode)
                        self._assert_exact_restore(
                            raw, self.config_path.read_bytes(), eol=eol,
                            expected_active=[], expected_ended=["target-ov"],
                            before_prefs=before_prefs,
                        )

    def test_exact_restore_blank_line_between_overlays_and_only_record(self):
        for eol_name, eol in (("lf", "\n"), ("crlf", "\r\n")):
            for final_newline in (True, False):
                for ended_mode in ("absent", "inline_empty"):
                    for mode in ("manual", "all", "time", "closed", "reset"):
                        with self.subTest(
                            eol=eol_name, final_newline=final_newline,
                            ended_mode=ended_mode, mode=mode,
                        ):
                            raw = self._build_config(
                                eol=eol,
                                final_newline=final_newline,
                                active_records=[("target-ov", self._until_for_mode(mode))],
                                blank_before_record=True,
                                ended_mode=ended_mode,
                                ended_position="above",
                            )
                            self.config_path.write_bytes(raw)
                            before_prefs = routefile.load_raw(self.config_path)
                            self._trigger_end(mode)
                            after = self.config_path.read_bytes()
                            if final_newline:
                                # Only the record's own lines are deleted; the blank line stays.
                                after_text = after.decode("utf-8")
                                self.assertIn(f"overlays: []{eol}{eol}", after_text)
                                adjusted = after_text.replace(f"overlays: []{eol}{eol}", f"overlays: []{eol}", 1)
                                self._assert_exact_restore(
                                    raw, adjusted.encode("utf-8"), eol=eol,
                                    expected_active=[], expected_ended=["target-ov"],
                                    before_prefs=before_prefs,
                                )
                            else:
                                # Unterminated EOF trims trailing blank/line breaks so no final newline is added.
                                self._assert_exact_restore(
                                    raw, after, eol=eol,
                                    expected_active=[], expected_ended=["target-ov"],
                                    before_prefs=before_prefs,
                                )

    def test_exact_restore_unterminated_top_level_setting_after_overlays(self):
        for eol_name, eol in (("lf", "\n"), ("crlf", "\r\n")):
            for ended_mode, ended_pos in (
                ("absent", "below"),
                ("inline_empty", "above"),
                ("existing", "below"),
            ):
                for mode in ("manual", "all", "time", "closed", "reset"):
                    with self.subTest(
                        eol=eol_name, ended_mode=ended_mode,
                        ended_pos=ended_pos, mode=mode,
                    ):
                        raw = self._build_config(
                            eol=eol,
                            final_newline=False,
                            active_records=[("target-ov", self._until_for_mode(mode))],
                            ended_mode=ended_mode,
                            ended_position=ended_pos,
                            tail_lines=["extra_setting: kept_value"],
                        )
                        self.config_path.write_bytes(raw)
                        before_prefs = routefile.load_raw(self.config_path)
                        self._trigger_end(mode)
                        expected_ended = (["prior-ended"] if ended_mode == "existing" else []) + ["target-ov"]
                        self._assert_exact_restore(
                            raw, self.config_path.read_bytes(), eol=eol,
                            expected_active=[], expected_ended=expected_ended,
                            before_prefs=before_prefs,
                        )

    def test_exact_restore_stray_cr_on_final_line_and_trailing_comment(self):
        for tail_kind, tail_line in (
            ("setting_cr", "extra_setting: untouched\r"),
            ("comment_cr", "# trailing note with lone CR\r"),
        ):
            for ended_mode in ("absent", "inline_empty", "existing"):
                for mode in ("manual", "all", "time", "closed", "reset"):
                    with self.subTest(tail_kind=tail_kind, ended_mode=ended_mode, mode=mode):
                        raw = self._build_config(
                            eol="\n",
                            final_newline=False,
                            active_records=[("target-ov", self._until_for_mode(mode))],
                            ended_mode=ended_mode,
                            ended_position="above",
                            tail_lines=[tail_line],
                        )
                        self.assertTrue(raw.endswith(tail_line.encode("utf-8")))
                        self.config_path.write_bytes(raw)
                        before_prefs = routefile.load_raw(self.config_path)
                        self._trigger_end(mode)
                        after = self.config_path.read_bytes()
                        if ended_mode != "absent":
                            self.assertTrue(after.endswith(tail_line.encode("utf-8")))
                        else:
                            self.assertIn((tail_line + "\nended_overlays:\n").encode("utf-8"), after)
                        expected_ended = (["prior-ended"] if ended_mode == "existing" else []) + ["target-ov"]
                        self._assert_exact_restore(
                            raw, after, eol="\n",
                            expected_active=[], expected_ended=expected_ended,
                            before_prefs=before_prefs,
                        )

    def test_exact_restore_ended_overlays_variants_above_and_below(self):
        for eol_name, eol in (("lf", "\n"), ("crlf", "\r\n")):
            for final_newline in (True, False):
                for ended_mode in ("absent", "inline_empty", "existing"):
                    positions = ("below",) if ended_mode == "absent" else ("above", "below")
                    for ended_pos in positions:
                        for mode in ("manual", "all", "time", "closed", "reset"):
                            with self.subTest(
                                eol=eol_name, final_newline=final_newline,
                                ended_mode=ended_mode, ended_pos=ended_pos, mode=mode,
                            ):
                                raw = self._build_config(
                                    eol=eol,
                                    final_newline=final_newline,
                                    active_records=[("target-ov", self._until_for_mode(mode))],
                                    ended_mode=ended_mode,
                                    ended_position=ended_pos,
                                )
                                self.config_path.write_bytes(raw)
                                before_prefs = routefile.load_raw(self.config_path)
                                self._trigger_end(mode)
                                expected_ended = (["prior-ended"] if ended_mode == "existing" else []) + ["target-ov"]
                                self._assert_exact_restore(
                                    raw, self.config_path.read_bytes(), eol=eol,
                                    expected_active=[], expected_ended=expected_ended,
                                    before_prefs=before_prefs,
                                )

    def test_exact_restore_remove_last_and_remove_middle_record(self):
        for eol_name, eol in (("lf", "\n"), ("crlf", "\r\n")):
            for final_newline in (True, False):
                for ended_mode in ("absent", "inline_empty"):
                    for which in ("last", "middle"):
                        for mode in ("manual", "time", "closed", "reset"):
                            with self.subTest(
                                eol=eol_name, final_newline=final_newline,
                                ended_mode=ended_mode, which=which, mode=mode,
                            ):
                                target_until = self._until_for_mode(mode)
                                if which == "last":
                                    records = [
                                        ("first-ov", "manual"),
                                        ("target-ov", target_until),
                                    ]
                                    expected_active = ["first-ov"]
                                else:
                                    records = [
                                        ("first-ov", "manual"),
                                        ("target-ov", target_until),
                                        ("last-ov", "manual"),
                                    ]
                                    expected_active = ["first-ov", "last-ov"]
                                raw = self._build_config(
                                    eol=eol,
                                    final_newline=final_newline,
                                    active_records=records,
                                    ended_mode=ended_mode,
                                    ended_position="above",
                                )
                                self.config_path.write_bytes(raw)
                                before_prefs = routefile.load_raw(self.config_path)
                                self._trigger_end(mode)
                                self._assert_exact_restore(
                                    raw, self.config_path.read_bytes(), eol=eol,
                                    expected_active=expected_active, expected_ended=["target-ov"],
                                    before_prefs=before_prefs,
                                )

    def test_exact_restore_block_keeps_its_own_eol_and_new_block_uses_dominant_eol(self):
        # LF file whose first line alone is CRLF: dominant EOL is LF, so new `ended_overlays:` uses LF.
        lines = REPLAY_CONFIG.rstrip("\n").split("\n") + [
            "overlays:",
            *self._record_lines("target-ov", "time:2026-12-11T14:00:00Z"),
        ]
        raw = (lines[0] + "\r\n" + "\n".join(lines[1:])).encode("utf-8")
        self.config_path.write_bytes(raw)
        before_prefs = routefile.load_raw(self.config_path)
        overlays.evaluate(path=self.config_path, now=self.T_NOW)
        self._assert_exact_restore(
            raw, self.config_path.read_bytes(), eol="\n",
            expected_active=[], expected_ended=["target-ov"],
            before_prefs=before_prefs,
        )

        # LF file whose existing `ended_overlays:` block uses CRLF: appended ended record keeps CRLF inside that block.
        base_lf = "\n".join(REPLAY_CONFIG.rstrip("\n").split("\n"))
        ended_crlf = "\r\n".join(["ended_overlays:", *self._record_lines("prior-ended", "manual", ended=True)])
        overlays_lf = "\n".join(["overlays:", *self._record_lines("target-ov", "time:2026-12-11T14:00:00Z")])
        raw_mixed = (base_lf + "\n" + ended_crlf + "\r\n" + overlays_lf).encode("utf-8")
        self.config_path.write_bytes(raw_mixed)
        overlays.evaluate(path=self.config_path, now=self.T_NOW)
        after_mixed = self.config_path.read_bytes().decode("utf-8")
        self.assertFalse(after_mixed.endswith("\n"))
        ranges = _overlay_block_ranges(after_mixed)
        ended_seg = after_mixed[ranges["ended_overlays"][0]:ranges["ended_overlays"][1]]
        self.assertNotIn("\n", ended_seg.replace("\r\n", ""))
        self.assertIn("  - name: target-ov\r\n", ended_seg)
        self.assertEqual(after_mixed[ranges["overlays"][0]:ranges["overlays"][1]], "overlays: []")
        self.assertEqual(after_mixed[:ranges["ended_overlays"][0]], base_lf + "\n")
        loaded = routefile.load_raw(self.config_path)
        self.assertEqual((loaded.status, loaded.overlays, [ov.name for ov in loaded.ended_overlays]),
                         ("ok", [], ["prior-ended", "target-ov"]))

    def test_exact_restore_overlay_set_preserves_final_newline_and_bytes(self):
        for eol_name, eol in (("lf", "\n"), ("crlf", "\r\n")):
            for final_newline in (True, False):
                for layout in ("absent", "inline_empty", "existing", "stray_cr"):
                    if layout == "stray_cr" and (eol_name != "lf" or final_newline):
                        continue
                    with self.subTest(eol=eol_name, final_newline=final_newline, layout=layout):
                        if layout == "absent":
                            raw = self._build_config(eol=eol, final_newline=final_newline)
                            expected_active = ["added-ov"]
                        elif layout == "inline_empty":
                            raw = self._build_config(eol=eol, final_newline=final_newline, overlays_inline="[]")
                            expected_active = ["added-ov"]
                        elif layout == "existing":
                            raw = self._build_config(
                                eol=eol, final_newline=final_newline,
                                active_records=[("first-ov", "manual")],
                            )
                            expected_active = ["first-ov", "added-ov"]
                        else:
                            raw = self._build_config(
                                eol="\n", final_newline=False,
                                tail_lines=["extra_setting: untouched\r"],
                            )
                            expected_active = ["added-ov"]
                        self.config_path.write_bytes(raw)
                        before_prefs = routefile.load_raw(self.config_path)
                        code, out, err = self.run_models(
                            "overlay", "set", "added-ov",
                            "--profile", "ui-light=codex/gpt-6.2-sol/high",
                            "--words", "add without altering unrelated bytes",
                        )
                        self.assertEqual((code, err), (0, ""), out)
                        self._assert_exact_restore(
                            raw, self.config_path.read_bytes(), eol=eol,
                            expected_active=expected_active, expected_ended=[],
                            before_prefs=before_prefs,
                        )

    def test_exact_restore_headroom_with_space_only_line_in_ended_overlays(self):
        prefix = REPLAY_CONFIG.rstrip("\n") + "\nended_overlays:\n"
        suffix = "\n" + "\n".join(self._record_lines("prior-ended", "manual", ended=True)) + "\n"
        pad_len = routefile.MAX_BYTES - 750 - len(prefix.encode("utf-8")) - len(suffix.encode("utf-8"))
        self.assertGreater(pad_len, 0)
        raw = (prefix + (" " * pad_len) + suffix).encode("utf-8")
        self.assertEqual(len(raw), routefile.MAX_BYTES - 750)
        self.config_path.write_bytes(raw)

        code, out, err = self.run_models(
            "overlay", "set", "short-ov",
            "--profile", "build-fast=codex/gpt-6.2-sol/medium",
            "--words", "short manual",
        )
        if code != 0:
            self.assertIn("256 KiB", err + out)
            self.assertEqual(self.config_path.read_bytes(), raw)
        else:
            long_words = "a" * 2000
            end_code, end_out, end_err = self.run_models(
                "overlay", "end", "short-ov", "--words", long_words,
            )
            self.assertEqual((end_code, end_err), (0, ""), end_out)
            after = self.config_path.read_bytes()
            self.assertLessEqual(len(after), routefile.MAX_BYTES)
            loaded = routefile.load_raw(self.config_path)
            self.assertEqual(loaded.status, "ok", loaded.problem)
            self.assertEqual(loaded.overlays, [])
            self.assertEqual([ov.name for ov in loaded.ended_overlays], ["short-ov"])
            self.assertEqual(loaded.ended_overlays[0].ended_words, long_words)

    def _pad_config(self, head_lines: list[str], tail_lines: list[str], *,
                    eol: str, target_bytes: int, final_newline: bool = True) -> bytes:
        head = eol.join(head_lines) + eol
        tail = eol.join(tail_lines) + (eol if final_newline else "")
        remaining = target_bytes - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
        self.assertGreater(remaining, len(eol) + 4)
        chunks: list[str] = []
        line_bytes = 200 + len(eol)
        while remaining >= line_bytes + len(eol) + 4:
            chunks.append("# " + ("p" * 198) + eol)
            remaining -= line_bytes
        chunks.append("# " + ("p" * (remaining - 2 - len(eol))) + eol)
        raw = (head + "".join(chunks) + tail).encode("utf-8")
        self.assertEqual(len(raw), target_bytes)
        return raw

    def test_headroom_refuses_wide_indent_and_2500_space_ended_block(self):
        prior_ov = routefile.Overlay(
            name="prior-ended",
            kind="profile",
            change={"build-fast": ("codex/gpt-6.2-sol/medium",)},
            scope="host",
            until="manual",
            words="prior words",
            set_by="tester",
            set_at="2026-12-11T12:00:00Z",
            ended_by="tester",
            ended_at="2026-12-11T12:30:00Z",
            ended_words="earlier end",
        )
        wide_prior = routefile.format_overlay_lines(prior_ov, "", indent=400)
        base_lines = REPLAY_CONFIG.rstrip("\n").split("\n")
        for eol_name, eol in (("lf", "\n"), ("crlf", "\r\n")):
            for position in ("eof", "midfile"):
                with self.subTest(eol=eol_name, position=position):
                    tail_lines = ["ended_overlays:", " " * 2500, *wide_prior]
                    if position == "midfile":
                        tail_lines.append("extra_setting: kept_value")
                    raw = self._pad_config(
                        base_lines, tail_lines, eol=eol, target_bytes=routefile.MAX_BYTES - 1500,
                    )
                    self.config_path.write_bytes(raw)
                    self.assertEqual(routefile.load_raw(self.config_path).status, "ok")

                    code, out, err = self.run_models(
                        "overlay", "set", "short-ov",
                        "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                        "--words", "short manual",
                    )
                    self.assertNotEqual(code, 0, f"expected refusal on {eol_name}/{position}: {out}")
                    self.assertIn("256 KiB", err + out)
                    self.assertEqual(self.config_path.read_bytes(), raw)

    def test_headroom_refuses_7000_space_ended_block_and_four_byte_words(self):
        base_lines = REPLAY_CONFIG.rstrip("\n").split("\n")
        prior_lines = self._record_lines("prior-ended", "manual", ended=True)
        four_byte_words = "\U0001f600" * 50
        for eol_name, eol in (("lf", "\n"), ("crlf", "\r\n")):
            for position in ("eof", "midfile"):
                for with_space_line in (True, False):
                    with self.subTest(eol=eol_name, position=position, with_space_line=with_space_line):
                        if with_space_line:
                            tail_lines = ["ended_overlays:", " " * 7000, *prior_lines]
                            target_bytes = routefile.MAX_BYTES - 1500
                        else:
                            tail_lines = ["ended_overlays: []"]
                            target_bytes = routefile.MAX_BYTES - 7500
                        if position == "midfile":
                            tail_lines.append("extra_setting: kept_value")
                        raw = self._pad_config(
                            base_lines, tail_lines, eol=eol, target_bytes=target_bytes,
                        )
                        self.config_path.write_bytes(raw)
                        self.assertEqual(routefile.load_raw(self.config_path).status, "ok")

                        code, out, err = self.run_models(
                            "overlay", "set", "short-ov",
                            "--profile", "build-fast=codex/gpt-6.2-sol/medium",
                            "--words", four_byte_words,
                        )
                        self.assertNotEqual(code, 0, f"expected refusal on {eol_name}/{position}: {out}")
                        self.assertIn("256 KiB", err + out)
                        self.assertEqual(self.config_path.read_bytes(), raw)

    def test_exact_restore_end_last_of_two_records_at_unterminated_eof_keeps_missing_final_newline(self):
        for eol_name, eol in (("lf", "\n"), ("crlf", "\r\n")):
            for sep in ("", "   "):
                for mode in ("manual", "time", "closed", "reset"):
                    with self.subTest(eol=eol_name, sep=sep, mode=mode):
                        first_rec = self._record_lines("first-ov", "manual", profile="build-fast",
                                                       route="codex/gpt-6.2-sol/medium")
                        target_rec = self._record_lines("target-ov", self._until_for_mode(mode),
                                                        profile="build-deep", route="codex/gpt-6.2-sol/high")
                        lines = [
                            *REPLAY_CONFIG.rstrip("\n").split("\n"),
                            "ended_overlays: []",
                            "overlays:",
                            *first_rec,
                            sep,
                            *target_rec,
                        ]
                        raw = eol.join(lines).encode("utf-8")
                        self.assertFalse(raw.endswith(b"\n"))
                        self.config_path.write_bytes(raw)
                        before_prefs = routefile.load_raw(self.config_path)
                        self._trigger_end(mode)
                        after = self.config_path.read_bytes()
                        self.assertFalse(
                            after.endswith(b"\n"),
                            f"unterminated EOF gained a final newline: {after[-40:]!r}",
                        )
                        self._assert_exact_restore(
                            raw, after, eol=eol,
                            expected_active=["first-ov"], expected_ended=["target-ov"],
                            before_prefs=before_prefs,
                        )

    def test_hand_edited_overfull_config_end_refuses_and_keeps_overlay_active(self):
        base_lines = REPLAY_CONFIG.rstrip("\n").split("\n")
        prior_ov = routefile.Overlay(
            name="prior-ended",
            kind="profile",
            change={"build-fast": ("codex/gpt-6.2-sol/medium",)},
            scope="host",
            until="manual",
            words="w",
            set_by="t",
            set_at="2026-12-11T12:00:00Z",
            ended_by="t",
            ended_at="2026-12-11T12:30:00Z",
            ended_words="e",
        )
        wide_prior = routefile.format_overlay_lines(prior_ov, "", indent=400)
        for mode in ("manual", "all", "time", "closed", "reset"):
            for has_prior_ended in (False, True):
                with self.subTest(mode=mode, has_prior_ended=has_prior_ended):
                    target_rec = self._record_lines("target-ov", self._until_for_mode(mode))
                    if has_prior_ended:
                        ended_lines = ["ended_overlays:", *wide_prior]
                        # Even after pruning prior-ended, re-indenting target-ov at indent=400 won't fit.
                        target_bytes = routefile.MAX_BYTES - 10
                    else:
                        ended_lines = ["ended_overlays: []"]
                        target_bytes = routefile.MAX_BYTES
                    tail_lines = [
                        *ended_lines,
                        "overlays:",
                        *target_rec,
                    ]
                    raw = self._pad_config(base_lines, tail_lines, eol="\n", target_bytes=target_bytes)
                    self.config_path.write_bytes(raw)
                    self.assertEqual(routefile.load_raw(self.config_path).status, "ok")

                    if mode == "manual":
                        code, out, err = self.run_models(
                            "overlay", "end", "target-ov", "--words", "w" * 500,
                        )
                        self.assertNotEqual(code, 0, out)
                        self.assertIn("256 KiB", err + out)
                    elif mode == "all":
                        code, out, err = self.run_models(
                            "overlay", "end", "--all", "--words", "w" * 500,
                        )
                        self.assertNotEqual(code, 0, out)
                        self.assertIn("256 KiB", err + out)
                    elif mode == "reset":
                        code, out, err = self.run_models(
                            "overlay", "end", "--when", "reset:codex",
                            "--at", "2026-12-11T13:00:00Z", "--source", "s" * 500,
                        )
                        self.assertNotEqual(code, 0, out)
                        self.assertIn("256 KiB", err + out)
                    else:
                        overlays.reset_command_warnings()
                        err_buf = io.StringIO()
                        with contextlib.redirect_stderr(err_buf):
                            evaluated = overlays.evaluate(path=self.config_path, now=self.T_NOW)
                            evaluated_again = overlays.evaluate(path=self.config_path, now=self.T_NOW)
                        self.assertEqual([ov.name for ov in evaluated.overlays], ["target-ov"])
                        self.assertEqual([ov.name for ov in evaluated_again.overlays], ["target-ov"])
                        self.assertEqual(len(err_buf.getvalue().splitlines()), 1, err_buf.getvalue())
                        self.assertIn("256 KiB", err_buf.getvalue())

                    self.assertEqual(self.config_path.read_bytes(), raw)
                    loaded = routefile.load_raw(self.config_path)
                    self.assertEqual(loaded.status, "ok", loaded.problem)
                    self.assertEqual([ov.name for ov in loaded.overlays], ["target-ov"])
                    expected_ended = ["prior-ended"] if has_prior_ended else []
                    self.assertEqual([ov.name for ov in loaded.ended_overlays], expected_ended)
                    self.assertFalse(overlays.notice_file().exists())

    def test_headroom_reset_subset_with_65000_space_separator_refuses_at_set(self):
        base_lines = REPLAY_CONFIG.rstrip("\n").split("\n")
        first_rec = self._record_lines("reset-a", "reset:codex", profile="build-fast",
                                       route="codex/gpt-6.2-sol/medium")
        second_rec = self._record_lines("reset-b", "reset:codex", profile="build-deep",
                                        route="codex/gpt-6.2-sol/high")
        tail_lines = [
            "ended_overlays: []",
            "overlays:",
            *first_rec,
            " " * 65000,
            *second_rec,
        ]
        raw = self._pad_config(
            base_lines, tail_lines, eol="\n", target_bytes=routefile.MAX_BYTES - 26000,
        )
        self.config_path.write_bytes(raw)
        self.assertEqual(routefile.load_raw(self.config_path).status, "ok")

        code, out, err = self.run_models(
            "overlay", "set", "manual-tail",
            "--profile", "ui-light=codex/gpt-6.2-sol/high",
            "--words", "manual tail overlay",
        )
        self.assertNotEqual(code, 0, f"expected set refusal with 65000-space separator: {out}")
        self.assertIn("256 KiB", err + out)
        self.assertEqual(self.config_path.read_bytes(), raw)

    def test_headroom_u1d7ce_digits_at_field_limits_refused_or_end_all_succeeds(self):
        base_lines = REPLAY_CONFIG.rstrip("\n").split("\n")
        tail_lines = ["ended_overlays: []"]
        # Pick the exact size that 642a32ef's emoji simulation barely admits (within 2 bytes) so
        # U+1D7CE all-digit quoting (+6 bytes) overflows unless set refuses or has enough room.
        ov_preview = routefile.Overlay(
            name="digit-ov", kind="profile",
            change={"build-fast": ("codex/gpt-6.2-sol/medium",)},
            scope="host", until="manual", words="short",
            set_by="tester", set_at="2026-12-11T12:00:00Z",
        )
        emoji_ended = routefile.Overlay(
            name="digit-ov", kind="profile",
            change={"build-fast": ("codex/gpt-6.2-sol/medium",)},
            scope="host", until="manual", words="short",
            set_by="tester", set_at="2026-12-11T12:00:00Z",
            ended_by="\U0001f600" * routefile.MAX_OVERLAY_ACTOR,
            ended_at="9999-12-31T23:59:59Z",
            ended_words="\U0001f600" * routefile.MAX_OVERLAY_TEXT,
            ended_reason="\U0001f600" * routefile.MAX_OVERLAY_TEXT,
            ended_source="\U0001f600" * routefile.MAX_OVERLAY_TEXT,
        )
        ended_bytes = len(("\n".join(routefile.format_overlay_lines(emoji_ended)) + "\n").encode("utf-8"))
        # Accounting for `ended_overlays: []` -> `ended_overlays:` (-3 bytes) + `overlays: []\n` (+13 bytes).
        target_bytes = routefile.MAX_BYTES - ended_bytes - 10
        raw = self._pad_config(base_lines, tail_lines, eol="\n", target_bytes=target_bytes)
        self.config_path.write_bytes(raw)
        self.assertEqual(routefile.load_raw(self.config_path).status, "ok")

        u1d7ce_actor = "\U0001D7CE" * routefile.MAX_OVERLAY_ACTOR
        u1d7ce_text = "\U0001D7CE" * routefile.MAX_OVERLAY_TEXT
        try:
            models_edit.apply(overlay_add=ov_preview, path=self.config_path)
        except PodError as exc:
            self.assertEqual(exc.code, "preferences_too_large")
            self.assertEqual(self.config_path.read_bytes(), raw)
        else:
            res, ended = models_edit.end_overlay(
                end_all=True,
                by=u1d7ce_actor,
                at="2026-12-11T13:00:00Z",
                words=u1d7ce_text,
                reason=u1d7ce_text,
                source=u1d7ce_text,
                path=self.config_path,
            )
            self.assertEqual((res.status, res.overlays, len(ended)), ("ok", [], 1))
            self.assertLessEqual(len(self.config_path.read_bytes()), routefile.MAX_BYTES)

        # And right inside the admitted bound, set succeeds and ending --all with U+1D7CE at every
        # field limit succeeds and stays within MAX_BYTES.
        admitted_target = (
            routefile.MAX_BYTES
            - overlays.ENDED_HEADER_BOUND
            - overlays.ended_row_bound(2, change_lines=1)
            - 400
        )
        raw_ok = self._pad_config(base_lines, tail_lines, eol="\n", target_bytes=admitted_target)
        self.config_path.write_bytes(raw_ok)
        models_edit.apply(overlay_add=ov_preview, path=self.config_path)
        res_ok, ended_ok = models_edit.end_overlay(
            end_all=True,
            by=u1d7ce_actor,
            at="2026-12-11T13:00:00Z",
            words=u1d7ce_text,
            reason=u1d7ce_text,
            source=u1d7ce_text,
            path=self.config_path,
        )
        self.assertEqual((res_ok.status, res_ok.overlays, len(ended_ok)), ("ok", [], 1))
        self.assertEqual(
            (ended_ok[0].ended_by, ended_ok[0].ended_words, ended_ok[0].ended_reason, ended_ok[0].ended_source),
            (u1d7ce_actor, u1d7ce_text, u1d7ce_text, u1d7ce_text),
        )
        self.assertLessEqual(len(self.config_path.read_bytes()), routefile.MAX_BYTES)

    def test_overfull_readable_config_auto_end_leaves_overlay_active_across_commands(self):
        base_lines = REPLAY_CONFIG.rstrip("\n").split("\n")
        for kind, until in (
            ("time", "time:2026-12-11T14:00:00Z"),
            ("closed", "closed:objective:closed-exact"),
        ):
            with self.subTest(kind=kind):
                ov_rec = self._record_lines(f"overfull-{kind}", until)
                tail_lines = [
                    "ended_overlays: []",
                    "overlays:",
                    *ov_rec,
                ]
                raw = self._pad_config(base_lines, tail_lines, eol="\n", target_bytes=routefile.MAX_BYTES)
                self.config_path.write_bytes(raw)
                self.assertEqual(routefile.load_raw(self.config_path).status, "ok")

                with patch.object(overlays, "now_utc", return_value=self.T_NOW):
                    for _ in range(2):
                        code, out, err = self.run_models("overlay", "list", "--json")
                        self.assertEqual(code, 0, f"overlay list failed on overfull {kind}: out={out!r} err={err!r}")
                        doc = json.loads(out)
                        self.assertEqual([ov["name"] for ov in doc["overlays"]], [f"overfull-{kind}"])
                        self.assertLessEqual(len(err.splitlines()), 1, f"expected at most 1 warning line: {err!r}")
                        self.assertEqual(self.config_path.read_bytes(), raw)
                        self.assertFalse(overlays.notice_file().exists())

                    # Loading still routes through the active overlay.
                    loaded = routefile.load(self.config_path, now=self.T_NOW)
                    self.assertEqual([ov.name for ov in loaded.overlays], [f"overfull-{kind}"])
                    self.assertEqual(
                        routefile.effective_profiles(loaded)["build-fast"].routes,
                        ("codex/gpt-6.2-sol/medium",),
                    )

                    # Manual end reaches its own edit and reports its own refusal.
                    end_code, end_out, end_err = self.run_models(
                        "overlay", "end", f"overfull-{kind}", "--words", "w" * 500,
                    )
                    self.assertNotEqual(end_code, 0, end_out)
                    self.assertIn("256 KiB", end_err + end_out)
                    self.assertEqual(self.config_path.read_bytes(), raw)

                    # Reset hook preflight does not fail the hook when no reset overlay matches.
                    rst_code, rst_out, rst_err = self.run_models(
                        "overlay", "end", "--when", "reset:codex",
                        "--at", "2026-12-11T13:00:00Z", "--source", "probe-1", "--json",
                    )
                    self.assertEqual(rst_code, 0, f"reset hook failed on preflight: out={rst_out!r} err={rst_err!r}")
                    self.assertEqual(json.loads(rst_out)["ended"], [])
                    self.assertLessEqual(len(rst_err.splitlines()), 1, f"expected at most 1 warning line: {rst_err!r}")
                    self.assertEqual(self.config_path.read_bytes(), raw)
                    self.assertFalse(overlays.notice_file().exists())

                    # An error writing the warning to stderr is ignored and loading still succeeds.
                    overlays.reset_command_warnings()

                    class _BrokenStderr:
                        def write(self, _text):
                            raise OSError("broken pipe")

                        def flush(self):
                            raise OSError("broken pipe")

                    with patch("sys.stderr", _BrokenStderr()):
                        res_broken = overlays.evaluate(path=self.config_path, now=self.T_NOW)
                    self.assertEqual([ov.name for ov in res_broken.overlays], [f"overfull-{kind}"])
                    self.assertEqual(self.config_path.read_bytes(), raw)

    def test_ended_row_bound_never_exceeded_across_character_classes_and_indents(self):
        char_classes = (
            ("four_byte_emoji", "\U0001f600"),
            ("four_byte_unicode_digit", "\U0001D7CE"),
            ("ascii_digit", "9"),
            ("double_quote_prefix", '"'),
            ("single_quote_prefix", "'"),
            ("hash_prefix", "#"),
            ("colon_space", ": "),
            ("backslash_prefix", "\\"),
        )
        base_prefix = REPLAY_CONFIG.rstrip("\n") + "\n"
        for indent in (0, 2, 4, 400):
            for kind, change in (
                ("profile", {"build-fast": ("codex/gpt-6.2-sol/medium",)}),
                ("profile", {
                    "build-fast": ("codex/gpt-6.2-sol/medium",),
                    "build-deep": ("codex/gpt-6.2-sol/high",),
                    "ui-light": ("codex/gpt-6.2-sol/high",),
                }),
                ("review-family", ("true", "false", "null", "codex")),
            ):
                bound = overlays.ended_row_bound(indent, change_lines=len(change))
                for label, token in char_classes:
                    with self.subTest(indent=indent, kind=kind, change_len=len(change), char_class=label):
                        if len(token) == 1:
                            actor = (token + "\U0001f600" * (routefile.MAX_OVERLAY_ACTOR - 1)) if token in ('"', "'", "#", "\\") else token * routefile.MAX_OVERLAY_ACTOR
                            text_val = (token + "\U0001f600" * (routefile.MAX_OVERLAY_TEXT - 1)) if token in ('"', "'", "#", "\\") else token * routefile.MAX_OVERLAY_TEXT
                        else:
                            actor = token + "\U0001f600" * (routefile.MAX_OVERLAY_ACTOR - len(token))
                            text_val = token + "\U0001f600" * (routefile.MAX_OVERLAY_TEXT - len(token))
                        self.assertEqual(len(actor), routefile.MAX_OVERLAY_ACTOR)
                        self.assertEqual(len(text_val), routefile.MAX_OVERLAY_TEXT)

                        # Build a minimal hand-edited LF active record (indent=0, omitted scope/until,
                        # unquoted scalar words where valid, short ISO set_at) to maximize ended growth.
                        active_lines = [
                            "- name: " + ("a" * 64),
                            f"  kind: {kind}",
                            f"  reason: {yamlsubset.format_scalar(text_val)}",
                            "  words: w",
                            f"  source: {yamlsubset.format_scalar(text_val)}",
                            "  set_by: u",
                            "  set_at: 20260101T00Z",
                            f"  set_run: {yamlsubset.format_scalar(actor)}",
                            f"  set_handle: {yamlsubset.format_scalar(actor)}",
                            "  change:",
                        ]
                        if kind == "profile":
                            for pname, routes in change.items():
                                active_lines.append(f"   {pname}: {' '.join(routes)}")
                        else:
                            for agent in change:
                                active_lines.append(f"   - {agent}")
                        active_bytes = len(("\n".join(active_lines) + "\n").encode("utf-8"))

                        ended_ov = routefile.Overlay(
                            name="a" * 64,
                            kind=kind,
                            change=change,
                            scope="host",
                            until="manual",
                            reason=text_val,
                            words="w",
                            source=text_val,
                            set_by="u",
                            set_at="2026-01-01T00:00:00Z",
                            set_run=actor,
                            set_handle=actor,
                            ended_by=actor,
                            ended_at="9999-12-31T23:59:59Z",
                            ended_words=text_val,
                            ended_reason=text_val,
                            ended_source=text_val,
                        )
                        rendered = routefile.format_overlay_lines(ended_ov, "\r", indent=indent)
                        rendered_bytes = len(("\n".join(rendered) + "\n").encode("utf-8"))
                        self.assertLessEqual(rendered_bytes - active_bytes, bound)

                        # Also check end-to-end `_rewrite_ended` delta with CRLF `ended_overlays:` at `indent`.
                        prior_ov = routefile.Overlay(
                            name="prior", kind="review-family", change=("codex",),
                            scope="host", until="manual", words="p",
                            set_by="u", set_at="2026-01-01T00:00:00Z",
                            ended_by="u", ended_at="2026-01-01T00:01:00Z", ended_words="p",
                        )
                        ended_block = "\r\n".join(
                            ["ended_overlays:", *routefile.format_overlay_lines(prior_ov, "", indent=indent)]
                        ) + "\r\n"
                        before_doc = base_prefix + ended_block + "overlays:\n" + "\n".join(active_lines)
                        after_doc = overlays._rewrite_ended(before_doc, {0}, (set(), [ended_ov]))
                        delta = len(after_doc.encode("utf-8")) - len(before_doc.encode("utf-8"))
                        self.assertLessEqual(delta, overlays.ENDED_HEADER_BOUND + bound)

    def test_unterminated_eof_trim_preserves_content_cr_on_non_blank_line(self):
        base_lines = REPLAY_CONFIG.rstrip("\n").split("\n")
        target_rec = self._record_lines("target-ov", "manual")
        raw = ("\n".join([
            *base_lines,
            "ended_overlays: []",
            "overlays:",
            "  # note with content CR\r\r",
            "   ",
            *target_rec,
        ])).encode("utf-8")
        self.assertFalse(raw.endswith(b"\n"))
        self.config_path.write_bytes(raw)
        code, out, err = self.run_models("overlay", "end", "target-ov", "--words", "done")
        self.assertEqual((code, err), (0, ""), out)
        after = self.config_path.read_bytes()
        self.assertFalse(after.endswith(b"\n"))
        self.assertTrue(after.endswith(b"  # note with content CR\r"), after[-40:])


if __name__ == "__main__":
    unittest.main()
