"""Temporary overlay lifecycle: objective lookup, race-safe `time:`/`closed:` auto-ending, `reset:POOL` hook, and Orca notices.

Coordination and `pod models` both use this module. It never imports `pod.models`, so coordination
stays free of model-catalog, terminal and network code.
"""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid

from . import log, orca, paths, routefile, state, yamlsubset
from .errors import PodError

_KEY_PREFIX = re.compile(r"^\s*(?:\"[^\"]*\"|'[^']*'|[^:#]+?)\s*:")
_ORCA_CALLER_ENV = ("ORCA_TERMINAL_HANDLE", "ORCA_AGENT_SESSION_ID", "ORCA_PANE_KEY")
NOTICE_TTL_SECONDS = 24 * 60 * 60
# Non-row overhead when ending any subset of overlays:
# - Absent `ended_overlays:` at unterminated EOF adds at most `\r\nended_overlays:\r\n` (19 bytes;
#   inline `[]`/`null`/`~` adds <= 0; an existing block adds <= 2 for a separator CRLF).
# - Clearing the last active overlay turns `overlays:` into `overlays: []` (+3 bytes).
# Total <= 22 bytes; 32 leaves a small fixed margin.
ENDED_HEADER_BOUND = 32
_warned_auto_end_too_large = False


def reset_command_warnings() -> None:
    """Reset per-command warning deduplication at CLI entry."""
    global _warned_auto_end_too_large
    _warned_auto_end_too_large = False


def _warn_auto_end_too_large(names: list[str]) -> None:
    """Emit at most one stderr warning line per command when an auto-end cannot fit, ignoring write errors."""
    global _warned_auto_end_too_large
    if _warned_auto_end_too_large:
        return
    _warned_auto_end_too_large = True
    noun = "Overlay" if len(names) == 1 else "Overlays"
    verb = "remains" if len(names) == 1 else "remain"
    try:
        if sys.stderr is not None:
            sys.stderr.write(
                f"pod: warning: {noun} {', '.join(names)} could not auto-end (preference file would exceed 256 KiB); "
                f"{verb} active. Trim comments or unused entries with `pod config edit`.\n"
            )
            sys.stderr.flush()
    except (OSError, ValueError):
        pass


@contextmanager
def config_lock(path: Path):
    """Exclusive preference-file lock shared by `pod models` edits and overlay auto-ending."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path.parent / ".config.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def set_line(line: str, value: str | None) -> str:
    """Replace the value of one `key: value` line, keeping indentation, comment and line ending."""
    head = _KEY_PREFIX.match(line).group()
    tail = line[len(yamlsubset.strip_comment(line)):]
    return head + (f" {value}" if value is not None else "") + tail


def _strip_line_break(text: str) -> str:
    """Remove one trailing CRLF or LF without touching a lone CR."""
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n"):
        return text[:-1]
    return text


def _trim_eof_line_breaks(text: str) -> str:
    """Remove trailing whitespace-only lines and line breaks at EOF without removing CR from non-blank content."""
    while text.endswith("\n"):
        text = _strip_line_break(text)
        last_nl = text.rfind("\n")
        tail = text[last_nl + 1:]
        if last_nl >= 0 and not tail.strip():
            text = text[:last_nl + 1]
    return text


def _block_indent(block: yamlsubset.Block | None) -> int:
    """Indentation `rewrite_record_block` uses when appending records to `block` (default 2)."""
    if block is not None and block.value is None and block.lines:
        first_content = block.lines[0][1]
        return len(first_content) - len(first_content.lstrip(" "))
    return 2


def ended_block_indent(text: str) -> int:
    """Indentation `rewrite_record_block` will use for `ended_overlays` in `text` (2 when absent/empty)."""
    return _block_indent(yamlsubset.parse(text).get("ended_overlays"))


def ended_row_bound(indent: int, *, change_lines: int = 1) -> int:
    """Proven upper bound on UTF-8 bytes one ended audit row can add at `ended_overlays` indentation `indent`.

    Derivation (`yamlsubset.format_scalar` never escapes or doubles quotes; it adds at most 2 ASCII
    quote bytes, and each validated character encodes to at most 4 UTF-8 bytes):
    1. Five new ended-only lines (absent from `overlays:`), each `(indent + 2)` spaces + key/sep +
       4 * field_limit + 2 quotes + 2 CRLF:
         ended_by (10, 128*4), ended_at (10, 20), ended_words (13, 2000*4),
         ended_reason (14, 2000*4), ended_source (14, 2000*4)
       = 5 * indent + 24,623.
    2. Reformatting the 12 active fixed lines (`name`, `kind`, `scope`, `until`, `reason`, `words`,
       `source`, `set_by`, `set_at`, `set_run`, `set_handle`, `change:`) moved from `overlays:` to
       `ended_overlays:` at `indent`:
       existing value bytes cancel (except `set_at` ISO normalization <= +20 and omitted hand-edited
       defaults `scope: host` +11, `until: manual` +13); re-indentation (`indent` for `name`,
       `indent + 2` for the other 11) + <= 2 quotes on 11 scalars + <= 2 CRLF on 12 lines + <= 2 `- `
       on `name` = 12 * indent + 110.
    3. Reformatting `change_lines` (`len(ov.change)`) nested lines already present in `overlays:`:
       each adds at most `(indent + 4)` indentation + 2 quotes + 2 CRLF = indent + 8.
    """
    ended_only = (
        5 * (indent + 2)
        + len("ended_by: ") + 4 * routefile.MAX_OVERLAY_ACTOR + 4
        + len("ended_at: ") + 20 + 4
        + len("ended_words: ") + 4 * routefile.MAX_OVERLAY_TEXT + 4
        + len("ended_reason: ") + 4 * routefile.MAX_OVERLAY_TEXT + 4
        + len("ended_source: ") + 4 * routefile.MAX_OVERLAY_TEXT + 4
    )
    active_reformat = 12 * indent + 110
    change_reformat = max(change_lines, 0) * (indent + 8)
    return ended_only + active_reformat + change_reformat


def _line_spans(raw_lines: list[str]) -> list[tuple[int, int, bool]]:
    """Return `(start, end_including_lf, has_lf)` character offsets matching `text.split('\\n')`."""
    spans: list[tuple[int, int, bool]] = []
    pos = 0
    last = len(raw_lines) - 1
    for idx, raw in enumerate(raw_lines):
        start = pos
        pos += len(raw)
        has_lf = idx < last
        if has_lf:
            pos += 1
        spans.append((start, pos, has_lf))
    return spans


def _dominant_eol(raw_lines: list[str], *, indices: list[int] | None = None) -> str | None:
    """Dominant terminated line ending (`'\\r\\n'` or `'\\n'`), or None if no targeted line has LF."""
    last = len(raw_lines) - 1
    crlf = 0
    lf = 0
    first_crlf: bool | None = None
    target = range(last) if indices is None else (idx for idx in indices if idx < last)
    for idx in target:
        is_crlf = raw_lines[idx].endswith("\r")
        if first_crlf is None:
            first_crlf = is_crlf
        if is_crlf:
            crlf += 1
        else:
            lf += 1
    if crlf == 0 and lf == 0:
        return None
    if crlf > lf:
        return "\r\n"
    if lf > crlf:
        return "\n"
    return "\r\n" if first_crlf else "\n"


def rewrite_record_block(text: str, key: str, remove_indices: set[int],
                         append_records: list[routefile.Overlay], *,
                         default_eol: str | None = None) -> str:
    """Splice only the `key:` record block (or append point when absent), leaving every other byte untouched."""
    if not remove_indices and not append_records:
        return text
    raw_lines = text.split("\n")
    blocks = yamlsubset.parse(text)
    block = blocks.get(key)
    file_eol = default_eol if default_eol is not None else (_dominant_eol(raw_lines) or "\n")
    if block is None:
        if not append_records:
            return text
        formatted = [line for ov in append_records for line in routefile.format_overlay_lines(ov, "", indent=2)]
        rendered = [f"{key}:", *formatted]
        if not text:
            return file_eol.join(rendered)
        if text.endswith("\n"):
            return text + "".join(line + file_eol for line in rendered)
        return text + file_eol + file_eol.join(rendered)

    line_spans = _line_spans(raw_lines)
    block_eol = _dominant_eol(raw_lines, indices=[block.start, *(i for i, _ in block.lines)]) or file_eol
    block_start = line_spans[block.start][0]
    block_end = line_spans[block.end - 1][1]
    block_ends_with_lf = line_spans[block.end - 1][2]

    if block.value is not None:
        if not append_records:
            return text
        formatted = [line for ov in append_records for line in routefile.format_overlay_lines(ov, "", indent=2)]
        header = set_line(text[block_start:block_end], None)
        if not header.endswith("\n"):
            header += block_eol
        replacement = header + block_eol.join(formatted) + (block_eol if block_ends_with_lf else "")
        return text[:block_start] + replacement + text[block_end:]

    record_spans = yamlsubset.record_line_indices(block)
    indent = _block_indent(block)
    drop_lines = {
        line_idx
        for rec_idx in remove_indices
        if 0 <= rec_idx < len(record_spans)
        for line_idx in record_spans[rec_idx]
    }
    if not drop_lines and not append_records:
        return text
    formatted = [line for ov in append_records for line in routefile.format_overlay_lines(ov, "", indent=indent)]
    kept_indices = [idx for idx in range(block.start, block.end) if idx not in drop_lines]
    kept_lines = [text[line_spans[idx][0]:line_spans[idx][1]] for idx in kept_indices]
    if drop_lines and not formatted and len(remove_indices & set(range(len(record_spans)))) == len(record_spans):
        kept_lines[0] = set_line(kept_lines[0], "[]")
    if formatted:
        prefix = "".join(kept_lines)
        if not prefix.endswith("\n"):
            prefix += block_eol
        replacement = prefix + block_eol.join(formatted) + (block_eol if block_ends_with_lf else "")
    else:
        replacement = "".join(kept_lines)
    updated = text[:block_start] + replacement + text[block_end:]
    if not text.endswith("\n") and updated.endswith("\n"):
        updated = _trim_eof_line_breaks(updated)
    return updated


def ended_overlay_plan(existing_count: int, ended_records: list[routefile.Overlay],
                       keep_total: int) -> tuple[set[int], list[routefile.Overlay]]:
    if keep_total < len(ended_records):
        raise ValueError("keep_total cannot drop newly ended overlay records")
    keep_existing = min(existing_count, keep_total - len(ended_records))
    return set(range(existing_count - keep_existing)), list(ended_records)


def fit_ended_rewrite(
    existing_ended_count: int,
    ended_records: list[routefile.Overlay],
    render,
    *,
    error_message: str,
    error_fix: str,
) -> tuple[str, int]:
    """Prune prior `ended_overlays` until `render(ended_ops)` fits `MAX_BYTES`; never drop newly ended rows."""
    min_keep = len(ended_records)
    keep_total = max(min_keep, min(existing_ended_count + min_keep, routefile.MAX_ENDED_OVERLAYS))
    while True:
        ended_ops = ended_overlay_plan(existing_ended_count, ended_records, keep_total)
        text = render(ended_ops)
        if len(text.encode("utf-8")) <= routefile.MAX_BYTES:
            return text, keep_total
        if keep_total == min_keep:
            raise PodError("preferences_too_large", error_message, fix=error_fix)
        keep_total -= 1


def find_objectives(obj_id: str) -> tuple[list[tuple[Path, state.State]], list[Path]]:
    """Readable non-empty objective logs matching `obj_id`, plus any matching logs that failed to read/fold."""
    matches: list[tuple[Path, state.State]] = []
    damaged: list[Path] = []
    try:
        candidates = log.every()
    except OSError:
        return matches, damaged
    for target in candidates:
        if target.stem != obj_id:
            continue
        try:
            entries = log.read(target)
            if not entries:
                continue
            folded = state.fold(entries)
        except (OSError, PodError):
            damaged.append(target)
            continue
        matches.append((target, folded))
    return matches, damaged


def require_open_objective(obj_id: str) -> tuple[Path, state.State]:
    """Validate that `obj_id` names one existing open objective on this host."""
    matches, damaged = find_objectives(obj_id)
    if not matches:
        if damaged:
            raise PodError("log_damaged", f"Objective {obj_id!r}'s log cannot be read.",
                           fix="restore the log file from a copy")
        raise PodError("objective_unknown", f"There is no objective {obj_id!r}.",
                       fix="run `pod status --all` to list open objectives")
    open_matches = [(target, folded) for target, folded in matches if not folded.closed]
    if not open_matches:
        if damaged:
            raise PodError("log_damaged", f"Objective {obj_id!r}'s log cannot be read.",
                           fix="restore the log file from a copy")
        raise PodError("objective_closed", f"Objective {obj_id!r} is already closed or dropped.",
                       fix="choose an open objective from `pod status --all`")
    if len(open_matches) > 1:
        repos = ", ".join(sorted(target.parent.name for target, _ in open_matches))
        raise PodError("objective_unclear", f"More than one open objective is called {obj_id!r}: {repos}.",
                       fix="close the other objective or choose a unique objective id")
    return open_matches[0]


def is_objective_closed(obj_id: str) -> bool:
    """True only when at least one readable log exists for `obj_id`, none is unreadable, and every one is closed."""
    matches, damaged = find_objectives(obj_id)
    if damaged or not matches:
        return False
    return all(folded.closed for _, folded in matches)


def setter_orca_identity() -> tuple[str | None, str | None]:
    """Best-effort capture of `(set_run, set_handle)` for the Orca conversation setting an overlay."""
    env_handle = (os.environ.get("ORCA_TERMINAL_HANDLE") or "").strip() or None
    if env_handle is not None:
        try:
            env_handle = routefile.clean_overlay_text(env_handle, "set_handle", max_length=routefile.MAX_OVERLAY_ACTOR)
        except ValueError:
            env_handle = None
    run_id: str | None = None
    handle: str | None = env_handle
    if not any(os.environ.get(var) for var in _ORCA_CALLER_ENV):
        return run_id, handle
    try:
        current = orca.run_current(timeout=15)
    except (OSError, PodError):
        current = None
    if isinstance(current, dict):
        raw_run = current.get("id")
        if isinstance(raw_run, str) and raw_run.strip():
            try:
                run_id = routefile.clean_overlay_text(raw_run.strip(), "set_run", max_length=routefile.MAX_OVERLAY_ACTOR)
            except ValueError:
                run_id = None
        raw_handle = current.get("coordinator_handle")
        if isinstance(raw_handle, str) and raw_handle.strip():
            try:
                handle = routefile.clean_overlay_text(raw_handle.strip(), "set_handle",
                                                      max_length=routefile.MAX_OVERLAY_ACTOR)
            except ValueError:
                pass
    return run_id, handle


def now_utc() -> datetime:
    """Current UTC timestamp; patchable in tests as the overlay clock."""
    return datetime.now(timezone.utc)


def _as_utc(now: datetime | None) -> datetime:
    if now is None:
        return now_utc()
    return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)


def format_utc(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class _DueOverlay:
    index: int
    overlay: routefile.Overlay
    reason: str
    closed_objective: str | None = None


def _has_auto_end(preferences: routefile.Preferences) -> bool:
    return any(
        ov.active and (
            routefile.overlay_until_closed_objective(ov.until) is not None
            or routefile.overlay_until_time(ov.until) is not None
        )
        for ov in preferences.overlays
    )


def _due_candidates(preferences: routefile.Preferences, *, now: datetime | None = None) -> list[_DueOverlay]:
    found: list[_DueOverlay] = []
    closed_cache: dict[str, bool] = {}
    current_now: datetime | None = None
    for idx, ov in enumerate(preferences.overlays):
        if not ov.active:
            continue
        until_dt = routefile.overlay_until_time(ov.until)
        if until_dt is not None:
            if current_now is None:
                current_now = _as_utc(now)
            if current_now >= until_dt:
                stamp = ov.until[len("time:"):]
                found.append(_DueOverlay(idx, ov, f"time {stamp}"))
            continue
        obj_id = routefile.overlay_until_closed_objective(ov.until)
        if obj_id is not None:
            closed = closed_cache.get(obj_id)
            if closed is None:
                closed = closed_cache[obj_id] = is_objective_closed(obj_id)
            if closed:
                found.append(_DueOverlay(idx, ov, f"objective {obj_id} closed", closed_objective=obj_id))
    return found


def _rewrite_ended(base_text: str, remove_indices: set[int],
                   ended_ops: tuple[set[int], list[routefile.Overlay]]) -> str:
    file_eol = _dominant_eol(base_text.split("\n")) or "\n"
    text = rewrite_record_block(base_text, "overlays", remove_indices, [], default_eol=file_eol)
    return rewrite_record_block(text, "ended_overlays", ended_ops[0], ended_ops[1], default_eol=file_eol)


def _apply_ended_locked(
    path: Path,
    select_due,
    *,
    ended_by: str,
    ended_at: str,
    ended_words_for,
    ended_source: str | None = None,
    refuse_invalid: bool = False,
) -> tuple[routefile.Preferences, list[tuple[routefile.Overlay, str | None]]]:
    """Under `.config.lock`, remove selected active overlays, append audit entries, and queue notices."""
    with config_lock(path):
        current = routefile.load_raw(path)
        if current.status == "invalid":
            if refuse_invalid:
                raise PodError("preferences_invalid", f"The preference file cannot be read: {current.problem}.",
                               fix="correct it with `pod config edit`; Pod never repairs or replaces it")
            return current, []
        if current.status != "ok":
            return current, []
        due: list[_DueOverlay] = select_due(current)
        if not due:
            return current, []
        remove_indices = {item.index for item in due}
        ended_with_ctx: list[tuple[routefile.Overlay, str | None]] = []
        for item in due:
            ended = replace(
                item.overlay,
                ended_by=ended_by,
                ended_at=ended_at,
                ended_words=ended_words_for(item.overlay),
                ended_reason=item.reason,
                ended_source=ended_source,
            )
            ended_with_ctx.append((ended, item.closed_objective))
        ended_records = [ov for ov, _ in ended_with_ctx]
        remaining = [ov for idx, ov in enumerate(current.overlays) if idx not in remove_indices]
        base_text = path.read_bytes().decode("utf-8")
        mode = os.stat(path).st_mode & 0o7777
        text, keep_total = fit_ended_rewrite(
            len(current.ended_overlays),
            ended_records,
            lambda ended_ops: _rewrite_ended(base_text, remove_indices, ended_ops),
            error_message="Ending the overlay would exceed the 256 KiB preference file limit without dropping its audit row.",
            error_fix="trim comments or unused entries with `pod config edit` and retry",
        )
        wanted_ended = (list(current.ended_overlays) + ended_records)[-keep_total:]
        handle, temporary = tempfile.mkstemp(prefix=".config.", dir=path.parent)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(text.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, mode or 0o600)
            result = routefile.load_raw(Path(temporary))
            if (result.status != "ok"
                    or result.routes != current.routes
                    or result.preferred != current.preferred
                    or result.pinned != current.pinned
                    or result.merge_authorization != current.merge_authorization
                    or result.review_cap != current.review_cap
                    or result.review_auto_round != current.review_auto_round
                    or result.max_active_workers != current.max_active_workers
                    or result.max_active_workers_by_role != current.max_active_workers_by_role
                    or result.authorization_verifier != current.authorization_verifier
                    or result.review_agents != current.review_agents
                    or result.paused_agents != current.paused_agents
                    or result.paused_meta != current.paused_meta
                    or result.soft_drained_agents != current.soft_drained_agents
                    or result.soft_drained_meta != current.soft_drained_meta
                    or result.role_holds != current.role_holds
                    or result.profiles != current.profiles
                    or result.default_profiles != current.default_profiles
                    or result.overlays != remaining
                    or result.ended_overlays != wanted_ended):
                raise PodError("preferences_edit_unsafe", "The overlay end could not be verified safely.",
                               fix="check the preference file with `pod config edit`")
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        result.path = path
        pending = _build_pending_notices(result, ended_with_ctx)
        if pending:
            try:
                _record_pending_notices(pending)
            except (OSError, PodError):
                pass
        return result, ended_with_ctx


def _end_due_locked(path: Path, *, now: datetime | None = None) -> tuple[routefile.Preferences, list[tuple[routefile.Overlay, str | None]]]:
    """Under `.config.lock`, remove active overlays whose `time:` or `closed:` condition is due."""
    current_now = _as_utc(now)
    return _apply_ended_locked(
        path,
        lambda prefs: _due_candidates(prefs, now=current_now),
        ended_by="pod",
        ended_at=format_utc(current_now),
        ended_words_for=lambda ov: f"auto: {ov.until}",
        ended_source=None,
        refuse_invalid=False,
    )


def reset_reason_suffix(observed_utc: str) -> str:
    return f" (reset at {observed_utc})"


def end_when(
    when: str,
    *,
    source: str,
    at: str,
    by: str = "host",
    ended_at: str | None = None,
    words: str | None = None,
    reason: str | None = None,
    path: Path | None = None,
) -> tuple[routefile.Preferences, list[routefile.Overlay]]:
    """End active `reset:POOL` overlays set strictly before `at`, recording `ended_source` and notifying."""
    pool = routefile.overlay_until_reset_pool(when)
    if pool is None:
        raise PodError(
            "overlay_invalid",
            f"Invalid --when condition {when!r}: must be 'reset:POOL' with a lowercase pool name.",
            fix="pass --when reset:POOL (e.g. --when reset:codex or --when reset:claude-max)",
        )
    try:
        observed_dt = routefile.parse_iso_utc(at)
    except ValueError as exc:
        raise PodError(
            "overlay_invalid",
            f"Invalid --at timestamp: {exc}.",
            fix="pass --at YYYY-MM-DDTHH:MM:SSZ (or +HH:MM/-HH:MM) with no fractional seconds",
        ) from exc
    observed_utc = format_utc(observed_dt)
    suffix = reset_reason_suffix(observed_utc)
    max_reason = routefile.MAX_OVERLAY_TEXT - len(suffix)
    try:
        clean_source = routefile.clean_overlay_text(source, "source", required=True)
        clean_by = routefile.clean_overlay_text(by, "ended_by", required=True, max_length=routefile.MAX_OVERLAY_ACTOR)
        clean_words = routefile.clean_overlay_text(words, "words") if words is not None else None
        clean_reason = routefile.clean_overlay_text(reason, "reason", max_length=max_reason) if reason is not None else None
        effective_reason = routefile.clean_overlay_text(
            f"{clean_reason}{suffix}" if clean_reason else f"pool {pool} reset at {observed_utc}",
            "reason",
            required=True,
        )
    except ValueError as exc:
        raise PodError(
            "overlay_invalid",
            str(exc),
            fix=f"supply single-line printable text without mixing single and double quotes "
                f"(at most {max_reason} characters for --reason with --when, {routefile.MAX_OVERLAY_TEXT} for other fields)",
        ) from exc
    if ended_at is not None:
        try:
            recorded_ended_at = format_utc(routefile._parse_iso_utc(ended_at))
        except ValueError as exc:
            raise PodError("overlay_invalid", f"Invalid ended_at timestamp: {exc}.",
                           fix="use YYYY-MM-DDTHH:MM:SSZ") from exc
    else:
        recorded_ended_at = format_utc(now_utc())
    target = paths.route_file() if path is None else path
    label = f"reset:{pool}"
    effective_words = clean_words or f"auto: {label}"

    def _select_reset(prefs: routefile.Preferences) -> list[_DueOverlay]:
        return [
            _DueOverlay(idx, ov, effective_reason)
            for idx, ov in enumerate(prefs.overlays)
            if ov.active and ov.until == label and routefile._parse_iso_utc(ov.set_at) < observed_dt
        ]

    result, ended_ctx = _apply_ended_locked(
        target,
        _select_reset,
        ended_by=clean_by,
        ended_at=recorded_ended_at,
        ended_words_for=lambda _ov: effective_words,
        ended_source=clean_source,
        refuse_invalid=True,
    )
    if ended_ctx:
        _flush_pending_notices()
    return result, [ov for ov, _ in ended_ctx]


def _remaining_clause(after_prefs: routefile.Preferences, ended_ov: routefile.Overlay,
                      closed_obj_id: str | None = None) -> str:
    """Describe what applies after `ended_ov` ended: `base routes apply` or the remaining overlay."""
    check_scope = "host" if closed_obj_id and ended_ov.scope == f"objective:{closed_obj_id}" else ended_ov.scope
    if ended_ov.kind == "profile" and isinstance(ended_ov.change, dict):
        per_profile = [
            (pname, (cov[-1].name if (cov := routefile.covering_overlays(after_prefs, pname, scope=check_scope)) else None))
            for pname in ended_ov.change
        ]
        covering_names = [ov_name for _, ov_name in per_profile if ov_name is not None]
        if not covering_names:
            return "base routes apply"
        if len(covering_names) == len(per_profile) and len(set(covering_names)) == 1:
            return f"overlay {covering_names[0]} applies"
        details = ", ".join(
            f"{pname} ({f'overlay {ov_name}' if ov_name else 'base'})"
            for pname, ov_name in per_profile
        )
        return f"{details} apply"
    if ended_ov.kind == "review-family" and isinstance(ended_ov.change, tuple):
        rem_rf = routefile.review_family_overlays(after_prefs, scope=check_scope)
        per_agent = [(agent, rem_rf[agent].name if agent in rem_rf else None) for agent in ended_ov.change]
        agent_covers = [ov_name for _, ov_name in per_agent if ov_name is not None]
        if not agent_covers:
            return "base routes apply"
        if len(agent_covers) == len(per_agent) and len(set(agent_covers)) == 1:
            return f"overlay {agent_covers[0]} applies"
        details = ", ".join(
            f"{agent} ({f'overlay {ov_name}' if ov_name else 'base'})"
            for agent, ov_name in per_agent
        )
        return f"{details} apply"
    return "base routes apply"


def _end_notice_body(after_prefs: routefile.Preferences, ended_ov: routefile.Overlay,
                     closed_obj_id: str | None = None) -> str:
    reason = ended_ov.ended_reason or (f"objective {closed_obj_id} closed" if closed_obj_id else ended_ov.until)
    return f"overlay {ended_ov.name} ended ({reason}); {_remaining_clause(after_prefs, ended_ov, closed_obj_id)}"


def notice_file() -> Path:
    """Persisted queue of pending overlay auto-end notices in Pod's state home."""
    return paths.state_home() / "overlay-end-notices-v2.json"


def _notice_request_id() -> str:
    """Fresh random Orca request id persisted per enqueued end notice so retries reuse it and new generations differ."""
    return str(uuid.uuid4())


def _build_pending_notices(after_prefs: routefile.Preferences,
                           ended_with_ctx: list[tuple[routefile.Overlay, str | None]]) -> list[dict]:
    now = time.time()
    notices: list[dict] = []
    for ended_ov, closed_obj_id in ended_with_ctx:
        if not ended_ov.set_run and not ended_ov.set_handle:
            continue
        reason = ended_ov.ended_reason or (f"objective {closed_obj_id} closed" if closed_obj_id else ended_ov.until)
        notices.append({
            "at": now,
            "body": _end_notice_body(after_prefs, ended_ov, closed_obj_id),
            "name": ended_ov.name,
            "reason": reason,
            "request": _notice_request_id(),
            "set_handle": ended_ov.set_handle,
            "set_run": ended_ov.set_run,
            "subject": f"Overlay {ended_ov.name} ended",
        })
    return notices


def _valid_notice(row: object, now: float) -> bool:
    if not isinstance(row, dict):
        return False
    at = row.get("at")
    if type(at) not in (int, float) or at <= now - NOTICE_TTL_SECONDS:
        return False
    for key in ("request", "name", "subject", "body"):
        if not isinstance(row.get(key), str) or not row[key]:
            return False
    set_run = row.get("set_run")
    set_handle = row.get("set_handle")
    if set_run is not None and (not isinstance(set_run, str) or not set_run):
        return False
    if set_handle is not None and (not isinstance(set_handle, str) or not set_handle):
        return False
    if not (set_run or set_handle):
        return False
    reason = row.get("reason")
    if reason is not None and not isinstance(reason, str):
        return False
    return True


def _read_notices(path: Path, now: float) -> tuple[list[dict], bool]:
    """Read, validate, deduplicate and TTL-prune pending notices without dropping committed entries."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], False
    except ValueError:
        return [], True
    if not isinstance(raw, dict) or not isinstance(raw.get("pending"), list):
        return [], True
    rows = raw["pending"]
    kept: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if not _valid_notice(row, now):
            continue
        req = row["request"]
        if req in seen:
            continue
        seen.add(req)
        kept.append(row)
    return kept, kept != rows


def _save_notices(path: Path, pending: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".overlay-end-notices-v2-", delete=False
    ) as out:
        temporary = Path(out.name)
        try:
            json.dump({"pending": pending}, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def _record_pending_notices(notices: list[dict]) -> set[str]:
    """Record new pending notices under `overlay-end-notices-v2.lock`. Returns newly added request ids."""
    if not notices:
        return set()
    path = notice_file()
    with log.locked(path.with_suffix(".lock")):
        now = time.time()
        pending, _ = _read_notices(path, now)
        existing = {row["request"] for row in pending}
        added: set[str] = set()
        for row in notices:
            if row["request"] not in existing:
                pending.append(row)
                existing.add(row["request"])
                added.add(row["request"])
        _save_notices(path, pending)
        return added


def _deliver_notice(entry: dict) -> str:
    """Deliver one pending end notice with `recover=True`. Returns `'done'`, `'retry'` or `'stop'`."""
    set_run: str | None = entry.get("set_run")
    set_handle: str | None = entry.get("set_handle")
    request: str = entry["request"]
    subject: str = entry["subject"]
    body: str = entry["body"]
    if not set_run and not set_handle:
        return "done"
    if set_run:
        run_address = f"run:{set_run}"
        try:
            resolved = orca.capacity_recipient(set_run)
        except PodError as exc:
            if exc.code == "run_not_found":
                return "done"
            if exc.code == "orca_unavailable":
                return "stop"
            candidates = [set_handle, run_address] if set_handle else [run_address]
        except OSError:
            return "retry"
        else:
            if resolved == run_address and set_handle:
                candidates = [set_handle, run_address]
            else:
                candidates = [resolved]
        for idx, recipient in enumerate(candidates):
            try:
                if orca.notify_run(set_run, recipient, request, subject=subject, body=body, recover=True):
                    return "done"
                return "retry"
            except PodError as exc:
                if exc.code == "run_not_found":
                    return "done"
                if exc.code == "orca_unavailable":
                    return "stop"
                if idx + 1 < len(candidates) and exc.code in ("terminal_not_found", "recipient_ambiguous"):
                    continue
                return "retry"
            except OSError:
                return "retry"
        return "retry"
    try:
        if orca.notify_run(None, set_handle, request, subject=subject, body=body, recover=True):
            return "done"
        return "retry"
    except PodError as exc:
        if exc.code == "run_not_found":
            return "done"
        if exc.code == "orca_unavailable":
            return "stop"
        return "retry"
    except OSError:
        return "retry"


def _flush_pending_notices() -> None:
    """Retry persisted pending end notices with `recover=True`; make no Orca call when nothing is pending."""
    try:
        path = notice_file()
        raw = path.read_bytes()
    except (OSError, PodError):
        return
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("pending") == []:
            return
    except ValueError:
        pass
    try:
        with log.locked(path.with_suffix(".lock")):
            now = time.time()
            pending, changed = _read_notices(path, now)
            if changed:
                _save_notices(path, pending)
            if not pending:
                return
            remaining: list[dict] = []
            for idx, entry in enumerate(pending):
                outcome = _deliver_notice(entry)
                if outcome == "done":
                    _save_notices(path, remaining + pending[idx + 1:])
                elif outcome == "stop":
                    remaining.extend(pending[idx:])
                    break
                else:
                    remaining.append(entry)
    except OSError:
        pass


def _derive_ended(preferences: routefile.Preferences,
                  due: list[_DueOverlay], *, ended_at: str) -> routefile.Preferences:
    """Derive due overlays as ended in memory when `config.yaml` cannot be written."""
    remove_indices = {item.index for item in due}
    ended_records = [
        replace(
            item.overlay,
            ended_by="pod",
            ended_at=ended_at,
            ended_words=f"auto: {item.overlay.until}",
            ended_reason=item.reason,
            ended_source=None,
        )
        for item in due
    ]
    remaining = [ov for idx, ov in enumerate(preferences.overlays) if idx not in remove_indices]
    wanted_ended = (list(preferences.ended_overlays) + ended_records)[-routefile.MAX_ENDED_OVERLAYS:]
    return replace(preferences, overlays=remaining, ended_overlays=wanted_ended)


def evaluate(preferences: routefile.Preferences | None = None, *, path: Path | None = None,
             notes: list[str] | None = None, now: datetime | None = None) -> routefile.Preferences:
    """Retry pending notices, then auto-end any active overlay whose `time:` or `closed:` condition is due.

    Fast path: makes no Orca call when nothing is pending, and returns without locking or scanning logs
    when no active overlay uses `time:` or `closed:`. When two commands race, only the first winner under
    `.config.lock` removes the overlay and records its pending notice. When the preference file cannot
    be written, due overlays are derived as ended in memory without writing or printing to stderr.
    """
    target = (preferences.path if preferences is not None else paths.route_file()) if path is None else path
    _flush_pending_notices()
    loaded = routefile.load_raw(target) if preferences is None else preferences
    if loaded.status != "ok" or not loaded.overlays:
        return loaded
    if not _has_auto_end(loaded):
        return loaded
    current_now = _as_utc(now)
    due = _due_candidates(loaded, now=current_now)
    if not due:
        return loaded
    try:
        result, ended = _end_due_locked(target, now=current_now)
    except (OSError, PodError) as exc:
        if isinstance(exc, PodError) and exc.code == "preferences_too_large":
            _warn_auto_end_too_large([item.overlay.name for item in due])
            return loaded
        if notes is not None:
            names = ", ".join(item.overlay.name for item in due)
            noun = "Overlay" if len(due) == 1 else "Overlays"
            notes.append(f"{noun} {names} treated as ended in memory (preference file not writable).")
        return _derive_ended(loaded, due, ended_at=format_utc(current_now))
    if ended:
        _flush_pending_notices()
    return result
