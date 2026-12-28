---
name: pod
description: Use when the user invokes Pod ($pod or /pod) to deliver an objective or GitHub issue through supervised Orca workers, or to continue, check or close a Pod objective.
license: MIT
compatibility: Linux, the latest stable CPython and Orca.
metadata:
  source: https://github.com/j3w1/pod
---

# Pod

You are the coordinator, in this conversation, with your current model. Pod keeps what no other
system keeps: the objective, its criteria, the facts that prove them and one delivery gate. Orca
owns workers, Git owns content, GitHub owns checks and merges. Never copy their state into Pod.

## Decide how much process the task needs

- **Direct work.** A change you can make and verify yourself, with no pull request gate, needs no
  objective. Do it and report what you observed.
- **An objective.** Open one when the work goes through a pull request, uses workers or must
  survive this conversation. A programme is several small objectives under one parent issue.
- **Workers** are for work that is independent, bounded and worth a second session: a separable
  implementation, an independent review, an investigation that would flood your context. Do the
  rest yourself.

## The eight commands

| Command | What it does |
| --- | --- |
| `pod open --issue N` or `--text "…"` | Returns the criteria |
| `pod dispatch` | Starts one worker: `--role` or `--profile`, `--title`, `--spec` or `--spec-file`, `--paths` |
| `pod accept aN` | Reads the worker's result and records your decision |
| `pod record` | Adds what only you know: a criterion met, a check, the person's words, the note, a wait |
| `pod status` | The derived picture, the open findings and what delivery still needs |
| `pod deliver` | Runs the gate and merges the exact candidate once; `--check` only prints the verdict |
| `pod resume` | Continues an objective from a new conversation |
| `pod drop --why "…"` | Stops an objective that will not be delivered |

`pod COMMAND --help` holds the flags and the rare cases. Replies end with `now`: the state and
next steps. A refusal prints a `fix:` line with the whole next step. Do that instead of trying
variations.

## The normal path

1. `pod open`. If a criterion can only be proved after the merge, say so:
   `pod record --after-merge c3`.
2. Work directly, or dispatch workers. A task text stands on its own: the goal, what is known, the
   files to read, what done looks like. Give an implementer its `--paths`. One implementer runs per
   worktree; a second one needs other paths and `--worktree new-child`.
3. End your turn. Orca wakes you when a worker reports. Bring its commit into your branch, then
   `pod accept a1 --integrated COMMIT`, or `--discarded`. Read what it flags.
4. `pod record --met c1 --facts 6,7`, with the fact numbers the commands printed, or `--why` with
   what you observed. `pod record --check "COMMAND"` runs a check and records its exit; commit
   first, so that it counts for that commit.
5. Push, open the pull request, then `pod deliver`. It lists what is missing, or merges. After a
   lost reply run it again; it never merges twice.

When a worker stops without reporting, read its pane to see why, then settle it:
`pod accept aN --refused` when its provider refused the work, `--discarded` otherwise. Then
dispatch again.

After a lost reply, `pod dispatch --retry aN` never starts a second worker. The next step of the
same investigation is `pod dispatch --follow-up aN --spec "…"`.
Reviews and implement steps always start fresh.

Work with no Git checkout, such as an analysis, runs from the terminal of an Orca folder
workspace: `pod open --no-delivery`, then dispatch as usual. A review there reviews the plan in its
task text. The objective closes when no criterion is open.

## Review

The project decides whether review is required (`.pod/config.yaml` on the target branch). Then
every changed path needs a passing review by a worker that changed nothing.

- Keep a job to five changed files. Above that its first review needs a `--reason`.
- Commit the candidate and run the project's `ready_check`, if it names one, with
  `pod record --check`. Then dispatch with `--role review`. Ask for every finding in one pass
  (collect mode): the reviewer reports all and repairs nothing; you correct them together.
- A review keeps covering a file while its content stays the same. After corrections, commit and
  review only the changed paths (`--paths`). When a fix is in another file than the finding,
  include that file. `pod status` lists what is uncovered.
- Name `--context` paths when a review depends on something it does not cover.
- A required finding closes when a later review of the corrected file passes, or the reviewer
  marks it fixed. A second opinion on unchanged content does not close it. A delivered fix stays
  closed while the job leaves the file alone. Pod compares whole files, so a fault that returns
  inside an otherwise new version of the file is for the review of the job that brings it back.
  Pod also misses a fault this job put back when that commit's review was recorded before the finding.
  In a correction review a finding blocks only when it states a reason, and Pod tells the reviewer
  which reasons count.
- `pod accept` lists under `no_file` a finding whose location names no single file: it counts
  against every path of its review until a later review covers them all or marks it fixed. It also
  lists a path that is not in the commit: if mistyped, only a fixed mark or the person's waiver
  closes that finding.
- Only the person waives a finding, whatever `merge_authorization` says:
  `pod record --waive a2.1 --why "…" --words "what they said"`.
- A provider's refusal is no review round. Settle it with `pod accept aN --refused` and dispatch the
  same work again, without `--route`: Pod passes over what refused, for any role. Never rephrase,
  narrow or split the work to get past a refusal.
- After `review_cap` failed rounds (default 2) Pod refuses another review, unless the newest one
  passed and left nothing open. With `review_auto_round` on, `pod record --auto-round --why "…"`
  allows one extra round per line of work; otherwise stop patching and split the job, cut it to
  the parts that passed, or ask the person. The `fix:` line lists those parts and each way on.
- Reviewers come from the profile, in its order. Naming one the preferences do not allow, or an
  Anthropic route ahead of the others, takes the person's own `--words`.

## Evidence

- Record only what was observed. A check that was not run or a result you could not read stays
  unknown. Never restate a worker's claim as your own observation.
- Worker success, local checks, hosted checks, independent review, project acceptance and the
  merge are separate facts. Report them separately.
- The person's decisions are theirs. For a merge authorization, a waiver or a change of scope, ask,
  then record their words with `--words`. The one cut you may make yourself is the one the
  `review_cap` refusal offers. Only `merge_authorization: coordinator` in their
  preferences lets you authorize a merge yourself.

## Continuing and stopping

- Keep `pod record --note "…"` current for a fresh conversation: plan, waits and next step. It
  replaces the previous note; name waits in the same call (`--wait TYPE:VALUE`, later
  `--clear-wait TYPE:VALUE`).
- A new conversation runs `pod resume` in the worktree or folder; only its Orca Run's current
  coordinator can change the objective.
- An objective closes once merged with no open criterion. Ending it releases finished workers and
  removes clean, delivered worktrees Orca made; handle any kept ones and rerun, or leave them,
  never forcing removal.
- Leave the issue's text and boxes alone while open: Pod ticks each proved criterion and comments
  its evidence from `--why` or the facts. A box that is no criterion may be ticked without adding
  words; put notes in a comment, because words added to the text keep the issue open.
- With `close_out` on, Pod locks the folder while open; once on the target, it closes the issue
  and, when no other objective is open there, deletes the GitHub branch and unlocks the folder.
  With a next job for the same folder, open it before the last one ends: the folder stays locked
  and its branch stays, and `--objective` names which one while both are open. Without a next job,
  let it end. An unreadable target leaves everything in place. Otherwise the branch, issue and
  each folder finish independently. If a step fails, follow `next` with
  `pod record --finish --objective ID` from any checkout of the repository, even without the
  original coordinator. This only retries a closed or dropped job. `pod status --all --landed`
  lists leftover Pod locks and open jobs that landed elsewhere. End those jobs with `pod drop`.

## Routes and models

Workers run only on routes the person enabled, and only on the Pin when one is set. Choose the
profile by the task's difficulty, risk and size. Without one Pod uses the role's default, or for a
review what the project's `review_risk` command answers. Delivery requires `review-deep` or an
explicit route the person named with `--words` when the command says deep, fails or gives an
unknown answer, or the rules cannot be read. Delivery skips the command when deep review already
covers every changed path.
`--dry-run` previews the route. Pod skips paused routes by itself. When every worker slot is
taken, end your turn; Orca wakes you when one is free.
`pod models` is the person's: do not change their preferences without their direction.

## Document types

Pod delivers an ordinary issue or a PES, and refuses an issue titled `EEL:` or `SEAL:`. Read
`references/pes-template.md`, `references/seal-template.md` or `references/eel-template.md` only
when asked to write such a document.
