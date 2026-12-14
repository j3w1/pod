"""Read the personal preference file and resolve dispatches. Coordination reads this and nothing else about models.

The file is the only authority for enabled routes, Preferred, Pin, profiles, permitted review
agents, paused or soft-drained agents, owned role holds and who may authorize a merge. Nothing here
writes it.
A file that cannot be read safely yields no eligible route and says why; it is never repaired
or replaced.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import functools
import json
from pathlib import Path
import re

from . import paths, yamlsubset
from .errors import PodError
from .state import ROLES

STATES = ("enabled", "disabled")
AUTHORIZERS = ("person", "coordinator")
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
MODEL_SUFFIX_AGENTS = frozenset({"antigravity"})
REGISTRY_PATH = Path(__file__).resolve().parent / "models" / "registry.json"
_AGENT_DEFAULT_FAMILY = {"claude": "Anthropic", "codex": "OpenAI", "antigravity": "Google"}
_AGENT_DEFAULT_POOL = {"claude": "claude-max", "codex": "codex", "antigravity": "agy-gemini"}
AGENT = re.compile(r"[a-z][a-z0-9_-]*")
PROFILE = re.compile(r"[a-z][a-z0-9_-]*")
ROUTE = re.compile(rf"{AGENT.pattern}/[A-Za-z0-9][A-Za-z0-9._-]*/[a-z][a-z0-9_-]*")
AGENT_LIST = re.compile(rf"\[ *(?:{AGENT.pattern}(?: *, *{AGENT.pattern})* *)?\]", re.ASCII)
_TTL = re.compile(r"^([1-9][0-9]*)([smhd]?)$")
_TTL_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
_QUOTA_NON_QUOTA_TERMS = re.compile(
    r"\b(?:no|not|non|without|never|maintenance|migration|migrate|offline|outage|incident|broken|debug|testing|test)\b",
    re.IGNORECASE,
)
_QUOTA_POSITIVE_REASON = re.compile(
    r"^(?:"
    r"quota(?:[ _-]+(?:exhausted|out|low|empty|hit|reached|exceeded|limit|depleted|cap|capped|full|drain(?:ed)?|hold|pause(?:d)?))?"
    r"|out[ _-]+of[ _-]+quota"
    r"|rate[ _-]?limit(?:ed|s)?"
    r"|429(?:[ _-]+(?:too[ _-]+many[ _-]+requests|rate[ _-]?limit(?:ed)?))?"
    r"|(?:weekly|daily|monthly|hourly|manual)[ _-]+(?:\d+(?:\.\d+)?(?:pct|%)|limit(?:ed)?|cap(?:ped)?|quota)"
    r"|keep[ _-]+bonus[ _-]+pool"
    r"|exhausted"
    r")$",
    re.IGNORECASE,
)
MAX_BYTES = 256 * 1024
EDIT = "run `pod models` to choose routes, or `pod config edit` to correct the file"


BROWSER_SCOPES = ("none", "readonly", "full")      # what a worker's browser MCP may do; CE_BROWSER_SCOPE takes the same
REFUSAL_MARKER = "on-refusal"


def browser_scope(profile: "Profile | None") -> str:
    """The scope a worker started from this profile is given: only what the profile declares, else none."""
    return profile.browser_scope if profile and profile.mcp and profile.browser_scope in BROWSER_SCOPES else "none"


@dataclass(frozen=True)
class Profile:
    name: str
    role: str
    mcp: bool
    routes: tuple[str, ...]
    browser_scope: str | None = None    # declared with `+mcp:<scope>`; bare `+mcp` declares none
    refusal_routes: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentHold:
    agent: str
    reason: str | None = None
    until: str | None = None      # ISO-8601 UTC timestamp e.g. 2026-11-26T04:00:00Z
    ttl: int | None = None        # positive integer seconds
    owner: str | None = None

    @property
    def has_metadata(self) -> bool:
        return bool(self.reason or self.until or self.ttl is not None or self.owner is not None)


@dataclass(frozen=True)
class RoleHold:
    """An owned hold on admitting one role's new dispatches. It lasts until the owner that set it releases it."""
    role: str
    owner: str
    reason: str | None = None


OVERLAY_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
OBJECTIVE_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}")
OVERLAY_KINDS = ("profile", "review-family")
SUPPORTED_OVERLAY_KINDS = ("profile", "review-family")
MAX_OVERLAY_TEXT = 2000
MAX_OVERLAY_ACTOR = 128
MAX_ENDED_OVERLAYS = 20
_ACTIVE_OVERLAY_FIELDS = frozenset({
    "name", "kind", "change", "scope", "until", "reason", "words", "source",
    "set_by", "set_at", "set_run", "set_handle",
})
_ENDED_ONLY_FIELDS = frozenset({
    "ended_by", "ended_at", "ended_words", "ended_reason", "ended_source",
})
_ENDED_OVERLAY_FIELDS = _ACTIVE_OVERLAY_FIELDS | _ENDED_ONLY_FIELDS


@dataclass(frozen=True)
class Overlay:
    """One named temporary routing overlay in `config.yaml` (active in `overlays`, ended in `ended_overlays`)."""
    name: str
    kind: str                                          # "profile" or "review-family"
    change: dict[str, tuple[str, ...]] | tuple[str, ...]  # profile: {name: (route, ...)}; review-family: (agent, ...)
    scope: str = "host"                                # "host" or "objective:ID"
    until: str = "manual"                              # "manual", "closed:objective:ID", "time:ISO" (UTC), or "reset:POOL"
    words: str = ""
    reason: str | None = None
    source: str | None = None
    set_by: str = ""
    set_at: str = ""
    set_run: str | None = None
    set_handle: str | None = None
    ended_by: str | None = None
    ended_at: str | None = None
    ended_words: str | None = None
    ended_reason: str | None = None
    ended_source: str | None = None

    @property
    def active(self) -> bool:
        return self.ended_at is None


@dataclass(frozen=True)
class TraceStep:
    route: str
    status: str        # selected, skipped or blocked
    code: str
    reason: str


@dataclass(frozen=True)
class Resolution:
    ok: bool
    role: str | None
    route: str | None
    wire: tuple[str, str, str | None] | None
    profile: str | None
    mcp: bool
    review_independence: str | None
    trace: list[TraceStep]
    error_code: str | None = None
    error_message: str | None = None
    error_fix: str | None = None
    author_families: tuple[str, ...] = ()
    reviewer_notes: tuple[str, ...] = ()
    reason: str | None = None
    review_fallback_reason: str | None = None
    same_family_fallback: dict | None = None
    claude_last_fallback: dict | None = None
    review_family_overlay: str | None = None
    review_family_overlay_words: str | None = None
    pinned: str | None = None
    profile_routes: tuple[str, ...] = ()


@dataclass
class Preferences:
    path: Path
    status: str = "absent"                 # ok, absent or invalid
    problem: str | None = None
    routes: dict = field(default_factory=dict)   # "agent/model/effort" -> "enabled" | "disabled"
    preferred: str | None = None
    pinned: str | None = None
    merge_authorization: str = "person"
    review_cap: int = 2                    # failed review rounds before a re-scope or the person's decision
    review_auto_round: bool = False        # one automatic extra review round on the first person-decides cap hit
    max_active_workers: int | None = None
    max_active_workers_by_role: dict[str, int] = field(default_factory=dict)
    authorization_verifier: list | None = None
    review_agents: list[str] = field(default_factory=list)
    paused_agents: list[str] = field(default_factory=list)
    paused_meta: dict[str, AgentHold] = field(default_factory=dict)
    soft_drained_agents: list[str] = field(default_factory=list)
    soft_drained_meta: dict[str, AgentHold] = field(default_factory=dict)
    role_holds: dict[str, RoleHold] = field(default_factory=dict)
    profiles: dict[str, Profile] = field(default_factory=dict)
    default_profiles: dict[str, str] = field(default_factory=dict)
    overlays: list[Overlay] = field(default_factory=list)
    ended_overlays: list[Overlay] = field(default_factory=list)

    def enabled(self) -> list[str]:
        return [key for key, state in self.routes.items() if state == "enabled"]

    def unavailable(self) -> PodError | None:
        if self.status != "ok":
            return PodError("routes_unavailable", f"No route is eligible: {self.problem or 'no preference file'}.",
                            fix=EDIT)
        return None

    def check(self, route: str) -> None:
        """Refuse a route the person has not enabled, or any route but the Pin while one is set."""
        if error := self.unavailable():
            raise error
        if not ROUTE.fullmatch(route or ""):
            raise PodError("route_invalid", f"{route!r} is not an agent/model/effort route.",
                           fix="name one enabled route, for example " + (self.enabled() or ["agent/model/effort"])[0])
        if self.pinned and route != self.pinned:
            raise PodError("route_not_pinned", f"The Pin is {self.pinned}; {route} cannot be used while it is set.",
                           fix=f"use --route {self.pinned}, or clear the Pin in `pod models`")
        if self.routes.get(route) != "enabled":
            raise PodError("route_not_enabled", f"{route} is not enabled.",
                           fix="use one of: " + (", ".join(self.enabled()) or "none enabled; " + EDIT))


@dataclass(frozen=True)
class _ModelInfo:
    agent: str
    id: str
    provider: str
    pool: str
    efforts: tuple[str, ...]
    wire: str


@functools.lru_cache(maxsize=1)
def _registry_index() -> dict[tuple[str, str], _ModelInfo]:
    """Read model metadata from shipped registry.json directly without importing pod.models."""
    try:
        document = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(document, dict):
        return {}
    index: dict[tuple[str, str], _ModelInfo] = {}
    for entry in document.get("models") or ():
        if not isinstance(entry, dict):
            continue
        agent, model_id = entry.get("agent"), entry.get("id")
        provider, pool = entry.get("provider"), entry.get("pool")
        efforts = entry.get("efforts") or ()
        wire = entry.get("wire", "effort-flag")
        if isinstance(agent, str) and isinstance(model_id, str) and isinstance(provider, str):
            index[(agent, model_id)] = _ModelInfo(
                agent=agent,
                id=model_id,
                provider=provider,
                pool=pool if isinstance(pool, str) else _AGENT_DEFAULT_POOL.get(agent, agent),
                efforts=tuple(item for item in efforts if isinstance(item, str)),
                wire=wire if isinstance(wire, str) else "effort-flag",
            )
    return index


def split(route: str) -> tuple[str, str, str]:
    agent, model, effort = route.split("/")
    return agent, model, effort


def _route_parts(route: str) -> tuple[str, str | None]:
    """Extract (agent, model | None) from a 1-, 2-, or 3-part route without raising ValueError."""
    parts = (route or "").split("/")
    agent = parts[0]
    model = parts[1] if len(parts) >= 2 and parts[1] else None
    return agent, model


def route_family(route: str) -> str:
    """Model family (provider: Anthropic, OpenAI, Google) for a route (2- or 3-part) or agent name."""
    agent, model = _route_parts(route)
    if model is None:
        return _AGENT_DEFAULT_FAMILY.get(agent, agent)
    info = _registry_index().get((agent, model))
    if info is not None:
        return info.provider
    if agent == "antigravity":
        if model.startswith("gemini-"):
            return "Google"
        if model.startswith("claude-"):
            return "Anthropic"
        return f"{agent}/{model}"
    return _AGENT_DEFAULT_FAMILY.get(agent, agent)


def route_pool(route: str) -> str:
    """Quota pool id (claude-max, codex, agy-gemini, agy-claude) for a route (2- or 3-part) or agent name."""
    agent, model = _route_parts(route)
    if model is None:
        return _AGENT_DEFAULT_POOL.get(agent, agent)
    info = _registry_index().get((agent, model))
    if info is not None:
        return info.pool
    if agent == "antigravity":
        if model.startswith("gemini-"):
            return "agy-gemini"
        if model.startswith("claude-"):
            return "agy-claude"
        return agent
    return _AGENT_DEFAULT_POOL.get(agent, agent)


def wire_route(route: str) -> tuple[str, str, str | None]:
    """Translate a canonical agent/model/effort route to Orca CLI (agent, model, effort | None).

    Refuses efforts not listed by the shipped registry for a known `(agent, model)`.
    Model-suffix routes (such as Antigravity) embed effort in the model id and omit `--effort`.
    """
    agent, model, effort = split(route)
    info = _registry_index().get((agent, model))
    if info is not None:
        if effort not in info.efforts:
            supported = ", ".join(info.efforts)
            raise PodError(
                "effort_not_supported",
                f"{route} uses effort {effort!r}, which {agent}/{model} does not support (supported: {supported}).",
                fix=f"use one of the supported efforts for {agent}/{model}: {supported}",
            )
        use_suffix = info.wire == "model-suffix"
    else:
        if effort not in EFFORTS:
            raise PodError(
                "effort_not_supported",
                f"{route} uses unsupported effort {effort!r}.",
                fix=f"use one of: {', '.join(EFFORTS)}",
            )
        use_suffix = agent in MODEL_SUFFIX_AGENTS
    if use_suffix:
        if model.endswith(f"-{effort}"):
            return agent, model, None
        return agent, f"{model}-{effort}", None
    return agent, model, effort


def _launch_identity(route: str) -> tuple[str, str, str | None] | None:
    """Resolved Orca launch identity `(agent, model, effort | None)` for a route string."""
    if ROUTE.fullmatch(route):
        try:
            return wire_route(route)
        except PodError:
            agent, model, effort = split(route)
            info = _registry_index().get((agent, model))
            use_suffix = (info.wire == "model-suffix") if info is not None else (agent in MODEL_SUFFIX_AGENTS)
            if use_suffix:
                return (agent, model if model.endswith(f"-{effort}") else f"{model}-{effort}", None)
            return (agent, model, effort)
    parts = route.split("/")
    if len(parts) == 2 and parts[0] and parts[1]:
        return (parts[0], parts[1], None)
    return None


def canonical_effective(effective: dict | str | None) -> str | None:
    """Normalize Orca's launch.effective back to canonical 3-part agent/model/effort."""
    if not effective:
        return None
    if isinstance(effective, str):
        if ROUTE.fullmatch(effective):
            agent, model, effort = split(effective)
            if agent in MODEL_SUFFIX_AGENTS and model.endswith(f"-{effort}"):
                return f"{agent}/{model[:-len(effort) - 1]}/{effort}"
        return effective
    if not isinstance(effective, dict):
        return None
    agent = effective.get("agent")
    model = effective.get("model")
    effort = effective.get("effort")
    if not agent or not model:
        return None
    agent_s, model_s = str(agent), str(model)
    effort_s = str(effort) if effort not in (None, "") else None
    if agent_s in MODEL_SUFFIX_AGENTS:
        if effort_s:
            if model_s.endswith(f"-{effort_s}"):
                model_s = model_s[:-len(effort_s) - 1]
            return f"{agent_s}/{model_s}/{effort_s}"
        base, sep, suffix = model_s.rpartition("-")
        if sep and base and suffix in EFFORTS:
            return f"{agent_s}/{base}/{suffix}"
        return f"{agent_s}/{model_s}"
    return f"{agent_s}/{model_s}/{effort_s}"


def parse_ttl(raw: str | int) -> int:
    """Parse a positive TTL in seconds, or with suffix s/m/h/d (for example 1800, 30m, 2h)."""
    if type(raw) is int:
        if raw <= 0:
            raise ValueError("ttl must be a positive duration")
        return raw
    if not isinstance(raw, str):
        raise ValueError(f"invalid ttl {raw!r}")
    match = _TTL.fullmatch(raw.strip().lower())
    if not match:
        raise ValueError(f"invalid ttl {raw!r}; use seconds or s/m/h/d such as 30m or 1800")
    return int(match.group(1)) * _TTL_UNITS[match.group(2)]


_STRICT_ISO_UTC = re.compile(
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"T(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?P<tz>Z|(?P<sign>[+-])(?P<tz_hour>\d{2}):(?P<tz_minute>\d{2}))",
    re.ASCII,
)


def parse_iso_utc(stamp: object) -> datetime:
    """Parse strict `YYYY-MM-DDTHH:MM:SS` followed by `Z` or `+HH:MM`/`-HH:MM` (no fractional seconds)."""
    if not isinstance(stamp, str) or not stamp:
        raise ValueError("timestamp must be YYYY-MM-DDTHH:MM:SS followed by Z or +HH:MM/-HH:MM")
    match = _STRICT_ISO_UTC.fullmatch(stamp)
    if not match:
        raise ValueError(
            f"timestamp {stamp!r} must use YYYY-MM-DDTHH:MM:SS followed by Z or +HH:MM/-HH:MM "
            "(fractional seconds and other separators are not allowed)"
        )
    if match.group("tz") == "Z":
        tz = timezone.utc
    else:
        tz_hour = int(match.group("tz_hour"))
        tz_minute = int(match.group("tz_minute"))
        if tz_hour > 23 or tz_minute > 59:
            raise ValueError(
                f"timestamp {stamp!r} has an invalid timezone offset (hours must be 00-23, minutes 00-59)"
            )
        delta = timedelta(hours=tz_hour, minutes=tz_minute)
        tz = timezone(-delta if match.group("sign") == "-" else delta)
    try:
        parsed = datetime(
            int(match.group("year")),
            int(match.group("month")),
            int(match.group("day")),
            int(match.group("hour")),
            int(match.group("minute")),
            int(match.group("second")),
            tzinfo=tz,
        )
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"timestamp {stamp!r} is not a valid calendar date/time or is out of range") from exc


def _parse_iso_utc(stamp: str) -> datetime:
    if not isinstance(stamp, str) or not stamp.strip():
        raise ValueError("until must be an ISO-8601 UTC timestamp")
    parsed = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"until timestamp {stamp!r} must include a timezone or Z")
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError(f"until timestamp {stamp!r} is out of range") from exc


def parse_agent_hold(agent: str, spec: object) -> AgentHold:
    """Parse one `agent: [owner=NAME] [reason] [ttl=SECONDS] [until=ISO]` mapping entry."""
    if not AGENT.fullmatch(agent or ""):
        raise ValueError(f"{agent!r} is not a valid agent name")
    if spec is None or spec is True:
        return AgentHold(agent=agent)
    if not isinstance(spec, str):
        raise ValueError(f"hold metadata for {agent} must be text or null")
    owner: str | None = None
    words = spec.split()
    first = words[0] if words else ""
    if first.startswith("owner="):
        owner = first.removeprefix("owner=")
        if not OWNER.fullmatch(owner):
            raise ValueError(f"the hold for {agent} has an invalid owner name {owner!r}")
        words = words[1:]
    reason_parts: list[str] = []
    until: str | None = None
    ttl: int | None = None
    for token in words:
        if token.startswith("until="):
            raw_until = token[len("until="):]
            parsed = _parse_iso_utc(raw_until)
            until = parsed.isoformat(timespec="seconds").replace("+00:00", "Z")
        elif token.startswith("ttl="):
            ttl = parse_ttl(token[len("ttl="):])
        else:
            reason_parts.append(token)
    reason = " ".join(reason_parts).strip() or None
    return AgentHold(agent=agent, reason=reason, until=until, ttl=ttl, owner=owner)


HOLDABLE_ROLES = ("implement", "review")
OWNER = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
HOLD_REASON = re.compile(r"[A-Za-z0-9 .,:;_/%()-]*", re.ASCII)
HOLD_REASON_ALLOWED = "ASCII letters, digits, spaces, and . , : ; - _ / % ( )"
HOLD_REASON_FIX = f"use only {HOLD_REASON_ALLOWED}"


def hold_reason(text: str | None) -> str | None:
    """Validate and normalize a hold reason shared by role holds and pool holds."""
    if text is None:
        return None
    if not isinstance(text, str):
        raise ValueError("a hold reason must be text")
    if not HOLD_REASON.fullmatch(text):
        raise ValueError(f"a hold reason may use only {HOLD_REASON_ALLOWED}")
    cleaned = " ".join(text.split())
    return cleaned or None


def role_hold_reason(text: str | None) -> str | None:
    """Validate and normalize a role hold's reason using the shared hold-reason rule."""
    return hold_reason(text)


def _read_role_hold_reason(text: str | None) -> str | None:
    """Read an existing on-disk role hold's reason without rejecting already-saved characters."""
    if text is None or not text.strip():
        return None
    cleaned = " ".join(text.split())
    if not cleaned.isprintable():
        raise ValueError("a role hold's reason must be printable text")
    if any(token.lstrip("'\"([{<").startswith(("owner=", "until=", "ttl=")) for token in cleaned.split()):
        raise ValueError("a role hold's reason cannot contain owner=, until= or ttl= words; a role hold has no expiry")
    if "'" in cleaned and '"' in cleaned:
        raise ValueError("a role hold's reason cannot contain both kinds of quote")
    return cleaned


def parse_role_hold(role: str, spec: object) -> RoleHold:
    """Parse one `role: owner=NAME [reason]` entry of `role_holds`."""
    if role not in HOLDABLE_ROLES:
        raise ValueError(f"role_holds.{role} must be one of {', '.join(HOLDABLE_ROLES)}")
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError(f"role_holds.{role} must name its owner as owner=NAME")
    first, _, rest = spec.strip().partition(" ")
    owner = first[len("owner="):] if first.startswith("owner=") else None
    if owner is None or not OWNER.fullmatch(owner):
        raise ValueError(f"role_holds.{role} must start with its owner as owner=NAME (lowercase letters, digits, . _ -)")
    return RoleHold(role=role, owner=owner, reason=_read_role_hold_reason(rest))


def load_role_holds(block: yamlsubset.Block) -> dict[str, RoleHold]:
    if block.value is not None and not block.lines:
        if block.value.strip() not in ("{}", "null", "~"):
            raise ValueError("role_holds must be an indented map of role: owner=NAME [reason]")
        return {}
    return {role: parse_role_hold(role, spec) for role, spec in yamlsubset.mapping(block).items()}


def _format_hold_value(parts: list[str], *, label: str = "hold") -> str:
    """Serialize role or pool hold parts as one YAML scalar, or null when empty."""
    if not parts:
        return "null"
    try:
        return yamlsubset.format_scalar(" ".join(parts))
    except ValueError as exc:
        raise ValueError(f"cannot serialize {label}'s reason: {exc}") from exc


def format_role_hold(hold: RoleHold) -> str:
    parts = [f"owner={hold.owner}"]
    if hold.reason:
        cleaned = " ".join(hold.reason.split())
        if cleaned:
            parts.append(cleaned)
    return _format_hold_value(parts, label="role hold")


def role_holds_view(preferences: "Preferences") -> list[dict]:
    return [{"role": hold.role, "owner": hold.owner, "reason": hold.reason}
            for hold in preferences.role_holds.values()]


def worker_cap_value(value: object, role: str | None = None) -> int:
    key = "max_active_workers" if role is None else f"max_active_workers_by_role.{role}"
    if role is not None and role not in ROLES:
        raise ValueError(f"{key} must name one of {', '.join(ROLES)}")
    if type(value) is not int or value < 1:
        raise ValueError(f"{key} must be a positive integer")
    return value


def worker_caps_view(preferences: Preferences) -> dict:
    return {"max_active_workers": preferences.max_active_workers,
            "max_active_workers_by_role": dict(preferences.max_active_workers_by_role)}


def role_hold_summary(hold: RoleHold) -> str:
    details = [f"owner {hold.owner}"] + ([hold.reason] if hold.reason else [])
    return f"{hold.role} ({', '.join(details)})"


def format_agent_hold(hold: AgentHold) -> str:
    """Serialize an AgentHold's metadata value for a 1-level YAML mapping."""
    parts = []
    if hold.owner is not None:
        parts.append(f"owner={hold.owner}")
    if hold.reason:
        cleaned = " ".join(hold.reason.split())
        if cleaned:
            parts.append(cleaned)
    if hold.ttl is not None:
        parts.append(f"ttl={hold.ttl}")
    if hold.until:
        parts.append(f"until={hold.until}")
    return _format_hold_value(parts, label="pool hold")


def hold_summary(hold: AgentHold) -> str:
    """Compact human-readable description of an AgentHold."""
    return f"{hold.agent}{_hold_clause(hold)}"


def hold_as_dict(hold: AgentHold) -> dict:
    data = {"agent": hold.agent, "reason": hold.reason, "until": hold.until, "ttl": hold.ttl}
    if hold.owner is not None:
        data["owner"] = hold.owner
    return data


def active_holds(holds: dict[str, AgentHold], *, agents: list[str] | tuple[str, ...] = (),
                 now: datetime | None = None) -> dict[str, AgentHold]:
    """Return holds that are currently in effect (dropping any whose `until` timestamp has elapsed)."""
    current = datetime.now(timezone.utc) if now is None else (
        now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc))
    source = dict(holds)
    for agent in agents:
        source.setdefault(agent, AgentHold(agent=agent))
    result: dict[str, AgentHold] = {}
    for agent, hold in source.items():
        if hold.until:
            try:
                if current >= _parse_iso_utc(hold.until):
                    continue
            except ValueError:
                pass
        result[agent] = hold
    return result


def valid_profile_name(name: object) -> bool:
    return isinstance(name, str) and bool(PROFILE.fullmatch(name))


@functools.lru_cache(maxsize=4)
def _read_shipped_default_profiles(target: Path) -> dict[str, str]:
    """Read validated shipped role defaults from registry.json directly without importing pod.models."""
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(document, dict):
        return {}
    defaults = document.get("defaults")
    if not isinstance(defaults, dict):
        return {}
    raw_profiles = defaults.get("profiles")
    if not isinstance(raw_profiles, dict):
        return {}
    shipped_profiles: dict[str, Profile] = {}
    for name, spec in raw_profiles.items():
        try:
            shipped_profiles[name] = parse_profile(name, spec)
        except ValueError:
            continue
    raw = defaults.get("default_profiles")
    if not isinstance(raw, dict):
        return {}
    resolved: dict[str, str] = {}
    for role, pname in raw.items():
        if role not in ROLES or not valid_profile_name(pname):
            continue
        prof = shipped_profiles.get(pname)
        if prof is not None and prof.role == role:
            resolved[role] = pname
    return resolved


def _shipped_default_profiles(path: Path | None = None) -> dict[str, str]:
    return _read_shipped_default_profiles(REGISTRY_PATH if path is None else path)


def parse_profile(name: str, spec: object) -> Profile:
    """Parse one flat profile line: `<role>[+mcp[:none|readonly|full]] <route1> [<route2> ...] [on-refusal <r1> ...]`."""
    if not valid_profile_name(name):
        raise ValueError(f"profiles.{name!r} must be a lowercase profile name")
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError(f"profiles.{name} must name a role and at least one route")
    parts = spec.split()
    if len(parts) < 2:
        raise ValueError(f"profiles.{name} must name a role and at least one route")
    head = parts[0]
    role, mcp, scope = head, False, None
    if "+mcp" in head:
        role, _, rest = head.partition("+mcp")
        mcp = True
        if rest:
            scope = rest[1:] if rest.startswith(":") else None
            if scope not in BROWSER_SCOPES:
                raise ValueError(f"profiles.{name} role {head!r}: the browser scope after +mcp: must be one of "
                                 f"{', '.join(BROWSER_SCOPES)}")
    if role not in ROLES:
        raise ValueError(f"profiles.{name} role {head!r} must be one of {', '.join(ROLES)} "
                         f"(with optional +mcp or +mcp:{'|'.join(BROWSER_SCOPES)})")
    tail = parts[1:]
    marker_count = tail.count(REFUSAL_MARKER)
    if marker_count and role != "review":
        raise ValueError(
            f"profiles.{name} has role {role}; {REFUSAL_MARKER!r} is only allowed on review profiles"
        )
    if marker_count > 1:
        raise ValueError(f"profiles.{name} names {REFUSAL_MARKER!r} more than once")
    if marker_count == 1:
        split_at = tail.index(REFUSAL_MARKER)
        raw_routes, raw_refusal = tail[:split_at], tail[split_at + 1:]
        if not raw_routes:
            raise ValueError(f"profiles.{name} must name at least one route before {REFUSAL_MARKER!r}")
        if not raw_refusal:
            raise ValueError(f"profiles.{name} must name at least one route after {REFUSAL_MARKER!r}")
    else:
        raw_routes, raw_refusal = tail, []
    routes = tuple(raw_routes)
    if any(not ROUTE.fullmatch(item) for item in routes):
        raise ValueError(f"profiles.{name} routes must be agent/model/effort values")
    if len(set(routes)) != len(routes):
        raise ValueError(f"profiles.{name} lists the same route more than once")
    refusal_routes = tuple(raw_refusal)
    if any(not ROUTE.fullmatch(item) for item in refusal_routes):
        raise ValueError(f"profiles.{name} refusal routes must be agent/model/effort values")
    if len(set(refusal_routes)) != len(refusal_routes):
        raise ValueError(f"profiles.{name} lists the same refusal route more than once")
    return Profile(name=name, role=role, mcp=mcp, routes=routes, browser_scope=scope, refusal_routes=refusal_routes)


def format_profile(profile: Profile) -> str:
    head = (f"{profile.role}+mcp" + (f":{profile.browser_scope}" if profile.browser_scope else "")) if profile.mcp else profile.role
    parts = [head, *profile.routes]
    if profile.refusal_routes:
        parts.extend((REFUSAL_MARKER, *profile.refusal_routes))
    return " ".join(parts)


def parse_overlay_routes(name: str, spec: object) -> tuple[str, ...]:
    """Parse one profile overlay value: `<route1> [<route2> ...]` (routes only; base controls role, MCP and browser scope)."""
    if not valid_profile_name(name):
        raise ValueError(f"overlay profile {name!r} must be a lowercase profile name")
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError(f"overlay profile {name!r} must list at least one route")
    parts = spec.split()
    for token in parts:
        if token == REFUSAL_MARKER:
            raise ValueError(
                f"overlay profile {name!r} cannot set {REFUSAL_MARKER!r}: "
                f"{REFUSAL_MARKER} routes belong on the base profile only (review profiles only)"
            )
        head = token.split("+mcp", 1)[0]
        if ("+mcp" in token or token in ROLES or head in ROLES or token in BROWSER_SCOPES
                or token.startswith(("browser:", "browser="))):
            raise ValueError(
                f"overlay profile {name!r} takes routes only; {token!r} is not allowed because "
                "the base profile controls role, MCP and browser scope"
            )
        if not ROUTE.fullmatch(token):
            raise ValueError(f"overlay profile {name!r} routes must be agent/model/effort values (got {token!r})")
    routes = tuple(parts)
    if len(set(routes)) != len(routes):
        raise ValueError(f"overlay profile {name!r} lists the same route more than once")
    return routes


def format_overlay_routes(routes: tuple[str, ...]) -> str:
    return " ".join(routes)


def parse_overlay_agents(name: str, raw: object) -> tuple[str, ...]:
    """Parse one review-family overlay agent list: non-empty sequence of unique valid agent names."""
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError(f"overlay {name!r} must list at least one agent in change")
    agents: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not AGENT.fullmatch(item):
            raise ValueError(f"overlay {name!r} agent {item!r} must be a valid lowercase agent name")
        if item in agents:
            raise ValueError(f"overlay {name!r} lists agent {item!r} more than once")
        agents.append(item)
    return tuple(agents)


def clean_overlay_text(value: object, field_name: str, *, required: bool = False,
                       max_length: int = MAX_OVERLAY_TEXT) -> str | None:
    """Validate one verbatim single-line overlay text field that round-trips through Pod's YAML subset."""
    if value is None:
        if required:
            raise ValueError(f"overlay {field_name} is required")
        return None
    if not isinstance(value, str):
        raise ValueError(f"overlay {field_name} must be text")
    if "\n" in value or "\r" in value:
        raise ValueError(f"overlay {field_name} cannot contain line breaks; single-line text is required to round-trip")
    if not value.strip():
        if required:
            raise ValueError(f"overlay {field_name} must not be empty")
        return None
    if not value.isprintable():
        raise ValueError(f"overlay {field_name} must be printable text")
    if "'" in value and '"' in value:
        raise ValueError(f"overlay {field_name} cannot contain both single and double quotes")
    if len(value) > max_length:
        raise ValueError(f"overlay {field_name} is too long ({len(value)} characters; limit is {max_length})")
    return value


def validate_overlay_kind(kind: object) -> str:
    if kind in SUPPORTED_OVERLAY_KINDS:
        return kind
    raise ValueError(f"overlay kind {kind!r} must be one of {', '.join(OVERLAY_KINDS)}")


def overlay_scope_objective(scope: str | None) -> str | None:
    """Objective id named by an `objective:ID` scope, or None for host scope."""
    if isinstance(scope, str) and scope.startswith("objective:"):
        obj_id = scope[len("objective:"):]
        if OBJECTIVE_ID.fullmatch(obj_id):
            return obj_id
    return None


def overlay_until_closed_objective(until: str | None) -> str | None:
    """Objective id named by a `closed:objective:ID` end condition, or None."""
    if isinstance(until, str) and until.startswith("closed:objective:"):
        obj_id = until[len("closed:objective:"):]
        if OBJECTIVE_ID.fullmatch(obj_id):
            return obj_id
    return None


def overlay_until_time(until: str | None) -> datetime | None:
    """UTC expiry timestamp named by a `time:ISO` end condition, or None."""
    if not isinstance(until, str) or not until.startswith("time:"):
        return None
    try:
        return parse_iso_utc(until[len("time:"):])
    except ValueError:
        return None


def overlay_until_reset_pool(until: str | None) -> str | None:
    """Pool name named by a `reset:POOL` end condition, or None."""
    if isinstance(until, str) and until.startswith("reset:"):
        pool = until[len("reset:"):]
        if AGENT.fullmatch(pool) and len(pool) <= MAX_OVERLAY_ACTOR:
            return pool
    return None


def validate_overlay_scope(scope: object) -> str:
    if scope is None or scope == "host":
        return "host"
    if isinstance(scope, str) and scope.startswith("objective:"):
        obj_id = scope[len("objective:"):]
        if OBJECTIVE_ID.fullmatch(obj_id):
            return scope
        raise ValueError(
            f"overlay scope {scope!r} must name a valid objective id (lowercase letters, digits, . _ -)"
        )
    raise ValueError(f"overlay scope {scope!r} must be 'host' or 'objective:ID'")


def validate_overlay_until(until: object) -> str:
    if until is None or until == "manual":
        return "manual"
    if isinstance(until, str) and until.startswith("closed:"):
        if until.startswith("closed:objective:") and OBJECTIVE_ID.fullmatch(until[len("closed:objective:"):]):
            return until
        raise ValueError(f"overlay until {until!r} must name a valid objective id as 'closed:objective:ID'")
    if isinstance(until, str) and until.startswith("time:"):
        raw = until[len("time:"):]
        parsed = parse_iso_utc(raw)
        return "time:" + parsed.isoformat(timespec="seconds").replace("+00:00", "Z")
    if isinstance(until, str) and until.startswith("reset:"):
        pool = overlay_until_reset_pool(until)
        if pool is not None:
            return until
        raise ValueError(f"overlay until {until!r} must name a valid lowercase pool name as 'reset:POOL'")
    raise ValueError(f"overlay until {until!r} must be 'manual', 'time:ISO', 'closed:objective:ID' or 'reset:POOL'")


def _normalize_iso_utc(stamp: object, field_name: str) -> str:
    if not isinstance(stamp, str) or not stamp.strip():
        raise ValueError(f"overlay {field_name} must be an ISO-8601 UTC timestamp")
    return _parse_iso_utc(stamp).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_overlay(raw: object, *, profiles: dict[str, Profile] | None = None, ended: bool = False) -> Overlay:
    """Validate and construct one Overlay record from parsed YAML data."""
    if not isinstance(raw, dict):
        raise ValueError("each overlay entry must be a mapping")
    if not ended:
        ended_present = sorted(set(raw) & _ENDED_ONLY_FIELDS)
        if ended_present:
            raise ValueError(f"ended overlay fields ({', '.join(ended_present)}) belong in ended_overlays, not overlays")
    allowed = _ENDED_OVERLAY_FIELDS if ended else _ACTIVE_OVERLAY_FIELDS
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"overlay contains unknown field(s): {', '.join(unknown)}")
    name = raw.get("name")
    if not isinstance(name, str) or not OVERLAY_NAME.fullmatch(name):
        raise ValueError(f"overlay name {name!r} must start with a lowercase letter and use only lowercase letters, digits, . _ -")
    kind = validate_overlay_kind(raw.get("kind"))
    scope = validate_overlay_scope(raw.get("scope", "host"))
    until = validate_overlay_until(raw.get("until", "manual"))
    words = clean_overlay_text(raw.get("words"), "words", required=True)
    reason = clean_overlay_text(raw.get("reason"), "reason")
    source = clean_overlay_text(raw.get("source"), "source")
    set_by = clean_overlay_text(raw.get("set_by"), "set_by", required=True, max_length=MAX_OVERLAY_ACTOR)
    set_at = _normalize_iso_utc(raw.get("set_at"), "set_at")
    set_run = clean_overlay_text(raw.get("set_run"), "set_run", max_length=MAX_OVERLAY_ACTOR)
    set_handle = clean_overlay_text(raw.get("set_handle"), "set_handle", max_length=MAX_OVERLAY_ACTOR)
    if ended:
        ended_at = _normalize_iso_utc(raw.get("ended_at"), "ended_at")
        ended_by = clean_overlay_text(raw.get("ended_by"), "ended_by", required=True, max_length=MAX_OVERLAY_ACTOR)
        ended_words = clean_overlay_text(raw.get("ended_words"), "ended_words")
        ended_reason = clean_overlay_text(raw.get("ended_reason"), "ended_reason")
        ended_source = clean_overlay_text(raw.get("ended_source"), "ended_source")
    else:
        ended_at = ended_by = ended_words = ended_reason = ended_source = None
    raw_change = raw.get("change")
    parsed_change: dict[str, tuple[str, ...]] | tuple[str, ...]
    if kind == "profile":
        if not isinstance(raw_change, dict) or not raw_change:
            raise ValueError(f"overlay {name!r} must define at least one profile in change")
        parsed_change = {}
        for pname, spec in raw_change.items():
            routes = parse_overlay_routes(pname, spec)
            if not ended and profiles is not None and pname not in profiles:
                raise ValueError(f"overlay {name!r} references unknown profile {pname!r}")
            parsed_change[pname] = routes
    else:
        parsed_change = parse_overlay_agents(name, raw_change)
    return Overlay(
        name=name, kind=kind, change=parsed_change, scope=scope, until=until,
        words=words, reason=reason, source=source, set_by=set_by, set_at=set_at,
        set_run=set_run, set_handle=set_handle,
        ended_by=ended_by, ended_at=ended_at, ended_words=ended_words,
        ended_reason=ended_reason, ended_source=ended_source,
    )


def load_overlays(block: yamlsubset.Block, *, profiles: dict[str, Profile]) -> list[Overlay]:
    entries = yamlsubset.records(block)
    overlays: list[Overlay] = []
    active_names: set[str] = set()
    for entry in entries:
        overlay = parse_overlay(entry, profiles=profiles, ended=False)
        if overlay.name in active_names:
            raise ValueError(f"active overlay {overlay.name!r} appears more than once")
        active_names.add(overlay.name)
        overlays.append(overlay)
    return overlays


def load_ended_overlays(block: yamlsubset.Block) -> list[Overlay]:
    return [parse_overlay(entry, profiles=None, ended=True) for entry in yamlsubset.records(block)]


def format_overlay_lines(overlay: Overlay, ending: str = "", *, indent: int = 2) -> list[str]:
    """Serialize one Overlay entry as indented YAML lines under `overlays:` or `ended_overlays:`."""
    pad = " " * indent
    fpad = " " * (indent + 2)
    cpad = " " * (indent + 4)
    lines = [
        f"{pad}- name: {yamlsubset.format_scalar(overlay.name)}{ending}",
        f"{fpad}kind: {yamlsubset.format_scalar(overlay.kind)}{ending}",
        f"{fpad}scope: {yamlsubset.format_scalar(overlay.scope)}{ending}",
        f"{fpad}until: {yamlsubset.format_scalar(overlay.until)}{ending}",
    ]
    if overlay.reason is not None:
        lines.append(f"{fpad}reason: {yamlsubset.format_scalar(overlay.reason)}{ending}")
    lines.append(f"{fpad}words: {yamlsubset.format_scalar(overlay.words, always_quote=True)}{ending}")
    if overlay.source is not None:
        lines.append(f"{fpad}source: {yamlsubset.format_scalar(overlay.source)}{ending}")
    lines.append(f"{fpad}set_by: {yamlsubset.format_scalar(overlay.set_by)}{ending}")
    lines.append(f"{fpad}set_at: {yamlsubset.format_scalar(overlay.set_at)}{ending}")
    if overlay.set_run is not None:
        lines.append(f"{fpad}set_run: {yamlsubset.format_scalar(overlay.set_run)}{ending}")
    if overlay.set_handle is not None:
        lines.append(f"{fpad}set_handle: {yamlsubset.format_scalar(overlay.set_handle)}{ending}")
    if overlay.ended_at is not None:
        lines.append(f"{fpad}ended_by: {yamlsubset.format_scalar(overlay.ended_by or '')}{ending}")
        lines.append(f"{fpad}ended_at: {yamlsubset.format_scalar(overlay.ended_at)}{ending}")
        if overlay.ended_words is not None:
            lines.append(f"{fpad}ended_words: {yamlsubset.format_scalar(overlay.ended_words, always_quote=True)}{ending}")
        if overlay.ended_reason is not None:
            lines.append(f"{fpad}ended_reason: {yamlsubset.format_scalar(overlay.ended_reason)}{ending}")
        if overlay.ended_source is not None:
            lines.append(f"{fpad}ended_source: {yamlsubset.format_scalar(overlay.ended_source)}{ending}")
    lines.append(f"{fpad}change:{ending}")
    if overlay.kind == "profile" and isinstance(overlay.change, dict):
        for pname, routes in overlay.change.items():
            lines.append(f"{cpad}{pname}: {format_overlay_routes(routes)}{ending}")
    else:
        for item in overlay.change:
            lines.append(f"{cpad}- {yamlsubset.format_scalar(str(item))}{ending}")
    return lines


def _overlay_scope(*, scope: str | None = None, objective: str | None = None) -> str:
    if scope is not None:
        return scope
    if objective:
        return objective if objective.startswith("objective:") else f"objective:{objective}"
    return "host"


def all_active_overlays(preferences: Preferences) -> list[Overlay]:
    """Every active overlay across all scopes (host and objective), in set order."""
    return [ov for ov in preferences.overlays if ov.active]


def active_overlays(preferences: Preferences, *, scope: str | None = None,
                    objective: str | None = None) -> list[Overlay]:
    """Active overlays applicable to `scope`/`objective`: host scope first in set order, then matching objective scope."""
    host = [ov for ov in preferences.overlays if ov.active and ov.scope == "host"]
    target = _overlay_scope(scope=scope, objective=objective)
    if target != "host":
        scoped = [ov for ov in preferences.overlays if ov.active and ov.scope == target]
        return host + scoped
    return host


def effective_profiles(preferences: Preferences, *, scope: str | None = None,
                       objective: str | None = None) -> dict[str, Profile]:
    """Base profiles with active profile-overlay route substitutions applied (objective beats host; last set wins per scope)."""
    resolved = dict(preferences.profiles)
    for ov in active_overlays(preferences, scope=scope, objective=objective):
        if ov.kind != "profile" or not isinstance(ov.change, dict):
            continue
        for pname, routes in ov.change.items():
            base = resolved.get(pname)
            if base is not None:
                resolved[pname] = replace(base, routes=routes)
    return resolved


def covering_overlays(preferences: Preferences, profile_name: str, *, scope: str | None = None,
                      objective: str | None = None, all_scopes: bool = False) -> list[Overlay]:
    """Active profile overlays that currently cover `profile_name`, in application order."""
    source = all_active_overlays(preferences) if all_scopes else active_overlays(preferences, scope=scope, objective=objective)
    return [
        ov for ov in source
        if ov.kind == "profile" and isinstance(ov.change, dict) and profile_name in ov.change
    ]


def review_family_overlays(preferences: Preferences, *, scope: str | None = None,
                           objective: str | None = None) -> dict[str, Overlay]:
    """Active review-family overlays indexed by allowed agent name (objective beats host; last set wins per scope)."""
    allowed: dict[str, Overlay] = {}
    for ov in active_overlays(preferences, scope=scope, objective=objective):
        if ov.kind != "review-family" or not isinstance(ov.change, tuple):
            continue
        for agent in ov.change:
            allowed[agent] = ov
    return allowed


def overlay_as_dict(overlay: Overlay, *, include_ended: bool = False) -> dict:
    change = (
        {pname: format_overlay_routes(routes) for pname, routes in overlay.change.items()}
        if overlay.kind == "profile" and isinstance(overlay.change, dict)
        else list(overlay.change)
    )
    data: dict = {
        "name": overlay.name,
        "kind": overlay.kind,
        "change": change,
        "scope": overlay.scope,
        "until": overlay.until,
        "reason": overlay.reason,
        "words": overlay.words,
        "source": overlay.source,
        "set_by": overlay.set_by,
        "set_at": overlay.set_at,
        "set_run": overlay.set_run,
        "set_handle": overlay.set_handle,
    }
    if include_ended or not overlay.active:
        data.update({
            "ended_by": overlay.ended_by,
            "ended_at": overlay.ended_at,
            "ended_words": overlay.ended_words,
            "ended_reason": overlay.ended_reason,
            "ended_source": overlay.ended_source,
        })
    return data


def _hold_since(hold: AgentHold) -> str | None:
    """Derive a hold's start timestamp from `until - ttl` when both are present."""
    if hold.until and hold.ttl is not None:
        try:
            started = _parse_iso_utc(hold.until) - timedelta(seconds=hold.ttl)
            return started.isoformat(timespec="seconds").replace("+00:00", "Z")
        except (ValueError, OverflowError):
            return None
    return None


def temporary_view(preferences: Preferences, *, now: datetime | None = None) -> list[dict]:
    """Unified list of every active temporary setting Pod owns: overlays, pauses, drains, role holds and worker caps."""
    items: list[dict] = []
    for ov in all_active_overlays(preferences):
        if ov.kind == "profile" and isinstance(ov.change, dict):
            summary = "; ".join(f"{pname}={format_overlay_routes(routes)}" for pname, routes in ov.change.items())
            what = f"overlay {ov.name}: {summary}"
        else:
            summary = ", ".join(str(item) for item in ov.change)
            what = f"overlay {ov.name} (review-family): allow same-family {summary}"
        why = f"{ov.reason} ({ov.words})" if ov.reason else ov.words
        items.append({
            "kind": "overlay",
            "name": ov.name,
            "what": what,
            "scope": ov.scope,
            "why": why,
            "who": ov.set_by,
            "since": ov.set_at,
            "until": ov.until,
        })
    active_paused = active_holds(preferences.paused_meta, agents=preferences.paused_agents, now=now)
    for agent, hold in active_paused.items():
        items.append({
            "kind": "pause",
            "what": f"pause {agent}",
            "scope": "host",
            "why": hold.reason,
            "who": hold.owner,
            "since": _hold_since(hold),
            "until": hold.until or "manual",
            "ttl": hold.ttl,
        })
    active_drained = active_holds(preferences.soft_drained_meta, agents=preferences.soft_drained_agents, now=now)
    for agent, hold in active_drained.items():
        items.append({
            "kind": "drain",
            "what": f"drain {agent}",
            "scope": "host",
            "why": hold.reason,
            "who": hold.owner,
            "since": _hold_since(hold),
            "until": hold.until or "manual",
            "ttl": hold.ttl,
        })
    for role, hold in preferences.role_holds.items():
        items.append({
            "kind": "role_hold",
            "what": f"role hold {role}",
            "scope": f"role:{role}",
            "why": hold.reason,
            "who": hold.owner,
            "since": None,
            "until": "manual",
        })
    if preferences.max_active_workers is not None:
        items.append({
            "kind": "worker_cap",
            "what": f"worker cap {preferences.max_active_workers}",
            "scope": "host",
            "why": None,
            "who": None,
            "since": None,
            "until": "manual",
        })
    for role, cap in sorted(preferences.max_active_workers_by_role.items()):
        items.append({
            "kind": "worker_cap",
            "what": f"worker cap {role}={cap}",
            "scope": f"role:{role}",
            "why": None,
            "who": None,
            "since": None,
            "until": "manual",
        })
    return items


def review_tag(
    reviewer: str,
    author_families: set[str] | frozenset[str],
    primary_agent: str | None,
    *,
    fallback: bool = False,
    same_family_fallback: bool = False,
    claude_last_fallback: bool = False,
) -> str:
    """Compute an honest factual proof tag for a review by comparing model families (providers)."""
    if claude_last_fallback:
        return "claude_last_fallback"
    reviewer_agent = _route_parts(reviewer)[0]
    reviewer_family = route_family(reviewer)
    normalized_authors = {route_family(item) for item in author_families if item}
    on_primary = not fallback and (primary_agent is None or reviewer_agent == primary_agent)
    if not normalized_authors:
        return "unknown_author" if on_primary else "fallback_unknown_author"
    if reviewer_family not in normalized_authors:
        return "cross_provider" if on_primary else "cross_provider_fallback"
    if same_family_fallback:
        return "same_family_fallback"
    return "same_provider" if on_primary else "same_provider_fallback"


def _agent_list(block: yamlsubset.Block, raw_line: str, key: str) -> list[str]:
    # The YAML reader trims whitespace. Check the original syntax before accepting its value.
    syntax = raw_line.partition("#")[0].removesuffix("\r")
    value = block.value
    if value and not block.lines and syntax.isascii() and syntax.isprintable() and AGENT_LIST.fullmatch(value):
        agents = AGENT.findall(value)
        if all(isinstance(yamlsubset.scalar(agent), str) for agent in agents):
            return agents
    raise ValueError(f"{key} must be an inline list of agent names such as [codex]")


def _agent_holds(block: yamlsubset.Block, raw_line: str, key: str) -> tuple[list[str], dict[str, AgentHold]]:
    """Read `paused_agents` or `soft_drained_agents` as either an inline list or a 1-level metadata map."""
    if block.value is not None and not block.lines:
        stripped = block.value.strip()
        if stripped in ("{}", "null", "~"):
            return [], {}
        if stripped.startswith("["):
            agents = _agent_list(block, raw_line, key)
            deduped: list[str] = []
            meta: dict[str, AgentHold] = {}
            for agent in agents:
                if agent not in meta:
                    deduped.append(agent)
                    meta[agent] = AgentHold(agent=agent)
            return deduped, meta
        raise ValueError(f"{key} must be an inline list such as [antigravity] or an indented agent map")
    raw_map = yamlsubset.mapping(block)
    agents_out: list[str] = []
    meta_out: dict[str, AgentHold] = {}
    for name, spec in raw_map.items():
        hold = parse_agent_hold(name, spec)
        agents_out.append(hold.agent)
        meta_out[hold.agent] = hold
    return agents_out, meta_out


def _route_hint(preferences: Preferences, route: str, *, objective: str | None = None) -> str:
    profile_routes = {
        item for prof in effective_profiles(preferences, objective=objective).values()
        for item in (*prof.routes, *prof.refusal_routes)
    }
    if route in profile_routes:
        return f"--route {route}"
    return f"--route {route} --reason 'why this route is needed'"


def _review_disallowed_fix(
    preferences: Preferences,
    *,
    exclude_agents: list[str] | tuple[str, ...] | set[str] = (),
    author_families: set[str] | frozenset[str] = frozenset(),
    objective: str | None = None,
    now: datetime | None = None,
    claude_route: bool = False,
) -> str:
    agents = preferences.review_agents
    probe = replace(preferences, pinned=None) if preferences.pinned else preferences
    allowed = None
    for key in preferences.enabled():
        if _is_claude_route(key):
            continue
        if agents and split(key)[0] not in agents:
            continue
        if resolve_dispatch(
            probe,
            role="review",
            route=key,
            reason="hint",
            exclude_agents=exclude_agents,
            author_families=author_families,
            objective=objective,
            now=now,
        ).ok:
            allowed = key
            break
    if allowed:
        fix = f"pass {_route_hint(preferences, allowed, objective=objective)}"
        if claude_route:
            fix += ", or pass the person's own --words for this Claude review"
        return f"clear or change the Pin in `pod models`, then {fix}" if preferences.pinned else fix
    exc_hint = "pass the person's own --words" if claude_route else "pass a review exception (--words or --after/--why)"
    if preferences.pinned:
        return ("clear or change the Pin in `pod models`, and enable or unpause an eligible route on an allowed "
                f"agent, wait for a pool, or {exc_hint}")
    return ("enable or unpause an eligible route on an allowed agent in `pod models`, wait for a pool, "
            f"or {exc_hint}")


def _review_route_block_reason(
    preferences: Preferences,
    cand: str,
    *,
    use_refusal_chain: bool,
    allow_review_exception: bool,
    allow_claude_exception: bool,
    allow_claude_last: bool = False,
) -> tuple[str, str] | None:
    """Return `(trace_reason, error_message)` if a review candidate is disallowed, else None.

    Outside the R3 refusal hop (`use_refusal_chain`), any Anthropic-family review route (on any agent)
    requires the person's `--words` (`allow_review_exception and allow_claude_exception`) for Pin,
    explicit `--route`, or running ahead of non-Anthropic routes. In a profile's normal review chain
    when no refusal hop is pending (`allow_claude_last=True`), Anthropic routes allowed by
    `review_agents` are held back for the last fallback instead of dropped. Non-Claude routes remain
    governed by `review_agents`.
    """
    if use_refusal_chain:
        return None
    agent = split(cand)[0]
    if _is_claude_route(cand):
        if allow_review_exception and allow_claude_exception:
            return None
        if preferences.review_agents and agent not in preferences.review_agents:
            return (
                f"agent {agent} is outside review_agents ({', '.join(preferences.review_agents)})",
                f"The review agent {agent} is outside review_agents.",
            )
        if allow_claude_last:
            return None
        return (
            "Anthropic-family review route requires --words outside a settled provider refusal",
            f"Anthropic-family review route {cand} requires the person's --words outside a settled provider refusal.",
        )
    if preferences.review_agents and agent not in preferences.review_agents and not allow_review_exception:
        return (
            f"agent {agent} is outside review_agents ({', '.join(preferences.review_agents)})",
            f"The review agent {agent} is outside review_agents.",
        )
    return None


def _hold_clause(hold: AgentHold) -> str:
    parts = []
    if hold.owner is not None:
        parts.append(f"owner {hold.owner}")
    if hold.reason:
        parts.append(hold.reason)
    if hold.until:
        parts.append(f"until {hold.until}")
    elif hold.ttl is not None:
        parts.append(f"ttl {hold.ttl}s")
    return f" ({', '.join(parts)})" if parts else ""


def _is_claude_route(route: str) -> bool:
    agent, model = _route_parts(route)
    return agent == "claude" or route_family(route) == "Anthropic" or (model is not None and model.startswith("claude-"))


def _is_quota_hold(hold: AgentHold) -> bool:
    """True only for unreasoned holds or holds that positively state quota/rate-limit exhaustion."""
    if not hold.reason or not hold.reason.strip():
        return True
    cleaned = " ".join(hold.reason.strip().split())
    if _QUOTA_NON_QUOTA_TERMS.search(cleaned):
        return False
    return bool(_QUOTA_POSITIVE_REASON.fullmatch(cleaned))


def _hold_fallback_reason(all_hits: list[tuple[str, str, str, AgentHold]]) -> tuple[str, str]:
    """Classify matched holds into `(reason, detail)` for same-family fallback records."""
    if any(hold.reason and _is_quota_hold(hold) for _, _, _, hold in all_hits):
        reason = "quota"
    elif any(state_kind == "paused" for state_kind, _, _, _ in all_hits):
        reason = "paused"
    else:
        reason = "drained"
    details = [
        f"{kind} {key} {'paused' if state_kind == 'paused' else 'soft-drained'}{_hold_clause(hold)}"
        for state_kind, kind, key, hold in all_hits
    ]
    return reason, "; ".join(details)


def _canonical_route(route: str) -> str:
    """Normalize a route string via its resolved Orca launch identity."""
    ident = _launch_identity(route)
    if ident is None:
        return route
    agent, model, effort = ident
    return canonical_effective({"agent": agent, "model": model, "effort": effort}) or route


def _route_model_key(route: str) -> tuple[str, str] | None:
    """Resolved model identity `(family, model_id)` for comparing whether a fallback reviewer uses a different model."""
    canon = _canonical_route(route)
    _, model = _route_parts(canon)
    if not model:
        return None
    return (route_family(canon), model)


def _effort_rank(route: str) -> int:
    """Ordinal effort rank from `EFFORTS` for the resolved route (higher is deeper effort; unknown is -1)."""
    parts = _canonical_route(route).split("/")
    effort = parts[2] if len(parts) >= 3 else ""
    try:
        return EFFORTS.index(effort)
    except ValueError:
        return -1


def _matched_holds(route: str, holds: dict[str, AgentHold]) -> list[tuple[str, str, AgentHold]]:
    """Return every hold covering a route (by agent name and/or quota pool id)."""
    matches: list[tuple[str, str, AgentHold]] = []
    agent, _ = _route_parts(route)
    if agent in holds:
        matches.append(("agent", agent, holds[agent]))
    pool = route_pool(route)
    if pool != agent and pool in holds:
        matches.append(("pool", pool, holds[pool]))
    return matches


def _matched_hold(route: str, holds: dict[str, AgentHold]) -> tuple[str, str, AgentHold] | None:
    """Match a route against holds keyed by agent name or quota pool id."""
    matches = _matched_holds(route, holds)
    return matches[0] if matches else None


def _route_in_effective(effective: str, routes: tuple[str, ...]) -> bool:
    if ROUTE.fullmatch(effective):
        return effective in routes
    agent, model = _route_parts(effective)
    if not model:
        return any(_route_parts(item)[0] == agent for item in routes)
    return any(_route_parts(item) == (agent, model) for item in routes)


def check_follow_up(preferences: Preferences, effective: str, *, profile: str | None = None,
                    objective: str | None = None) -> None:
    """Check preferences, active overlay parity and holds for Orca's inherited agent and model."""
    if error := preferences.unavailable():
        raise error
    if profile:
        covering = covering_overlays(preferences, profile, objective=objective)
        if covering:
            eff_prof = effective_profiles(preferences, objective=objective).get(profile)
            if eff_prof is not None and not _route_in_effective(effective, eff_prof.routes):
                names = ", ".join(ov.name for ov in covering)
                noun = "overlay" if len(covering) == 1 else "overlays"
                raise PodError(
                    "overlay_route_changed",
                    f"Cannot follow up {effective}: active {noun} {names} changed profile {profile!r} "
                    f"to {', '.join(eff_prof.routes)}.",
                    fix=f"start a fresh dispatch (`pod dispatch --profile {profile} ...`) or end {noun} {names}",
                )
    now = datetime.now(timezone.utc)
    for field, label, agents, meta in (
        ("paused_agents", "paused", preferences.paused_agents, preferences.paused_meta),
        ("soft_drained_agents", "soft-drained", preferences.soft_drained_agents, preferences.soft_drained_meta),
    ):
        hit = _matched_hold(effective, active_holds(meta, agents=agents, now=now))
        if hit:
            kind, key, hold = hit
            why = f"{kind} {key} is {label} in {field}{_hold_clause(hold)}"
            fix = "wait for the hold to clear or its TTL to expire, then follow up again"
            if preferences.pinned == effective:
                raise PodError("pinned_agent_excluded", f"The Pin {effective} cannot run because {why}.", fix=fix)
            raise PodError("follow_up_held", f"Skipped {effective}: {why}.", fix=fix)


def _matched_exclude(route: str, excluded: set[str]) -> tuple[str, str] | None:
    agent = split(route)[0]
    if agent in excluded:
        return "agent", agent
    pool = route_pool(route)
    if pool in excluded:
        return "pool", pool
    return None


def effective_default_profiles(preferences: Preferences) -> dict[str, str]:
    """Resolved default profile per role: explicit default_profiles, else shipped registry defaults when present."""
    resolved: dict[str, str] = {}
    missing: list[str] = []
    for role in ROLES:
        pname = preferences.default_profiles.get(role)
        if pname and pname in preferences.profiles and preferences.profiles[pname].role == role:
            resolved[role] = pname
        else:
            missing.append(role)
    if missing:
        shipped = _shipped_default_profiles()
        for role in missing:
            builtin = shipped.get(role)
            if builtin and builtin in preferences.profiles and preferences.profiles[builtin].role == role:
                resolved[role] = builtin
    return resolved


def routing_policy(preferences: Preferences, *, now: datetime | None = None) -> dict:
    """Stable routing-authority block for `pod models --json` and downstream doc renderers."""
    active_paused = active_holds(preferences.paused_meta, agents=preferences.paused_agents, now=now)
    active_drained = active_holds(preferences.soft_drained_meta, agents=preferences.soft_drained_agents, now=now)

    def _hold_rows(agents: list[str], meta: dict[str, AgentHold], active: dict[str, AgentHold]) -> list[dict]:
        rows = []
        seen: set[str] = set()
        for agent in [*agents, *meta]:
            if agent in seen:
                continue
            seen.add(agent)
            hold = meta.get(agent) or AgentHold(agent=agent)
            rows.append({**hold_as_dict(hold), "active": agent in active})
        return rows

    def _profile_block(mapping: dict[str, Profile]) -> dict[str, dict]:
        return {
            name: {
                "role": prof.role,
                "mcp": prof.mcp,
                "routes": list(prof.routes),
                "refusal_routes": list(prof.refusal_routes),
                "spec": format_profile(prof),
            }
            for name, prof in mapping.items()
        }

    eff_profiles = effective_profiles(preferences)
    return {
        "schema": "pod-routing/v1",
        "status": preferences.status,
        "preferred": preferences.preferred,
        "pinned": preferences.pinned,
        "default_profiles": effective_default_profiles(preferences),
        "review_agents": list(preferences.review_agents),
        "profiles": _profile_block(eff_profiles),
        "pauses": {
            "paused_agents": _hold_rows(preferences.paused_agents, preferences.paused_meta, active_paused),
            "soft_drained_agents": _hold_rows(preferences.soft_drained_agents, preferences.soft_drained_meta, active_drained),
        },
    }


def _collect_unusable_routes(
    evaluated_skips: list[dict],
    chosen_family: str,
    *,
    refusal_hop: bool,
    refused_route_set: frozenset[str],
) -> list[dict]:
    """Collect deduplicated unusable routes outside `chosen_family` for fallback proof records."""
    unusable_routes: list[dict] = []
    seen_unusable: set[str] = set()
    seen_unusable_launches: set[tuple[str, str, str | None]] = set()
    for item in evaluated_skips:
        if item["family"] == chosen_family or item["route"] in seen_unusable:
            continue
        seen_unusable.add(item["route"])
        if (launch_id := _launch_identity(item["route"])) is not None:
            seen_unusable_launches.add(launch_id)
        unusable_routes.append(dict(item))
    if refusal_hop:
        for refused_route in sorted(refused_route_set):
            ref_family = route_family(refused_route)
            ref_launch = _launch_identity(refused_route)
            if (ref_family == chosen_family or refused_route in seen_unusable
                    or (ref_launch is not None and ref_launch in seen_unusable_launches)):
                continue
            seen_unusable.add(refused_route)
            if ref_launch is not None:
                seen_unusable_launches.add(ref_launch)
            unusable_routes.append({
                "route": refused_route,
                "family": ref_family,
                "reason": "refused",
                "detail": f"route {refused_route} refused a prior attempt",
            })
    return unusable_routes


def _format_unusable_routes(unusable_routes: list[dict]) -> str:
    return "; ".join(
        f"{item['route']} ({item['reason']}: {item['detail']})"
        if item["reason"] in ("quota", "paused", "drained")
        else f"{item['route']} ({item['reason']})"
        for item in unusable_routes
    )


def _resolve_dispatch_once(
    preferences: Preferences,
    *,
    role: str | None = None,
    profile: str | None = None,
    route: str | None = None,
    reason: str | None = None,
    exclude_agents: list[str] | tuple[str, ...] | set[str] = (),
    author_families: set[str] | frozenset[str] = frozenset(),
    author_routes: set[str] | frozenset[str] = frozenset(),
    reviewer_notes: list[str] | tuple[str, ...] = (),
    allow_review_exception: bool = False,
    allow_claude_exception: bool = True,
    refusal_hop: bool = False,
    refused_agents: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
    refused_routes: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
    allow_same_family_agents: frozenset[str] = frozenset(),
    review_family_overlay_by_agent: dict[str, Overlay] | None = None,
    objective: str | None = None,
    now: datetime | None = None,
) -> Resolution:
    """Single pure dispatch pass; `allow_same_family_agents` lifts only `reviewer_same_family` (Pin)."""
    raw_authors = [item for item in (*author_families, *author_routes) if item]
    normalized_authors = frozenset(route_family(item) for item in raw_authors)
    sorted_authors = tuple(sorted(normalized_authors))
    author_models = frozenset(
        key for item in raw_authors
        if "/" in item and (key := _route_model_key(item)) is not None
    )
    kept_notes = tuple(str(note) for note in reviewer_notes if str(note).strip())
    cleaned_reason = " ".join(reason.split())[:500] if isinstance(reason, str) and reason.strip() else None
    refused_route_set = frozenset(item.strip() for item in refused_routes if item and item.strip())
    refused_launch_set = frozenset(
        ident for item in refused_route_set if (ident := _launch_identity(item)) is not None
    )
    refused_agent_set = frozenset(
        {item.strip() for item in refused_agents if item and item.strip()}
        | {item.partition("/")[0] for item in refused_route_set}
    )
    if error := preferences.unavailable():
        return Resolution(False, role, None, None, profile, False, None, [],
                          error.code, str(error), error.fix,
                          author_families=sorted_authors, reviewer_notes=kept_notes)
    # Single substitution point: apply active profile overlays (host, then objective) before every existing routing mechanism.
    profiles = effective_profiles(preferences, objective=objective)
    prof: Profile | None = None
    mcp = False
    if profile is not None:
        prof = profiles.get(profile)
        if prof is None:
            known = ", ".join(profiles) or "none configured; define profiles in `pod models`"
            return Resolution(False, role, None, None, profile, False, None, [],
                              "profile_unknown", f"There is no profile {profile!r}.",
                              f"choose one of: {known}",
                              author_families=sorted_authors, reviewer_notes=kept_notes)
        if role is not None and role != prof.role:
            return Resolution(False, role, None, None, profile, prof.mcp, None, [],
                              "profile_role_mismatch",
                              f"Profile {profile!r} has role {prof.role}, not {role}.",
                              f"omit --role or pass --role {prof.role}",
                              author_families=sorted_authors, reviewer_notes=kept_notes)
        role = prof.role
        mcp = prof.mcp
    if role not in ROLES:
        return Resolution(False, role, None, None, profile, mcp, None, [],
                          "dispatch_incomplete", "A dispatch needs a valid role.",
                          "pass --role implement|review|investigate or --profile NAME",
                          author_families=sorted_authors, reviewer_notes=kept_notes)
    held = preferences.role_holds.get(role)
    if held is not None:
        return Resolution(False, role, None, None, profile, mcp, None, [],
                          "role_held",
                          f"New {role} work is on hold, owned by {held.owner}" + (f" ({held.reason})" if held.reason else "")
                          + "; no route is tried.",
                          f"wait until {held.owner} releases it; investigate work is still available",
                          author_families=sorted_authors, reviewer_notes=kept_notes)
    if prof is None and route is None:
        default_name = effective_default_profiles(preferences).get(role)
        if default_name:
            prof = profiles[default_name]
            profile = prof.name
            mcp = prof.mcp
    excluded_list = [item.strip() for item in exclude_agents if item and item.strip()]
    for item in excluded_list:
        if not AGENT.fullmatch(item):
            return Resolution(False, role, None, None, profile, mcp, None, [],
                              "agent_invalid", f"{item!r} is not a valid agent or pool name.",
                              "pass a plain agent or pool name such as codex, claude, antigravity, agy-gemini or agy-claude",
                              author_families=sorted_authors, reviewer_notes=kept_notes)
    excluded = set(excluded_list)
    if role == "implement" and prof and excluded and any(_matched_exclude(r, excluded) for r in prof.routes):
        return Resolution(False, role, None, None, profile, mcp, None, [],
                          "exclude_agent_implement",
                          f"--exclude-agent would skip a route in implement profile {profile!r}.",
                          "omit --exclude-agent. Review routing prefers a different family when available",
                          author_families=sorted_authors, reviewer_notes=kept_notes)
    paused = active_holds(preferences.paused_meta, agents=preferences.paused_agents, now=now)
    drained = active_holds(preferences.soft_drained_meta, agents=preferences.soft_drained_agents, now=now)
    profile_routes = {
        item for prof_item in profiles.values()
        for item in (*prof_item.routes, *prof_item.refusal_routes)
    }
    trace: list[TraceStep] = []

    def _refuse_outside_profiles(chosen_route: str) -> Resolution:
        trace.append(TraceStep(
            chosen_route, "blocked", "route_outside_profiles",
            f"Blocked {chosen_route}: route is outside every configured profile and no --reason was given."))
        return Resolution(
            False, role, None, None, profile, mcp, None, trace,
            "route_outside_profiles",
            f"{chosen_route} is outside every configured profile; pass --reason TEXT to use it.",
            "choose a --profile, pick a route listed in a profile, or pass --reason 'why this route is needed'",
            author_families=sorted_authors, reviewer_notes=kept_notes)

    # Manual Pin is fail-closed and never silently overridden, except that a settled provider refusal
    # for the same work takes precedence so Pin never relaunches a refused route.
    use_refusal_chain = bool(refusal_hop and route is None and prof is not None and role == "review" and prof.refusal_routes)
    if preferences.pinned and not (refusal_hop and route is None):
        if route is not None and route != preferences.pinned:
            trace.append(TraceStep(route, "blocked", "route_not_pinned",
                                   f"Blocked {route}: Pin is set to {preferences.pinned}."))
            return Resolution(False, role, None, None, profile, mcp, None, trace,
                              "route_not_pinned",
                              f"The Pin is {preferences.pinned}; {route} cannot be used while it is set.",
                              f"omit --route, use {_route_hint(preferences, preferences.pinned, objective=objective)}, or clear the Pin in `pod models`",
                              author_families=sorted_authors, reviewer_notes=kept_notes)
        pin_agent = split(preferences.pinned)[0]
        paused_hit = _matched_hold(preferences.pinned, paused)
        drained_hit = _matched_hold(preferences.pinned, drained)
        excluded_hit = _matched_exclude(preferences.pinned, excluded)
        if paused_hit or drained_hit or excluded_hit:
            if paused_hit:
                kind, key, hold = paused_hit
                why = f"{kind} {key} is paused in paused_agents{_hold_clause(hold)}"
            elif drained_hit:
                kind, key, hold = drained_hit
                why = f"{kind} {key} is soft-drained in soft_drained_agents{_hold_clause(hold)}"
            else:
                kind, key = excluded_hit
                why = f"{kind} {key} is excluded by --exclude-agent"
            if paused_hit or drained_hit:
                unpause = f"pod models --unpause {key}"
                if hold.owner is not None:
                    unpause += f" --owner {hold.owner}"
                fix = f"unpause {key} with `{unpause}`"
            else:
                fix = f"omit --exclude-agent {key}"
            fix += " or clear the Pin in `pod models`"
            trace.append(TraceStep(preferences.pinned, "blocked", "pinned_agent_excluded",
                                   f"Blocked Pin {preferences.pinned}: {why}."))
            return Resolution(False, role, None, None, profile, mcp, None, trace,
                              "pinned_agent_excluded",
                              f"The Pin {preferences.pinned} cannot run because {why}.", fix,
                              author_families=sorted_authors, reviewer_notes=kept_notes)
        chosen = preferences.pinned
        try:
            wired = wire_route(chosen)
        except PodError as exc:
            trace.append(TraceStep(chosen, "blocked", exc.code, f"Blocked Pin {chosen}: {exc}"))
            return Resolution(False, role, None, None, profile, mcp, None, trace,
                              exc.code, str(exc), exc.fix,
                              author_families=sorted_authors, reviewer_notes=kept_notes)
        pin_exception = allow_review_exception and (allow_claude_exception or not _is_claude_route(preferences.pinned))
        if role == "review":
            blocked = _review_route_block_reason(
                preferences, preferences.pinned,
                use_refusal_chain=False,
                allow_review_exception=allow_review_exception,
                allow_claude_exception=allow_claude_exception,
            )
            if blocked is not None:
                trace_why, err_msg = blocked
                trace.append(TraceStep(preferences.pinned, "blocked", "reviewer_agent_not_allowed",
                                       f"Blocked Pin {preferences.pinned}: {trace_why}."))
                return Resolution(False, role, None, None, profile, mcp, None, trace,
                                  "reviewer_agent_not_allowed", err_msg,
                                  _review_disallowed_fix(preferences, exclude_agents=excluded_list,
                                                         author_families=normalized_authors,
                                                         objective=objective, now=now,
                                                         claude_route=_is_claude_route(preferences.pinned)),
                                  author_families=sorted_authors, reviewer_notes=kept_notes)
        same_family_pin = (role == "review" and route is None and bool(normalized_authors)
                           and route_family(preferences.pinned) in normalized_authors)
        if same_family_pin and not pin_exception and pin_agent not in allow_same_family_agents:
            family = route_family(preferences.pinned)
            trace.append(TraceStep(preferences.pinned, "blocked", "author_family",
                                   f"Blocked Pin {preferences.pinned}: model family {family} authored this diff."))
            return Resolution(False, role, None, None, profile, mcp, None, trace,
                              "reviewer_same_family",
                              f"The pinned reviewer {preferences.pinned} uses the author's model family ({family}).",
                              "clear the Pin in `pod models`, or pass a review exception (--words or --after/--why)",
                              author_families=sorted_authors, reviewer_notes=kept_notes)
        if route is not None and chosen not in profile_routes and not cleaned_reason:
            return _refuse_outside_profiles(chosen)
        rf_overlay = (
            (review_family_overlay_by_agent or {}).get(pin_agent)
            if same_family_pin and not pin_exception and pin_agent in allow_same_family_agents
            else None
        )
        primary_agent = preferences.review_agents[0] if preferences.review_agents else None
        tag = review_tag(chosen, normalized_authors, primary_agent) if role == "review" else None
        extra = ""
        if tag:
            details = [tag]
            if rf_overlay is not None:
                details.append(f"review-family overlay: {rf_overlay.name}")
            if sorted_authors:
                details.append(f"authors: {', '.join(sorted_authors)}")
            extra = f" ({'; '.join(details)})"
        trace.append(TraceStep(chosen, "selected", "selected", f"Selected Pin {chosen}{extra}."))
        return Resolution(True, role, chosen, wired, profile, mcp, tag, trace,
                          author_families=sorted_authors, reviewer_notes=kept_notes, reason=cleaned_reason,
                          review_family_overlay=rf_overlay.name if rf_overlay is not None else None,
                          review_family_overlay_words=rf_overlay.words if rf_overlay is not None else None,
                          pinned=chosen if route is None else None,
                          profile_routes=prof.routes if prof is not None else ())

    # Ordered candidate list in profile order: explicit --route, else (during a pending refusal hop on a
    # review profile with on-refusal) the on-refusal list followed by the untried normal chain, else
    # --profile / default_profiles, else Preferred (or bypassed Pin).
    if route is not None:
        if not ROUTE.fullmatch(route or ""):
            return Resolution(False, role, None, None, profile, mcp, None, [],
                              "route_invalid", f"{route!r} is not an agent/model/effort route.",
                              "name one enabled route, for example " + (preferences.enabled() or ["agent/model/effort"])[0],
                              author_families=sorted_authors, reviewer_notes=kept_notes)
        candidate_entries = [(route, False)]
    elif use_refusal_chain:
        candidate_entries = [(cand, True) for cand in prof.refusal_routes] + [
            (cand, False) for cand in prof.routes
        ]
    elif prof is not None:
        candidate_entries = [(cand, False) for cand in prof.routes]
    elif preferences.preferred:
        candidate_entries = [(preferences.preferred, False)]
    elif preferences.pinned:
        candidate_entries = [(preferences.pinned, False)]
    else:
        return Resolution(False, role, None, None, profile, mcp, None, [],
                          "route_required", "No Pin, default profile or Preferred route is set.",
                          "pass --profile or --route with --reason (if outside profiles), enabled: "
                          + (", ".join(preferences.enabled()) or "none enabled; run `pod models`"),
                          author_families=sorted_authors, reviewer_notes=kept_notes)

    eligible: list[str] = []
    held_keys: set[str] = set()
    effort_errors: dict[str, PodError] = {}
    auto_review_family_check = (role == "review" and route is None and bool(normalized_authors)
                                and not allow_review_exception)
    allow_claude_last = (role == "review" and route is None and prof is not None
                         and not allow_review_exception and not refusal_hop)
    same_family_eligible: list[str] = []
    claude_last_eligible: list[str] = []
    evaluated_skips: list[dict] = []
    seen_candidates: set[str] = set()
    cand_index: dict[str, int] = {}

    for cand, is_refusal_chain in candidate_entries:
        if cand in seen_candidates:
            continue
        seen_candidates.add(cand)
        cand_index[cand] = len(cand_index)
        agent = split(cand)[0]
        family = route_family(cand)
        paused_hits = _matched_holds(cand, paused)
        drained_hits = _matched_holds(cand, drained)
        if paused_hits or drained_hits:
            all_hits = (
                [("paused", kind, key, hold) for kind, key, hold in paused_hits]
                + [("soft_drained", kind, key, hold) for kind, key, hold in drained_hits]
            )
            for _, _, key, _ in all_hits:
                held_keys.add(key)
            hold_reason, hold_detail = _hold_fallback_reason(all_hits)
            evaluated_skips.append({"route": cand, "family": family, "reason": hold_reason, "detail": hold_detail})
            if paused_hits:
                kind, key, hold = paused_hits[0]
                trace.append(TraceStep(cand, "skipped", "paused_agent",
                                       f"Skipped {cand}: {kind} {key} is paused in paused_agents{_hold_clause(hold)}."))
            else:
                kind, key, hold = drained_hits[0]
                trace.append(TraceStep(cand, "skipped", "soft_drained_agent",
                                       f"Skipped {cand}: {kind} {key} is soft-drained in soft_drained_agents"
                                       f"{_hold_clause(hold)}."))
            continue
        excluded_hit = _matched_exclude(cand, excluded)
        if excluded_hit:
            kind, key = excluded_hit
            evaluated_skips.append({
                "route": cand, "family": family, "reason": "not_allowed",
                "detail": f"{kind} {key} is excluded by --exclude-agent",
            })
            trace.append(TraceStep(cand, "skipped", "excluded_agent",
                                   f"Skipped {cand}: {kind} {key} is excluded by --exclude-agent."))
            continue
        if refusal_hop:
            if use_refusal_chain:
                cand_launch = _launch_identity(cand)
                if (cand in refused_route_set
                        or (cand_launch is not None and cand_launch in refused_launch_set)):
                    evaluated_skips.append({
                        "route": cand, "family": family, "reason": "refused",
                        "detail": f"route {cand} refused a prior attempt",
                    })
                    trace.append(TraceStep(cand, "skipped", "provider_refusal",
                                           f"Skipped {cand}: route {cand} refused a prior attempt."))
                    continue
            elif agent in refused_agent_set:
                evaluated_skips.append({
                    "route": cand, "family": family, "reason": "refused",
                    "detail": f"agent {agent} refused a prior attempt",
                })
                trace.append(TraceStep(cand, "skipped", "provider_refusal",
                                       f"Skipped {cand}: agent {agent} refused a prior attempt."))
                continue
        if preferences.routes.get(cand) != "enabled":
            evaluated_skips.append({
                "route": cand, "family": family, "reason": "not_allowed",
                "detail": "route is not enabled",
            })
            trace.append(TraceStep(cand, "skipped", "route_not_enabled",
                                   f"Skipped {cand}: route is not enabled."))
            continue
        try:
            wire_route(cand)
        except PodError as exc:
            effort_errors[cand] = exc
            evaluated_skips.append({
                "route": cand, "family": family, "reason": "not_allowed",
                "detail": str(exc),
            })
            trace.append(TraceStep(cand, "skipped", exc.code, f"Skipped {cand}: {exc}"))
            continue
        cand_exception = allow_review_exception and (allow_claude_exception or not _is_claude_route(cand))
        if role == "review":
            hold_claude = allow_claude_last and not is_refusal_chain
            blocked = _review_route_block_reason(
                preferences, cand,
                use_refusal_chain=is_refusal_chain,
                allow_review_exception=allow_review_exception,
                allow_claude_exception=allow_claude_exception,
                allow_claude_last=hold_claude,
            )
            if blocked is not None:
                trace_why, _ = blocked
                evaluated_skips.append({
                    "route": cand, "family": family, "reason": "not_allowed",
                    "detail": trace_why,
                })
                trace.append(TraceStep(cand, "skipped", "reviewer_agent_not_allowed",
                                       f"Skipped {cand}: {trace_why}."))
                continue
            if hold_claude and _is_claude_route(cand):
                claude_last_eligible.append(cand)
                evaluated_skips.append({
                    "route": cand, "family": family, "reason": "not_allowed",
                    "detail": "Anthropic-family review route held for last fallback",
                })
                trace.append(TraceStep(
                    cand, "skipped", "claude_last_deferred",
                    f"Skipped {cand}: Anthropic review route held for last fallback.",
                ))
                continue
        if auto_review_family_check and not cand_exception and family in normalized_authors:
            same_family_eligible.append(cand)
            evaluated_skips.append({
                "route": cand, "family": family, "reason": "authored",
                "detail": f"model family {family} authored this diff",
            })
            trace.append(TraceStep(cand, "skipped", "author_family",
                                   f"Skipped {cand}: model family {family} authored this diff."))
            continue
        eligible.append(cand)
        if not (role == "review" and normalized_authors and family in normalized_authors):
            break

    review_fallback_reason: str | None = None
    same_family_fallback: dict | None = None
    claude_last_fallback: dict | None = None
    if eligible:
        if role == "review" and len(eligible) > 1 and normalized_authors:
            eligible = sorted(eligible, key=lambda item: route_family(item) in normalized_authors)
    elif auto_review_family_check and same_family_eligible:
        ranked = sorted(
            same_family_eligible,
            key=lambda cand: (
                _route_model_key(cand) in author_models,
                -_effort_rank(cand),
            ),
        )
        chosen = ranked[0]
        eligible = [chosen]
        chosen_family = route_family(chosen)
        unusable_routes = _collect_unusable_routes(
            evaluated_skips, chosen_family,
            refusal_hop=refusal_hop, refused_route_set=refused_route_set,
        )
        if unusable_routes:
            review_fallback_reason = "no different-family review route usable: " + _format_unusable_routes(unusable_routes)
        else:
            review_fallback_reason = (
                f"no different-family review route in profile (authored: {', '.join(sorted_authors)})"
            )
        same_family_fallback = {
            "reason": review_fallback_reason,
            "unusable_routes": unusable_routes,
        }
    elif claude_last_eligible:
        chosen = claude_last_eligible[0]
        eligible = [chosen]
        chosen_family = route_family(chosen)
        unusable_routes = _collect_unusable_routes(
            evaluated_skips, chosen_family,
            refusal_hop=refusal_hop, refused_route_set=refused_route_set,
        )
        same_family_author = chosen_family in normalized_authors
        same_family_note = f" (same family as author: {chosen_family})" if same_family_author else ""
        if unusable_routes:
            review_fallback_reason = (
                f"no non-Anthropic review route usable{same_family_note}: "
                + _format_unusable_routes(unusable_routes)
            )
        else:
            review_fallback_reason = f"no non-Anthropic review route in profile{same_family_note}"
        claude_last_fallback = {
            "reason": review_fallback_reason,
            "unusable_routes": unusable_routes,
        }

    if eligible:
        chosen = eligible[0]
        if route is not None and chosen not in profile_routes and not cleaned_reason:
            return _refuse_outside_profiles(chosen)
        if same_family_fallback is not None:
            trace = [step for step in trace if not (step.route == chosen and step.code == "author_family")]
        if allow_claude_last and chosen in cand_index:
            chosen_idx = cand_index[chosen]
            if claude_last_fallback is not None:
                trace = [
                    step for step in trace
                    if not _is_claude_route(step.route)
                ] + [
                    step for step in trace
                    if _is_claude_route(step.route)
                    and step.route != chosen
                    and cand_index.get(step.route, chosen_idx) < chosen_idx
                ]
            else:
                trace = [
                    step for step in trace
                    if step.route != chosen
                    and not (
                        _is_claude_route(step.route)
                        and cand_index.get(step.route, chosen_idx) > chosen_idx
                    )
                ]
        primary_agent = preferences.review_agents[0] if preferences.review_agents else None
        tag = review_tag(
            chosen, normalized_authors, primary_agent,
            fallback=bool(same_family_fallback or claude_last_fallback) or use_refusal_chain,
            same_family_fallback=bool(same_family_fallback),
            claude_last_fallback=bool(claude_last_fallback),
        ) if role == "review" else None
        extra = ""
        if tag:
            details = [tag]
            if review_fallback_reason:
                details.append(review_fallback_reason)
            if sorted_authors:
                details.append(f"authors: {', '.join(sorted_authors)}")
            extra = f" ({'; '.join(details)})"
        trace.append(TraceStep(chosen, "selected", "selected", f"Selected {chosen}{extra}."))
        return Resolution(True, role, chosen, wire_route(chosen), profile, mcp, tag, trace,
                          author_families=sorted_authors, reviewer_notes=kept_notes, reason=cleaned_reason,
                          review_fallback_reason=review_fallback_reason,
                          same_family_fallback=same_family_fallback,
                          claude_last_fallback=claude_last_fallback,
                          profile_routes=prof.routes if prof is not None else ())

    # Zero candidates remain: preserve exact refusal codes for single-route mode.
    if (prof is None or route is not None) and len(trace) == 1:
        only = trace[0]
        if only.code == "route_not_enabled":
            return Resolution(False, role, None, None, profile, mcp, None, trace,
                              "route_not_enabled", f"{only.route} is not enabled.",
                              "use one of: " + (", ".join(preferences.enabled()) or "none enabled; " + EDIT),
                              author_families=sorted_authors, reviewer_notes=kept_notes)
        if only.code == "reviewer_agent_not_allowed":
            agent = split(only.route)[0]
            blocked = _review_route_block_reason(
                preferences, only.route,
                use_refusal_chain=False,
                allow_review_exception=allow_review_exception,
                allow_claude_exception=allow_claude_exception,
            )
            err_msg = blocked[1] if blocked is not None else f"The review agent {agent} is outside review_agents."
            return Resolution(False, role, None, None, profile, mcp, None, trace,
                              "reviewer_agent_not_allowed", err_msg,
                              _review_disallowed_fix(preferences, exclude_agents=excluded_list,
                                                     author_families=normalized_authors,
                                                     objective=objective, now=now,
                                                     claude_route=_is_claude_route(only.route)),
                              author_families=sorted_authors, reviewer_notes=kept_notes)
        if only.code == "effort_not_supported" and only.route in effort_errors:
            exc = effort_errors[only.route]
            return Resolution(False, role, None, None, profile, mcp, None, trace,
                              exc.code, str(exc), exc.fix,
                              author_families=sorted_authors, reviewer_notes=kept_notes)

    reasons = " ".join(step.reason for step in trace)
    hints = []
    held_names = sorted(held_keys)
    if held_names:
        hint = "unpause " + ", ".join(held_names) + " with `pod models --unpause <pool|agent>`"
        if any(key in held_keys and hold.owner for holds in (paused, drained) for key, hold in holds.items()):
            hint += ", supplying `--owner NAME` for an owned hold"
        hints.append(hint)
    if any(step.code == "excluded_agent" for step in trace):
        hints.append("omit --exclude-agent")
    if any(step.code == "provider_refusal" for step in trace):
        hints.append("configure or enable a non-refused route for this profile")
    if any(step.code == "route_not_enabled" for step in trace):
        hints.append("enable a candidate route in `pod models`")
    disallowed_steps = [step for step in trace if step.code == "reviewer_agent_not_allowed"]
    if disallowed_steps:
        if any(not _is_claude_route(step.route) for step in disallowed_steps):
            hints.append("allow one of the candidate agents in review_agents")
        if any(_is_claude_route(step.route) for step in disallowed_steps):
            hints.append("pass the person's own --words for an Anthropic review")
    if any(step.code == "effort_not_supported" for step in trace):
        hints.append("choose a supported effort for the model")
    subject = f"profile {profile}" if profile else f"route {candidate_entries[0][0]}"
    return Resolution(False, role, None, None, profile, mcp, None, trace,
                      "no_eligible_route",
                      f"Paused: no eligible route remains for {subject}. {reasons}",
                      "; or ".join(hints) or EDIT,
                      author_families=sorted_authors, reviewer_notes=kept_notes)


def resolve_dispatch(
    preferences: Preferences,
    *,
    role: str | None = None,
    profile: str | None = None,
    route: str | None = None,
    reason: str | None = None,
    exclude_agents: list[str] | tuple[str, ...] | set[str] = (),
    author_families: set[str] | frozenset[str] = frozenset(),
    author_routes: set[str] | frozenset[str] = frozenset(),
    reviewer_notes: list[str] | tuple[str, ...] = (),
    allow_review_exception: bool = False,
    allow_claude_exception: bool = True,
    refusal_hop: bool = False,
    refused_agents: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
    refused_routes: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
    apply_review_family_overlays: bool = True,
    objective: str | None = None,
    now: datetime | None = None,
) -> Resolution:
    """Single pure dispatch resolver used by `pod dispatch`, `--dry-run`, and `pod models` What-If.

    An active `review-family` overlay supplies the person's `--words` only when the base same-family
    rule refuses with `reviewer_same_family` (on a manual Pin), lifting that refusal for the overlay's
    named agents alone.
    """
    res = _resolve_dispatch_once(
        preferences, role=role, profile=profile, route=route, reason=reason,
        exclude_agents=exclude_agents, author_families=author_families,
        author_routes=author_routes,
        reviewer_notes=reviewer_notes, allow_review_exception=allow_review_exception,
        allow_claude_exception=allow_claude_exception, refusal_hop=refusal_hop,
        refused_agents=refused_agents, refused_routes=refused_routes,
        objective=objective, now=now,
    )
    if (not res.ok and res.error_code == "reviewer_same_family"
            and not allow_review_exception and apply_review_family_overlays):
        rf_overlays = review_family_overlays(preferences, objective=objective)
        if rf_overlays:
            overlaid = _resolve_dispatch_once(
                preferences, role=role, profile=profile, route=route, reason=reason,
                exclude_agents=exclude_agents, author_families=author_families,
                author_routes=author_routes,
                reviewer_notes=reviewer_notes, allow_review_exception=False,
                allow_claude_exception=allow_claude_exception, refusal_hop=refusal_hop,
                refused_agents=refused_agents, refused_routes=refused_routes,
                allow_same_family_agents=frozenset(rf_overlays),
                review_family_overlay_by_agent=rf_overlays,
                objective=objective, now=now,
            )
            if overlaid.ok:
                return overlaid
    return res


def load_raw(path: Path | None = None) -> Preferences:
    """Read and parse the preference file directly without evaluating overlays or contacting Orca."""
    path = paths.route_file() if path is None else path
    result = Preferences(path)
    try:
        if path.is_symlink() or not path.is_file():
            if path.is_symlink() or path.exists():
                result.status, result.problem = "invalid", "the preference file is not a regular file"
            return result
        raw = path.read_bytes()
        if len(raw) > MAX_BYTES:
            raise ValueError("the file is larger than 256 KiB")
        text = raw.decode("utf-8")
        blocks = yamlsubset.parse(text)
        schema = yamlsubset.scalar(blocks["schema"].value) if "schema" in blocks else None
        if schema != "pod/v2":
            raise ValueError(f"schema is {schema!r}, expected pod/v2")
        routes = yamlsubset.mapping(blocks["routes"]) if "routes" in blocks else {}
        for key, state in routes.items():
            if not ROUTE.fullmatch(key) or state not in STATES:
                raise ValueError(f"routes.{key} must be an agent/model/effort key set to enabled or disabled")
        for name in ("preferred", "pinned"):
            value = yamlsubset.scalar(blocks[name].value) if name in blocks and not blocks[name].lines else None
            if name in blocks and blocks[name].lines:
                raise ValueError(f"{name} must be one route or null")
            if value is not None and routes.get(value) != "enabled":
                raise ValueError(f"{name} names {value!r}, which is not an enabled route")
            setattr(result, name, value)
        if "merge_authorization" in blocks:
            who = yamlsubset.scalar(blocks["merge_authorization"].value)
            if who not in AUTHORIZERS:
                raise ValueError("merge_authorization must be person or coordinator")
            result.merge_authorization = who
        if "review_cap" in blocks:
            cap = yamlsubset.scalar(blocks["review_cap"].value)
            if isinstance(cap, bool) or not isinstance(cap, int) or not 1 <= cap <= 20:
                raise ValueError("review_cap must be a whole number from 1 to 20")
            result.review_cap = cap
        if "review_auto_round" in blocks:
            block = blocks["review_auto_round"]
            if block.lines:
                raise ValueError("review_auto_round must be true or false")
            try:
                auto = yamlsubset.scalar(block.value)
            except ValueError as exc:
                raise ValueError("review_auto_round must be true or false") from exc
            if not isinstance(auto, bool):
                raise ValueError("review_auto_round must be true or false")
            result.review_auto_round = auto
        if "max_active_workers" in blocks:
            result.max_active_workers = worker_cap_value(yamlsubset.scalar(blocks["max_active_workers"].value))
        if "max_active_workers_by_role" in blocks:
            block = blocks["max_active_workers_by_role"]
            if block.value not in (None, "{}"):
                raise ValueError("max_active_workers_by_role must be a map of role to positive integer")
            result.max_active_workers_by_role = {role: worker_cap_value(value, role)
                                                 for role, value in yamlsubset.mapping(block).items()}
        if "authorization_verifier" in blocks:
            command = yamlsubset.sequence(blocks["authorization_verifier"])
            if command and (len(command) > 16 or any(not isinstance(part, str) or not part for part in command)
                            or not command[0].startswith("/")):
                raise ValueError("authorization_verifier must be an absolute command and up to 15 arguments")
            result.authorization_verifier = command or None
        raw_lines = text.split("\n")
        if "review_agents" in blocks:
            block = blocks["review_agents"]
            result.review_agents = _agent_list(block, raw_lines[block.start], "review_agents")
        if "paused_agents" in blocks:
            block = blocks["paused_agents"]
            result.paused_agents, result.paused_meta = _agent_holds(block, raw_lines[block.start], "paused_agents")
        if "soft_drained_agents" in blocks:
            block = blocks["soft_drained_agents"]
            result.soft_drained_agents, result.soft_drained_meta = _agent_holds(
                block, raw_lines[block.start], "soft_drained_agents")
        if "role_holds" in blocks:
            result.role_holds = load_role_holds(blocks["role_holds"])
        if "profiles" in blocks:
            raw_profiles = yamlsubset.mapping(blocks["profiles"])
            result.profiles = {name: parse_profile(name, spec) for name, spec in raw_profiles.items()}
        if "overlays" in blocks:
            result.overlays = load_overlays(blocks["overlays"], profiles=result.profiles)
        if "ended_overlays" in blocks:
            result.ended_overlays = load_ended_overlays(blocks["ended_overlays"])
        if "default_profiles" in blocks:
            raw_defaults = yamlsubset.mapping(blocks["default_profiles"])
            parsed_defaults: dict[str, str] = {}
            for role_key, pname in raw_defaults.items():
                if role_key not in ROLES:
                    raise ValueError(f"default_profiles.{role_key} must be one of {', '.join(ROLES)}")
                if not valid_profile_name(pname):
                    raise ValueError(f"default_profiles.{role_key} must name a valid profile")
                prof = result.profiles.get(pname)
                if prof is None:
                    raise ValueError(f"default_profiles.{role_key} names unknown profile {pname!r}")
                if prof.role != role_key:
                    raise ValueError(f"default_profiles.{role_key} names profile {pname!r} with role {prof.role}, not {role_key}")
                parsed_defaults[role_key] = pname
            result.default_profiles = parsed_defaults
        result.routes, result.status = routes, "ok"
    except (OSError, UnicodeError, ValueError, OverflowError) as exc:
        result.status, result.problem = "invalid", str(exc)
        result.routes, result.preferred, result.pinned = {}, None, None
        result.merge_authorization, result.authorization_verifier, result.review_cap = "person", None, 2
        result.review_auto_round = False
        result.review_agents, result.paused_agents, result.paused_meta = [], [], {}
        result.soft_drained_agents, result.soft_drained_meta, result.profiles = [], {}, {}
        result.default_profiles, result.role_holds, result.overlays, result.ended_overlays = {}, {}, [], []
        result.max_active_workers, result.max_active_workers_by_role = None, {}
    return result


def load(path: Path | None = None, *, notes: list[str] | None = None,
         now: datetime | None = None) -> Preferences:
    """Load the live preference file after evaluating due overlays and flushing committed end notices."""
    from . import overlays
    return overlays.evaluate(path=path, notes=notes, now=now)
