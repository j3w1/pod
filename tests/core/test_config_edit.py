import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pod import paths
from pod.errors import PodError
from pod.models import edit
from tests.core.support import CoreCase


class ConfigEditLockTests(CoreCase):
    def editor(self, change=None, *, status=0, text="# edited\n", mutate=None):
        def run(command, **_):
            copy = command[-1]
            if mutate:
                mutate(copy)
            elif text is not None:
                with open(copy, "a", encoding="utf-8") as handle:
                    handle.write(text)
            if change:
                change()
            return SimpleNamespace(returncode=status)
        return patch("subprocess.run", side_effect=run)

    def kept(self):
        return list(paths.route_file().parent.glob(".config-edit-*"))

    def test_an_unchallenged_edit_is_saved_and_the_copy_is_gone(self):
        target = paths.route_file()
        with self.editor():
            edit.edit_in_editor(target, ["ed"])
        self.assertTrue(target.read_text().endswith("# edited\n"))
        self.assertEqual(self.kept(), [])

    def test_a_save_made_while_the_editor_was_open_is_never_lost(self):
        target = paths.route_file()
        with self.editor(change=lambda: edit.apply(preferred="codex/sol/high")):
            with self.assertRaises(PodError) as caught:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(caught.exception.code, "preferences_changed")
        self.assertIn("preferred: codex/sol/high", target.read_text())
        self.assertTrue(self.kept()[0].read_text().endswith("# edited\n"))
        self.assertIn(str(self.kept()[0]), str(caught.exception))

    def test_a_failed_or_missing_editor_installs_nothing(self):
        target = paths.route_file()
        before = target.read_bytes()
        with self.editor(status=7):
            with self.assertRaises(PodError) as caught:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(caught.exception.code, "editor_failed")
        self.assertEqual(target.read_bytes(), before)
        self.assertIn(str(self.kept()[0]), str(caught.exception))       # the edit it made is reported
        self.kept()[0].unlink()
        with patch("subprocess.run", side_effect=FileNotFoundError(2, "No such file")):
            with self.assertRaises(PodError) as missing:
                edit.edit_in_editor(target, ["nope"])
        self.assertEqual(missing.exception.code, "editor_failed")
        self.assertEqual((target.read_bytes(), self.kept()), (before, []))

    def test_an_unreadable_result_is_not_installed_but_an_invalid_original_may_be_repaired(self):
        target = paths.route_file()
        before = target.read_bytes()
        with self.editor(text="\t: not: [yaml\n"):
            with self.assertRaises(PodError) as caught:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(caught.exception.code, "preferences_invalid")
        self.assertEqual(target.read_bytes(), before)
        self.kept()[0].unlink()
        target.write_text("\t: not: [yaml\n")
        with self.editor(mutate=lambda copy: Path(copy).write_text(before.decode())):
            edit.edit_in_editor(target, ["ed"])
        self.assertEqual(target.read_bytes(), before)

    def test_a_symlink_or_a_removed_file_is_a_conflict_that_keeps_the_edit(self):
        target = paths.route_file()
        real = target.parent / "real.yaml"
        real.write_bytes(target.read_bytes())
        target.unlink()
        target.symlink_to(real)
        with self.assertRaises(PodError) as refused:
            edit.edit_in_editor(target, ["ed"])
        self.assertEqual(refused.exception.code, "preferences_invalid")
        self.assertTrue(target.is_symlink())
        target.unlink()
        target.write_bytes(real.read_bytes())
        with self.editor(change=target.unlink):
            with self.assertRaises(PodError) as gone:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(gone.exception.code, "preferences_changed")
        self.assertIn(str(self.kept()[0]), str(gone.exception))

    def test_the_saved_file_keeps_the_live_files_mode_whatever_the_editor_left(self):
        target = paths.route_file()
        target.chmod(0o600)

        def atomic_save(copy):
            data = Path(copy).read_text() + "# edited\n"
            os.unlink(copy)
            with open(copy, "w") as handle:
                handle.write(data)
            os.chmod(copy, 0o644)
        with self.editor(mutate=atomic_save):
            edit.edit_in_editor(target, ["ed"])
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_an_identical_replacement_a_symlinked_output_and_a_vanished_output_are_refused(self):
        target = paths.route_file()
        original = target.read_bytes()

        def swap_same_bytes():
            other = target.with_name("replacement.yaml")           # made while the old file still exists: a new inode
            other.write_bytes(original)
            os.replace(other, target)
        with self.editor(change=swap_same_bytes):
            with self.assertRaises(PodError) as same:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(same.exception.code, "preferences_changed")
        self.kept()[0].unlink()

        def symlink_output(copy):
            real = Path(copy).with_suffix(".real")
            real.write_bytes(b"x: 1\n")
            os.unlink(copy)
            os.symlink(real, copy)
        with self.editor(mutate=symlink_output):
            with self.assertRaises(PodError) as linked:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(linked.exception.code, "editor_failed")
        self.assertEqual(target.read_bytes(), original)
        for leftover in self.kept():
            leftover.unlink()
        with self.editor(mutate=lambda copy: os.unlink(copy), status=3):
            with self.assertRaises(PodError) as vanished:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(vanished.exception.code, "editor_failed")

    def test_a_concurrent_valid_save_beats_an_invalid_result_with_a_conflict(self):
        target = paths.route_file()
        with self.editor(text="\t: not: [yaml\n", change=lambda: edit.apply(preferred="codex/sol/high")):
            with self.assertRaises(PodError) as caught:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(caught.exception.code, "preferences_changed")

    def test_a_directory_or_unreadable_output_is_refused_without_deleting_a_regular_copy(self):
        target = paths.route_file()
        before = target.read_bytes()

        def directory_output(copy):
            os.unlink(copy)
            os.mkdir(copy)
        with self.editor(mutate=directory_output):
            with self.assertRaises(PodError) as caught:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(caught.exception.code, "editor_failed")
        self.kept()[0].rmdir()

        def unreadable(copy):
            Path(copy).write_text("# edited\n")
            os.chmod(copy, 0)
        with self.editor(mutate=unreadable):
            with self.assertRaises(PodError) as unread:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(unread.exception.code, "editor_failed")
        self.assertEqual(target.read_bytes(), before)
        kept = self.kept()
        self.assertEqual(len(kept), 1)                          # the person's only copy of the edit survives
        os.chmod(kept[0], 0o600)
        self.assertEqual(kept[0].read_text(), "# edited\n")

    def test_an_editor_save_that_lands_while_waiting_for_the_lock_is_kept_not_discarded(self):
        target = paths.route_file()
        before = target.read_bytes()
        real = edit._locked

        def later_save(path):
            for copy in path.parent.glob(".config-edit-*"):
                copy.write_text(copy.read_text() + "# later\n")
            return real(path)
        for variant in ("regular", "directory"):
            with self.subTest(variant=variant):
                def hook(path, variant=variant):
                    if variant == "regular":
                        return later_save(path)
                    for copy in path.parent.glob(".config-edit-*"):
                        copy.unlink()
                        copy.mkdir()
                    return real(path)
                with self.editor(), patch.object(edit, "_locked", side_effect=hook):
                    with self.assertRaises(PodError) as caught:
                        edit.edit_in_editor(target, ["ed"])
                self.assertEqual(caught.exception.code, "preferences_changed")
                self.assertEqual(target.read_bytes(), before)
                kept = self.kept()
                self.assertEqual(len(kept), 1)
                if variant == "regular":
                    self.assertTrue(kept[0].read_text().endswith("# later\n"))        # the newer save survives
                    kept[0].unlink()
                else:
                    kept[0].rmdir()

    def test_a_save_that_lands_after_install_is_kept_and_reported(self):
        target = paths.route_file()
        real = os.replace
        calls = []

        def replace(src, dst):
            calls.append(Path(src).name)
            if str(src).endswith(".yaml") and Path(dst) != target and Path(src).name.startswith(".config-edit-"):
                Path(src).write_text(Path(src).read_text() + "# after\n")      # the editor saves again just now
            return real(src, dst)
        with self.editor(), patch("os.replace", side_effect=replace):
            with self.assertRaises(PodError) as caught:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(caught.exception.code, "preferences_changed")
        self.assertTrue(target.read_text().endswith("# edited\n"))            # the validated snapshot was installed
        kept = list(target.parent.glob(".config-edit-*.done"))
        self.assertEqual(len(kept), 1)
        self.assertTrue(kept[0].read_text().endswith("# after\n"))

    def test_a_late_save_that_cannot_be_read_is_still_reported_with_its_path(self):
        target = paths.route_file()
        real = os.replace

        def replace(src, dst):
            if Path(src).name.startswith(".config-edit-") and Path(dst) != target:
                Path(src).write_text("# unreadable later\n")
                os.chmod(src, 0)
            return real(src, dst)
        with self.editor(), patch("os.replace", side_effect=replace):
            with self.assertRaises(PodError) as caught:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(caught.exception.code, "preferences_changed")
        kept = list(target.parent.glob(".config-edit-*.done"))
        self.assertEqual(len(kept), 1)
        self.assertIn(str(kept[0]), str(caught.exception))
        os.chmod(kept[0], 0o600)

    def test_staged_edit_refuses_disallowed_hold_reasons_for_role_and_pool_holds(self):
        from pod import routefile

        target = paths.route_file()
        before = target.read_bytes()
        role_cases = (
            "role_holds:\n  implement: owner=alice ref#369\n",
            'role_holds:\n  implement: "owner=alice see #369"\n',
            "role_holds:\n  implement: 'owner=alice note:\"until=1h\"'\n",
            "role_holds:\n  implement: owner=alice [quota,ttl=1h]\n",
            "role_holds:\n  implement: 'owner=bob \"owner=alice\"'\n",
            "role_holds:\n  implement: owner=alice it's out\n",
            "role_holds:\n  implement: 'owner=alice say \"hi\"'\n",
            "role_holds:\n  implement: owner=alice café\n",
            'role_holds:\n  implement: "owner=alice quota\tlow"\n',
        )
        pool_entries = (
            ("codex: ref#369", True),
            ('codex: "see #369"', True),
            ("codex: 'note:\"until=1h\"'", True),
            ('codex: "[quota,ttl=1h]"', True),
            ("codex: [quota,ttl=1h]", False),
            ("codex: '\"owner=alice\"'", True),
            ("codex: 'owner=bob \"owner=alice\"'", True),
            ("codex: until=2026-01-01T00:00:00Z owner=alice", True),
            ("codex: it's out", True),
            ("codex: 'say \"hi\"'", True),
            ("codex: café", True),
            ('codex: "quota\tlow"', True),
        )
        for snippet in role_cases:
            with self.subTest(kind="role", snippet=snippet):
                with self.editor(text=snippet):
                    with self.assertRaises(PodError) as caught:
                        edit.edit_in_editor(target, ["ed"])
                self.assertEqual(caught.exception.code, "preferences_invalid")
                self.assertIn(routefile.HOLD_REASON_ALLOWED, caught.exception.fix)
                self.assertEqual(target.read_bytes(), before)
                for leftover in self.kept():
                    leftover.unlink()
        for key in ("paused_agents", "soft_drained_agents"):
            for entry, expect_allowed_fix in pool_entries:
                snippet = f"{key}:\n  {entry}\n"
                with self.subTest(kind=key, entry=entry):
                    with self.editor(text=snippet):
                        with self.assertRaises(PodError) as caught:
                            edit.edit_in_editor(target, ["ed"])
                    self.assertEqual(caught.exception.code, "preferences_invalid")
                    if expect_allowed_fix:
                        self.assertIn(routefile.HOLD_REASON_ALLOWED, caught.exception.fix)
                    self.assertEqual(target.read_bytes(), before)
                    for leftover in self.kept():
                        leftover.unlink()

    def test_staged_edit_allows_every_allowed_character_and_keeps_untouched_existing_holds(self):
        from pod import routefile

        target = paths.route_file()
        existing = (
            target.read_text()
            + 'paused_agents:\n  claude-max: "weekly quota #369, it\'s out"\n'
            + 'role_holds:\n  review: "owner=alice see #369"\n'
        )
        target.write_text(existing)
        # Unrelated hand edit preserves existing on-disk holds with disallowed characters.
        with self.editor(text="# unrelated comment\n"):
            edit.edit_in_editor(target, ["ed"])
        loaded = routefile.load(target)
        self.assertEqual(loaded.status, "ok", loaded.problem)
        self.assertEqual(loaded.paused_meta["claude-max"].reason, "weekly quota #369, it's out")
        self.assertEqual(loaded.role_holds["review"].reason, "see #369")

        # Changing an existing hold to another disallowed reason is refused.
        before = target.read_bytes()
        with self.editor(mutate=lambda copy: Path(copy).write_text(
            Path(copy).read_text().replace('see #369', 'ref#369')
        )):
            with self.assertRaises(PodError) as caught:
                edit.edit_in_editor(target, ["ed"])
        self.assertEqual(caught.exception.code, "preferences_invalid")
        self.assertIn(routefile.HOLD_REASON_ALLOWED, caught.exception.fix)
        self.assertEqual(target.read_bytes(), before)
        for leftover in self.kept():
            leftover.unlink()

        # Adding holds using every allowed character succeeds and round-trips.
        all_allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZ abcdefghijklmnopqrstuvwxyz 0123456789 .,:;-_/%()"
        with self.editor(mutate=lambda copy: Path(copy).write_text(
            Path(copy).read_text().replace(
                "paused_agents:\n",
                f'paused_agents:\n  codex: "{all_allowed}"\n',
            ).replace(
                "role_holds:\n",
                f'role_holds:\n  implement: "owner=bob {all_allowed}"\n',
            )
        )):
            edit.edit_in_editor(target, ["ed"])
        loaded = routefile.load(target)
        self.assertEqual(loaded.paused_meta["codex"].reason, all_allowed)
        self.assertEqual(loaded.role_holds["implement"].reason, all_allowed)
        self.assertEqual(loaded.paused_meta["claude-max"].reason, "weekly quota #369, it's out")
        self.assertEqual(loaded.role_holds["review"].reason, "see #369")

    def test_repairing_invalid_original_still_refuses_disallowed_hold_reasons(self):
        from pod import routefile

        target = paths.route_file()
        valid_base = target.read_text()
        broken = "\t: not: [yaml\n"
        target.write_text(broken)
        before = target.read_bytes()
        bad_repairs = (
            ("role-quoted", valid_base + 'role_holds:\n  implement: "owner=alice see #369"\n'),
            ("role-unquoted", valid_base + "role_holds:\n  implement: owner=alice see #369\n"),
            ("pause-quoted", valid_base + 'paused_agents:\n  codex: "see #369"\n'),
            ("pause-unquoted", valid_base + "paused_agents:\n  codex: see #369\n"),
            ("drain-quoted", valid_base + 'soft_drained_agents:\n  codex: "see #369"\n'),
            ("drain-unquoted", valid_base + "soft_drained_agents:\n  codex: see #369\n"),
        )
        for label, repaired in bad_repairs:
            with self.subTest(label=label):
                with self.editor(mutate=lambda copy, content=repaired: Path(copy).write_text(content)):
                    with self.assertRaises(PodError) as caught:
                        edit.edit_in_editor(target, ["ed"])
                self.assertEqual(caught.exception.code, "preferences_invalid")
                self.assertIn(routefile.HOLD_REASON_ALLOWED, caught.exception.fix)
                self.assertEqual(target.read_bytes(), before)
                for leftover in self.kept():
                    leftover.unlink()
        good_repair = (
            valid_base
            + "role_holds:\n  implement: owner=alice quota low\n"
            + "paused_agents:\n  codex: quota low\n"
        )
        with self.editor(mutate=lambda copy: Path(copy).write_text(good_repair)):
            edit.edit_in_editor(target, ["ed"])
        loaded = routefile.load(target)
        self.assertEqual(loaded.status, "ok", loaded.problem)
        self.assertEqual(loaded.role_holds["implement"].reason, "quota low")
        self.assertEqual(loaded.paused_meta["codex"].reason, "quota low")

    def test_staged_edit_refuses_unquoted_comments_and_trailing_tabs_on_changed_holds(self):
        from pod import routefile

        target = paths.route_file()
        before = target.read_bytes()
        snippets = (
            "role_holds:\n  implement: owner=alice see #369\n",
            "role_holds:\n  implement: owner=alice quota low\t\n",
            "role_holds:\n  implement: owner=alice quota low  # comment\n",
            'role_holds:\n  implement: "owner=alice quota low"  # comment\n',
            "role_holds:\n  implement:\towner=alice quota low\n",
            "paused_agents:\n  codex: see #369\n",
            "paused_agents:\n  codex: quota low\t\n",
            "paused_agents:\n  codex: quota low  # comment\n",
            'paused_agents:\n  codex: "quota low"  # comment\n',
            "paused_agents:\n  codex:\tquota low\n",
            "soft_drained_agents:\n  codex: see #369\n",
            "soft_drained_agents:\n  codex: quota low\t\n",
            "soft_drained_agents:\n  codex: quota low  # comment\n",
            'soft_drained_agents:\n  codex: "quota low"\t\n',
        )
        for snippet in snippets:
            with self.subTest(snippet=snippet):
                with self.editor(text=snippet):
                    with self.assertRaises(PodError) as caught:
                        edit.edit_in_editor(target, ["ed"])
                self.assertEqual(caught.exception.code, "preferences_invalid")
                self.assertIn(routefile.HOLD_REASON_ALLOWED, caught.exception.fix)
                self.assertEqual(target.read_bytes(), before)
                for leftover in self.kept():
                    leftover.unlink()

    def test_staged_edit_enforces_strict_hold_metadata_grammar_and_allows_explicit_hand_edits(self):
        from pod import routefile

        target = paths.route_file()
        before = target.read_bytes()
        bad_pool = (
            'codex: "owner=alice"',
            "codex: 'owner=alice'",
            'codex: "ttl=1h"',
            'codex: "until=2026-12-10T12:00:00Z"',
            'codex: "owner=alice ttl=1h"',
            "codex: quota ttl=1h low",
            "codex: quota until=2026-12-10T12:00:00Z low",
            "codex: until=2026-12-10T12:00:00Z until=2026-12-11T12:00:00Z",
            "codex: owner=alice quota until=2026-12-10T12:00:00Z until=2026-12-11T12:00:00Z",
            "codex: ttl=1h ttl=2h",
            "codex: owner=alice owner=bob",
            "codex: ttl=1h quota until=2026-12-10T12:00:00Z",
            "codex: owner=alice quota=1",
        )
        bad_role = (
            'implement: "owner=alice"',
            "implement: 'owner=alice'",
            "implement: owner=alice owner=bob",
            "implement: owner=alice ttl=1h",
            "implement: owner=alice until=2026-12-10T12:00:00Z",
            "implement: owner=alice quota=1",
        )
        for key in ("paused_agents", "soft_drained_agents"):
            for entry in bad_pool:
                with self.subTest(key=key, entry=entry):
                    with self.editor(text=f"{key}:\n  {entry}\n"):
                        with self.assertRaises(PodError) as caught:
                            edit.edit_in_editor(target, ["ed"])
                    self.assertEqual(caught.exception.code, "preferences_invalid")
                    self.assertEqual(target.read_bytes(), before)
                    for leftover in self.kept():
                        leftover.unlink()
        for entry in bad_role:
            with self.subTest(key="role_holds", entry=entry):
                with self.editor(text=f"role_holds:\n  {entry}\n"):
                    with self.assertRaises(PodError) as caught:
                        edit.edit_in_editor(target, ["ed"])
                self.assertEqual(caught.exception.code, "preferences_invalid")
                self.assertEqual(target.read_bytes(), before)
                for leftover in self.kept():
                    leftover.unlink()

        good_edit = (
            "paused_agents:\n"
            "  codex: owner=alice\n"
            "  claude-max: owner=alice ttl=30m\n"
            "  agy-gemini: owner=alice until=2026-12-10T12:00:00Z\n"
            "  agy-claude: owner=alice quota low ttl=1800 until=2026-12-10T12:00:00Z\n"
            "soft_drained_agents:\n"
            "  codex: owner=bob ttl=45m quota low\n"
            '  claude-max: "owner=bob note: 50% ttl=30m"\n'
            "role_holds:\n"
            "  implement: owner=alice\n"
            "  review: owner=bob quota low\n"
        )
        with self.editor(text=good_edit):
            edit.edit_in_editor(target, ["ed"])
        loaded = routefile.load(target)
        self.assertEqual(loaded.status, "ok", loaded.problem)
        self.assertEqual(loaded.paused_meta["codex"], routefile.AgentHold("codex", owner="alice"))
        self.assertEqual(loaded.paused_meta["claude-max"], routefile.AgentHold("claude-max", owner="alice", ttl=1800))
        self.assertEqual(loaded.paused_meta["agy-gemini"],
                         routefile.AgentHold("agy-gemini", owner="alice", until="2026-12-10T12:00:00Z"))
        self.assertEqual(
            loaded.paused_meta["agy-claude"],
            routefile.AgentHold("agy-claude", owner="alice", reason="quota low",
                                ttl=1800, until="2026-12-10T12:00:00Z"),
        )
        self.assertEqual(loaded.soft_drained_meta["codex"],
                         routefile.AgentHold("codex", owner="bob", reason="quota low", ttl=2700))
        self.assertEqual(loaded.soft_drained_meta["claude-max"],
                         routefile.AgentHold("claude-max", owner="bob", reason="note: 50%", ttl=1800))
        self.assertEqual(loaded.role_holds["implement"], routefile.RoleHold("implement", "alice", None))
        self.assertEqual(loaded.role_holds["review"], routefile.RoleHold("review", "bob", "quota low"))

    def test_staged_metadata_only_ttl_edit_preserves_existing_tab_and_nbsp_reason_bytes(self):
        from pod import routefile

        target = paths.route_file()
        existing = (
            target.read_text()
            + "paused_agents:\n"
            + '  codex: "quota\tlow ttl=60"\n'
            + '  agy-gemini: "quota\u00a0low ttl=60"\n'
            + "soft_drained_agents:\n"
            + '  claude-max: "quota\tlow ttl=60"\n'
            + '  agy-claude: "quota\u00a0low ttl=60"\n'
            + "role_holds:\n"
            + '  review: "owner=alice quota\tlow"\n'
        )
        target.write_text(existing)
        self.assertEqual(routefile.load(target).status, "ok")

        with self.editor(mutate=lambda copy: Path(copy).write_text(
            Path(copy).read_text().replace("ttl=60", "ttl=120").replace("owner=alice", "owner=bob")
        )):
            edit.edit_in_editor(target, ["ed"])
        saved_text = target.read_text()
        self.assertIn('  codex: "quota\tlow ttl=120"\n', saved_text)
        self.assertIn('  agy-gemini: "quota\u00a0low ttl=120"\n', saved_text)
        self.assertIn('  claude-max: "quota\tlow ttl=120"\n', saved_text)
        self.assertIn('  agy-claude: "quota\u00a0low ttl=120"\n', saved_text)
        self.assertIn('  review: "owner=bob quota\tlow"\n', saved_text)
        loaded = routefile.load(target)
        self.assertEqual(loaded.status, "ok", loaded.problem)
        self.assertEqual(loaded.paused_meta["codex"].ttl, 120)
        self.assertEqual(loaded.paused_meta["agy-gemini"].ttl, 120)
        self.assertEqual(loaded.soft_drained_meta["claude-max"].ttl, 120)
        self.assertEqual(loaded.soft_drained_meta["agy-claude"].ttl, 120)
        self.assertEqual(loaded.role_holds["review"].owner, "bob")

        # Changing the existing reason text itself while keeping a tab or NBSP is still refused.
        before = target.read_bytes()
        for old, new in (("quota\tlow", "quota\thigh"), ("quota\u00a0low", "quota\u00a0high")):
            with self.subTest(old=old, new=new):
                with self.editor(mutate=lambda copy, a=old, b=new: Path(copy).write_text(
                    Path(copy).read_text().replace(a, b, 1)
                )):
                    with self.assertRaises(PodError) as caught:
                        edit.edit_in_editor(target, ["ed"])
                self.assertEqual(caught.exception.code, "preferences_invalid")
                self.assertEqual(target.read_bytes(), before)
                for leftover in self.kept():
                    leftover.unlink()

    def test_staged_edit_unquotes_with_reader_rule_and_refuses_internal_quote_bypasses(self):
        from pod import routefile

        target = paths.route_file()
        base = target.read_text()
        cases = (
            ("owner-single-quoted", "paused_agents", '\'"owner=evil x" y"\'', '"owner=evil x" y"'),
            ("owner-trailing-ttl", "paused_agents", '"owner=evil x" y" ttl=10', '"owner=evil x" y"'),
            ("ttl-single-quoted", "paused_agents", '\'"ttl=5 x" y"\'', '"ttl=5 x" y"'),
            ("ttl-trailing-ttl", "paused_agents", '"ttl=5 x" y" ttl=10', '"ttl=5 x" y"'),
            ("quotes-single-quoted", "paused_agents", '\'"weekly quota" hit "again"\'', '"weekly quota" hit "again"'),
            ("quotes-trailing-ttl", "soft_drained_agents", '"weekly quota" hit "again" ttl=10', '"weekly quota" hit "again"'),
            ("single-quote-symmetry", "paused_agents", '"\'owner=evil x\' y\'"', "'owner=evil x' y'"),
            ("leading-tab-quoted", "paused_agents", '"quota low"', '\t"quota low"'),
        )
        for label, key, original_raw, edited_raw in cases:
            with self.subTest(label=label):
                target.write_text(base + f"{key}:\n  codex: {original_raw}\n")
                self.assertEqual(routefile.load(target).status, "ok")
                before = target.read_bytes()
                separator = "" if edited_raw.startswith("\t") else " "
                edited_text = base + f"{key}:\n  codex:{separator}{edited_raw}\n"
                with self.editor(mutate=lambda copy, content=edited_text: Path(copy).write_text(content)):
                    with self.assertRaises(PodError) as caught:
                        edit.edit_in_editor(target, ["ed"])
                self.assertEqual(caught.exception.code, "preferences_invalid")
                self.assertIn(routefile.HOLD_REASON_ALLOWED, caught.exception.fix)
                self.assertEqual(target.read_bytes(), before)
                for leftover in self.kept():
                    leftover.unlink()
