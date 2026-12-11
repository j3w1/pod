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
import tempfile
import time
import uuid

from . import log, orca, paths, routefile, state, yamlsubset
from .errors import PodError

_KEY_PREFIX = re.compile(r"^\s*(?:\"[^\"]*\"|'[^']*'|[^:#]+?)\s*:")
_ORCA_CALLER_ENV = ("ORCA_TERMINAL_HANDLE", "ORCA_AGENT_SESSION_ID", "ORCA_PANE_KEY")
NOTICE_TTL_SECONDS = 24 * 60 * 60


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


def rewrite_record_block(lines: list[str], key: str, remove_indices: set[int],
                         append_records: list[routefile.Overlay], ending: str) -> list[str]:
    if not remove_indices and not append_records:
        return lines
    lines = list(lines)
    had_final_newline = bool(lines and lines[-1] == "")
    blocks = yamlsubset.parse("\n".join(lines))
    block = blocks.get(key)
    if block is None:
        if not append_records:
            return lines
        formatted = [line for ov in append_records for line in routefile.format_overlay_lines(ov, ending)]
        if key == "ended_overlays" and "overlays" in blocks:
            insert_at = blocks["overlays"].end
            if insert_at < len(lines) and not (had_final_newline and insert_at == len(lines) - 1):
                lines[insert_at:insert_at] = [f"{key}:{ending}", *formatted]
                return lines
        if had_final_newline:
            lines.pop()
            return lines + [f"{key}:{ending}", *formatted, ""]
        if lines and ending and not lines[-1].endswith(ending):
            lines[-1] = lines[-1] + ending
        if ending:
            formatted[-1] = formatted[-1].removesuffix(ending)
        return lines + [f"{key}:{ending}", *formatted]
    if block.value is not None:
        if not append_records:
            return lines
        formatted = [line for ov in append_records for line in routefile.format_overlay_lines(ov, ending)]
        at_eof_without_nl = not had_final_newline and block.start == len(lines) - 1
        lines[block.start] = set_line(lines[block.start], None)
        if at_eof_without_nl:
            if ending and not lines[block.start].endswith(ending):
                lines[block.start] = lines[block.start] + ending
            if ending:
                formatted[-1] = formatted[-1].removesuffix(ending)
        lines[block.start + 1:block.start + 1] = formatted
        return lines
    spans = yamlsubset.record_line_indices(block)
    indent = 2
    if block.lines:
        first_content = block.lines[0][1]
        indent = len(first_content) - len(first_content.lstrip(" "))
    drop_lines = {
        line_idx
        for rec_idx in remove_indices
        if 0 <= rec_idx < len(spans)
        for line_idx in spans[rec_idx]
    }
    formatted = [line for ov in append_records for line in routefile.format_overlay_lines(ov, ending, indent=indent)]
    if formatted:
        at_eof_without_nl = not had_final_newline and block.end == len(lines)
        if at_eof_without_nl:
            if lines and ending and not lines[-1].endswith(ending):
                lines[-1] = lines[-1] + ending
            if ending:
                formatted[-1] = formatted[-1].removesuffix(ending)
        lines[block.end:block.end] = formatted
    if drop_lines:
        lines = [line for idx, line in enumerate(lines) if idx not in drop_lines]
    if drop_lines and not formatted and len(remove_indices & set(range(len(spans)))) == len(spans):
        re_blocks = yamlsubset.parse("\n".join(lines))
        re_block = re_blocks.get(key)
        if re_block is not None and re_block.value is None and not re_block.lines:
            lines[re_block.start] = set_line(lines[re_block.start], "[]")
    if not had_final_newline and lines and ending and lines[-1].endswith(ending):
        lines[-1] = lines[-1].removesuffix(ending)
    return lines


def ended_overlay_plan(existing_count: int, ended_records: list[routefile.Overlay],
                       keep_total: int) -> tuple[set[int], list[routefile.Overlay]]:
    if keep_total <= 0:
        return set(range(existing_count)), []
    if keep_total >= len(ended_records):
        keep_existing = min(existing_count, keep_total - len(ended_records))
        return set(range(existing_count - keep_existing)), list(ended_records)
    return set(range(existing_count)), list(ended_records[-keep_total:])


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
    lines = base_text.split("\n")
    ending = "\r" if lines and lines[0].endswith("\r") else ""
    lines = rewrite_record_block(lines, "overlays", remove_indices, [], ending)
    lines = rewrite_record_block(lines, "ended_overlays", ended_ops[0], ended_ops[1], ending)
    return "\n".join(lines)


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
        keep_total = min(len(current.ended_overlays) + len(ended_records), routefile.MAX_ENDED_OVERLAYS)
        while True:
            ended_ops = ended_overlay_plan(len(current.ended_overlays), ended_records, keep_total)
            text = _rewrite_ended(base_text, remove_indices, ended_ops)
            if len(text.encode("utf-8")) <= routefile.MAX_BYTES or keep_total == 0:
                break
            keep_total -= 1
        wanted_ended = (list(current.ended_overlays) + ended_records)[-keep_total:] if keep_total > 0 else []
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
            result.path = path
            pending = _build_pending_notices(result, ended_with_ctx, config_path=path)
            recorded_requests = _record_pending_notices(pending) if pending else set()
            try:
                os.replace(temporary, path)
            except BaseException:
                if recorded_requests:
                    _remove_pending_notices(recorded_requests)
                raise
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        result.path = path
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
    try:
        clean_source = routefile.clean_overlay_text(source, "source", required=True)
        clean_by = routefile.clean_overlay_text(by, "ended_by", required=True, max_length=routefile.MAX_OVERLAY_ACTOR)
        clean_words = routefile.clean_overlay_text(words, "words") if words is not None else None
        clean_reason = routefile.clean_overlay_text(reason, "reason") if reason is not None else None
        effective_reason = routefile.clean_overlay_text(
            f"{clean_reason} (reset at {observed_utc})" if clean_reason else f"pool {pool} reset at {observed_utc}",
            "reason",
            required=True,
        )
    except ValueError as exc:
        raise PodError(
            "overlay_invalid",
            str(exc),
            fix="supply single-line printable text within 2000 characters without mixing single and double quotes",
        ) from exc
    if ended_at is not None:
        try:
            recorded_ended_at = format_utc(routefile.parse_iso_utc(ended_at))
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
            if ov.active and ov.until == label and routefile.parse_iso_utc(ov.set_at) < observed_dt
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
        _flush_pending_notices(config_path=target)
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
    return paths.state_home() / "overlay-end-notices.json"


def _notice_request_id() -> str:
    """Fresh random Orca request id persisted per enqueued end notice so retries reuse it and new generations differ."""
    return str(uuid.uuid4())


def _build_pending_notices(after_prefs: routefile.Preferences,
                           ended_with_ctx: list[tuple[routefile.Overlay, str | None]],
                           *, config_path: Path | None = None) -> list[dict]:
    now = time.time()
    cfg = str(config_path) if config_path is not None else str(after_prefs.path)
    notices: list[dict] = []
    for ended_ov, closed_obj_id in ended_with_ctx:
        if not ended_ov.set_run and not ended_ov.set_handle:
            continue
        reason = ended_ov.ended_reason or (f"objective {closed_obj_id} closed" if closed_obj_id else ended_ov.until)
        notices.append({
            "at": now,
            "body": _end_notice_body(after_prefs, ended_ov, closed_obj_id),
            "config_path": cfg,
            "ended_at": ended_ov.ended_at,
            "ended_by": ended_ov.ended_by,
            "ended_source": ended_ov.ended_source,
            "ended_words": ended_ov.ended_words,
            "kind": ended_ov.kind,
            "name": ended_ov.name,
            "reason": reason,
            "request": _notice_request_id(),
            "scope": ended_ov.scope,
            "set_at": ended_ov.set_at,
            "set_handle": ended_ov.set_handle,
            "set_run": ended_ov.set_run,
            "subject": f"Overlay {ended_ov.name} ended",
            "until": ended_ov.until,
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
    for opt_key in ("reason", "config_path", "set_at", "until", "scope", "kind",
                    "ended_at", "ended_by", "ended_words", "ended_source"):
        val = row.get(opt_key)
        if val is not None and not isinstance(val, str):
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
        mode="w", encoding="utf-8", dir=path.parent, prefix=".overlay-end-notices-", delete=False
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
    """Record new pending notices under `overlay-end-notices.lock`. Returns newly added request ids."""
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


def _remove_pending_notices(requests: set[str]) -> None:
    """Best-effort rollback of newly added pending notices if replacing `config.yaml` fails."""
    if not requests:
        return
    path = notice_file()
    try:
        with log.locked(path.with_suffix(".lock")):
            now = time.time()
            pending, _ = _read_notices(path, now)
            kept = [row for row in pending if row["request"] not in requests]
            if kept != pending:
                _save_notices(path, kept)
    except OSError:
        pass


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


def _overlay_ended_in_prefs(entry: dict, prefs: routefile.Preferences) -> bool:
    """True when `prefs` shows the notice's overlay generation ended (in `ended_overlays` or no longer active)."""
    name = entry["name"]
    for ev in prefs.ended_overlays:
        if ev.name != name:
            continue
        if "set_at" in entry and ev.set_at != entry["set_at"]:
            continue
        if "until" in entry and ev.until != entry["until"]:
            continue
        if "scope" in entry and ev.scope != entry["scope"]:
            continue
        if "kind" in entry and ev.kind != entry["kind"]:
            continue
        if "ended_at" in entry and ev.ended_at != entry["ended_at"]:
            continue
        if "ended_by" in entry and ev.ended_by != entry["ended_by"]:
            continue
        if "ended_words" in entry and ev.ended_words != entry["ended_words"]:
            continue
        if "ended_source" in entry and ev.ended_source != entry["ended_source"]:
            continue
        if "ended_at" in entry and "reason" in entry and ev.ended_reason != entry["reason"]:
            continue
        return True
    for ov in prefs.overlays:
        if not ov.active or ov.name != name:
            continue
        if "set_at" in entry and ov.set_at != entry["set_at"]:
            continue
        if "until" in entry and ov.until != entry["until"]:
            continue
        if "scope" in entry and ov.scope != entry["scope"]:
            continue
        if "kind" in entry and ov.kind != entry["kind"]:
            continue
        return False
    return True


def _notice_commit_state(entry: dict, default_config_path: Path | None) -> str:
    """Verify whether a pending notice's end committed on disk: `'committed'`, `'pending'` or `'drop'`."""
    raw_cfg = entry.get("config_path")
    try:
        cfg_path = Path(raw_cfg) if raw_cfg else (default_config_path or paths.route_file())
    except PodError:
        return "pending"
    prefs = routefile.load_raw(cfg_path)
    if prefs.status == "absent":
        return "committed"
    if prefs.status != "ok":
        return "pending"
    if _overlay_ended_in_prefs(entry, prefs):
        return "committed"
    # Still active on disk: non-blocking check on `.config.lock` distinguishes an in-flight writer from a failed commit.
    lock_path = cfg_path.parent / ".config.lock"
    try:
        with open(lock_path, "a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return "pending"
            rechecked = routefile.load_raw(cfg_path)
            if rechecked.status == "absent":
                return "committed"
            if rechecked.status != "ok":
                return "pending"
            if _overlay_ended_in_prefs(entry, rechecked):
                return "committed"
            return "drop"
    except OSError:
        return "pending"


def _flush_pending_notices(*, config_path: Path | None = None) -> None:
    """Retry committed pending end notices with `recover=True`; make no Orca call when nothing is pending."""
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
                commit_state = _notice_commit_state(entry, config_path)
                if commit_state == "drop":
                    _save_notices(path, remaining + pending[idx + 1:])
                    continue
                if commit_state == "pending":
                    remaining.append(entry)
                    continue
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
    _flush_pending_notices(config_path=target)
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
    except (OSError, PodError):
        if notes is not None:
            names = ", ".join(item.overlay.name for item in due)
            noun = "Overlay" if len(due) == 1 else "Overlays"
            notes.append(f"{noun} {names} treated as ended in memory (preference file not writable).")
        return _derive_ended(loaded, due, ended_at=format_utc(current_now))
    if ended:
        _flush_pending_notices(config_path=target)
    return result
