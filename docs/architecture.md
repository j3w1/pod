# Pod architecture

Command help and the tests are the contract for behaviour; [Pod's Enduring Design Principles](design-principles.md) constrain every change.

## Who owns what

| Owner | Owns | Pod's relation |
| --- | --- | --- |
| Pod | Objective, criteria, facts, the gate, route preferences, worker-cap retry requests | Authoritative |
| Orca | Runs and who coordinates them, Tasks, Dispatches, workers, messages, worktrees, request deduplication | Stores ids, reads at use, starts workers only through Orca |
| Git | Commits, trees, blobs, changed paths, ancestry | Reads, never copies |
| GitHub | Pull requests, required checks, merge state, issue text | Reads, optionally publishes the gate status, merges and updates the issue |
| Host | Worktree admission and cleanup, process liveness, names, questions and consent delivery | Offers one list read; calls the host's verifier when configured |
| Project | Whether review is required, merge method, required checks, ready/risk checks, gate status | Reads at the gate from the target branch |

Dependencies point one way. Nothing Pod needs in order to finish waits on a system that waits on Pod.

## The five concepts

| Concept | Content |
| --- | --- |
| Objective | Source (issue reference and body digest, or a sentence), target branch, worktree or folder workspace, branch, Orca Run, pull request, one continuation note |
| Criterion | Text and `open`, `met` (with fact numbers or what was observed) or `dropped` (with why); post-merge criteria are marked so |
| Assignment | Orca Task and Dispatch ids, frozen packet digest, role, declared paths, base commit, requested/effective route, review exception when used |
| Fact | Immutable: worker result, check, review with findings, CI readback, authorization, waiver, scope change, decision, takeover, wait, coordinator refusal; names commit and tree where it has one |
| Effect | Intent and read-back outcome of a merge, a gate status withdrawal, an issue update, a lead handoff or a cleanup |

One append-only JSONL file per objective lives at `<state home>/objectives/<repository>/<objective>.jsonl`, written under a file lock (`skills/pod/log.py`) and folded into state (`skills/pod/state.py`). Closure is derived: an objective is closed when no criterion is open and every delivery it opened is merged (or it was opened with `--no-delivery`, or dropped).

## One assignment's path

- **Succeeds.** `pod dispatch` verifies ownership, resolves the route and worker caps, logs the assignment with derived Orca request ids before calling Orca, runs `task-create` and `worker-start` (with guarded tab naming), and returns `now`. A worker finishes through Orca with a JSON object stating `outcome` (plus `commit`, `checks`, `summary`; reviews add `verdict`, `findings: [{path, required, text, basis?}]`, and `marks` in correction reviews). `pod accept` parses the last such JSON object and records the `result`/`review` fact. `pod deliver` checks the gate, merges the exact head, ticks and comments the source issue, wakes the verified dispatching lead Run, and cleans up finished workers and their worktrees.
- **Fails or stalls.** A refused start voids the assignment (and fails an unused Task). A lost reply holds its paths as `start_unknown` until `pod dispatch --retry` settles from Orca's `request-show` receipt (or `pod accept --discarded` once proven stopped). A `submit_withheld` worker refuses with `task_not_submitted` and shows as `not read`. A provider refusal with no report settles via `pod accept --refused` (void, excluded from `review_cap`, triggers `on-refusal` routing). A failed review counts toward `review_cap` across the objective's lineage and blocks delivery until a later independent review of changed content passes or marks the finding fixed, or the person waives it with `--words`.

## Invariants

- **Writer** (`skills/pod/log.py`, `skills/pod/commands.py`). Global lock order is `objective < checkout < rebind < Run`. Run-bound writers fence on `orca orchestration run-current`; only `pod resume` transfers ownership (`not_current_owner` otherwise; `pod drop` has explicit `run_gone`/`run_unowned` recovery). Outside Git, folder objectives bind by `workspace_id` + `workspace_instance_id`, open with `--no-delivery`, and refuse delivery (`folder_no_delivery`). Standing seats (`--seat`) require `--words` to close or drop. Structured waits (`--wait`/`--clear-wait`) and coordinator refusals (`--coordinator-refused`, exempt from owner check) are stored and surfaced without interpreting them.
- **Proof** (`skills/pod/proof.py`). Applicability is derived, never declared: checks bind to tree; reviews bind to blob and context paths. A candidate is reviewed when every changed path against its merge base is covered by an applicable completed independent review with no open required finding. Correction reviews carry `corrects` and accept `marks` (`fixed: true|false`) and required-finding `basis`; delivered-fix closure checks the merge base with `origin/<target>` (whole-file comparison, so a fault returning inside otherwise new content is for the job that brings it back). Waivers always require the person's `--words`. Mistyped plain paths look like missing files and stay open until marked fixed or waived.
- **Gate** (`skills/pod/gate.py`, `skills/pod/project.py`). Deterministic, with no model calls: local head equals PR head on a clean tree; required checks are green; review coverage and `.pod/config.yaml` rules hold; pre-merge criteria are met or dropped; authorization covers repository, target and candidate.
- **Cleanup** (`skills/pod/cleanup.py`, `skills/pod/ending.py`). Never forced: releases only finished/exited workers whose terminals Orca owns and clean, delivered `new-…` worktrees. Under `close_out: true`, Pod locks open worktrees (`Pod job open`), verifies landed commits on the freshly fetched target, ticks/closes the source issue when safe, sets `branch.NAME.base`, deletes the remote branch with a compare-and-swap push, and unlocks. Pod removes no objective worktree or local branch; the host/lead or Orca removes the folder once unlocked.
- **Preferences and models** (`skills/pod/routefile.py`, `skills/pod/overlays.py`, `skills/pod/models/`). `<config home>/config.yaml` (`schema: pod/v2`) is the sole authority for routing, holds, caps and verifier config. Only the person changes preferences. `pod models` (`skills/pod/models/`, offline with no network or cache) prints the registry and preference summary and edits routes, profiles, holds, caps and overlays via CLI flags against `skills/pod/models/registry.json` (fresh installs enable registered efforts except `ultra`; adding a model to an existing install enables nothing; existing files with older keys such as `refresh:` still load). Hand-edited keys no command writes: `merge_authorization` (`person` default, or `coordinator`), `review_cap` (1–20, default 2), `review_auto_round` (`false` default), `close_out` (`false` default), and `authorization_verifier` (host verifier command list). Host quota hook: `pod models overlay end --when reset:POOL --at ISO --source ID` ends opted-in `reset:POOL` overlays set strictly before `--at` (`YYYY-MM-DDTHH:MM:SS(Z|+HH:MM|-HH:MM)`); Pod never evaluates `reset:POOL` on its own.

## Delegated decisions

`pod record --delegated KIND --card REF` (`one-more-round`, `split`, or `scope` with `--scope TEXT`) runs `authorization_verifier` (`pod-authorization/v1`, `action: "delegated"`) under the objective and Run locks. `one-more-round` and `split` require a pending `review_cap` decision (after the re-scope and any automatic round are used or given up via `--auto-round-not-allowed` / `--nothing-to-cut`); `one-more-round` and `scope` clear counted failures, while `split` answers the cap until a subsequent `scope` fact carries out the split. Card identity is local to the objective (exact replay is idempotent; reuse with another answer refuses with `delegation_used`). A delegated answer grants no merge or standing authorization, waiver or seat closure. A later `pod record --decision TEXT --words WORDS` supersedes earlier delegated answers (`tests/core/test_delegated.py`).

## Contracts for external tools and project rules

- **Authorization verifier (`pod-authorization/v1`).** When `authorization_verifier` is configured, Pod sends one JSON object on stdin (`action`: `merge`, `drop-orphan`, `delegated`, or lead handoff). The host program owns its own verification: for `drop-orphan`, it must verify the current caller against its own repository lead authority; for `delegated`, it owns card eligibility, the recommended option and the active away window. Within 60 seconds it must exit 0 and return one JSON object echoing every request field plus `"verified": true` (and `window: {id, started_at, start_words}` for `delegated`, with ISO 8601 + timezone `started_at`). Any missing verifier, nonzero exit, timeout, malformed reply or field mismatch refuses (`delegation_unverified` for delegated; not authorized otherwise) and appends nothing.
- **Project rules (`.pod/config.yaml`, `schema: pod-project/v1`, read from the target branch).** Hand-edited keys: `review` (`required` or `none`), `final_tree_review` (`true` requires passing review at exact final tree), `merge_method` (`merge`, `squash` or `rebase`), `required_checks` (list; default GitHub's required checks), `ready_check` (command <300 chars; must exit 0 via `pod record --check` on the candidate tree), `review_risk` (command <300 chars), and `gate_status` (optional target branch name).
  - **`review_risk`** runs in the worktree with `POD_BASE` and `POD_COMMIT`, must only read, and must print `review-deep` or `review-fast` and exit 0 within 60 seconds (any other output, exit, timeout or unreadable file means `review-deep`). A change cannot judge itself: any repository-hosted risk list or script must be read from `POD_BASE` (e.g. `git show "$POD_BASE:..."`), never from the working tree.
  - **`gate_status`** is off by default. Enable it in `.pod/config.yaml` before requiring the `"Pod gate"` commit status on that branch in GitHub, and disable the GitHub branch-protection rule first when turning it off or when the gate cannot run (only the owner changing GitHub branch protection is the way out, never an agent; the gate stops mistakes and shortcuts, not intent). Only delivery to that exact target publishes `success`; owed withdrawals retry on subsequent `deliver` and `drop`.
- **Downstream daemons & tab naming.** Pod names only the workers it dispatches, once, from a default or Pod-supplied title, and never touches role or coordinator tabs. Downstream daemons identify Pod dispatches by `--task-title` starting with `[<objective>:<ident>]` and derived `orca.request_id` / `orca.task_request_id`.
- **JSON reader rules.** Readers must check `schema` and fail closed on an unknown or missing schema. In `pod-objectives/v1`, rows with `problem` omit `assignment_records` and `events`. Absent keys differ from empty lists: `coordinator_refusals`, `pending_decisions`, `decisions` and single-objective `waits` are always present (possibly `[]`), whereas `--all` `waits` and `findings_closed_earlier` appear only when non-empty, and `browser_scope` is `none` or unlinked until the dispatch id joins the row.

## Interfaces other programs may rely on

| Interface | Contract | Test |
| --- | --- | --- |
| `pod status --json` | Single-objective JSON (`assignment_records`, `review_rounds`, `waits`, `coordinator_refusals`, `pending_decisions`, `decisions`) | `tests/core/test_cli.py`, `tests/core/test_delegated.py`, `tests/core/test_wait.py`, `tests/core/test_coordinator_refusal.py` |
| `pod status --all --json` | `pod-objectives/v1` (open objectives, `unaccepted` with `browser_scope`, `assignment_records`, `waits`, `coordinator_refusals`) | `tests/core/test_cli.py`, `tests/core/test_wait.py`, `tests/core/test_coordinator_refusal.py` |
| `pod status --all --landed --json` | `pod-landed/v1` (open objectives whose own recorded work is on target) | `tests/core/test_ending.py` |
| `pod status --results --json` | `pod-results/v1` (per-model review outcomes from local logs) | `tests/core/test_results.py` |
| `pod deliver --check` | Check-only gate verdict (`pass`, `authorized`) without merging or publishing | `tests/core/test_gate.py` |
| `pod config --json` | Preferences and `capabilities.folder_no_delivery` | `tests/core/test_cli.py`, `tests/core/test_folder.py` |
| `pod models --json` | `pod-routing/v1` routing export, `base_profiles`, `overlays`, `temporary` | `tests/models/test_cli.py`, `tests/core/test_overlays.py` |
| `pod models status --json` | `schema`, `registry` (`models`, `routes`), and `preferences` | `tests/models/test_cli.py`, `tests/models/test_registry.py` |
| `authorization_verifier` | `pod-authorization/v1` (`merge`, `drop-orphan`, `delegated`, lead handoff) | `tests/core/test_gate.py`, `tests/core/test_owner.py`, `tests/core/test_delegated.py` |
| `.pod/config.yaml` | `pod-project/v1` (`review`, `final_tree_review`, `merge_method`, `required_checks`, `ready_check`, `review_risk`, `gate_status`) | `tests/core/test_first_review.py`, `tests/core/test_ready_check.py`, `tests/core/test_gate.py` |
