import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from pod import cli, commands, log, orca, state
from tests.core.support import CoreCase, ROUTES

SKILLS = str(Path(__file__).resolve().parents[2] / "skills")


class WaitTests(CoreCase):
    def run_pod(self, *argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        here = os.getcwd()
        os.chdir(cwd or self.repo)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(list(argv))
        finally:
            os.chdir(here)
        return code, out.getvalue(), err.getvalue()

    def test_state_facts_include_wait_and_wait_cleared(self):
        self.assertIn("wait", state.FACTS)
        self.assertIn("wait_cleared", state.FACTS)

    def test_set_list_clear_reset_idempotent_and_exact_fact_shape(self):
        stamps = iter(f"2026-01-01T00:00:{second:02d}Z" for second in range(1, 40))
        with patch.object(log, "now", side_effect=lambda: next(stamps)):
            self.opened()

            # Empty waits: JSON always carries waits:[], plain text omits waits.
            code, out, err = self.run_pod("status", "--local", "--json")
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["waits"], [])
            code, plain_empty, err = self.run_pod("status", "--local")
            self.assertEqual((code, err), (0, ""))
            self.assertNotIn("waits:", plain_empty)

            # Set multiple repeatable waits (covering all five allowed types and colon in value).
            code, out, err = self.run_pod(
                "record",
                "--wait", "release:0.23.45",
                "--wait", "owner:oq-1",
                "--wait", "designer:r2",
                "--wait", "issue:419",
                "--wait", "parked:card:7",
                "--json",
            )
            self.assertEqual((code, err), (0, ""))
            recorded = json.loads(out)
            self.assertEqual(len(recorded["entries"]), 5)

            entries = self.entries("widget")
            wait_facts = [entries[n] for n in recorded["entries"]]
            self.assertEqual(
                [(f["kind"], f["fact"], f["type"], f["value"]) for f in wait_facts],
                [
                    ("fact", "wait", "release", "0.23.45"),
                    ("fact", "wait", "owner", "oq-1"),
                    ("fact", "wait", "designer", "r2"),
                    ("fact", "wait", "issue", "419"),
                    ("fact", "wait", "parked", "card:7"),
                ],
            )
            for fact in wait_facts:
                self.assertEqual(set(fact), {"kind", "fact", "type", "value", "n", "at"})

            # Single-objective JSON lists waits in log order with epoch seconds.
            shown = commands.status(self.repo, "widget", remote=False, typed=True)
            self.assertEqual(
                [(w["type"], w["value"]) for w in shown["waits"]],
                [
                    ("release", "0.23.45"),
                    ("owner", "oq-1"),
                    ("designer", "r2"),
                    ("issue", "419"),
                    ("parked", "card:7"),
                ],
            )
            for row, fact in zip(shown["waits"], wait_facts):
                self.assertEqual(set(row), {"type", "value", "at"})
                self.assertEqual(row["at"], commands._epoch(fact["at"]))
                self.assertIsInstance(row["at"], int)

            # Single-objective plain status prints one line `waits: release:... owner:...`.
            code, plain_out, err = self.run_pod("status", "--local")
            self.assertEqual((code, err), (0, ""))
            wait_lines = [line for line in plain_out.splitlines() if line.startswith("waits:")]
            self.assertEqual(
                wait_lines,
                ["waits: release:0.23.45 owner:oq-1 designer:r2 issue:419 parked:card:7"],
            )

            # Idempotent set appends no new fact and succeeds cleanly.
            before_repeat = self.entries("widget")
            code, out, err = self.run_pod("record", "--wait", "release:0.23.45", "--json")
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["entries"], [])
            self.assertEqual(self.entries("widget"), before_repeat)

            # Duplicate --wait in one call appends only one fact.
            code, out, err = self.run_pod(
                "record", "--wait", "release:#42", "--wait", "release:#42", "--json",
            )
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(len(json.loads(out)["entries"]), 1)

            # Clear two waits (repeatable).
            code, out, err = self.run_pod(
                "record", "--clear-wait", "release:0.23.45", "--clear-wait", "designer:r2", "--json",
            )
            self.assertEqual((code, err), (0, ""))
            cleared_ids = json.loads(out)["entries"]
            self.assertEqual(len(cleared_ids), 2)
            cleared_facts = [self.entries("widget")[n] for n in cleared_ids]
            self.assertEqual(
                [(f["kind"], f["fact"], f["type"], f["value"]) for f in cleared_facts],
                [
                    ("fact", "wait_cleared", "release", "0.23.45"),
                    ("fact", "wait_cleared", "designer", "r2"),
                ],
            )
            for fact in cleared_facts:
                self.assertEqual(set(fact), {"kind", "fact", "type", "value", "n", "at"})

            after_clear = commands.status(self.repo, "widget", remote=False, typed=True)
            self.assertEqual(
                [(w["type"], w["value"]) for w in after_clear["waits"]],
                [
                    ("owner", "oq-1"),
                    ("issue", "419"),
                    ("parked", "card:7"),
                    ("release", "#42"),
                ],
            )

            # Re-setting a previously cleared wait re-adds it at the end with the new setting timestamp.
            first_at = shown["waits"][0]["at"]
            code, out, err = self.run_pod("record", "--wait", "release:0.23.45", "--json")
            self.assertEqual((code, err), (0, ""))
            reset_id = json.loads(out)["entries"][0]
            reset_fact = self.entries("widget")[reset_id]
            after_reset = commands.status(self.repo, "widget", remote=False, typed=True)
            self.assertEqual(
                [(w["type"], w["value"]) for w in after_reset["waits"]],
                [
                    ("owner", "oq-1"),
                    ("issue", "419"),
                    ("parked", "card:7"),
                    ("release", "#42"),
                    ("release", "0.23.45"),
                ],
            )
            self.assertEqual(after_reset["waits"][-1]["at"], commands._epoch(reset_fact["at"]))
            self.assertGreater(after_reset["waits"][-1]["at"], first_at)

    def test_validation_bad_shapes_unknown_types_and_limits(self):
        self.opened()
        before = self.entries("widget")

        # Exactly 120-char value succeeds.
        max_val = "v" * 120
        commands.record(self.repo, "widget", wait=[f"release:{max_val}"])
        self.assertEqual(commands.status(self.repo, "widget", remote=False, typed=True)["waits"][0]["value"], max_val)
        commands.record(self.repo, "widget", clear_wait=[f"release:{max_val}"])

        # Private-use (Unicode category Co) and other printable characters are allowed.
        pua_wait = "parked:a\ue000b"
        commands.record(self.repo, "widget", wait=[pua_wait])
        self.assertEqual(
            [(w["type"], w["value"]) for w in commands.status(self.repo, "widget", remote=False, typed=True)["waits"]],
            [("parked", "a\ue000b")],
        )
        commands.record(self.repo, "widget", clear_wait=[pua_wait])
        after_max = self.entries("widget")

        bad_inputs = [
            "",
            "release",
            "release:",
            ":value",
            "unknown:123",
            "RELEASE:0.23.45",
            " release:0.23.45",
            "release:0.23.45 ",
            "release: 0.23.45",
            "release:a b",
            "release:a\tb",
            "release:a\nb",
            "release:a\rb",
            "release:a\x00b",
            "release:a\x1bb",
            "release:a\x7fb",
            "release:a\u200bb",
            "release:" + ("a" * 121),
            "blocked:foo",
        ]
        for bad in bad_inputs:
            for kwarg in ("wait", "clear_wait"):
                with self.subTest(bad=bad, kwarg=kwarg):
                    err = self.refused("wait_invalid", commands.record, self.repo, "widget", **{kwarg: [bad]})
                    combined = f"{err} {err.fix}"
                    self.assertIn("TYPE:VALUE", combined)
                    for allowed in ("release", "owner", "designer", "issue", "parked"):
                        self.assertIn(allowed, combined)
                    self.assertEqual(self.entries("widget"), after_max)

        # Atomic refusal: a valid wait paired with an invalid one writes nothing.
        self.refused("wait_invalid", commands.record, self.repo, "widget", wait=["release:0.23.45", "bogus:1"])
        self.assertEqual(self.entries("widget"), after_max)
        self.assertGreater(len(after_max), len(before))

    def test_surrogate_escaped_bytes_refused_via_cli_leaving_incomplete_tail_untouched(self):
        self.opened()
        target, _, _, _ = commands.locate(self.repo, "widget")
        with target.open("ab") as fh:
            fh.write(b'{"partial":true')
        raw_before = target.read_bytes()

        env = {**os.environ, "PYTHONPATH": SKILLS}
        for flag in ("--wait", "--clear-wait"):
            with self.subTest(flag=flag):
                proc = subprocess.run(
                    [sys.executable, "-m", "pod", "record", flag, b"parked:a\xffb", "--json"],
                    cwd=self.repo,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual((proc.returncode, proc.stderr), (2, ""))
                refused = json.loads(proc.stdout)["refused"]
                self.assertEqual(refused["code"], "wait_invalid")
                self.assertEqual(target.read_bytes(), raw_before)

    def test_clear_not_set_refused_atomically(self):
        self.opened()
        commands.record(self.repo, "widget", wait=["release:0.23.45"])
        before = self.entries("widget")

        # Never set -> wait_not_set.
        self.refused("wait_not_set", commands.record, self.repo, "widget", clear_wait=["owner:oq-1"])
        # Wrong value for existing type -> wait_not_set (exact TYPE:VALUE match).
        self.refused("wait_not_set", commands.record, self.repo, "widget", clear_wait=["release:0.23.46"])
        # Wrong type for existing value -> wait_not_set.
        self.refused("wait_not_set", commands.record, self.repo, "widget", clear_wait=["issue:0.23.45"])
        # Atomic: clearing one set and one unset in a single call writes nothing.
        self.refused("wait_not_set", commands.record, self.repo, "widget",
                     clear_wait=["release:0.23.45", "owner:missing"])
        # Atomic: clearing the same wait twice in one call writes nothing.
        self.refused("wait_not_set", commands.record, self.repo, "widget",
                     clear_wait=["release:0.23.45", "release:0.23.45"])
        self.assertEqual(self.entries("widget"), before)

        # After clearing once, clearing again refuses with wait_not_set.
        commands.record(self.repo, "widget", clear_wait=["release:0.23.45"])
        after_clear = self.entries("widget")
        self.refused("wait_not_set", commands.record, self.repo, "widget", clear_wait=["release:0.23.45"])
        self.assertEqual(self.entries("widget"), after_clear)

    def test_closed_and_dropped_objectives_refuse_changes_and_keep_waits_readable(self):
        # Closed (--no-delivery) objective.
        commands.open_(self.repo, text="Done task", objective="done-obj", delivery=False)
        commands.record(self.repo, "done-obj", wait=["release:0.23.45", "owner:oq-1"])
        commands.record(self.repo, "done-obj", clear_wait=["owner:oq-1"])
        commands.record(self.repo, "done-obj", met=["c1"], why="finished")
        closed_entries = self.entries("done-obj")

        self.refused("objective_closed", commands.record, self.repo, "done-obj", wait=["issue:419"])
        self.refused("objective_closed", commands.record, self.repo, "done-obj", wait=["release:0.23.45"])
        self.refused("objective_closed", commands.record, self.repo, "done-obj", clear_wait=["release:0.23.45"])
        self.assertEqual(self.entries("done-obj"), closed_entries)

        # Stored wait stays readable in both JSON and plain status.
        closed_json = commands.status(self.repo, "done-obj", remote=False, typed=True)
        self.assertEqual(closed_json["state"], "closed")
        self.assertEqual([(w["type"], w["value"]) for w in closed_json["waits"]], [("release", "0.23.45")])
        closed_plain = commands.status(self.repo, "done-obj", remote=False, typed=False)
        self.assertEqual(closed_plain["waits"], "release:0.23.45")

        # Dropped objective.
        commands.open_(self.repo, text="Drop task", objective="drop-obj", criteria=["x"])
        commands.record(self.repo, "drop-obj", wait=["parked:card-9"])
        commands.drop(self.repo, "drop-obj", why="superseded")
        dropped_entries = self.entries("drop-obj")

        self.refused("objective_closed", commands.record, self.repo, "drop-obj", wait=["release:main"])
        self.refused("objective_closed", commands.record, self.repo, "drop-obj", clear_wait=["parked:card-9"])
        self.assertEqual(self.entries("drop-obj"), dropped_entries)

        dropped_json = commands.status(self.repo, "drop-obj", remote=False, typed=True)
        self.assertEqual(dropped_json["state"], "dropped")
        self.assertEqual([(w["type"], w["value"]) for w in dropped_json["waits"]], [("parked", "card-9")])

    def test_owner_rule_and_folder_guard(self):
        run = orca.run_create("Owned task")
        commands.open_(self.repo, text="Owned task", objective="owned", criteria=["it works"], run=run)
        commands.record(self.repo, "owned", wait=["release:0.23.45"])
        before = self.entries("owned")

        # Non-owner refused for both --wait and --clear-wait.
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_other"
        self.refused("not_current_owner", commands.record, self.repo, "owned", wait=["owner:oq-1"])
        self.refused("not_current_owner", commands.record, self.repo, "owned", clear_wait=["release:0.23.45"])
        self.assertEqual(self.entries("owned"), before)

        # Unreadable Orca refused with orca_unknown.
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"
        self.set_orca(fail="run-current")
        self.refused("orca_unknown", commands.record, self.repo, "owned", wait=["owner:oq-1"])
        self.assertEqual(self.entries("owned"), before)
        self.set_orca(fail=None)

        # Owner succeeds.
        commands.record(self.repo, "owned", clear_wait=["release:0.23.45"], wait=["owner:oq-1"])
        shown = commands.status(self.repo, "owned", remote=False, typed=True)
        self.assertEqual([(w["type"], w["value"]) for w in shown["waits"]], [("owner", "oq-1")])

        # Folder workspace: own workspace succeeds, sibling workspace refused with folder_binding_mismatch.
        folder = (self.tmp / "desk").resolve()
        folder.mkdir()
        ws1 = {"id": "folder:desk-1", "repoId": "proj_desk", "path": str(folder),
               "address": "folder:desk-1", "instanceId": "inst_1"}
        ws2 = {"id": "folder:desk-2", "repoId": "proj_desk", "path": str(folder),
               "address": "folder:desk-2", "instanceId": "inst_2"}
        self.set_orca(
            repos={"proj_desk": "folder"},
            folders=[ws1, ws2],
            terminals={"term_one": "folder:desk-1", "term_sibling": "folder:desk-2"},
        )
        commands.open_(folder, text="Desk work", objective="desk-1", delivery=False)
        commands.record(folder, "desk-1", wait=["designer:r1"])
        desk_log = log.path("folder-proj_desk", "desk-1")
        desk_before = log.read(desk_log)

        os.environ["ORCA_TERMINAL_HANDLE"] = "term_sibling"
        self.refused("folder_binding_mismatch", commands.record, folder, "desk-1", wait=["owner:oq-2"])
        self.refused("folder_binding_mismatch", commands.record, folder, "desk-1", clear_wait=["designer:r1"])
        self.assertEqual(log.read(desk_log), desk_before)

    def test_sibling_git_worktree_refused_with_workspace_mismatch(self):
        self.opened()
        commands.record(self.repo, "widget", wait=["release:0.23.45"])
        sibling = (self.tmp / "sibling-wt").resolve()
        self.git(self.repo, "worktree", "add", "-q", "-b", "sibling-branch", str(sibling), "main")
        before = self.entries("widget")

        # Both --wait and --clear-wait from a sibling linked worktree with --objective ID are refused.
        for argv in (
            ("record", "--objective", "widget", "--wait", "owner:oq-1", "--json"),
            ("record", "--objective", "widget", "--clear-wait", "release:0.23.45", "--json"),
        ):
            with self.subTest(argv=argv):
                code, out, err = self.run_pod(*argv, cwd=sibling)
                self.assertEqual((code, err), (2, ""))
                refused = json.loads(out)["refused"]
                self.assertEqual(refused["code"], "workspace_mismatch")
                self.assertIn(str(self.repo), refused["message"])
                self.assertEqual(self.entries("widget"), before)

        # Sibling worktree with an objective that HAS a Run owned by another terminal still gets
        # workspace_mismatch (stored-worktree check runs before the owner check).
        run = orca.run_create("Owned sibling task")
        commands.open_(self.repo, text="Owned sibling task", objective="owned-wt", criteria=["it works"], run=run)
        commands.record(self.repo, "owned-wt", wait=["release:0.23.45"])
        owned_before = self.entries("owned-wt")
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_other"
        try:
            for argv in (
                ("record", "--objective", "owned-wt", "--wait", "owner:oq-1", "--json"),
                ("record", "--objective", "owned-wt", "--clear-wait", "release:0.23.45", "--json"),
            ):
                with self.subTest(non_owner_sibling=argv):
                    code, out, err = self.run_pod(*argv, cwd=sibling)
                    self.assertEqual((code, err), (2, ""))
                    refused = json.loads(out)["refused"]
                    self.assertEqual(refused["code"], "workspace_mismatch")
                    self.assertEqual(self.entries("owned-wt"), owned_before)
        finally:
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"

        # Recording from a subdirectory of the objective's own worktree still works.
        subdir = self.repo / "nested"
        subdir.mkdir()
        commands.record(subdir, "widget", clear_wait=["release:0.23.45"], wait=["owner:oq-1"])
        shown = commands.status(self.repo, "widget", remote=False, typed=True)
        self.assertEqual([(w["type"], w["value"]) for w in shown["waits"]], [("owner", "oq-1")])

    def test_wait_exclusive_of_other_record_actions_and_no_partial_writes(self):
        self.opened()
        # --wait and --clear-wait combine with each other.
        commands.record(self.repo, "widget", wait=["owner:oq-1"])
        commands.record(self.repo, "widget", clear_wait=["owner:oq-1"], wait=["release:0.23.45"])
        shown = commands.status(self.repo, "widget", remote=False, typed=True)
        self.assertEqual([(w["type"], w["value"]) for w in shown["waits"]], [("release", "0.23.45")])
        before = self.entries("widget")

        # Failing-check path: --wait + --check (exit != 0) + --met refuses up front without writing anything.
        self.refused(
            "wait_exclusive", commands.record, self.repo, "widget",
            wait=["owner:oq-2"], check="false", met=["c1"],
        )
        self.assertEqual(self.entries("widget"), before)

        # Unbound-check path: dirty worktree + --wait + --check + --met refuses up front without writing anything.
        dirty = self.repo / "untracked.tmp"
        dirty.write_text("dirty\n", encoding="utf-8")
        try:
            self.refused(
                "wait_exclusive", commands.record, self.repo, "widget",
                wait=["owner:oq-2"], check="true", met=["c1"],
            )
            self.assertEqual(self.entries("widget"), before)
        finally:
            dirty.unlink()

        # A note joins them in the same call; a refused wait leaves the note unwritten too.
        self.refused("wait_not_set", commands.record, self.repo, "widget", clear_wait=["owner:oq-9"], note="lost")
        self.refused("wait_exclusive", commands.record, self.repo, "widget",
                     wait=["owner:oq-2"], note="waiting on j3w1", decision="go")
        self.assertEqual(self.entries("widget"), before)
        joined = commands.record(self.repo, "widget", clear_wait=["release:0.23.45"], wait=["owner:oq-2"],
                                 note="waiting on j3w1")
        self.assertEqual(joined["recorded"], ["wait cleared (release:0.23.45)", "wait set (owner:oq-2)", "note updated"])
        after = commands.fold(self.entries("widget"))
        self.assertEqual(after.objective["note"], "waiting on j3w1")
        self.assertEqual([(w["type"], w["value"]) for w in after.active_waits()], [("owner", "oq-2")])

        # Explicitly supplied empty non-wait options (e.g. --facts '') are still refused before any write.
        commands.record(self.repo, "widget", wait=["parked:x"])
        before_empty = self.entries("widget")
        for argv in (
            ("record", "--clear-wait", "parked:x", "--facts", "", "--json"),
            ("record", "--wait", "owner:oq-2", "--paths", "", "--json"),
            ("record", "--wait", "owner:oq-2", "--note", "", "--json"),
        ):
            with self.subTest(empty_opt=argv):
                code, out, err = self.run_pod(*argv)
                self.assertEqual((code, err), (2, ""))
                self.assertEqual(json.loads(out)["refused"]["code"], "wait_exclusive")
                self.assertEqual(self.entries("widget"), before_empty)
        active = [(w["type"], w["value"]) for w in commands.status(self.repo, "widget", remote=False, typed=True)["waits"]]
        self.assertIn(("parked", "x"), active)

        # Exclusive with --coordinator-refused and --auto-round.
        run = orca.run_create("Excl task")
        commands.open_(self.repo, text="Excl task", objective="excl", criteria=["x"], run=run)
        self.refused("coordinator_refused_exclusive", commands.record, self.repo, "excl",
                     coordinator_refused=True, run=run, terminal="term_one", why="refused",
                     wait=["release:0.23.45"])
        self.refused("auto_round_exclusive", commands.record, self.repo, "excl",
                     auto_round=True, why="narrow", wait=["release:0.23.45"])

    def test_status_all_names_the_repository_of_same_named_objectives(self):
        body = "## Proof of Done\n- [ ] it works\n"
        self.issue(482, "PES: Same number", body)
        other = self.tmp / "other"
        self.git(self.tmp, "clone", "-q", "-b", "main", str(self.bare), str(other))
        url = "https://github.com/acme/gadgets.git"
        self.git(other, "config", f"url.{self.bare}.insteadOf", url)
        self.git(other, "remote", "set-url", "origin", url)
        self.git(other, "switch", "-q", "-c", "other-work")

        expected = {"acme/widgets": (self.repo, "term_one", ["release:1.2.3", "owner:oq-1"]),
                    "acme/gadgets": (other, "term_other", ["issue:7"])}
        facts = {}
        for repository, (cwd, terminal, waits) in expected.items():
            os.environ["ORCA_TERMINAL_HANDLE"] = terminal
            run = orca.run_create(repository)
            opened = commands.open_(cwd, source="482", run=run)
            self.assertEqual(opened["objective"], "issue-482")
            commands.record(cwd, "issue-482", wait=waits)
            facts[repository] = (run, commands.record(cwd, "issue-482", coordinator_refused=True, run=run,
                                                      terminal=terminal, why="refused")["fact"])

        code, out, err = self.run_pod("status", "--all", "--json")
        self.assertEqual((code, err), (0, ""))
        listed = json.loads(out)
        self.assertEqual({(row["repository"], row["objective"]) for row in listed["objectives"]},
                         {(repository, "issue-482") for repository in expected})
        self.assertEqual({(row["repository"], row["objective"], f"{row['type']}:{row['value']}") for row in listed["waits"]},
                         {(repository, "issue-482", wait) for repository, (_, _, waits) in expected.items() for wait in waits})
        self.assertEqual({(row["repository"], row["objective"], row["run"]) for row in listed["coordinator_refusals"]},
                         {(repository, "issue-482", run) for repository, (run, _) in facts.items()})

        code, text, err = self.run_pod("status", "--all")
        self.assertEqual((code, err), (0, ""))
        for repository, (_, terminal, waits) in expected.items():
            run, fact = facts[repository]
            self.assertIn(f"{repository} issue-482: {' '.join(waits)}\n", text)
            self.assertIn(f"{repository} #{fact} issue-482 {run} {terminal}: refused", text)

        # One objective keeps its own shape: the repository is already named there.
        single = commands.status(other, None, remote=False, typed=True)
        self.assertEqual([set(row) for row in single["waits"]], [{"type", "value", "at"}])
        self.assertNotIn("repository", single["coordinator_refusals"][0])

    def test_status_all_json_and_text_preserve_row_and_unaccepted_keys(self):
        self.write_routes(ROUTES)
        commands.open_(self.repo, text="Alpha", objective="alpha", criteria=["a works"])
        started = commands.dispatch(self.repo, "alpha", role="implement", title="write", spec="Write.", paths_=["a.py"])
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_beta"
        run_b = orca.run_create("Beta")
        commands.open_(self.repo, text="Beta", objective="beta", criteria=["b works"], run=run_b)
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_closed"
        commands.open_(self.repo, text="Gamma", objective="gamma", delivery=False)

        code, before_out, err = self.run_pod("status", "--all", "--json")
        self.assertEqual((code, err), (0, ""))
        before_all = json.loads(before_out)
        self.assertEqual(set(before_all), {"schema", "objectives", "coordinator_refusals"})
        self.assertNotIn("waits", before_all)
        before_alpha = next(row for row in before_all["objectives"] if row["objective"] == "alpha")
        before_row_keys = set(before_alpha)
        before_unaccepted_keys = set(before_alpha["unaccepted"][0])
        before_assignment_records = before_alpha["assignment_records"]
        before_events = before_alpha["events"]

        # With one active wait, `--all --json` carries top-level `waits`.
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_one"
        commands.record(self.repo, "alpha", wait=["release:0.23.45"])
        code, one_out, err = self.run_pod("status", "--all", "--json")
        self.assertEqual((code, err), (0, ""))
        one_all = json.loads(one_out)
        self.assertEqual(set(one_all), {"schema", "objectives", "coordinator_refusals", "waits"})
        self.assertEqual(
            [(item["objective"], item["type"], item["value"]) for item in one_all["waits"]],
            [("alpha", "release", "0.23.45")],
        )

        # Record additional waits on alpha, beta, and gamma (then close gamma so --all omits gamma's wait).
        commands.record(self.repo, "alpha", wait=["owner:oq-1"])
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_beta"
        commands.record(self.repo, "beta", wait=["issue:419"])
        os.environ["ORCA_TERMINAL_HANDLE"] = "term_closed"
        commands.record(self.repo, "gamma", wait=["parked:card-1"])
        commands.record(self.repo, "gamma", met=["c1"], why="done")

        code, out, err = self.run_pod("status", "--all", "--json")
        self.assertEqual((code, err), (0, ""))
        after_all = json.loads(out)
        self.assertEqual(after_all["schema"], "pod-objectives/v1")
        self.assertIn("coordinator_refusals", after_all)
        self.assertIn("waits", after_all)

        after_alpha = next(row for row in after_all["objectives"] if row["objective"] == "alpha")
        self.assertEqual(set(after_alpha), before_row_keys)
        self.assertEqual(set(after_alpha["unaccepted"][0]), before_unaccepted_keys)
        self.assertEqual(after_alpha["assignment_records"], before_assignment_records)
        self.assertEqual(after_alpha["events"], before_events)
        self.assertNotIn("waits", after_alpha)
        self.assertEqual(started["assignment"], after_alpha["unaccepted"][0]["assignment"])

        self.assertEqual(
            [(item["objective"], item["type"], item["value"]) for item in after_all["waits"]],
            [
                ("alpha", "release", "0.23.45"),
                ("alpha", "owner", "oq-1"),
                ("beta", "issue", "419"),
            ],
        )
        for item in after_all["waits"]:
            self.assertEqual(set(item), {"objective", "repository", "type", "value", "at"})
            self.assertIsInstance(item["at"], int)

        # Plain-text `pod status --all` includes open waits and omits closed gamma.
        code, text_all, err = self.run_pod("status", "--all")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("alpha: release:0.23.45 owner:oq-1", text_all)
        self.assertIn("beta: issue:419", text_all)
        self.assertNotIn("parked:card-1", text_all)
