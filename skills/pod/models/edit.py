"""Change the personal preference file: only on the person's explicit action, one line at a time.

An edit rewrites the affected lines and leaves every other byte as it was, including keys this
version does not use. The result is checked before it replaces the file, so an edit can never
leave a file Pod cannot read. Refresh, discovery and update never call this module.
"""

from dataclasses import replace
import os
from pathlib import Path
import re
import stat
import tempfile

from .. import installer, overlays, paths, routefile, yamlsubset
from ..errors import PodError
from . import registry

KEEP = object()
_WORST_OVERLAY_CHAR = "\U0001f600"
_WORST_ENDED_BY = _WORST_OVERLAY_CHAR * routefile.MAX_OVERLAY_ACTOR
_WORST_ENDED_AT = "9999-12-31T23:59:59Z"
_WORST_ENDED_TEXT = _WORST_OVERLAY_CHAR * routefile.MAX_OVERLAY_TEXT
_locked = overlays.config_lock
_set_line = overlays.set_line
_rewrite_record_block = overlays.rewrite_record_block


def _worst_case_ended(overlay: routefile.Overlay) -> routefile.Overlay:
    return replace(
        overlay,
        ended_by=_WORST_ENDED_BY,
        ended_at=_WORST_ENDED_AT,
        ended_words=_WORST_ENDED_TEXT,
        ended_reason=_WORST_ENDED_TEXT,
        ended_source=_WORST_ENDED_TEXT,
    )


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _read_regular(path: Path) -> tuple[bytes, tuple[int, int]]:
    """Bytes and (device, inode) of one regular file read through the same open handle; never follows a symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        with os.fdopen(os.dup(fd), "rb") as handle:
            return handle.read(), (info.st_dev, info.st_ino)
    finally:
        os.close(fd)


def edit_in_editor(path: Path, editor: list[str]) -> None:
    """Open the file in an editor on a copy, then save it under the config lock.

    The editor runs outside the lock so `pod models` is not held up. Saving takes the same lock
    as `apply` and first checks, in this order, that the live file is still the same regular file
    with the same bytes it was when the editor opened (else `preferences_changed`); only then are the
    edited bytes (read before the lock and confirmed unchanged under it) checked to be readable if the
    original was, and written to a fresh file that replaces the live one with the live file's mode. A failed or missing
    editor installs nothing. An edited copy that is not saved is kept and its path reported."""
    import subprocess
    try:
        original, identity = _read_regular(path)
    except OSError:
        raise PodError("preferences_invalid", f"{path} is not a regular preference file.",
                       fix="replace it with a regular file; Pod never follows a symlink here") from None
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".config-edit-", suffix=".yaml", delete=False) as handle:
        handle.write(original)
    copy = Path(handle.name)
    copy.chmod(0o600)

    def stage(data: bytes) -> Path:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".config-stage-", suffix=".yaml", delete=False) as out:
            out.write(data)
        return Path(out.name)

    snapshot = stage(original)
    try:
        original_ok = routefile.load_raw(snapshot).status == "ok"
    finally:
        snapshot.unlink(missing_ok=True)

    def keep(code: str, message: str, fix: str) -> PodError:
        return PodError(code, f"{message} Your edit is kept at {copy}." if copy.exists() else message, fix=fix)

    def unusable_output() -> PodError:
        if copy.is_symlink():                      # our own staging name, never the person's file
            try:
                copy.unlink()
            except OSError:
                pass
        return PodError("editor_failed", "The editor left no readable regular file to save; nothing was saved.",
                        fix=f"run `pod config edit` again" + (f"; any edit is at {copy}" if copy.exists() else ""))

    try:
        done = subprocess.run([*editor, str(copy)], check=False)
    except OSError as exc:
        copy.unlink(missing_ok=True)
        raise PodError("editor_failed", f"The editor could not run: {exc.strerror or type(exc).__name__}.",
                       fix="set VISUAL or EDITOR to an editor that exists") from exc
    try:
        edited, _ = _read_regular(copy)            # the one snapshot every later decision uses
    except OSError:
        raise unusable_output() from None
    if done.returncode != 0:
        if edited == original:
            copy.unlink(missing_ok=True)
            raise PodError("editor_failed", f"The editor exited with status {done.returncode}; nothing was saved.",
                           fix="run `pod config edit` again")
        raise keep("editor_failed", f"The editor exited with status {done.returncode}; nothing was saved.",
                   f"check {copy}, then copy it over {path} if it is right")
    if edited == original:
        copy.unlink(missing_ok=True)
        return
    with _locked(path):
        try:
            live, live_identity = _read_regular(path)
        except OSError:
            live, live_identity = None, None
        if live is None or live_identity != identity or live != original:
            raise keep("preferences_changed", "The preference file changed, was replaced or removed while you edited.",
                       f"merge {copy} into {path} by hand, then delete the copy")
        try:
            again, _ = _read_regular(copy)
        except OSError:
            again = None
        if again != edited:                          # the editor saved again while Pod waited for the lock
            raise keep("preferences_changed", "The editor's output changed while it was being saved; nothing was saved.",
                       f"run `pod config edit` again or merge {copy} into {path} by hand")
        staged = stage(edited)
        try:
            checked = routefile.load_raw(staged)
            if original_ok and checked.status != "ok":
                detail = f" ({routefile.HOLD_REASON_FIX})" if "hold's reason" in (checked.problem or "") else ""
                raise keep("preferences_invalid", f"The edited file cannot be read: {checked.problem}.",
                           f"correct {copy}{detail}, then copy it over {path}")
            if checked.status == "ok":
                try:
                    _validate_edited_holds(
                        original.decode("utf-8") if original_ok else None,
                        edited.decode("utf-8"),
                    )
                except ValueError as exc:
                    raise keep("preferences_invalid", f"The edited file has an invalid hold: {exc}.",
                               f"correct {copy} ({routefile.HOLD_REASON_FIX}), then copy it over {path}") from exc
            staged.chmod(os.stat(path).st_mode & 0o7777)
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
        # Set the copy aside atomically, then look: whatever the editor saved up to this instant is what we see.
        done = copy.with_name(copy.name + ".done")
        try:
            os.replace(copy, done)
        except OSError:
            return                                   # nothing left under that name to look at
        try:
            later = _read_regular(done)[0]
        except OSError:
            later = None                             # moved but unreadable: report it rather than hide it
        if later != edited:
            raise PodError("preferences_changed", f"Saved, but the editor wrote again afterwards; that newer copy is kept at {done}.",
                           fix=f"merge {done} into {path} by hand, then delete it")
        done.unlink(missing_ok=True)


def _refuse_invalid(preferences: routefile.Preferences) -> None:
    if preferences.status == "invalid":
        raise PodError("preferences_invalid", f"The preference file cannot be read: {preferences.problem}.",
                       fix="correct it with `pod config edit`; Pod never repairs or replaces it")


def _rewrite_mapping(lines: list[str], key: str, updates: dict[str, str | None], ending: str,
                     *, keep_removed_comments: bool = False) -> list[str]:
    if not updates:
        return lines
    blocks = yamlsubset.parse("\n".join(lines))
    block = blocks.get(key)
    if block is None:
        added = [f"  {name}: {value}{ending}" for name, value in updates.items() if value is not None]
        if not added:
            return lines
        if lines and lines[-1] == "":
            lines.pop()
        return lines + [f"{key}:{ending}", *added, ""]
    present = {}
    for index, content in block.lines:
        name = content.strip().split(":", 1)[0].strip().strip("'\"")
        present[name] = index
    indent = "  "
    if block.lines:
        first = lines[block.lines[0][0]]
        indent = first[:len(first) - len(first.lstrip())]
    removed_indices = set()
    added = []
    for name, value in updates.items():
        if value is None:
            if name in present:
                index = present[name]
                comment = lines[index][len(yamlsubset.strip_comment(lines[index])):].strip()
                if keep_removed_comments and comment:
                    lines[index] = f"{indent}{comment}{ending}"
                else:
                    removed_indices.add(index)
        elif name in present:
            lines[present[name]] = _set_line(lines[present[name]], value)
        else:
            added.append(f"{indent}{name}: {value}{ending}")
    if block.value is not None:            # `<key>: {}` written inline
        if added:
            lines[block.start] = _set_line(lines[block.start], None)
            lines[block.start + 1:block.start + 1] = added
        return lines
    if added:
        lines[block.end:block.end] = added
    if removed_indices:
        lines = [line for idx, line in enumerate(lines) if idx not in removed_indices]
    if any(value is None for value in updates.values()):
        re_blocks = yamlsubset.parse("\n".join(lines))
        re_block = re_blocks.get(key)
        if re_block is not None and re_block.value is None and not re_block.lines:
            lines[re_block.start] = _set_line(lines[re_block.start], "{}")
    return lines


def _rewrite_holds(lines: list[str], key: str, holds: dict[str, routefile.AgentHold], ending: str) -> list[str]:
    blocks = yamlsubset.parse("\n".join(lines))
    block = blocks.get(key)
    if key == "role_holds":           # only the changed entries are rewritten; comments and other entries stay
        before = routefile.load_role_holds(block) if block is not None else {}
        updates = {role: None for role in before if role not in holds}
        for role, hold in holds.items():
            if before.get(role) != hold:
                try:
                    updates[role] = routefile.format_role_hold(hold)
                except ValueError as exc:
                    raise PodError("role_hold_invalid", str(exc), fix=routefile.HOLD_REASON_FIX) from exc
        return _rewrite_mapping(lines, key, updates, ending)
    before = ({agent: routefile.parse_agent_hold(agent, spec) for agent, spec in yamlsubset.mapping(block).items()}
              if block is not None and block.value is None else {})
    updates = {agent: None for agent in before if agent not in holds}
    if not any(hold.has_metadata for hold in holds.values()) and not (before.keys() & holds.keys()):
        written = "[" + ", ".join(holds) + "]"
        if block is None:
            if lines and lines[-1] == "":
                lines.pop()
            return lines + [f"{key}: {written}{ending}", ""]
        lines = _rewrite_mapping(lines, key, updates, ending, keep_removed_comments=True)
        lines[block.start] = _set_line(lines[block.start], written)
        return lines
    for agent, hold in holds.items():
        if before.get(agent) != hold:
            try:
                updates[agent] = routefile.format_agent_hold(hold)
            except ValueError as exc:
                raise PodError("agent_invalid", str(exc), fix=routefile.HOLD_REASON_FIX) from exc
    return _rewrite_mapping(lines, key, updates, ending, keep_removed_comments=True)


def _rewrite(text: str, routes: dict, scalars: dict, profiles: dict | None = None,
             holds: dict[str, dict[str, routefile.AgentHold]] | None = None,
             default_profiles: dict[str, str | None] | None = None,
             role_caps: dict[str, str | None] | None = None,
             overlay_ops: tuple[set[int], list[routefile.Overlay]] | None = None,
             ended_overlay_ops: tuple[set[int], list[routefile.Overlay]] | None = None) -> str:
    if routes or default_profiles or profiles or role_caps or holds:
        lines = text.split("\n")
        ending = "\r" if lines and lines[0].endswith("\r") else ""
        lines = _rewrite_mapping(lines, "routes", routes, ending)
        lines = _rewrite_mapping(lines, "default_profiles", default_profiles or {}, ending)
        lines = _rewrite_mapping(lines, "profiles", profiles or {}, ending)
        lines = _rewrite_mapping(lines, "max_active_workers_by_role", role_caps or {}, ending, keep_removed_comments=True)
        for key, mapping in (holds or {}).items():
            lines = _rewrite_holds(lines, key, mapping, ending)
        text = "\n".join(lines)
    if overlay_ops is not None or ended_overlay_ops is not None:
        file_eol = overlays._dominant_eol(text.split("\n")) or "\n"
        if overlay_ops is not None:
            text = _rewrite_record_block(text, "overlays", overlay_ops[0], overlay_ops[1], default_eol=file_eol)
        if ended_overlay_ops is not None:
            text = _rewrite_record_block(text, "ended_overlays", ended_overlay_ops[0], ended_overlay_ops[1],
                                         default_eol=file_eol)
    if scalars:
        lines = text.split("\n")
        ending = "\r" if lines and lines[0].endswith("\r") else ""
        blocks = yamlsubset.parse(text)
        for name, value in scalars.items():
            block = blocks.get(name)
            if name == "max_active_workers" and value is None:
                if block is not None:
                    line = lines[block.start]
                    lines[block.start] = line[len(yamlsubset.strip_comment(line)):].lstrip(" \t")
                continue
            written = "null" if value is None else value
            if block is None:
                if lines and lines[-1] == "":
                    lines.pop()
                lines += [f"{name}: {written}{ending}", ""]
            else:
                lines[block.start] = _set_line(lines[block.start], written)
        text = "\n".join(lines)
    return text


def _validate_agent_list(value: object, field_name: str) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise PodError("agent_invalid", f"{field_name} must be a list of agent names.",
                       fix="pass plain agent names such as codex, claude or antigravity")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not routefile.AGENT.fullmatch(item):
            raise PodError("agent_invalid", f"{item!r} is not a valid agent name for {field_name}.",
                           fix="use plain lowercase agent names such as codex, claude or antigravity")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


_RAW_HOLD_KEY = re.compile(
    r"""^ *(?P<key>"[^"]*"|'[^']*'|[^\s#:'"\-\[\]{},&*!|>%@`][^:#]*?)(?P<pre_colon>\s*):(?P<raw_value>.*)$"""
)


def _has_disallowed_whitespace_or_control(text: str) -> bool:
    return any((ch.isspace() and ch != " ") or ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _raw_hold_entries(text: str, blocks: dict[str, yamlsubset.Block], key: str) -> dict[str, tuple[str, str]]:
    """Map entry name -> (whitespace_before_colon, raw_value_after_colon) from raw source lines."""
    block = blocks.get(key)
    if block is None or block.value is not None:
        return {}
    raw_lines = text.split("\n")
    crlf = bool(raw_lines and raw_lines[0].endswith("\r"))
    entries: dict[str, tuple[str, str]] = {}
    for index, _content in block.lines:
        raw_line = raw_lines[index].removesuffix("\r") if crlf else raw_lines[index]
        match = _RAW_HOLD_KEY.match(raw_line)
        if not match:
            raise ValueError(f"line {index + 1}: expected `name: value` under {key}")
        name = yamlsubset._unquote(match["key"].strip())
        entries[name] = (match["pre_colon"], match["raw_value"])
    return entries


def _orig_raw_reason(prev_raw_value: str | None, *, is_role: bool) -> str | None:
    """Extract the exact unnormalized reason substring from a readable original hold entry."""
    if prev_raw_value is None:
        return None
    no_comment = yamlsubset.strip_comment(prev_raw_value).strip()
    if not no_comment:
        return None
    inner = yamlsubset.scalar(no_comment)
    if not isinstance(inner, str):
        return None
    if is_role:
        stripped = inner.strip()
        _first, sep, rest = stripped.partition(" ")
        if not sep:
            return None
        rest_tokens = list(re.finditer(r"\S+", rest))
        if not rest_tokens:
            return None
        return rest[rest_tokens[0].start():rest_tokens[-1].end()]
    spans = list(re.finditer(r"\S+", inner))
    reason_indices = [
        idx for idx, match in enumerate(spans)
        if not ((idx == 0 and match.group().startswith("owner="))
                or match.group().startswith(("ttl=", "until=")))
    ]
    if not reason_indices:
        return None
    if reason_indices[-1] - reason_indices[0] + 1 != len(reason_indices):
        return None
    return inner[spans[reason_indices[0]].start():spans[reason_indices[-1]].end()]


def _unquote_raw_hold_value(raw_value: str) -> tuple[bool, object]:
    """Decode raw hold source value text with yamlsubset.scalar after checking comments and padding."""
    if yamlsubset.strip_comment(raw_value) != raw_value.rstrip(" "):
        raise ValueError("a changed or new hold entry cannot carry a trailing comment or disallowed trailing whitespace")
    if raw_value.lstrip(" ") != raw_value.lstrip():
        raise ValueError("a hold entry may use only ASCII spaces after ':'")
    trimmed = raw_value.strip(" ")
    decoded = yamlsubset.scalar(trimmed)
    quoted = isinstance(decoded, str) and len(decoded) != len(trimmed)
    return quoted, decoded


def _consume_strict_timing(token: str, ttl: int | None, until: str | None) -> tuple[int | None, str | None]:
    if token.startswith("ttl="):
        if ttl is not None:
            raise ValueError("a pool hold may specify ttl= at most once")
        raw = token[len("ttl="):]
        if not raw or not raw.isascii() or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise ValueError(f"invalid ttl {raw!r}")
        return routefile.parse_ttl(raw), until
    if token.startswith("until="):
        if until is not None:
            raise ValueError("a pool hold may specify until= at most once")
        raw = token[len("until="):]
        if not raw or not raw.isascii() or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise ValueError(f"invalid until {raw!r}")
        parsed = routefile._parse_iso_utc(raw)
        return ttl, parsed.isoformat(timespec="seconds").replace("+00:00", "Z")
    raise AssertionError(f"unexpected timing token {token!r}")


def _validate_strict_hold_tokens(inner: str, *, quoted: bool, is_role: bool,
                                 orig_raw_reason: str | None) -> None:
    """Strictly parse hold metadata before the permissive reader and validate changed reasons."""
    tokens = [(m.start(), m.end(), m.group()) for m in re.finditer(r"[^ ]+", inner)]
    if is_role:
        if not tokens or not tokens[0][2].startswith("owner="):
            raise ValueError("a role hold must start with owner=NAME")
        owner_val = tokens[0][2][len("owner="):]
        if not routefile.OWNER.fullmatch(owner_val):
            raise ValueError(f"invalid role hold owner {owner_val!r}")
        reason_tokens = tokens[1:]
        if not reason_tokens:
            if quoted:
                raise ValueError("quoted hold metadata without a reason is ambiguous; leave metadata unquoted")
            return
        reason_span = inner[reason_tokens[0][0]:reason_tokens[-1][1]]
        if orig_raw_reason is not None and reason_span == orig_raw_reason:
            return
        for _start, _end, tok in reason_tokens:
            if tok.startswith("owner="):
                raise ValueError("owner= must appear first and at most once")
            if tok.startswith(("ttl=", "until=")):
                raise ValueError("a role hold has no expiry and cannot contain ttl= or until=")
        if "=" in reason_span:
            raise ValueError(f"a hold reason may use only {routefile.HOLD_REASON_ALLOWED}")
        routefile.hold_reason(reason_span)
        return
    if not tokens:
        if quoted:
            raise ValueError("a quoted hold entry cannot be empty")
        return
    idx = 0
    end = len(tokens)
    ttl: int | None = None
    until: str | None = None
    if tokens[0][2].startswith("owner="):
        owner_val = tokens[0][2][len("owner="):]
        if not routefile.OWNER.fullmatch(owner_val):
            raise ValueError(f"invalid hold owner {owner_val!r}")
        idx = 1
    leading_timing = False
    while idx < end and tokens[idx][2].startswith(("ttl=", "until=")):
        ttl, until = _consume_strict_timing(tokens[idx][2], ttl, until)
        leading_timing = True
        idx += 1
    while end > idx and tokens[end - 1][2].startswith(("ttl=", "until=")):
        if leading_timing:
            raise ValueError("pool hold timing metadata cannot be split before and after the reason")
        ttl, until = _consume_strict_timing(tokens[end - 1][2], ttl, until)
        end -= 1
    if idx == end:
        if quoted:
            raise ValueError("quoted hold metadata without a reason is ambiguous; leave metadata unquoted")
        return
    reason_span = inner[tokens[idx][0]:tokens[end - 1][1]]
    if orig_raw_reason is not None and reason_span == orig_raw_reason:
        return
    for _start, _end, tok in tokens[idx:end]:
        if tok.startswith("owner="):
            raise ValueError("owner= must appear first and at most once")
        if tok.startswith(("ttl=", "until=")):
            raise ValueError("ttl= and until= cannot appear inside the hold reason")
    if "=" in reason_span:
        raise ValueError(f"a hold reason may use only {routefile.HOLD_REASON_ALLOWED}")
    routefile.hold_reason(reason_span)


def _validate_edited_holds(original_text: str | None, edited_text: str) -> None:
    """Strictly validate every new or changed hold line in the staged edit."""
    orig_blocks = yamlsubset.parse(original_text) if original_text is not None else {}
    edit_blocks = yamlsubset.parse(edited_text)
    for key, is_role in (
        ("role_holds", True),
        ("paused_agents", False),
        ("soft_drained_agents", False),
    ):
        prev_entries = _raw_hold_entries(original_text, orig_blocks, key) if original_text is not None else {}
        curr_entries = _raw_hold_entries(edited_text, edit_blocks, key)
        for name, (pre_colon, raw_value) in curr_entries.items():
            prev_entry = prev_entries.get(name)
            if prev_entry == (pre_colon, raw_value):
                continue
            if any(ch != " " for ch in pre_colon):
                raise ValueError(f"a hold entry may use only ASCII spaces before ':'")
            quoted, inner = _unquote_raw_hold_value(raw_value)
            if not is_role and (inner is None or inner is True):
                continue
            if not isinstance(inner, str):
                raise ValueError("a hold entry must be text")
            orig_reason = _orig_raw_reason(prev_entry[1], is_role=is_role) if prev_entry is not None else None
            _validate_strict_hold_tokens(inner, quoted=quoted, is_role=is_role, orig_raw_reason=orig_reason)


def _check_preserved_pool_hold_roundtrip(candidate: routefile.AgentHold,
                                         round_tripped: routefile.AgentHold) -> None:
    """Refuse keeping an existing pool hold reason when rewriting would place it where metadata is parsed."""
    words = candidate.reason.split() if candidate.reason else []
    first = words[0] if words else ""
    if (
        (candidate.owner is None and first.startswith("owner="))
        or first.startswith(("until=", "ttl="))
        or round_tripped.owner != candidate.owner
        or round_tripped.reason != candidate.reason
    ):
        raise ValueError(
            f"cannot preserve the hold's existing reason for {candidate.agent} through the formatter "
            "because rewriting would parse it as hold metadata; edit with `pod config edit` or update the reason"
        )


def _validate_holds(value: object, field_name: str,
                    *, unchanged: dict[str, routefile.AgentHold] | None = None) -> dict[str, routefile.AgentHold]:
    if isinstance(value, (list, tuple)):
        return {agent: routefile.AgentHold(agent=agent) for agent in _validate_agent_list(value, field_name)}
    if isinstance(value, dict):
        result: dict[str, routefile.AgentHold] = {}
        fix = f"{routefile.HOLD_REASON_FIX}; supply a valid owner, positive ttl and ISO-8601 UTC until timestamp"
        for agent, spec in value.items():
            if not isinstance(agent, str) or not routefile.AGENT.fullmatch(agent):
                raise PodError("agent_invalid", f"{agent!r} is not a valid agent name for {field_name}.",
                               fix="use plain lowercase agent names such as codex, claude or antigravity")
            prev = unchanged.get(agent) if unchanged is not None else None
            if isinstance(spec, routefile.AgentHold):
                normalized_spec = replace(spec, agent=agent)
                if prev == normalized_spec:
                    result[agent] = prev
                    continue
                try:
                    if normalized_spec.owner is not None and (
                        not isinstance(normalized_spec.owner, str)
                        or not routefile.OWNER.fullmatch(normalized_spec.owner)
                    ):
                        raise ValueError(f"the hold for {agent} has an invalid owner name {normalized_spec.owner!r}")
                    preserving_reason = prev is not None and prev.reason == normalized_spec.reason
                    if preserving_reason:
                        reason = prev.reason
                    else:
                        reason = routefile.hold_reason(normalized_spec.reason)
                    candidate = replace(normalized_spec, reason=reason)
                    formatted = routefile.format_agent_hold(candidate)
                    hold = routefile.parse_agent_hold(agent, yamlsubset.scalar(formatted))
                    if preserving_reason:
                        _check_preserved_pool_hold_roundtrip(candidate, hold)
                except ValueError as exc:
                    raise PodError("agent_invalid", str(exc), fix=fix) from exc
                result[agent] = hold
                continue
            try:
                if isinstance(spec, str):
                    if _has_disallowed_whitespace_or_control(spec):
                        hold = routefile.parse_agent_hold(agent, spec)
                        if prev == hold:
                            result[agent] = prev
                            continue
                        if prev is not None and prev.reason == hold.reason:
                            raise ValueError(
                                f"cannot preserve the hold's reason whitespace for {agent} through the formatter; "
                                "edit with `pod config edit` or update the reason"
                            )
                        raise ValueError(f"a hold reason may use only {routefile.HOLD_REASON_ALLOWED}")
                    orig_reason = prev.reason if prev is not None else None
                    _validate_strict_hold_tokens(spec, quoted=False, is_role=False, orig_raw_reason=orig_reason)
                hold = routefile.parse_agent_hold(agent, spec)
                if prev == hold:
                    result[agent] = prev
                    continue
                if prev is not None and prev.reason == hold.reason:
                    formatted = routefile.format_agent_hold(hold)
                    round_tripped = routefile.parse_agent_hold(agent, yamlsubset.scalar(formatted))
                    _check_preserved_pool_hold_roundtrip(hold, round_tripped)
                    hold = round_tripped
                else:
                    hold = replace(hold, reason=routefile.hold_reason(hold.reason))
                    formatted = routefile.format_agent_hold(hold)
                    hold = routefile.parse_agent_hold(agent, yamlsubset.scalar(formatted))
            except ValueError as exc:
                raise PodError("agent_invalid", str(exc), fix=fix) from exc
            result[agent] = hold
        return result
    raise PodError("agent_invalid", f"{field_name} must be a list of agent names or a mapping of agent metadata.",
                   fix="pass plain agent names such as codex, claude or antigravity")


def _initial_text() -> str:
    """Single shipped default source (`registry.json`) with empty `routes: {}` so only explicit edits enable routes."""
    return installer.default_preferences(registry.FILE.parent.parent, include_routes=False).decode("utf-8")


def apply(*, routes: dict | None = None, preferred=KEEP, pinned=KEEP,
          profiles: dict[str, str | None] | None = None,
          default_profiles: dict[str, str | None] | None = None,
          paused_agents=KEEP, soft_drained_agents=KEEP, review_agents=KEEP,
          pool_holds: dict[str, tuple[str, routefile.AgentHold] | None] | None = None,
          role_holds: dict[str, routefile.RoleHold | None] | None = None, owner: str | None = None,
          max_workers=KEEP, role_caps: dict[str, int | None] | None = None,
          overlay_add: routefile.Overlay | None = None, overlay_end: dict | None = None,
          _ended_out: list[routefile.Overlay] | None = None,
          expected: bytes | None = None, path: Path | None = None, models=None) -> routefile.Preferences:
    """Apply one explicit change. `expected` is the file content the person was looking at.

    Enabling needs a route in the shipped registry; a stored key the registry does not list can
    only be disabled. Preferred and Pin name an enabled route or None. `role_holds` sets (a hold) or
    clears (None) a role's hold. `pool_holds` moves a pool to the named hold map or clears it
    from both maps (None). A hold owned by another name is refused.
    """
    path = paths.route_file() if path is None else path
    routes = dict(routes or {})
    profile_updates = dict(profiles or {})
    default_updates = dict(default_profiles or {})
    known = registry.routes(registry.load() if models is None else models)
    with _locked(path):
        current = routefile.load_raw(path)
        _refuse_invalid(current)
        raw = path.read_bytes() if current.status == "ok" else b""
        if expected is not None and raw != expected:
            raise PodError("preferences_changed", "The preference file changed since it was shown.",
                           fix="reload and repeat the change")
        for key, state in routes.items():
            if state not in routefile.STATES or not routefile.ROUTE.fullmatch(key):
                raise PodError("route_invalid", f"{key!r} cannot be set to {state!r}.",
                               fix="name an agent/model/effort route and enabled or disabled")
            if state == "enabled" and key not in known:
                raise PodError("route_not_routable", f"{key} is not in the shipped registry, so it cannot be enabled.",
                               fix="choose a route `pod models` shows as routable")
        parsed_profiles: dict[str, routefile.Profile | None] = {}
        for name, spec in profile_updates.items():
            if not routefile.valid_profile_name(name):
                raise PodError("profile_invalid", f"{name!r} is not a valid profile name.",
                               fix="use a lowercase profile name such as scout-fast or build-deep")
            if spec is None:
                parsed_profiles[name] = None
            else:
                try:
                    parsed_profiles[name] = routefile.parse_profile(name, spec)
                except ValueError as exc:
                    fix = (
                        f"omit {routefile.REFUSAL_MARKER!r} on implement and investigate profiles; "
                        f"only review profiles accept {routefile.REFUSAL_MARKER!r}"
                        if "only allowed on review profiles" in str(exc) else
                        "use '<role>[+mcp[:none|readonly|full]] <agent/model/effort> [...] [on-refusal <agent/model/effort> ...]'"
                    )
                    raise PodError("profile_invalid", str(exc), fix=fix) from exc
        if current.status == "ok":
            base_profiles = dict(current.profiles)
            base_defaults = dict(current.default_profiles)
        else:
            shipped = registry.defaults()
            base_profiles = {name: routefile.parse_profile(name, spec)
                             for name, spec in (shipped.get("profiles") or {}).items()}
            base_defaults = dict(shipped.get("default_profiles") or {})
        after_profiles = dict(base_profiles)
        for name, parsed in parsed_profiles.items():
            if parsed is None:
                after_profiles.pop(name, None)
            else:
                after_profiles[name] = parsed
        after_defaults = dict(base_defaults)
        for role_key, pname in default_updates.items():
            if role_key not in routefile.ROLES:
                raise PodError("profile_invalid", f"{role_key!r} is not a valid role for default_profiles.",
                               fix="use one of: " + ", ".join(routefile.ROLES))
            if pname is None:
                after_defaults.pop(role_key, None)
            else:
                if not routefile.valid_profile_name(pname):
                    raise PodError("profile_invalid", f"{pname!r} is not a valid profile name.",
                                   fix="use a configured profile name")
                prof = after_profiles.get(pname)
                if prof is None:
                    raise PodError("profile_unknown", f"There is no profile {pname!r}.",
                                   fix="choose one of: " + (", ".join(after_profiles) or "define a profile first"))
                if prof.role != role_key:
                    raise PodError("profile_role_mismatch",
                                   f"Profile {pname!r} has role {prof.role}, not {role_key}.",
                                   fix=f"choose a profile with role {role_key}")
                after_defaults[role_key] = pname
        for role_key, pname in after_defaults.items():
            prof = after_profiles.get(pname)
            if prof is None or prof.role != role_key:
                raise PodError("profile_in_use",
                               f"Profile {pname!r} is the default profile for {role_key} and cannot be removed or changed to another role.",
                               fix=f"update or clear default_profiles.{role_key} first")

        wanted_overlays = list(current.overlays)
        wanted_ended = list(current.ended_overlays)
        overlay_remove: set[int] = set()
        overlay_append: list[routefile.Overlay] = []
        overlays_changed = False
        ended_records: list[routefile.Overlay] = []
        if overlay_add is not None and overlay_end is not None:
            raise PodError("overlay_invalid", "Cannot set and end an overlay in the same change.",
                           fix="run `pod models overlay set` and `pod models overlay end` separately")
        if overlay_add is not None:
            try:
                routefile.clean_overlay_text(overlay_add.words, "words", required=True)
                routefile.clean_overlay_text(overlay_add.reason, "reason")
                routefile.clean_overlay_text(overlay_add.source, "source")
                routefile.clean_overlay_text(overlay_add.set_by, "set_by", required=True,
                                             max_length=routefile.MAX_OVERLAY_ACTOR)
                routefile.clean_overlay_text(overlay_add.set_run, "set_run",
                                             max_length=routefile.MAX_OVERLAY_ACTOR)
                routefile.clean_overlay_text(overlay_add.set_handle, "set_handle",
                                             max_length=routefile.MAX_OVERLAY_ACTOR)
            except ValueError as exc:
                raise PodError("overlay_invalid", str(exc),
                               fix="supply single-line printable text within 2000 characters without mixing single and double quotes") from exc
            if any(ov.active and ov.name == overlay_add.name for ov in wanted_overlays):
                raise PodError("overlay_exists", f"Active overlay {overlay_add.name!r} already exists.",
                               fix=f"end it first with `pod models overlay end {overlay_add.name} --words '...'`, or choose another name")
            try:
                routefile.validate_overlay_kind(overlay_add.kind)
                routefile.validate_overlay_scope(overlay_add.scope)
                normalized_until = routefile.validate_overlay_until(overlay_add.until)
            except ValueError as exc:
                raise PodError("overlay_invalid", str(exc),
                               fix="use kind 'profile' or 'review-family', scope 'host' or 'objective:ID', "
                                   "and until 'manual', 'time:ISO', 'closed:objective:ID' or 'reset:POOL'") from exc
            if normalized_until != overlay_add.until:
                overlay_add = replace(overlay_add, until=normalized_until)
            until_dt = routefile.overlay_until_time(overlay_add.until)
            if until_dt is not None and until_dt <= overlays.now_utc():
                raise PodError(
                    "overlay_invalid",
                    f"Overlay until {overlay_add.until!r} is already in the past.",
                    fix="pass a future ISO-8601 timestamp with timezone or Z",
                )
            referenced_objectives = list(dict.fromkeys(
                obj_id for obj_id in (
                    routefile.overlay_scope_objective(overlay_add.scope),
                    routefile.overlay_until_closed_objective(overlay_add.until),
                ) if obj_id is not None
            ))
            for obj_id in referenced_objectives:
                overlays.require_open_objective(obj_id)
            if overlay_add.kind == "profile":
                if not isinstance(overlay_add.change, dict) or not overlay_add.change:
                    raise PodError("overlay_invalid", f"Profile overlay {overlay_add.name!r} must define at least one profile.",
                                   fix="pass --profile 'NAME=<route> [...]'")
                for pname in overlay_add.change:
                    if pname not in after_profiles:
                        raise PodError("profile_unknown", f"There is no base profile {pname!r} to overlay.",
                                       fix="choose one of: " + (", ".join(after_profiles) or "define a profile first"))
            elif overlay_add.kind == "review-family":
                try:
                    routefile.parse_overlay_agents(overlay_add.name, overlay_add.change)
                except ValueError as exc:
                    raise PodError("agent_invalid", str(exc),
                                   fix="pass plain lowercase agent names such as codex or codex,antigravity") from exc
            wanted_overlays.append(overlay_add)
            overlay_append.append(overlay_add)
            overlays_changed = True
        if overlay_end is not None:
            try:
                end_words = routefile.clean_overlay_text(overlay_end.get("words"), "words", required=True)
                end_reason = routefile.clean_overlay_text(overlay_end.get("reason"), "reason")
                end_source = routefile.clean_overlay_text(overlay_end.get("source"), "source")
                end_by = routefile.clean_overlay_text(overlay_end.get("by"), "ended_by", required=True,
                                                      max_length=routefile.MAX_OVERLAY_ACTOR)
            except ValueError as exc:
                raise PodError("overlay_invalid", str(exc),
                               fix="supply single-line printable text within 2000 characters without mixing single and double quotes") from exc
            end_all = bool(overlay_end.get("all"))
            target_name = overlay_end.get("name")
            if not end_all:
                if not any(ov.active and ov.name == target_name for ov in wanted_overlays):
                    raise PodError("overlay_unknown", f"There is no active overlay {target_name!r}.",
                                   fix="run `pod models overlay list` to see active overlays")
            remaining_overlays: list[routefile.Overlay] = []
            for idx, ov in enumerate(wanted_overlays):
                if ov.active and (end_all or ov.name == target_name):
                    ended = replace(
                        ov,
                        ended_by=end_by,
                        ended_at=overlay_end["at"],
                        ended_words=end_words,
                        ended_reason=end_reason,
                        ended_source=end_source,
                    )
                    overlay_remove.add(idx)
                    ended_records.append(ended)
                    overlays_changed = True
                else:
                    remaining_overlays.append(ov)
            wanted_overlays = remaining_overlays
        for ov in wanted_overlays:
            if not ov.active or ov.kind != "profile" or not isinstance(ov.change, dict):
                continue
            for pname in ov.change:
                if pname not in after_profiles:
                    raise PodError("profile_in_use",
                                   f"Profile {pname!r} is covered by active overlay {ov.name!r} and cannot be removed.",
                                   fix=f"end overlay {ov.name!r} first with `pod models overlay end {ov.name} --words '...'`")
        after = {**current.routes, **routes}
        scalars = {}
        for name, value in (("preferred", preferred), ("pinned", pinned)):
            held = getattr(current, name)
            if value is KEEP:
                if held is not None and after.get(held) != "enabled":
                    label = "Preferred route" if name == "preferred" else "Pin"
                    raise PodError("route_in_use", f"{held} is the {label}; it cannot be disabled while it is.",
                                   fix=f"clear the {label} first, then disable the route")
                continue
            if value is not None and after.get(value) != "enabled":
                raise PodError("route_not_enabled", f"{value} is not an enabled route.",
                               fix="enable the route first")
            if value != held:
                scalars[name] = value

        wanted_max_workers = current.max_active_workers
        wanted_role_caps = dict(current.max_active_workers_by_role)
        cap_updates: dict[str, str | None] = {}
        try:
            if max_workers is not KEEP:
                wanted_max_workers = None if max_workers is None else routefile.worker_cap_value(max_workers)
                if wanted_max_workers != current.max_active_workers:
                    scalars["max_active_workers"] = wanted_max_workers
            for role, value in (role_caps or {}).items():
                if role not in routefile.ROLES:
                    raise ValueError(f"worker cap role must be one of {', '.join(routefile.ROLES)}")
                if value is not None:
                    routefile.worker_cap_value(value, role)
                if value == wanted_role_caps.get(role):
                    continue
                if value is None:
                    wanted_role_caps.pop(role)
                else:
                    wanted_role_caps[role] = value
                cap_updates[role] = str(value) if value is not None else None
        except ValueError as exc:
            raise PodError("worker_cap_invalid", str(exc),
                           fix="use --max-workers N|none or --max-workers-role ROLE=N|none") from exc

        if pool_holds and owner is not None and not routefile.OWNER.fullmatch(owner):
            raise PodError("pool_hold_invalid", f"Invalid pool hold owner {owner!r}.",
                           fix="pass --owner NAME (lowercase letters, digits, . _ -)")
        hold_updates = {}
        wanted_holds = {}
        for key, before, agents, replacement in (
            ("paused_agents", current.paused_meta, current.paused_agents, paused_agents),
            ("soft_drained_agents", current.soft_drained_meta, current.soft_drained_agents, soft_drained_agents),
        ):
            wanted = dict(before) if replacement is KEEP else _validate_holds(replacement, key, unchanged=before)
            for agent, change in (pool_holds or {}).items():
                if change is not None and change[0] == key:
                    wanted.update(_validate_holds({agent: change[1]}, key))
                else:
                    wanted.pop(agent, None)
            if wanted != before or list(wanted) != agents:
                for agent, existing in routefile.active_holds(before).items():
                    new_hold = wanted.get(agent)
                    if (existing.owner is not None and new_hold != existing
                            and (owner != existing.owner or (new_hold is not None and new_hold.owner != owner))):
                        raise PodError("pool_hold_owned", f"The {agent} hold in {key} is owned by {existing.owner}.",
                                       fix=f"ask {existing.owner} to change or release the hold")
                hold_updates[key] = wanted
            wanted_holds[key] = wanted
        wanted_paused_meta = wanted_holds["paused_agents"]
        wanted_drained_meta = wanted_holds["soft_drained_agents"]

        wanted_role_holds = dict(current.role_holds)
        if role_holds:
            if not isinstance(owner, str) or not routefile.OWNER.fullmatch(owner):
                raise PodError("role_hold_invalid", "A role hold names its owner.",
                               fix="pass --owner NAME (lowercase letters, digits, . _ -)")
            for role_key, hold in role_holds.items():
                if role_key not in routefile.HOLDABLE_ROLES:
                    raise PodError("role_hold_invalid", f"{role_key!r} cannot be held; only "
                                   f"{' and '.join(routefile.HOLDABLE_ROLES)} can.",
                                   fix="hold implement or review; investigate work always stays available")
                existing = current.role_holds.get(role_key)
                if existing is not None and existing.owner != owner:
                    raise PodError("role_hold_owned", f"The {role_key} hold is owned by {existing.owner}, not {owner}.",
                                   fix=f"only {existing.owner} can change or release it")
                if hold is None:
                    wanted_role_holds.pop(role_key, None)
                    continue
                try:
                    reason = routefile.role_hold_reason(hold.reason)
                except ValueError as exc:
                    raise PodError("role_hold_invalid", str(exc), fix=routefile.HOLD_REASON_FIX) from exc
                wanted_role_holds[role_key] = routefile.RoleHold(role_key, owner, reason)
            if wanted_role_holds != current.role_holds:
                hold_updates["role_holds"] = wanted_role_holds

        wanted_review = current.review_agents
        if review_agents is not KEEP:
            wanted_review = _validate_agent_list(review_agents, "review_agents")
            if wanted_review != current.review_agents:
                scalars["review_agents"] = "[" + ", ".join(wanted_review) + "]"

        routes = {key: state for key, state in routes.items() if current.routes.get(key) != state}
        formatted_profiles: dict[str, str | None] = {}
        for name, parsed in parsed_profiles.items():
            if parsed is None:
                if name in base_profiles:
                    formatted_profiles[name] = None
            elif base_profiles.get(name) != parsed:
                formatted_profiles[name] = routefile.format_profile(parsed)
        formatted_defaults: dict[str, str | None] = {}
        for role_key, pname in default_updates.items():
            if pname is None:
                if role_key in base_defaults:
                    formatted_defaults[role_key] = None
            elif base_defaults.get(role_key) != pname:
                formatted_defaults[role_key] = installer.yaml_string(pname)

        creating = current.status == "absent" and bool(
            routes or scalars or parsed_profiles or default_updates or hold_updates or cap_updates or overlays_changed
        )
        if not (creating or routes or scalars or formatted_profiles or formatted_defaults or hold_updates or cap_updates
                or overlays_changed):
            if _ended_out is not None:
                _ended_out.extend(ended_records)
            return current
        base_text = raw.decode("utf-8") if current.status == "ok" else _initial_text()
        base_prefs = current if current.status == "ok" else None
        overlay_ops = (overlay_remove, overlay_append) if overlays_changed else None
        if ended_records:
            text, keep_total = overlays.fit_ended_rewrite(
                len(current.ended_overlays),
                ended_records,
                lambda ended_ops: _rewrite(base_text, routes, scalars, formatted_profiles, hold_updates,
                                           formatted_defaults, role_caps=cap_updates,
                                           overlay_ops=overlay_ops, ended_overlay_ops=ended_ops),
                error_message="Ending the overlay would exceed the 256 KiB preference file limit without dropping its audit row.",
                error_fix="trim comments or unused entries with `pod config edit` and retry",
            )
            wanted_ended = (list(current.ended_overlays) + ended_records)[-keep_total:]
        else:
            text = _rewrite(base_text, routes, scalars, formatted_profiles, hold_updates, formatted_defaults,
                            role_caps=cap_updates, overlay_ops=overlay_ops)
            if overlay_add is not None:
                error_message = (
                    f"Adding overlay {overlay_add.name!r} would leave too little room under the 256 KiB "
                    "preference file limit to end it safely."
                )
                error_fix = "trim comments or unused entries with `pod config edit`, or end existing overlays first"
                if len(text.encode("utf-8")) > routefile.MAX_BYTES:
                    raise PodError("preferences_too_large", error_message, fix=error_fix)
                worst_ended = [_worst_case_ended(ov) for ov in wanted_overlays]
                simulations = [(set(range(len(wanted_overlays))), worst_ended)]
                if len(wanted_overlays) > 1:
                    simulations.append(({len(wanted_overlays) - 1}, [worst_ended[-1]]))
                for sim_remove, sim_ended in simulations:
                    overlays.fit_ended_rewrite(
                        len(current.ended_overlays),
                        sim_ended,
                        lambda ended_ops, rem=sim_remove: _rewrite(
                            text, {}, {}, overlay_ops=(rem, []), ended_overlay_ops=ended_ops,
                        ),
                        error_message=error_message,
                        error_fix=error_fix,
                    )
        handle, temporary = tempfile.mkstemp(prefix=".config.", dir=path.parent)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(text.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            result = routefile.load_raw(Path(temporary))
            wanted_routes = {**current.routes, **routes}
            expected_profiles = dict(base_prefs.profiles) if base_prefs is not None else dict(result.profiles)
            for name, parsed in parsed_profiles.items():
                if parsed is None:
                    expected_profiles.pop(name, None)
                else:
                    expected_profiles[name] = parsed
            expected_defaults = dict(base_prefs.default_profiles) if base_prefs is not None else dict(result.default_profiles)
            for role_key, pname in default_updates.items():
                if pname is None:
                    expected_defaults.pop(role_key, None)
                else:
                    expected_defaults[role_key] = pname
            expected_review = wanted_review if (base_prefs is not None or review_agents is not KEEP) else result.review_agents
            if (result.status != "ok" or result.routes != wanted_routes
                    or result.preferred != scalars.get("preferred", current.preferred)
                    or result.pinned != scalars.get("pinned", current.pinned)
                    or result.paused_agents != list(wanted_paused_meta)
                    or result.paused_meta != wanted_paused_meta
                    or result.soft_drained_agents != list(wanted_drained_meta)
                    or result.soft_drained_meta != wanted_drained_meta
                    or result.role_holds != wanted_role_holds
                    or result.max_active_workers != wanted_max_workers
                    or result.max_active_workers_by_role != wanted_role_caps
                    or result.review_agents != expected_review
                    or result.profiles != expected_profiles
                    or result.default_profiles != expected_defaults
                    or result.overlays != wanted_overlays
                    or result.ended_overlays != wanted_ended):
                raise PodError("preferences_edit_unsafe", "The change could not be written as a one-line edit.",
                               fix="make the change with `pod config edit`")
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        result.path = path
        if _ended_out is not None:
            _ended_out.extend(ended_records)
        return result


def end_overlay(*, name: str | None = None, end_all: bool = False, by: str, at: str,
                words: str, reason: str | None = None, source: str | None = None,
                path: Path | None = None) -> tuple[routefile.Preferences, list[routefile.Overlay]]:
    """End one named active overlay or all active overlays under the preference lock."""
    ended: list[routefile.Overlay] = []
    result = apply(
        overlay_end={"name": name, "all": end_all, "by": by, "at": at, "words": words, "reason": reason, "source": source},
        _ended_out=ended,
        path=path,
    )
    return result, ended
