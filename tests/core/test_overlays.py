"""End-to-end replay tests for temporary route overlays (Slice a) through the fake Orca."""

import contextlib
import io
import json
import unittest

from pod import cli, commands, routefile
from pod.models import cli as models_cli
from tests.core.support import CoreCase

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

    def dispatch_implement(self, profile: str, title: str, path: str, expected_route: str) -> str:
        """Dispatch an implement worker through fake Orca, verify the route Orca actually received, and finish it."""
        dry = commands.dispatch(self.repo, None, profile=profile, title=title, spec="Implement it.", dry_run=True)
        self.assertTrue(dry["ok"], dry)
        self.assertEqual(dry["route"], expected_route)
        started = commands.dispatch(self.repo, None, profile=profile, title=title, spec="Implement it.", paths_=[path])
        self.assertEqual(started["route"], expected_route)
        self.assert_orca_received(started["dispatch"], expected_route)
        commit = self.commit({path: f"{title}\n"}, title)
        self.finish(started["task"], {"outcome": "succeeded", "commit": commit, "summary": "done"})
        commands.accept(self.repo, None, started["assignment"], integrated=commit)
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

        # 4b. Manual-reset step (a2.10): a reset passes (automatic --when reset:... is refused; manual overlays stay untouched).
        before_reset = self.config_path.read_bytes()
        code, out, _ = self.run_models(
            "overlay", "end", "--when", "reset:codex", "--words", "reset passed", "--json"
        )
        self.assertEqual(code, 2, out)
        self.assertEqual(json.loads(out)["error"]["code"], "overlay_unsupported")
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
        loaded = routefile.load(self.config_path)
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

    def test_content_gate_fallback_under_overlay(self):
        # Author the diff with Google so OpenAI (Codex) is an independent primary reviewer.
        self.dispatch_implement("build-fast", "google change", "src/cg.py", "antigravity/gemini-4-neon/medium")
        # Limit review_agents to [codex] and put an overlay on review-fast with codex first and claude fallback.
        self.assertEqual(self.run_models("--review-agents", "codex")[0], 0)
        self.assertEqual(self.run_models(
            "overlay", "set", "review-sol-first",
            "--profile", "review-fast=codex/gpt-6.2-sol/high claude/claude-sonnet-5-5/high",
            "--words", "use sol first for reviews",
        )[0], 0)
        self.assertEqual([ov["name"] for ov in self.overlay_list_json()["overlays"]], ["review-sol-first"])
        self.assertEqual(self.models_json()["routing"]["profiles"]["review-fast"]["routes"],
                         ["codex/gpt-6.2-sol/high", "claude/claude-sonnet-5-5/high"])

        # First review dispatches on the overlay's first route (verified at fake Orca).
        prior = commands.dispatch(self.repo, None, profile="review-fast", title="review 1", spec="Review it.")
        self.assertEqual(prior["route"], "codex/gpt-6.2-sol/high")
        self.assert_orca_received(prior["dispatch"], "codex/gpt-6.2-sol/high")
        # Provider content gate stops the worker without a report; Pod discards it with provider_content_gate.
        orca_state = self.orca()
        orca_state["workers"][prior["dispatch"]]["workerState"] = "stopped"
        self.orca_file.write_text(json.dumps(orca_state))
        commands.accept(self.repo, None, prior["assignment"], discarded=True, why="provider_content_gate")

        # Fallback review via --after --why with --exclude-agent codex picks the overlay's claude fallback route.
        args = cli.parser().parse_args([
            "dispatch", "--profile", "review-fast", "--exclude-agent", "codex",
            "--title", "review 2", "--spec", "Review after content gate.",
            "--after", prior["assignment"], "--why", "provider_content_gate",
        ])
        fallback = cli.execute(args, self.repo)
        self.assertEqual(fallback["route"], "claude/claude-sonnet-5-5/high")
        self.assert_orca_received(fallback["dispatch"], "claude/claude-sonnet-5-5/high")
        # Verify the review_exception was recorded cleanly on the assignment.
        entries = self.entries("widget")
        row = next(e for e in entries if e.get("kind") == "assignment" and e.get("id") == fallback["assignment"]
                   and "review_exception" in e)
        self.assertEqual(row["review_exception"], {"kind": "after", "after": prior["assignment"],
                                                   "why": "provider_content_gate"})


if __name__ == "__main__":
    unittest.main()
