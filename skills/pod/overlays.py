"""Temporary overlay lifecycle: objective lookup, race-safe `closed:` auto-ending, and Orca notices.

Coordination and `pod models` both use this module. It never imports `pod.models`, so coordination
stays free of model-catalog, terminal and network code.
"""

from contextlib import contextmanager
from dataclasses import replace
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
MAX_PENDING_NOTICES = 100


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
    blocks = yamlsubset.parse("\n".join(lines))
    block = blocks.get(key)
    if block is None:
        if not append_records:
            return lines
        formatted = [line for ov in append_records for line in routefile.format_overlay_lines(ov, ending)]
        if lines and lines[-1] == "":
            lines.pop()
        return lines + [f"{key}:{ending}", *formatted, ""]
    if block.value is not None:
        if not append_records:
            return lines
        formatted = [line for ov in append_records for line in routefile.format_overlay_lines(ov, ending)]
        lines[block.start] = set_line(lines[block.start], None)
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
        lines[block.end:block.end] = formatted
    if drop_lines:
        lines = [line for idx, line in enumerate(lines) if idx not in drop_lines]
    if drop_lines and not formatted and len(remove_indices & set(range(len(spans)))) == len(spans):
        re_blocks = yamlsubset.parse("\n".join(lines))
        re_block = re_blocks.get(key)
        if re_block is not None and re_block.value is None and not re_block.lines:
            lines[re_block.start] = set_line(lines[re_block.start], "[]")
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


def _closed_candidates(preferences: routefile.Preferences) -> list[tuple[int, routefile.Overlay, str]]:
    found: list[tuple[int, routefile.Overlay, str]] = []
    cache: dict[str, bool] = {}
    for idx, ov in enumerate(preferences.overlays):
        if not ov.active:
            continue
        obj_id = routefile.overlay_until_closed_objective(ov.until)
        if obj_id is None:
            continue
        closed = cache.get(obj_id)
        if closed is None:
            closed = cache[obj_id] = is_objective_closed(obj_id)
        if closed:
            found.append((idx, ov, obj_id))
    return found


def _rewrite_ended(base_text: str, remove_indices: set[int],
                   ended_ops: tuple[set[int], list[routefile.Overlay]]) -> str:
    lines = base_text.split("\n")
    ending = "\r" if lines and lines[0].endswith("\r") else ""
    lines = rewrite_record_block(lines, "overlays", remove_indices, [], ending)
    lines = rewrite_record_block(lines, "ended_overlays", ended_ops[0], ended_ops[1], ending)
    return "\n".join(lines)


def _end_closed_locked(path: Path) -> tuple[routefile.Preferences, list[tuple[routefile.Overlay, str]]]:
    """Under `.config.lock`, remove active overlays whose `closed:objective:ID` objective has closed."""
    with config_lock(path):
        current = routefile.load(path)
        if current.status != "ok":
            return current, []
        due = _closed_candidates(current)
        if not due:
            return current, []
        remove_indices = {idx for idx, _, _ in due}
        ended_at = log.now()
        ended_with_ids: list[tuple[routefile.Overlay, str]] = []
        for _, ov, obj_id in due:
            ended = replace(
                ov,
                ended_by="pod",
                ended_at=ended_at,
                ended_words=f"auto: {ov.until}",
                ended_reason=f"objective {obj_id} closed",
                ended_source=None,
            )
            ended_with_ids.append((ended, obj_id))
        ended_records = [ov for ov, _ in ended_with_ids]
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
            result = routefile.load(Path(temporary))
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
                raise PodError("preferences_edit_unsafe", "The overlay auto-end could not be verified safely.",
                               fix="check the preference file with `pod config edit`")
            pending = _build_pending_notices(result, ended_with_ids)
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
        return result, ended_with_ids


def _remaining_clause(after_prefs: routefile.Preferences, ended_ov: routefile.Overlay, obj_id: str) -> str:
    """Describe what applies after `ended_ov` ended: `base routes apply` or the remaining overlay."""
    check_scope = "host" if ended_ov.scope == f"objective:{obj_id}" else ended_ov.scope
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


def _end_notice_body(after_prefs: routefile.Preferences, ended_ov: routefile.Overlay, obj_id: str) -> str:
    return f"overlay {ended_ov.name} ended (objective {obj_id} closed); {_remaining_clause(after_prefs, ended_ov, obj_id)}"


def notice_file() -> Path:
    """Persisted queue of pending overlay auto-end notices in Pod's state home."""
    return paths.state_home() / "overlay-end-notices.json"


def _notice_request_id(ended_ov: routefile.Overlay) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pod:overlay-end:{ended_ov.name}:{ended_ov.set_at}:{ended_ov.until}"))


def _build_pending_notices(after_prefs: routefile.Preferences,
                           ended_with_ids: list[tuple[routefile.Overlay, str]]) -> list[dict]:
    now = time.time()
    notices: list[dict] = []
    for ended_ov, obj_id in ended_with_ids:
        if not ended_ov.set_run and not ended_ov.set_handle:
            continue
        notices.append({
            "at": now,
            "body": _end_notice_body(after_prefs, ended_ov, obj_id),
            "name": ended_ov.name,
            "reason": ended_ov.ended_reason or f"objective {obj_id} closed",
            "request": _notice_request_id(ended_ov),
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
    """Read, validate, deduplicate, bound and TTL-prune pending notices. Returns `(pending, changed)`."""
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
    if len(kept) > MAX_PENDING_NOTICES:
        kept = kept[-MAX_PENDING_NOTICES:]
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
        if len(pending) > MAX_PENDING_NOTICES:
            pending = pending[-MAX_PENDING_NOTICES:]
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


def _flush_pending_notices() -> None:
    """Retry persisted end notices with `recover=True`; make no Orca call when nothing is pending."""
    path = notice_file()
    try:
        raw = path.read_bytes()
    except OSError:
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
                  due: list[tuple[int, routefile.Overlay, str]]) -> routefile.Preferences:
    """Derive due overlays as ended in memory when `config.yaml` cannot be written."""
    remove_indices = {idx for idx, _, _ in due}
    ended_at = log.now()
    ended_records = [
        replace(
            ov,
            ended_by="pod",
            ended_at=ended_at,
            ended_words=f"auto: {ov.until}",
            ended_reason=f"objective {obj_id} closed",
            ended_source=None,
        )
        for _, ov, obj_id in due
    ]
    remaining = [ov for idx, ov in enumerate(preferences.overlays) if idx not in remove_indices]
    wanted_ended = (list(preferences.ended_overlays) + ended_records)[-routefile.MAX_ENDED_OVERLAYS:]
    return replace(preferences, overlays=remaining, ended_overlays=wanted_ended)


def evaluate(preferences: routefile.Preferences | None = None, *, path: Path | None = None,
             notes: list[str] | None = None) -> routefile.Preferences:
    """Retry pending notices, then auto-end any active overlay whose `closed:objective:ID` objective is closed.

    Fast path: makes no Orca call when nothing is pending, and returns without locking or scanning logs
    when no active overlay uses `closed:`. When two commands race, only the first winner under
    `.config.lock` removes the overlay and records its pending notice. When the preference file cannot
    be written, due overlays are derived as ended in memory without writing or printing to stderr.
    """
    _flush_pending_notices()
    target = (preferences.path if preferences is not None else paths.route_file()) if path is None else path
    loaded = routefile.load(target) if preferences is None else preferences
    if loaded.status != "ok" or not loaded.overlays:
        return loaded
    if not any(ov.active and routefile.overlay_until_closed_objective(ov.until) is not None for ov in loaded.overlays):
        return loaded
    due = _closed_candidates(loaded)
    if not due:
        return loaded
    try:
        result, ended = _end_closed_locked(target)
    except (OSError, PodError):
        if notes is not None:
            names = ", ".join(ov.name for _, ov, _ in due)
            noun = "Overlay" if len(due) == 1 else "Overlays"
            notes.append(f"{noun} {names} treated as ended in memory (preference file not writable).")
        return _derive_ended(loaded, due)
    if ended:
        _flush_pending_notices()
    return result
