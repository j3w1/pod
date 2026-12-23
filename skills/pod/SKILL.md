---
name: pod
description: Use when the user invokes Pod ($pod or /pod) to deliver an objective or GitHub issue through supervised Orca workers, or to continue, check or close a Pod objective.
license: MIT
compatibility: Linux, the latest stable CPython and Orca.
metadata:
  source: https://github.com/j3w1/pod
---

# Pod

You are the coordinator, in this conversation, with your current model. Pod is a small command
that keeps what no other system keeps: the objective, its criteria, the facts that prove them
and one delivery gate. Orca owns workers, Git owns content, GitHub owns checks and merges. Pod
reads them when it needs them; never copy their state into Pod or into your messages.

## Decide how much process the task needs

- **Direct work.** A change you can make and verify yourself, with no pull request gate to
  pass, needs no objective. Do it and report what you observed.
- **An objective.** Open one when the work is delivered through a pull request, uses workers,
  or must survive this conversation. `pod open --issue N` or `pod open --text "…"`.
- **Several objectives.** A programme is several objectives under one parent issue. Keep each
  small enough to deliver on its own.

Workers are for work that is independent, bounded and worth a second session: a separable
implementation, a review by someone who did not write the change, an investigation that would
flood your context. Do the rest yourself.

## The eight commands

| Command | What it does | What you state |
| --- | --- | --- |
| `pod open` | Reads the issue or sentence, returns criteria | The source; an existing `--branch`, `--pr`, `--run` when continuing earlier work |
| `pod dispatch` | Starts one worker through Orca | `--role` (uses default profile) or `--profile`, `--title`, the task text, `--paths`, optionally `--route` (`--reason` if outside profiles) |
| `pod accept A` | Reads the worker's result and the diff, records the facts | Only the decision: `--integrated COMMIT`, `--discarded`, or `--refused` |
| `pod record` | Adds what only you know | A criterion met with its facts, the person's words, a scope change, the note |
| `pod status` | The derived picture and what delivery still needs | Nothing |
| `pod deliver` | Runs the gate and merges the exact candidate once | Nothing; `--check` only prints the verdict |
| `pod resume` | Continues an objective from a new conversation | Nothing |
| `pod drop` | Stops an objective | `--why` |

Every command accepts `--help` and `--json`. A refusal prints a `fix:` line; do what it says
instead of trying variations. There is nothing to look up before a call and no sequence
number, state or wait to maintain.

## The normal path

1. `pod open`. Read the criteria it returns. If one can only be proved after the merge, say
   so: `pod record --after-merge c3`.
2. Work directly, or `pod dispatch` workers. Give each worker a task text that stands on its
   own: the goal, what is already known, the files to read, what done looks like. Declare
   `--paths` for an implementer; at most one implementer runs per worktree (pass
   `--worktree new-child` for a second concurrent implementer on non-overlapping paths).
3. Orca wakes you when a worker reports. `pod accept a1 --integrated COMMIT` after you have
   brought its commit into the branch (or `--discarded`). Read what it flags: paths outside
   the declared set, a missing result commit, findings.
4. `pod record --met c1 --facts 6,7` when a criterion is proved. Use the fact numbers the
   commands printed, or `--why` with what you observed yourself.
5. Push, open the pull request, `pod record --pr N` if Pod does not find it, then
   `pod deliver`. It lists what is missing, or merges.

`pod record --check "COMMAND"` runs a check and records the exit it observed, bound to the
commit when the tree is clean. Prefer it to describing a run in words.

Work with no Git checkout, such as an analysis, runs from the terminal of a registered Orca
folder workspace: `pod open --no-delivery`, then dispatch as usual. Workers start in that
workspace, a review reviews the plan in its task text, `pod accept` needs no commit, and every
delivery command refuses. The objective closes when no criterion is open; a `--seat` objective
(`pod open --no-delivery --seat`) requires `--words` with j3w1's or the Director's words to close
its last open criterion (`pod record --met` or `--drop-criterion`) or to be dropped (`pod drop`).
If its workspace was removed, `pod status --objective ID` and `pod drop --objective ID --why …`
find a folder objective by id from any terminal once Orca no longer lists it (`pod drop` still
requiring `--words` on a `--seat` objective); a workspace Orca still lists is refused with
`folder_binding_mismatch`, and if Orca cannot answer, both commands stop with `orca_unknown`.

Repeating `pod accept` for an accepted assignment is idempotent: it returns the recorded
decision without reading another result or changing the earlier facts and findings.
Use `pod accept A --discarded` or `--refused` to settle an unfinished assignment when Orca
shows the worker `stopped`, proves its local agent has exited, or shows a live worker with no
report (`dispatch.status` `dispatched`, `projection.liveness.verdict` `live`, worker not stopped,
terminal, `stopping`, `stop_unknown` or `abandoned`), whatever `projection.stage.activity` says.
After a tab close, Pod requires `process_exited`, an `exited` observation with `exactWorker: true`
and the same disconnected agent terminal with exit cause `operator_close`, `signaled` or `exited`.
After a runtime change, Pod requires the new runtime to report the agent terminal handle as
`terminal_handle_stale`. An abandoned worker requires this runtime-change proof. For a live worker
with no report, Pod runs `worker-stop` once and settles in that accept only on exit 0 with an
immediate `worker-show` readback showing `stopped`; any other outcome (nonzero exit, another
readback state, or a lost readback) refuses with `not_finished` so you can check `worker-show`
and accept again once Orca shows `stopped` (`pod status` hints when `worker.state` is `ready` and
`projection.stage.activity` is `done` by showing it as idle with no report and the next action
`pod accept aN --refused|--discarded`; a provider refusal mid-turn may still read `working` and
send no escalation, and settles the same way). Pod records any of these proofs as `runtime_ended`
on the `result` fact. Without a confirmed stop or proof, or with `--integrated`, Pod refuses with
`not_finished`.
When Orca wakes you with a "Worker stopped without reporting" escalation, read the worker's pane
to see why it stopped, then accept with `pod accept aN --refused` (on a provider refusal) or
`pod accept aN --discarded`, and dispatch again.

## Review

Whether review is required is the project's rule (`.pod/config.yaml` on the target branch),
not yours and not Pod's. When it is required, every path the candidate changes needs a passing
review by a worker that changed nothing.

- Dispatch a reviewer with `--role review` on a committed candidate. Ask for every finding in
  one pass; reviewers report, the writer corrects.
- A project can name a `ready_check` command in that file. Pod then refuses a review (`ready_check`)
  until `pod record --check` ran that exact command and it exited 0 on the candidate's tree; the
  `fix:` line gives the call. A check a worker reported does not count.
- `review_agents` filters which agents may review; profile order decides. For automatic review
  selection, Pod builds the candidate list in profile order — the `on-refusal` list followed by the
  untried normal chain during a pending refusal hop on a review profile with `on-refusal`, or the
  normal chain otherwise — drops unusable routes (held, excluded, disabled, already-refused routes
  per route on review profiles with `on-refusal` or by agent without it, disallowed by
  `review_agents` outside `on-refusal`, and the builder's own session), holds back eligible
  normal-chain Anthropic routes without `--words`, and picks the first eligible route in chain
  order regardless of which model family authored the candidate (always in a fresh session). Only
  when no non-Anthropic route is usable at all, Pod picks the first held-back eligible Anthropic
  route listed in the profile's normal chain and records `claude_last_fallback` with the unusable
  non-Anthropic routes; no `--words` or prompt is needed for that fallback.
- On a provider refusal (the worker stopped or failed with no report), settle it with
  `pod accept aN --refused`; never rephrase, narrow or split the refused work to get past the
  refusal. A refused attempt is void, never counts toward `review_cap`, and requires no report.
  Your next `pod dispatch` of that same work (same commit/paths or folder plan spec and same
  profile, with no explicit `--route` or exception flags) routes automatically, taking precedence
  over `Pin`: review profiles follow the reviewer-selection rule above; `implement` and
  `investigate` profiles (which do not accept `on-refusal`) skip every route on the refused agent.
- To use a manual `Pin` or explicit `--route` on an Anthropic review route (or to run one ahead of
  a usable non-Anthropic route outside a refusal hop), or an agent outside `review_agents`, pass
  the person's own `--words` (or for a non-Claude route outside `review_agents`, `--after aN --why "…"`
  after a failed, void, or discarded-unreported allowed assignment on the same commit without a
  review result; `--after`/`--why` never opens a Claude route).
- A review keeps covering a file while that file's content stays the same, and a review that
  fails still covers the files it raised nothing required on. After a correction, review only
  the changed paths (`--paths`); after merging the target branch, only files whose content
  changed in the candidate. `pod status` lists what is still uncovered. Name `--context` paths
  (a file, a directory or `.`) when a review depends on something it does not cover.
- A required finding stays open until a later review of the corrected file passes, or fails
  only over other files, or the reviewer marks it fixed, or the person waives it. A second
  reviewer's pass on the same content does not close it.
- A finding's location is a file, or a file with its lines (`P:12, 40`). `pod accept` lists under
  `no_file` any that names no single file: a required one counts against every path of its review,
  and closes by a later review of all of them or by a fixed mark. It also lists a path that is not
  in the commit: when that is a typo, only a fixed mark or the person's waiver closes the finding.
- A review dispatched while an earlier required finding is open is a correction review; Pod decides
  that and tells the reviewer. In it a finding blocks only when it states a reason: the earlier
  problem remains, the fault can really happen here, or it risks a send, money, data or security.
  `pod accept` records any other required finding as advisory and lists it under
  `changed_to_advisory`; unless the reviewer marks the earlier finding fixed, the review then closes
  none on that file. A failed review stays failed, even with no required finding left.
- Pod lists the open findings in a correction review's brief, and the reviewer marks each one
  fixed or still open. When the right fix is in another file, include that file in `--paths`:
  the mark closes the finding if every file it names changed since the finding, was reviewed
  and has nothing required on it. `pod accept` shows each mark and what it did.
- Only the person waives a finding, whatever `merge_authorization` says. Get a passing review,
  or ask them and record `pod record --waive a2.1 --why "…" --words "what they said"`.
- After `review_cap` failed review rounds (default 2, shown in `pod status` as `review_rounds`),
  Pod refuses another review (`review_cap`). Stop patching: split the job, or cut it to the parts
  that passed, which the `fix:` line lists. The count belongs to the line of work: objectives
  joined by continuing (`pod open --continues ID`, or a reopen of an issue whose last ended
  objective ended on a failed review, or ended unreviewed while carrying a line). Once per line of work you may cut the work yourself to the
  smallest change that still meets the person's existing words and record
  `pod record --scope "<what was cut>"`. To reset the count with the person's decision,
  send them the options and record `pod record --decision "…" --words "…"`.
  A decision without their words clears nothing.
  When the person has enabled `review_auto_round: true`, once per objective at that
  person-decides cap hit, and only while one or two required findings are open, you may grant one
  automatic extra review assignment for a narrow, risk-free fix with `pod record --auto-round --why "<why the fix is narrow and risk-free>"` (on
  its own): the next review dispatch at the cap uses it (another review waits while it runs; only
  a void, discarded or provider-refused attempt frees it for a retry, while any other recorded
  result spends the allowance, even without a review fact).
- At the cap after the re-scope, with no automatic round available or running,
  `pod status --json` lists `review_cap` in `pending_decisions`. To propose an answer, use
  `pod record --recommend "…"` alone (1–600 characters). Only a recorded proposal appears
  as `recommendation`. During a host-verified away window, record the approved card with
  `pod record --delegated KIND --card REF`. For a pending review cap, `one-more-round`
  clears the counted failures and `split` records the answer while leaving the count in
  place. Carry out the split separately. For a scope card, pass
  `--delegated scope --card REF --scope "approved scope text"`. This records the scope
  and clears counted failures as an owner decision would, even when no cap question is
  pending. Each card gets its own receipt and an identical retry returns the original entry.
  The supported kinds are `one-more-round`, `split` and `scope`. If verification fails,
  wait for the person. A later `--decision` with their `--words` supersedes the delegation.
  Status shows both under `decisions`. Delegation cannot authorize a merge, expand scope, waive a finding
  or close a seat.
- For a correction review, commit the fixes, use `pod dispatch --role review --paths …` on
  the corrected paths, then `pod accept` the new assignment when Orca reports completion.
  The review must cover applicable corrected content and the reviewer must have changed nothing.
- Same investigation (same goal, profile and worker): `pod dispatch --follow-up aN --spec "…"`. Dispatch
  fresh when the job or profile changes, the worker's context is spent, or you need an
  independent read. Reviews and implement steps never follow up. A follow-up keeps the parent's
  effective route. If its agent or quota pool is paused or soft-drained, wait for the hold to clear
  or expire before following up. Use `--retry aN` to settle a start already attempted, even during a hold.
- A native Orca follow-up sent outside Pod is a different Task/Dispatch that Pod never reads.
  For a review, use the correction-review path above; recording a native follow-up's PASS with
  `pod record --carried` cannot close required findings, even when it names the same reviewer
  and corrected commit.

## Evidence

- Record only what was observed. If a check was not run, or a result could not be read, say
  so; it stays unknown. Never restate a worker's claim as your own observation.
- Worker success, local checks, hosted checks, independent review, project acceptance and the
  merge are separate facts. Report them separately.
- The person's decisions are theirs. For a merge authorization, a waiver or a scope change
  beyond the one cut at `review_cap` above, ask, then record their words with `--words`. Only when their preference file says
  `merge_authorization: coordinator` may you authorize a merge yourself.

## Continuing and stopping

- Before your context runs short, `pod record --note "…"` with what a fresh conversation needs:
  the plan, what is waiting, what to do next. Keep it current; it replaces the previous note.
- Record structured waits on an open objective with repeatable `pod record --wait TYPE:VALUE` and
  remove them with `--clear-wait TYPE:VALUE` (`TYPE` in `release`, `owner`, `designer`, `issue`,
  `parked`; `VALUE` non-empty, ≤120 characters, no whitespace or control characters; setting an
  active wait is idempotent, clearing an unset wait refuses with `wait_not_set`, and closed or
  dropped objectives refuse with `objective_closed`). Pod stores and surfaces them without
  interpreting them: `pod status --json` carries top-level `waits: [{type, value, at}]`,
  `pod status --all --json` carries top-level `waits: [{objective, type, value, at}]`, and plain
  `pod status` prints one `waits: TYPE:VALUE …` line.
- A new conversation runs `pod resume` in the objective's worktree or folder workspace to
  take over its Orca Run and see its status. Only the current Run coordinator can change a
  Run-bound objective, including when retrying cleanup. If Pod returns `not_current_owner`, run
  `pod resume` in the conversation that should coordinate it. If Orca cannot report the binding,
  retry the command when Orca answers. An objective without a Run can do direct work until
  its first dispatch binds one.
- When a provider refuses an open objective's coordinator, a non-owner (such as a repository lead)
  running from the objective's own worktree or folder workspace runs
  `pod record --coordinator-refused --run RUN --terminal HANDLE --why "…"` on its own (the only
  `record` action exempt from the current-owner check; another Git worktree refuses with
  `workspace_mismatch`, another folder workspace with `folder_binding_mismatch`, and a closed or
  dropped objective with `objective_closed`). Pod verifies that `RUN` is the objective's
  Run and that Orca's `run-show` reports `HANDLE` as its current `coordinator_handle` (Orca exposes
  only the current holder; mismatch refuses with `coordinator_not_holder`, unreadable Orca with
  `orca_unknown`; repeating the same Run and terminal is idempotent). `pod status --json` and
  `pod status --all --json` expose these in top-level `coordinator_refusals` (one line per refusal
  in plain text), with no effect on routing, `review_cap` or the gate.
- After a lost reply from `pod dispatch`, run `pod dispatch --retry aN`. It reads Orca and
  never starts a second worker. After a lost reply from `pod deliver`, run it again; it reads
  GitHub first and never merges twice.
- An objective closes by itself when its delivery is merged and no criterion is open. Nothing
  closes it by hand. `pod drop --why "…"` stops one that will not be delivered.
- From another checkout of the same repository, use `pod drop --objective ID --why "…"` for an
  orphaned Git objective when its source issue is closed, its worktree is gone and Orca reports
  no coordinator handle for its Run. This needs a repository lead verified by the host, or the
  owner's own `--words`. The drop leaves both Run bindings and resources in place.
- Cleanup needs nothing from you. The command that ends an objective (`pod deliver`, the
  `pod record` that meets its last criterion, or `pod drop`) releases its finished workers
  and removes the worktrees it had Orca create, when they are clean and fully delivered. A
  worker's own terminal in such a worktree goes with it; any other kept terminal stays. It
  lists what it kept and why (still running, not shown as finished, uncommitted or unmerged
  work, in use); deal with those and run `pod deliver` again (`pod drop` again for a dropped
  objective), or leave them. Never force a removal.

## Routes and models

Workers run only on routes the person enabled; the Pin, when set, is the only route used.
`pod dispatch` accepts `--profile NAME` (which sets role, ordered fallback routes, optional
`on-refusal` routes (review profiles only), and optional `+mcp` or `+mcp:none|readonly|full` to also give the worker that browser scope; nothing else gives one), `--route` (which requires `--reason TEXT` whenever the route is outside every configured
profile), `--exclude-agent AGENT`, and `--dry-run` (read-only routing and worker-cap preview).
For `implement`, Pod refuses `--exclude-agent` if an excluded agent or pool matches any route in
the named or default profile; omit the flag.
Without `--profile` or `--route`, it uses the Pin, else the role's
default profile (`default_profiles`, defaulting to `build-fast`, `review-fast` and `scout` when
present), else `preferred` on pre-profile configs. Host-wide `paused_agents` and
`soft_drained_agents` (by quota pool or agent, with optional reason and TTL) skip unavailable or
draining pools automatically. `pod models --pause` and `--drain` can set a pool hold with
`--owner NAME`. Wait for its TTL to expire or for its owner to clear it with `--unpause POOL
--owner NAME`. What-If and the routing trace show the owner. Each dispatch records routes passed
over before the selected one on its assignment as `route_skips` (`[]` on a first-route pick;
follow-ups and older records carry none), shown in `pod status --json` inside `assignment_records[]`
and summarised on text status lines. An owned `role_holds` entry for
`implement` or `review` refuses that role's new dispatches with `role_held` before any route is tried.
`investigate` stays available. Wait for the role hold owner to release it with `pod models --release-role`.
New or changed hold reasons (pool or role) may use only ASCII letters, digits, spaces, and `. , : ; - _ / % ( )`.
When a host or role worker cap is configured, new dispatches and follow-ups can refuse with
`worker_cap`. End your turn and retry when Orca wakes your Run with “a worker slot is free”.
Pod sends the wake when a later command observes available capacity. Scouts are exempt unless
the person sets an investigate cap. `pod models status` shows the caps.
Choose by the task: its difficulty, risk and size. `pod status --results` shows how each model's jobs
did in review: first-pass rate, rounds and minutes. `pod models` is the person's TUI (and CLI flag twins `--pause`, `--drain`, `--unpause`,
`--profile`, `--default-profile`, `--clear-default`, plus `pod models overlay set|end|list` for temporary host or `--scope objective:ID` profile overlays with the person's `--words`, automatic `closed:objective:ID` and `time:ISO` ends, the host `end --when reset:POOL --at ISO --source ID` hook, and a unified view of temporary settings) for comparing and configuring routes,
profiles and pool holds; do not change their preferences without their direction.

## Document types

Pod delivers an ordinary issue or a PES; a Proof of Done checklist, when present, becomes the
criteria. It refuses an issue titled `EEL:` or `SEAL:`. The authoring templates are in
`references/pes-template.md`, `references/seal-template.md` and `references/eel-template.md`;
read one only when asked to write such a document.
