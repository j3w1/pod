---
name: pod
description: Use when the user invokes Pod ($pod or /pod) to deliver an objective or GitHub issue through supervised Orca workers, or to continue, check or close a Pod objective.
license: MIT
compatibility: Linux, the latest stable CPython and Orca.
metadata:
  source: https://github.com/j3w1/pod
---

# Pod

You run this job in this conversation, with your current model. Pod keeps the objective, its
criteria, its proof facts and one delivery gate; Orca owns workers, Git owns content and GitHub
owns checks and merges, so never copy their state into Pod.

- Do direct work with no objective when no pull request gate is needed, and report what you observed.
- Open an objective for pull-request work, workers or multi-turn work; a programme is several small
  objectives under one parent issue.
- Use workers only for independent, bounded work worth a second session; do the rest yourself.
- Once a worker's finished part is accepted, whoever holds the objective corrects it; there is no
  new worker per correction.

| Command | What it does |
| --- | --- |
| `pod open --issue N` or `pod open --text "…"` | Opens an objective and returns its criteria |
| `pod dispatch --role R --title "…" --spec "…" --paths A` | Starts one worker (`--profile` sets role and routes) |
| `pod accept a1 --integrated COMMIT` | Records a worker's result (`--discarded`, `--refused`) |
| `pod record --met c1 --facts 6,7` | Records criteria, `--check`, `--why`, `--note`, `--wait`, `--words` |
| `pod status` | Shows the derived picture, open findings and what delivery needs |
| `pod deliver` | Runs the gate and merges the exact candidate once; `--check` only prints the verdict |
| `pod resume` | Continues an objective from a new conversation |
| `pod drop --why "…"` | Stops an objective that will not be delivered |

`pod COMMAND --help` holds flags and rare cases. Replies end with `now` and refusals print `fix:`;
follow `fix:` instead of trying variations.

## Normal path

- Start with `pod open`; mark post-merge criteria with `pod record --after-merge c1`.
- Choose a worker's `--profile` by the task's difficulty, risk and size.
- Give each worker standalone task text: the goal, what is known, which files to read and what done looks like.
- Give a writing worker its `--paths`; one runs per worktree, and a second needs other paths and `--worktree new-child`.
- End your turn so Orca wakes you, integrate its commit, run `pod accept` and read what it flags.
- When a worker stops without reporting, read its pane and see `pod accept --help`.
- Commit before `pod record --check "COMMAND"` so the exit counts for that commit; prove criteria with `pod record --met`, then push, open the pull request and run `pod deliver`.

## Review

- Keep a job to five changed files. When review is required, every changed path needs a passing review by a worker that changed nothing.
- Ask that worker for every finding in one pass without repairs, then fix them together.
- Reviews keep covering unchanged files: commit fixes and review only changed paths (`pod dispatch --role review --paths A`), plus any other file a fix touched.
- Name `--context` paths when a review depends on something it does not cover.
- A required finding closes only when a review of the corrected file passes or marks it fixed, or the person waives it; unchanged content does not close it.
- Never rephrase, narrow or split work to get past a provider refusal: run `pod accept a1 --refused` and dispatch the same work again without `--route`.

## Evidence, decisions and stopping

- Record only what you observed; an unread or unrun check stays unknown, and never restate a worker's claim as your own.
- Report worker success, local checks, hosted checks, independent review, project acceptance and the merge separately.
- Only the person waives a finding, whatever `merge_authorization` says (`pod record --waive a2.1 --why "…" --words "…"`).
- Only `merge_authorization: coordinator` lets you authorize a merge yourself; otherwise ask and record `--words`.
- A scope change, or a route or review worker the preferences do not allow, takes the person's `--words`. The one scope cut you may make yourself is the one the `review_cap` refusal offers.
- The preferences (`pod models`, `pod config edit`) are the person's; do not change them without their direction.
- Keep `pod record --note "…"` current (`--wait` and `--clear-wait` as needed) for `pod resume`.
- Leave the issue's text and boxes alone while open and put notes in a comment, because edits to the text keep the issue open.
- Never force-remove kept worktrees when an objective ends, and end work landed outside `pod deliver` with `pod drop`.
- Read `references/pes-template.md`, `references/seal-template.md` or `references/eel-template.md` only when asked to write one.
