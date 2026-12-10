"""The five concepts, folded from an objective's log. Nothing here is stored; it is recomputed.

Entry kinds: `objective` (opens the log, later ones change its fields), `criterion` (latest
entry for an id wins), `assignment` (latest for an id wins), `fact` (immutable) and `effect`
(an intent, then its provider-read outcome).
"""

from dataclasses import dataclass, field

from .errors import PodError

FACTS = ("result", "check", "review", "ci", "authorization", "waiver", "scope", "decision", "note", "takeover",
         "coordinator_refused", "auto_round", "wait", "wait_cleared")
ROLES = ("implement", "review", "investigate")


@dataclass
class State:
    entries: list = field(default_factory=list)
    objective: dict = field(default_factory=dict)
    criteria: dict = field(default_factory=dict)      # id -> latest criterion entry
    assignments: dict = field(default_factory=dict)   # id -> merged assignment entries
    facts: list = field(default_factory=list)
    effects: dict = field(default_factory=dict)       # id -> {"intent": entry, "outcome": entry | None}

    @property
    def id(self) -> str:
        return self.objective["id"]

    def of(self, kind: str) -> list[dict]:
        return [fact for fact in self.facts if fact["fact"] == kind]

    def result(self, assignment: str) -> dict | None:
        return next((fact for fact in self.of("result") if fact["assignment"] == assignment), None)

    def merges(self) -> list[dict]:
        return [effect for effect in self.effects.values() if effect["intent"]["effect"] == "merge"]

    def merged(self, effect: dict) -> bool:
        return bool(effect["outcome"] and effect["outcome"].get("merged") is True)

    def open_criteria(self, *, before_merge_only: bool = False) -> list[dict]:
        return [row for row in self.criteria.values() if row["state"] == "open"
                and not (before_merge_only and row.get("after_merge"))]

    @property
    def dropped(self) -> bool:
        return bool(self.objective.get("dropped"))

    @property
    def seat(self) -> bool:
        return bool(self.objective.get("seat"))

    @property
    def closed(self) -> bool:
        """Derived: no criterion is open and every delivery opened is merged. Nothing writes this.

        An objective that delivers stays open until a delivery has merged; one opened as needing
        no delivery, such as an investigation, is closed once no criterion is open.
        """
        if self.dropped:
            return True
        merges = self.merges()
        if self.open_criteria() or any(effect["outcome"] is None for effect in merges):
            return False               # a criterion is open, or a merge was asked for and its outcome is not read yet
        return any(self.merged(effect) for effect in merges) or self.objective.get("delivery") == "none"

    def next_id(self, prefix: str, existing) -> str:
        numbers = [int(key[len(prefix):]) for key in existing if key.startswith(prefix) and key[len(prefix):].isdigit()]
        return f"{prefix}{1 + max(numbers or [0])}"

    def author_routes(self, root=None, commit: str | None = None) -> set[str]:
        """Canonical routes with an accepted (integrated) implement assignment on this objective.

        With a root and a commit, an integrated assignment is omitted only when Git proves its
        integrated commit (and any distinct result commit it produced) is not an ancestor of
        `commit`; missing or unreachable commits still count.
        """
        from . import gitio
        routes = set()
        for row in self.assignments.values():
            if row.get("role") != "implement" or row.get("void"):
                continue
            done = self.result(row["id"])
            if not done or done.get("decision") != "integrated":
                continue
            if root is not None and commit:
                integrated = done.get("integrated_at")
                if isinstance(integrated, str) and integrated and integrated != commit:
                    if gitio.ancestry(root, integrated, commit) is False:
                        result_commit = done.get("commit")
                        if not (
                            isinstance(result_commit, str)
                            and result_commit
                            and result_commit != integrated
                            and result_commit != row.get("base")
                            and gitio.ancestry(root, result_commit, commit) is True
                        ):
                            continue
            route = row.get("effective") or row.get("route") or ""
            if route:
                routes.add(route)
        return routes

    def author_families(self, root=None, commit: str | None = None) -> set[str]:
        """Model families (providers) with an accepted implement assignment on this objective.

        With a root and a commit, scopes to assignments whose integrated work is in `commit`'s
        history (keeping assignments whose integrated commit is missing or cannot be checked).
        """
        from . import routefile
        return {routefile.route_family(route) for route in self.author_routes(root, commit)}

    def implement_dispatches(self) -> set[str]:
        """Dispatch ids of non-void implement assignments on this objective."""
        return {row["dispatch"] for row in self.assignments.values()
                if row.get("role") == "implement" and not row.get("void") and row.get("dispatch")}

    def reviewer_notes(self) -> list[dict]:
        """Persisted reviewer notes and partial findings from review and result facts."""
        notes: list[dict] = []
        for fact in self.facts:
            kind = fact.get("fact")
            if kind == "review" and fact.get("notes"):
                notes.append({
                    "assignment": fact.get("reviewer"),
                    "commit": fact.get("commit"),
                    "verdict": fact.get("verdict"),
                    "notes": fact["notes"],
                })
            elif kind == "result" and fact.get("role") == "review" and (
                fact.get("reviewer_notes") or fact.get("partial_findings")
            ):
                row = self.assignments.get(fact.get("assignment") or "") or {}
                notes.append({
                    "assignment": fact.get("assignment"),
                    "commit": row.get("base"),
                    "verdict": None,
                    "notes": fact.get("reviewer_notes") or "",
                    "partial_findings": list(fact.get("partial_findings") or []),
                })
        return notes

    def active_waits(self) -> list[dict]:
        """Derived active wait facts in log order (set minus cleared; re-setting re-adds at its new position)."""
        active: dict[tuple[str, str], dict] = {}
        for fact in self.facts:
            kind = fact.get("fact")
            if kind not in ("wait", "wait_cleared"):
                continue
            wait_type, value = fact.get("type"), fact.get("value")
            if not (isinstance(wait_type, str) and isinstance(value, str)):
                continue
            key = (wait_type, value)
            if kind == "wait":
                active.setdefault(key, fact)
            else:
                active.pop(key, None)
        return list(active.values())


def fold(entries: list[dict]) -> State:
    state = State(entries=entries)
    for entry in entries:
        apply(state, entry)
    if entries and "id" not in state.objective:
        raise PodError("log_damaged", "The log does not begin with an objective.", fix="restore the log file from a copy")
    return state


def apply(state: State, entry: dict) -> None:
    """Fold one more entry into `state`, as `fold` does for each in turn."""
    kind = entry.get("kind")
    if kind == "objective":
        state.objective.update({key: value for key, value in entry.items() if key not in ("kind", "n", "at")})
        state.objective.setdefault("opened", entry["at"])
    elif kind == "criterion":
        state.criteria[entry["id"]] = {**state.criteria.get(entry["id"], {}), **entry}
    elif kind == "assignment":
        state.assignments[entry["id"]] = {**state.assignments.get(entry["id"], {}), **entry}
    elif kind == "fact":
        state.facts.append(entry)
        if entry.get("fact") == "result" and entry.get("decision") == "refused" and entry.get("refusal"):
            ident = entry.get("assignment")
            if ident and ident in state.assignments:
                state.assignments[ident] = {
                    **state.assignments[ident],
                    "void": True,
                    "refusal": entry["refusal"],
                }
    elif kind == "effect":
        slot = state.effects.setdefault(entry["id"], {"intent": None, "outcome": None})
        slot["outcome" if entry["phase"] == "outcome" else "intent"] = entry
    else:
        raise PodError("log_damaged", f"Entry {entry.get('n')} has an unknown kind {kind!r}.",
                       fix="update Pod; this log was written by a newer version")
