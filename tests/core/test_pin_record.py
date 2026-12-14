import contextlib
import io
import json
import os
from unittest import mock

from pod import commands, log, routefile, state
from pod.models import cli as models_cli
from tests.core.support import CoreCase


PIN_CONFIG = """\
schema: pod/v2
routes:
  codex/gpt-6.1-terra/high: enabled
  antigravity/gemini-4-neon/high: enabled
  antigravity/gemini-4-neon/medium: enabled
  claude/opus/high: enabled
  claude/sonnet/high: enabled
preferred: null
pinned: null
review_agents: [codex, antigravity]
profiles:
  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.1-terra/high
  scout: investigate antigravity/gemini-4-neon/medium codex/gpt-6.1-terra/high
  review-fast: review codex/gpt-6.1-terra/high antigravity/gemini-4-neon/high on-refusal claude/sonnet/high antigravity/gemini-4-neon/high
default_profiles:
  implement: build-fast
  investigate: scout
  review: review-fast
"""

FOLDER_PROJECT = "11111111-2222-3333-4444-555555555555"


class PinAndProfileRoutesRecordTests(CoreCase):
    def setUp(self):
        super().setUp()
        self.write_routes(PIN_CONFIG)
        self.objective = self.opened()

    def set_profile_overlay(self, name: str, profile_spec: str) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = models_cli.main([
                "overlay", "set", name,
                "--profile", profile_spec,
                "--words", f"apply {name}",
            ])
        self.assertEqual((code, err.getvalue()), (0, ""), out.getvalue())

    def write_pin_config(
        self,
        *,
        pinned: str = "null",
        build_fast: str = "antigravity/gemini-4-neon/medium codex/gpt-6.1-terra/high",
        scout: str = "antigravity/gemini-4-neon/medium codex/gpt-6.1-terra/high",
    ) -> None:
        text = PIN_CONFIG.replace("pinned: null\n", f"pinned: {pinned}\n")
        text = text.replace(
            "  build-fast: implement antigravity/gemini-4-neon/medium codex/gpt-6.1-terra/high\n",
            f"  build-fast: implement {build_fast}\n",
        )
        text = text.replace(
            "  scout: investigate antigravity/gemini-4-neon/medium codex/gpt-6.1-terra/high\n",
            f"  scout: investigate {scout}\n",
        )
        self.write_routes(text)

    def assignment_entry(self, ident: str, *, target=None) -> dict:
        entries = log.read(target) if target is not None else self.entries(self.objective)
        folded = state.fold(entries)
        return folded.assignments[ident]

    def record_by_id(self, ident: str, *, typed_status: dict | None = None, repo=None) -> dict:
        doc = typed_status or commands.status(repo or self.repo, None, remote=False, typed=True)
        return next(item for item in doc["assignment_records"] if item["assignment"] == ident)

    def stop_worker(self, task: str) -> None:
        orca_state = self.orca()
        orca_state["tasks"][task]["status"] = "blocked"
        row = next(item for item in orca_state["workers"].values() if item["taskId"] == task)
        row.update(workerState="stopped", dispatchStatus="failed", terminalState="retained")
        self.orca_file.write_text(json.dumps(orca_state))

    def test_pinned_dispatch_records_pinned_and_unpinned_omits_it(self):
        # Pinned to a route outside build-fast: assignment records both pinned and build-fast's profile_routes.
        self.write_pin_config(pinned="claude/sonnet/high")
        pinned_res = commands.dispatch(
            self.repo, None, profile="build-fast", title="pinned work", spec="Implement.", paths_=["src/"],
        )
        self.assertEqual(pinned_res["route"], "claude/sonnet/high")
        commit = self.commit({"src/a.py": "x = 1\n"})
        self.finish(pinned_res["task"], {"outcome": "succeeded", "commit": commit, "summary": "done"})
        commands.accept(self.repo, None, pinned_res["assignment"], integrated=commit)

        # Unpinned dispatch: assignment omits pinned and records profile_routes.
        self.write_pin_config(pinned="null")
        unpinned_res = commands.dispatch(
            self.repo, None, profile="build-fast", title="unpinned work", spec="Implement 2.", paths_=["src/"],
        )
        self.assertEqual(unpinned_res["route"], "antigravity/gemini-4-neon/medium")

        expected_routes = ["antigravity/gemini-4-neon/medium", "codex/gpt-6.1-terra/high"]

        a1 = self.assignment_entry(pinned_res["assignment"])
        self.assertEqual(a1["pinned"], "claude/sonnet/high")
        self.assertEqual(a1["profile_routes"], expected_routes)

        a2 = self.assignment_entry(unpinned_res["assignment"])
        self.assertNotIn("pinned", a2)
        self.assertEqual(a2["profile_routes"], expected_routes)

        # pod status --json surfaces both inside assignment_records[].
        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        self.assertNotIn("pinned", status_doc)
        self.assertNotIn("profile_routes", status_doc)
        r1 = self.record_by_id(pinned_res["assignment"], typed_status=status_doc)
        r2 = self.record_by_id(unpinned_res["assignment"], typed_status=status_doc)
        self.assertEqual(r1["pinned"], "claude/sonnet/high")
        self.assertEqual(r1["profile_routes"], expected_routes)
        self.assertNotIn("pinned", r2)
        self.assertEqual(r2["profile_routes"], expected_routes)

        # pod status --all --json exposes them only inside assignment_records[], never row or unaccepted[].
        all_doc = commands.listing(typed=True)
        row = all_doc["objectives"][0]
        self.assertNotIn("pinned", row)
        self.assertNotIn("profile_routes", row)
        for item in row["unaccepted"]:
            self.assertNotIn("pinned", item)
            self.assertNotIn("profile_routes", item)
        all_by_id = {item["assignment"]: item for item in row["assignment_records"]}
        self.assertEqual(all_by_id[pinned_res["assignment"]]["pinned"], "claude/sonnet/high")
        self.assertEqual(all_by_id[pinned_res["assignment"]]["profile_routes"], expected_routes)
        self.assertNotIn("pinned", all_by_id[unpinned_res["assignment"]])
        self.assertEqual(all_by_id[unpinned_res["assignment"]]["profile_routes"], expected_routes)

    def test_profile_routes_with_overlay_stays_immutable_after_config_changes(self):
        self.write_pin_config(pinned="claude/sonnet/high")
        self.set_profile_overlay("fast-swap", "build-fast=codex/gpt-6.1-terra/high claude/opus/high")
        disp = commands.dispatch(
            self.repo, None, profile="build-fast", title="overlaid", spec="Do.", paths_=["src/"],
        )
        expected_routes = ["codex/gpt-6.1-terra/high", "claude/opus/high"]

        # Change the Pin, remove the overlay, and rewrite build-fast's base routes afterwards.
        self.write_pin_config(pinned="antigravity/gemini-4-neon/high", build_fast="claude/opus/high")

        # Recorded values in the log and in pod status --json remain what was used at dispatch.
        entry = self.assignment_entry(disp["assignment"])
        self.assertEqual(entry["pinned"], "claude/sonnet/high")
        self.assertEqual(entry["profile_routes"], expected_routes)

        rec = self.record_by_id(disp["assignment"])
        self.assertEqual(rec["pinned"], "claude/sonnet/high")
        self.assertEqual(rec["profile_routes"], expected_routes)

    def test_non_profile_dispatch_omits_profile_routes(self):
        # Unpinned explicit --route without a profile.
        unpinned = commands.dispatch(
            self.repo, None, role="investigate", route="claude/opus/high", reason="one-off check",
            title="explicit route", spec="Look.",
        )
        e1 = self.assignment_entry(unpinned["assignment"])
        self.assertNotIn("profile", e1)
        self.assertNotIn("profile_routes", e1)
        self.assertNotIn("pinned", e1)
        r1 = self.record_by_id(unpinned["assignment"])
        self.assertIsNone(r1["profile"])
        self.assertNotIn("profile_routes", r1)
        self.assertNotIn("pinned", r1)

        # Pinned dispatch without a profile (no investigate profile configured, no --route):
        # Pin selects the route, so pinned is recorded while profile_routes is omitted.
        no_investigate_profile = (
            PIN_CONFIG
            .replace("pinned: null\n", "pinned: claude/opus/high\n")
            .replace("  scout: investigate antigravity/gemini-4-neon/medium codex/gpt-6.1-terra/high\n", "")
            .replace("  investigate: scout\n", "")
        )
        self.write_routes(no_investigate_profile)
        pinned = commands.dispatch(
            self.repo, None, role="investigate",
            title="pinned without profile", spec="Look again.",
        )
        e2 = self.assignment_entry(pinned["assignment"])
        self.assertNotIn("profile", e2)
        self.assertNotIn("profile_routes", e2)
        self.assertEqual(e2["pinned"], "claude/opus/high")
        r2 = self.record_by_id(pinned["assignment"])
        self.assertNotIn("profile_routes", r2)
        self.assertEqual(r2["pinned"], "claude/opus/high")

    def test_explicit_route_matching_pin_omits_pinned(self):
        # Explicit --route equal to the configured Pin (no profile): caller chose the route,
        # Pin only permitted it, so pinned must not be recorded.
        self.write_pin_config(pinned="claude/opus/high")
        prefs = routefile.load()
        res = routefile.resolve_dispatch(
            prefs, role="investigate", route="claude/opus/high", reason="explicit",
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.route, "claude/opus/high")
        self.assertIsNone(res.pinned)

        disp = commands.dispatch(
            self.repo, None, role="investigate", route="claude/opus/high", reason="explicit",
            title="explicit matching pin", spec="Check explicitly.",
        )
        self.assertEqual(disp["route"], "claude/opus/high")
        e1 = self.assignment_entry(disp["assignment"])
        self.assertNotIn("pinned", e1)
        self.assertNotIn("profile_routes", e1)
        r1 = self.record_by_id(disp["assignment"])
        self.assertNotIn("pinned", r1)
        self.assertNotIn("profile_routes", r1)

        # Explicit --route equal to the configured Pin with a profile: omits pinned, keeps profile_routes.
        self.write_pin_config(pinned="codex/gpt-6.1-terra/high")
        disp_prof = commands.dispatch(
            self.repo, None, profile="build-fast", route="codex/gpt-6.1-terra/high",
            title="explicit matching pin with profile", spec="Implement explicitly.", paths_=["src/"],
        )
        self.assertEqual(disp_prof["route"], "codex/gpt-6.1-terra/high")
        expected_routes = ["antigravity/gemini-4-neon/medium", "codex/gpt-6.1-terra/high"]
        e2 = self.assignment_entry(disp_prof["assignment"])
        self.assertNotIn("pinned", e2)
        self.assertEqual(e2["profile_routes"], expected_routes)
        r2 = self.record_by_id(disp_prof["assignment"])
        self.assertNotIn("pinned", r2)
        self.assertEqual(r2["profile_routes"], expected_routes)

    def test_refusal_hop_bypasses_pin_and_records_profile_routes(self):
        self.write_pin_config(pinned="codex/gpt-6.1-terra/high")
        first = commands.dispatch(
            self.repo, None, profile="build-fast", title="attempt 1", spec="Implement.", paths_=["src/"],
        )
        self.assertEqual(first["route"], "codex/gpt-6.1-terra/high")
        self.stop_worker(first["task"])
        commands.accept(self.repo, None, first["assignment"], refused=True, why="provider refused")

        # Next dispatch for the same work is a refusal hop: bypasses Pin and chooses non-refused profile route.
        hop = commands.dispatch(
            self.repo, None, profile="build-fast", title="attempt 2", spec="Implement.", paths_=["src/"],
        )
        self.assertEqual(hop["route"], "antigravity/gemini-4-neon/medium")

        expected_routes = ["antigravity/gemini-4-neon/medium", "codex/gpt-6.1-terra/high"]
        e1 = self.assignment_entry(first["assignment"])
        e2 = self.assignment_entry(hop["assignment"])
        self.assertEqual(e1["pinned"], "codex/gpt-6.1-terra/high")
        self.assertEqual(e1["profile_routes"], expected_routes)
        self.assertNotIn("pinned", e2)
        self.assertEqual(e2["profile_routes"], expected_routes)
        self.assertEqual(e2["refusal_of"]["assignment"], first["assignment"])

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        r1 = self.record_by_id(first["assignment"], typed_status=status_doc)
        r2 = self.record_by_id(hop["assignment"], typed_status=status_doc)
        self.assertEqual(r1["pinned"], "codex/gpt-6.1-terra/high")
        self.assertEqual(r1["profile_routes"], expected_routes)
        self.assertNotIn("pinned", r2)
        self.assertEqual(r2["profile_routes"], expected_routes)

    def test_follow_up_copies_parent_pinned_and_profile_routes(self):
        # Pinned + overlaid parent investigation.
        self.write_pin_config(pinned="codex/gpt-6.1-terra/high")
        self.set_profile_overlay("scout-swap", "scout=claude/opus/high codex/gpt-6.1-terra/high")
        parent = commands.dispatch(
            self.repo, None, profile="scout", title="inv 1", spec="Investigate.",
        )
        self.finish(parent["task"], {"outcome": "succeeded", "summary": "part 1"})

        # Mutate config before follow-up: clear Pin, drop overlay, change scout base routes.
        self.write_pin_config(pinned="null", scout="antigravity/gemini-4-neon/medium")

        child = commands.dispatch(
            self.repo, None, follow_up=parent["assignment"], spec="Follow up.",
        )
        expected_routes = ["claude/opus/high", "codex/gpt-6.1-terra/high"]

        child_entry = self.assignment_entry(child["assignment"])
        self.assertEqual(child_entry["pinned"], "codex/gpt-6.1-terra/high")
        self.assertEqual(child_entry["profile_routes"], expected_routes)

        child_rec = self.record_by_id(child["assignment"])
        self.assertEqual(child_rec["pinned"], "codex/gpt-6.1-terra/high")
        self.assertEqual(child_rec["profile_routes"], expected_routes)

        # Unpinned parent follow-up omits pinned and copies profile_routes.
        parent2 = commands.dispatch(self.repo, None, profile="scout", title="inv 2", spec="Investigate 2.")
        self.finish(parent2["task"], {"outcome": "succeeded", "summary": "part 2"})
        self.write_pin_config(pinned="claude/sonnet/high", scout="claude/opus/high")
        child2 = commands.dispatch(self.repo, None, follow_up=parent2["assignment"], spec="Follow up 2.")
        c2_entry = self.assignment_entry(child2["assignment"])
        self.assertNotIn("pinned", c2_entry)
        self.assertEqual(c2_entry["profile_routes"], ["antigravity/gemini-4-neon/medium"])
        c2_rec = self.record_by_id(child2["assignment"])
        self.assertNotIn("pinned", c2_rec)
        self.assertEqual(c2_rec["profile_routes"], ["antigravity/gemini-4-neon/medium"])

    def test_folder_dispatch_records_pinned_and_profile_routes(self):
        folder = (self.tmp / "analysts").resolve()
        folder.mkdir(parents=True)
        row = {"id": "folder:f-1", "repoId": FOLDER_PROJECT, "path": str(folder),
               "address": "folder:f-1", "instanceId": "i-1"}
        self.set_orca(folders=[row], repos={FOLDER_PROJECT: "folder"}, terminals={"term_a": "folder:f-1"})
        self.write_pin_config(pinned="claude/sonnet/high")
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_a"}):
            commands.open_(folder, text="Plan work", objective="layout", criteria=["plan"], delivery=False)
            disp = commands.dispatch(folder, "layout", profile="scout", title="folder inv", spec="Explore.")
            status_doc = commands.status(folder, "layout", remote=False, typed=True)
        expected_routes = ["antigravity/gemini-4-neon/medium", "codex/gpt-6.1-terra/high"]
        entry = self.assignment_entry(disp["assignment"], target=log.path(f"folder-{FOLDER_PROJECT}", "layout"))
        self.assertEqual(entry["pinned"], "claude/sonnet/high")
        self.assertEqual(entry["profile_routes"], expected_routes)
        rec = self.record_by_id(disp["assignment"], typed_status=status_doc)
        self.assertEqual(rec["pinned"], "claude/sonnet/high")
        self.assertEqual(rec["profile_routes"], expected_routes)

    def test_older_records_without_pinned_or_profile_routes_stay_valid(self):
        # Strip pinned and profile_routes from a logged assignment to simulate an older log.
        disp = commands.dispatch(self.repo, None, profile="scout", title="older record", spec="Look.")
        self.finish(disp["task"], {"outcome": "succeeded", "summary": "done"})
        target = log.path("acme--widgets", self.objective)
        stripped = []
        for line in target.read_text().splitlines():
            obj = json.loads(line)
            if obj.get("kind") == "assignment":
                obj.pop("pinned", None)
                obj.pop("profile_routes", None)
            stripped.append(json.dumps(obj))
        target.write_text("\n".join(stripped) + "\n")

        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        rec = self.record_by_id(disp["assignment"], typed_status=status_doc)
        self.assertEqual(rec["profile"], "scout")
        self.assertNotIn("pinned", rec)
        self.assertNotIn("profile_routes", rec)

        # Follow-up of an older parent also stays valid and omits both keys.
        child = commands.dispatch(self.repo, None, follow_up=disp["assignment"], spec="Next.")
        c_rec = self.record_by_id(child["assignment"])
        self.assertNotIn("pinned", c_rec)
        self.assertNotIn("profile_routes", c_rec)

    def test_review_dispatch_records_pinned_and_profile_routes(self):
        # Implement first so review has a commit to inspect.
        impl = commands.dispatch(
            self.repo, None, profile="build-fast", title="impl", spec="Implement.", paths_=["src/"],
        )
        commit = self.commit({"src/app.py": "x = 1\n"})
        self.finish(impl["task"], {"outcome": "succeeded", "commit": commit, "summary": "done"})
        commands.accept(self.repo, None, impl["assignment"], integrated=commit)

        # Pinned review (different family from antigravity author).
        self.write_pin_config(pinned="codex/gpt-6.1-terra/high")
        rev_pinned = commands.dispatch(
            self.repo, None, profile="review-fast", title="pinned rev", spec="Review.",
        )
        self.finish(rev_pinned["task"], {"outcome": "succeeded", "verdict": "pass", "findings": [], "summary": "ok"})
        commands.accept(self.repo, None, rev_pinned["assignment"])

        # Unpinned review.
        self.write_pin_config(pinned="null")
        rev_unpinned = commands.dispatch(
            self.repo, None, profile="review-fast", title="unpinned rev", spec="Review again.",
        )

        expected_routes = ["codex/gpt-6.1-terra/high", "antigravity/gemini-4-neon/high"]
        status_doc = commands.status(self.repo, None, remote=False, typed=True)
        r_pinned = self.record_by_id(rev_pinned["assignment"], typed_status=status_doc)
        r_unpinned = self.record_by_id(rev_unpinned["assignment"], typed_status=status_doc)
        self.assertEqual(r_pinned["pinned"], "codex/gpt-6.1-terra/high")
        self.assertEqual(r_pinned["profile_routes"], expected_routes)
        self.assertNotIn("pinned", r_unpinned)
        self.assertEqual(r_unpinned["profile_routes"], expected_routes)

    def test_resolution_unit_pinned_and_profile_routes(self):
        self.write_pin_config(pinned="claude/sonnet/high")
        prefs = routefile.load()

        res_pinned = routefile.resolve_dispatch(prefs, profile="build-fast")
        self.assertTrue(res_pinned.ok)
        self.assertEqual(res_pinned.pinned, "claude/sonnet/high")
        self.assertEqual(res_pinned.profile_routes, ("antigravity/gemini-4-neon/medium", "codex/gpt-6.1-terra/high"))

        res_hop = routefile.resolve_dispatch(
            prefs, profile="build-fast", refusal_hop=True, refused_agents={"codex"},
        )
        self.assertTrue(res_hop.ok)
        self.assertIsNone(res_hop.pinned)
        self.assertEqual(res_hop.profile_routes, ("antigravity/gemini-4-neon/medium", "codex/gpt-6.1-terra/high"))

        self.write_pin_config(pinned="null")
        prefs_unpinned = routefile.load()
        res_unpinned = routefile.resolve_dispatch(prefs_unpinned, profile="build-fast")
        self.assertTrue(res_unpinned.ok)
        self.assertIsNone(res_unpinned.pinned)
        self.assertEqual(res_unpinned.profile_routes, ("antigravity/gemini-4-neon/medium", "codex/gpt-6.1-terra/high"))

        res_no_prof = routefile.resolve_dispatch(
            prefs_unpinned, role="investigate", route="claude/opus/high", reason="explicit",
        )
        self.assertTrue(res_no_prof.ok)
        self.assertIsNone(res_no_prof.pinned)
        self.assertIsNone(res_no_prof.profile)
        self.assertEqual(res_no_prof.profile_routes, ())
