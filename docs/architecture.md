# Pod architecture

This document describes Pod's design. Command help and the tests are the contract for behaviour, and
[Pod's Enduring Design Principles](design-principles.md) constrain every change.

## Who owns what

| Owner | Owns | Pod's relation |
| --- | --- | --- |
| Pod | Objective, criteria, facts, the gate, route preferences, worker-cap retry requests | Authoritative |
| Orca | Runs and who coordinates them, Tasks, Dispatches, workers, messages, worktrees, request deduplication | Stores ids, reads at use, starts workers only through Orca |
| Git | Commits, trees, blobs, changed paths, ancestry | Reads, never copies |
| GitHub | Pull requests, required checks, merge state, issue text | Reads, optionally publishes the gate status, merges and updates the issue |
| Host | Worktree admission and cleanup, process liveness, names, questions and consent delivery | Offers one list read; calls the host's verifier when one is configured |
| Project | Whether review is required, the merge method, required checks | Reads at the gate, from the target branch |

Dependencies point one way. Nothing Pod needs in order to finish waits on a system that waits
on Pod.

## The five concepts

| Concept | Content |
| --- | --- |
| Objective | Source (issue reference and body digest, or a sentence), target branch, worktree, branch, Orca Run, pull request, one continuation note |
| Criterion | Text and `open`, `met` (with fact numbers or what was observed) or `dropped` (with why). One that can only be proved after a merge is marked so |
| Assignment | Orca Task and Dispatch ids, the digest of the frozen packet, role, declared paths, base commit, requested route, review exception when used |
| Fact | Immutable: a worker result, check, review with findings, CI readback, authorization, waiver, scope change, decision, takeover. Names its commit and tree where it has one |
| Effect | The intent and the read-back outcome of a merge, a gate status withdrawal, an issue update or a cleanup |

**Storage.** One append-only file per objective at
`<state home>/objectives/<repository>/<objective>.jsonl`, one JSON entry per line, written
under a file lock (`skills/pod/log.py`). State is a fold over the file
(`skills/pod/state.py`). An append names the length it read, so a writer with an older view is
refused. A partial last line was never an entry and is ignored. There is no caller-supplied
sequence, no limit on entries and no snapshot. Records written by 0.21 live beside this
directory, are never read by the core and are never modified.

**Closure is derived.** An objective is closed when no criterion is open and every delivery it
opened is merged (or it was opened with `--no-delivery`, or dropped). No command closes one.
When a Run-bound objective closes, Pod asks the configured host authorization verifier for the
original dispatching lead. With a matching verified answer it records the handoff intent and asks
Orca to wake the lead's Run, using an objective-scoped request ID. A repeated closure command reads
Orca's receipt and can resume a pending send with the original inputs. A missing receipt after an
intent leaves delivery unknown because Orca may have pruned it or scoped it to an earlier caller.
Pod leaves an unrecognized intent untouched.
An explicit cross-Run refusal confirms that a Run-addressed handoff sent nothing. A later closure
retry can start a new request once Orca supplies a coordinator address for the same lead Run.
Verification or mail failure leaves closure in effect.

**Folder workspaces.** Outside every Git worktree, Pod runs in the registered Orca folder
workspace of the calling terminal (`ORCA_TERMINAL_HANDLE`): `orca terminal show` names the
workspace, `orca worktree show` gives its address and instance, and the project must be of kind
`folder`. Every workspace of a folder project can share one path, so the binding is the
workspace address (`workspace_id`: `folder:<id>`, or `id:` and the workspace's own Orca id) and
its native instance (`workspace_instance_id`, required); the path is checked as an attribute and
never chooses the objective. A selector Orca refuses as naming several workspaces is refused
(`folder_workspace_ambiguous`). Every command checks the binding on the exact state it folds:
writers under their lock, an open of an existing id included; `status` and the dispatch preview
on the snapshot they read. Outside Git, `pod status --local` and `pod dispatch --dry-run`
still read Orca to identify and verify the folder workspace. `--local` skips live worker
status and GitHub reads, and `--dry-run` starts no worker. A lost start is recovered only from
Orca's own receipt. Without a receipt it stays unknown. Sibling workspaces can share title
markers in the same Run. A folder objective is opened with
`--no-delivery`, logs under `folder-<project id>`, and has no branch, pull request, target or
base. Workers start in that same workspace (`--worktree` must name it exactly; Pod makes no
worktree for them, and reads and renames their tabs through the workspace address, never the shared path), a review reviews the plan in its task text, and an implement result is
accepted without a commit. `pod status` and `pod resume` show recorded required and advisory
findings as `plan_review_findings`, straight from the log, including after closure.
Every delivery command (`deliver`, `record --authorize`, `--check`,
`--waive`, `--carried`, `--commit`, `--pr`, `--branch`) refuses with `folder_no_delivery`.
`pod drop --objective ID` also works outside the objective's own workspace, from any terminal,
when Orca proves that workspace gone: `orca worktree show` on its address answers
`selector_not_found`, or names another instance. The drop records that proof as
`workspace_gone`; a workspace Orca still lists, or cannot answer for, is refused. The log of the caller's own place
is used first, as for every drop; only folder objectives (by their folded kind, never an empty
file) are found elsewhere, and an id that names more than one candidate is refused (`objective_unclear`).
`pod status --objective ID` finds a folder objective by id from anywhere outside its workspace once
Orca no longer lists that workspace, under the same workspace-gone proof as `pod drop`: a workspace
Orca still lists is refused with `folder_binding_mismatch`, and if Orca cannot answer, both commands
stop with `orca_unknown`.
A standing seat objective (`pod open --no-delivery --seat`, recorded as `seat: true` on the
objective and omitted from status JSON) refuses `pod record --met` or `--drop-criterion` of its
last open criterion and `pod drop` (including an orphaned-workspace drop) with
`seat_words_required` unless `--words` carries j3w1's or the Director's words, which are recorded
on that entry.
`pod config --json` reports `capabilities.folder_no_delivery: true`. Git repositories never
consult Orca for this.

## Derived proof

Nothing about applicability is declared (`skills/pod/proof.py`).

- A check fact applies to a candidate with the same tree.
- A review fact applies to a path while the candidate's blob at that path equals the blob at
  the reviewed commit. It lapses when a context path it named changes.
- A candidate is reviewed when every path it changes against its merge base with the target is
  covered by an applicable completed review, by a reviewer who changed nothing, that raised no
  required finding on that path (and none that names no file). A review that fails over two files
  therefore still covers the others; one that fails without naming any required finding covers
  nothing. A project may also require the review at the exact final
  tree. A context path may be a directory, or `.` for the whole tree.
- A required finding is open until a later review of corrected content at its path, content
  the candidate still holds, passes or fails only over other paths, or marks it fixed, or a
  waiver names it. When
  every path of a finding was already absent at the original review and stays absent, a later
  passing review covering that path with no required finding and none changed to advisory closes it once other paths in
  that review changed since the original review and the candidate still holds those reviewed
  contents. A second opinion on the same content and a carried review close nothing, and
  bringing the content back reopens it.
- A review dispatched while required findings are open is told which (`corrects` on its assignment),
  and its result may mark each one: `"marks": [{"finding", "fixed", "files"}]`, kept on the review
  fact. `fixed: true` closes it when the review is completed and independent, names at least one
  file, and every named file changed since the finding was raised, is among the review's paths
  with nothing required on it, and is in the candidate as reviewed. When that does not hold on the
  commit the review read, the review counts as if it had no mark and the rule above decides; if
  the finding stays open, `pod accept` says why the mark does not count. A mark that held there
  and no longer does, because a named file changed again, reopens the finding whatever the rule
  above says. `fixed: false` keeps the finding open for that review, whatever the rule above says,
  and raises it on the content that review read as well: whatever closes it must differ from every
  content it was raised on, so neither a second opinion nor putting earlier content back does. Nor
  does a change to another file when the finding's own file was absent at that review: the
  absent-path case above no longer applies, and only a fixed mark or new content at its path
  closes it. A finding with no mark, and every record made before marks existed, follows the rule
  above.
- A required finding the rules above leave open is still closed when its fix was delivered and the file is no
  longer this job's to answer for, because other jobs change delivered files under their own reviews. All of
  this must hold: the rules above closed it on a commit that a later completed, independent review read; Git
  shows that commit in the merge base of the candidate and `origin/<target>`; the candidate has the files that
  closed it (the finding's own path, or the files a fixed mark names) exactly as that merge base has them; and
  in none of them is what the fix changed, content or file mode, again as it was where the finding was raised
  or marked still open. For a file that stayed absent, the other changed files of the closing review count
  too. The newest such commit decides. The finding stays open when Git gives no clear answer to any of these questions, when the commit does not
  have every commit the finding was raised or marked still open on in its history (it is older than the fault, beside
  it, or a rebase replaced the faulty commit), when a commit reviewed and delivered after it has the faulty
  content again, or when a review recorded later marked it still open. The closing keeps its words
  (`passed in entry N` or `fixed in entry N`). `pod status` of one objective lists these under
  `findings_closed_earlier`, each with its review and that commit, only when there are any; `pod status --all`
  does not. Limits: whole file contents are compared, so a fault that returns inside otherwise new content is
  for the review of the job that brings it back. Pod also misses a fault this job put back when that commit's
  review was recorded before the finding.
- A waiver always carries the person's words; `merge_authorization` does not cover it. Waivers
  recorded without words by earlier versions keep their effect.
- `proof.finding_closed(cwd, state, finding, candidate)` answers for a host's own gate what closed
  a finding for a commit (`waived in entry N`, `passed in entry N` or `fixed in entry N`), or
  `None` while it is open or unknown. A host that applies the parts of this module itself does not
  see the marks or the findings changed to advisory, so it can also close a finding that a
  reviewer said remains.
- Finding locations `P:LINE`, `P:LINE:COL` and `P:` with a list of lines and ranges, also one written
  over several lines, match the unique file `P` in the original reviewed tree; a literal tracked
  filename takes precedence. A plain path that is no file there stands for itself, because the
  change may have deleted the file or the finding may ask for it: relative to the root with no `./`,
  no spaces, wildcards or quotes, no text or line numbers after the name, no trailing slash, and no
  directory in that tree. Folder names may hold brackets, as in `app/(auth)/page.tsx`, and a name may
  hold `#` or extend a tracked name, as in `docs/C#.md` or `units/app@.service` beside `units/app`. Any
  other location, such as `src/`, `src/a.py: pay()`, `HEAD:src/a.py`, `src/a.py#L3`, `src/a.py-12`,
  `src/a.py/pay` or one that could name two files, names no file: like a finding without a location it
  counts against every path of its review, and it closes by a later review that covers all of them or
  by a fixed mark. Text after a tracked name that has no extension, as in `Makefile#install`, reads as
  a longer name. A missing file named like text after a tracked name, such as `app.log-12` beside
  `app.log`, names no file.
- Limit: a mistyped plain path, such as `a.py` for `src/a.py`, looks like a missing file. That
  review can still count `src/a.py` as clean, but the finding itself stays open and blocks the
  merge until a review marks it fixed or the person waives it.
- `pod accept` records a list of lines on one line (`P:970, 1221`) when `P` is in the reviewed
  commit, records any other location as written, and lists under `no_file` the findings whose
  location names no single file or a path that is not there. Locations already recorded are never rewritten.
- Review dispatch includes required finding paths changed since their original review, within
  the requested scope, even when their correction leaves no net diff against the target. A finding closed
  by a delivered fix adds no path of its own: what changed there since is other jobs' work. While a
  required finding is open, the same holds for every path its review's commit had changed.
- A review Orca did not report as completed keeps its findings, covers nothing and closes
  nothing.

So a review of only the corrected paths composes with an earlier full review, and merging the
target branch reopens only files whose content changed in the candidate.

## The writer

Orca owns the coordinator binding. Writers follow one global lock order — objective (on the
objective's log file), then checkout, rebinding, and Run (local file locks under
`<state home>/run-locks/`). Run-bound writers take the objective lock first, then the shared
rebinding lock, then a per-Run lock, and hold them through the ownership check and mutation,
including across objectives in different repositories that share a Run.
`open`, `dispatch` (including retries and follow-ups), `accept`,
`record`, `deliver` and `drop` check ownership with `orca orchestration run-current --json --full`
when the objective has a Run. `open --run` on a new objective requires that
binding before writing the objective and its criteria. `open` in a Git checkout also holds that
checkout's exclusive per-checkout lock between the objective lock and the rebinding and Run locks,
through its ownership check and write, so a host step that takes the same lock (such as removing
the worktree) cannot race a new objective onto the checkout. A folder workspace has no checkout
lock.

During `pod record --check CMD`, Pod holds the objective lock and an exclusive per-checkout lock
(keyed by the resolved Git worktree top-level path) while `CMD` runs, releasing only the shared
rebinding lock and per-Run lock. Keeping the objective lock prevents concurrent appends to the
same objective, and keeping the per-checkout lock from before commit/tree capture through
re-validation and append serializes checks on the same checkout so sibling checks cannot mutate
the working tree underneath one another, while releasing the rebinding and Run locks lets
`pod resume`, other writers on the same Run and checks on other checkouts proceed without
waiting for the Run lock. Before releasing the rebinding and Run locks Pod checks ownership and
captures Orca's Run binding (`id`, `consumer_generation` and `coordinator_handle`, when bound),
then acquires the checkout lock while holding only the objective lock. Once it holds the checkout
lock, and before starting `CMD`, Pod takes the shared rebinding lock and per-Run lock in the same
global order (`objective < checkout < rebind < Run`), re-checks ownership (`not_current_owner` or
`orca_unknown`) and compares Orca's Run binding against the one captured earlier (`check_stale`),
refusing without running `CMD` if anything changed while waiting for the checkout lock; it then
releases the rebinding and Run locks again while `CMD` runs. After `CMD` finishes it re-acquires
the shared rebinding lock and per-Run lock in the same global order and repeats that ownership and
binding check (refusing with `not_current_owner`, `orca_unknown` or `check_stale`, including when
a sibling objective resumed away and back) before appending anything. Besides `open`, no other
command takes the checkout lock, and `pod resume` takes its destination objective lock before acquiring the
rebinding lock exclusively. However, while a check waits for the checkout lock it holds its own
objective lock, so a check command that itself calls Pod on that waiting objective (or starts
another `pod record --check` or a `pod open` on the same checkout) blocks until the check timeout. Objectives
sharing a Run already behave this way when a command calls Pod on another objective held behind
the Run lock. Git binding is unchanged: Pod binds the check to a commit only when the working
tree was clean before `CMD` and still holds the same commit and tree with no tracked file changed
after it (untracked files the check itself leaves behind do not unbind it), and otherwise records
the check without a commit or tree.

`pod deliver` (gate evaluation, any host `authorization_verifier`, pending-merge recovery, merge
and issue reporting) and the target-head `git fetch` before cleanup in `record`, `drop` and
`deliver` stay under the locks: the gate's evaluation, verifier and merge must remain one fenced
step because the merge acts on that evaluation, and the cleanup fetch is the short proof cleanup
relies on.

In Orca 1.4.286, `run-current` and `run-use` call `resolveCoordinatorTerminalHandle`.
`resolveOrchestrationTerminalHandle` first delegates to the injected session identity when
present. For a terminal it validates the inherited handle and uses
`resolveOrchestrationPaneTerminalHandle` to recover the current handle from the pane key if
the handle is stale. The server's `orchestration.runCurrent` handler calls
`getCurrentRunForCoordinator` for the resolved caller. It returns only that caller's current
Run, or `run: null`. The native consumer fence also uses `getCurrentRunForCoordinator` or
`getCoordinatedRun` for an explicit Run. Both lookups use `runsBoundToCoordinator`, which
matches the stable pane identity or the session id for the current generation. Two terminal
processes on the same pane identity are one coordinator to Orca. Pod fences at that same
identity boundary.

Pod requires the objective's Run id and a generation at least as recent as its latest
recorded takeover for that Run, if any. A mismatch returns `not_current_owner` with
`pod resume` as the fix. A binding must carry the Run id, `consumer_generation` and
`coordinator_handle`. Orca reports an explicit null handle for a session without a pane.
An unreadable or partial binding returns `orca_unknown` before Pod records or acts on it.

Fresh and follow-up dispatch previews check the binding of the objective snapshot they read.
Other read-only commands, including `deliver --check`, skip this check.
An objective with no Run can still do direct work. Its first dispatch creates and binds a
Run, takes its Run lock and checks its binding before writing the assignment. Folder objectives
also require their bound workspace, and once they have a Run they use the same ownership
check. A folder objective can still be dropped from elsewhere when Orca
positively proves its bound workspace instance is gone. That proof, recorded with the drop,
lets the objective be stopped and safely tidied when its workspace can no longer host a
coordinator.

For a Run-bound objective, if ownership fails with `not_current_owner`, only `pod drop`
checks `orca orchestration run-show --id RUN`. These are the recovery paths:

- `run_not_found` permits dropping any objective; the drop records
  `run_gone: {"run": RUN, "orca": "run_not_found"}` and cleanup reports that the Run is gone,
  leaving all resources untouched.
- For a seat objective, a complete Run record for the exact Run whose `coordinator_handle`
  is explicitly null (`None`) permits dropping with `--words`; the drop records
  `run_unowned: {"run": RUN, "orca": "no_coordinator"}` and cleanup reports that the Run has no
  coordinator, leaving the workspace and all resources untouched.
- For an issue-backed Git objective, an explicit `pod drop --objective ID --why REASON` from a
  checkout of its repository can use the same `run_unowned` proof.
  The recorded checkout path must be absent and GitHub must report the recorded source issue
  closed, including when that issue belongs to another repository. Lead authority covers
  the objective's repository.
  Supply the owner's words with `--words`, or run from a repository lead's conversation that
  the configured host verifier can verify. Pod rechecks the Run's generation, null handle and
  absent checkout before appending the drop. The Run and its resources are left in place.
- With `close_out` on, landed work can stand in for the closed issue and the absent checkout
  (see "What goes with an objective").

For these unowned-Run paths, a present coordinator handle or incomplete Orca binding keeps the
ownership refusal. An unreadable source issue also refuses the Git orphan drop. Seat objectives
always require `--words` before dropping.

A non-owner (such as a repository lead) running from an open objective's own worktree or folder
workspace may record that a provider refused the Run's coordinator with
`pod record --coordinator-refused --run RUN --terminal HANDLE --why TEXT` (another Git worktree
refuses with `workspace_mismatch`, another folder workspace with `folder_binding_mismatch`, and a
closed or dropped objective with `objective_closed`). It is the only `record`
action exempt from the current-owner check, cannot be combined with other `record` actions, and
still takes the objective and Run locks. Pod requires `RUN` to be this objective's Run and calls
`orca orchestration run-show --id RUN --json --full` to verify `HANDLE` matches Orca's current
`coordinator_handle` (Orca exposes only the current holder, not earlier holders; a mismatch refuses
with `coordinator_not_holder` naming Run and terminal, and an unreadable Orca reply refuses with
`orca_unknown`). Repeating the same Run and terminal is idempotent and returns the existing fact
number without appending. The appended `coordinator_refused` fact (`why` stripped, non-empty,
≤600 characters) has no effect on worker routing, `review_cap`, the gate, pauses/drains or
overlays. `pod status --json` and `pod status --all --json` surface recorded refusals in a
top-level `coordinator_refusals: [{objective, run, terminal, fact, why, at}]` list (`fact` is the
fact number, `at` is epoch seconds or null, always present and empty when none; plain-text status
prints one line per refusal). With `--all`, each row also has `repository`, the objective row's
value, and each plain-text line starts with it. This leaves objective rows, `unaccepted[]`,
`assignment_records[]` and event kinds unchanged.

Structured waits on an open objective are recorded with repeatable `pod record --wait TYPE:VALUE`
and cleared with repeatable `pod record --clear-wait TYPE:VALUE` under the folder/worktree guard
(refusing another Git worktree with `workspace_mismatch`) and usual owner check. The wait flags
can be combined with each other and with a non-empty `--note`, all written in one append. Mixing a
wait flag with any other `record` action refuses
before anything is written, with `wait_exclusive` or the other action's own exclusivity code for
`--coordinator-refused`, `--auto-round`, `--auto-round-not-allowed`, `--nothing-to-cut`, `--recommend` or `--delegated`. Closed or dropped
objectives refuse with `objective_closed` while keeping their stored waits readable.
`TYPE` must be one of `release`, `owner`, `designer`, `issue` or `parked`, and `VALUE`
must be non-empty, at most 120 characters, with no whitespace, control characters or invalid UTF-8; anything else
refuses with `wait_invalid`. Clearing a wait that is not currently set refuses with `wait_not_set`,
and setting one already set is idempotent without appending a new fact. Pod appends `wait` and
`wait_cleared` facts (`{"kind": "fact", "fact": "wait" | "wait_cleared", "type", "value"}`), derives
the active set in log order (exact `TYPE:VALUE` match; re-setting re-adds with the new fact's
timestamp), and stores and shows waits without interpreting them. Single-objective
`pod status --json` exposes top-level `waits: [{type, value, at}]` (always present, `[]` when none;
plain-text status shows one line `waits: TYPE:VALUE …`), and `pod status --all --json` exposes
top-level `waits: [{objective, repository, type, value, at}]` beside `coordinator_refusals` only
when at least one listed objective has an active wait (`at` is epoch seconds of the setting fact,
`repository` is the objective row's value; plain text shows one
`REPOSITORY OBJECTIVE: TYPE:VALUE …` line per objective), leaving objective rows,
`unaccepted[]`, `assignment_records[]` and event kinds unchanged.

- `pod resume` takes the destination objective lock first, then the rebinding lock exclusively.
  `run-use` can unbind retained Runs beyond the one visible through `run-current`. The exclusive
  lock covers writes to every Run while Pod discovers the current Run and rebinds. Pod takes
  the visible current and destination Run locks in Run id order and logs the takeover only
  after a complete `run-use` receipt. This also works on ended objectives that still need
  reporting or cleanup. Orca fences the earlier conversation and replays worker starts carrying
  a request id it has already seen.
- `pod dispatch` derives its start request id (`orca.request_id`) and Task-creation request id
  (`orca.task_request_id`, distinct from the start request) from the repository, objective and
  assignment, records the assignment before calling Orca, and starts a worker in two Orca calls:
  `orchestration task-create` with `--spec-file`, `--task-title` (marker `[<objective>:<ident>]`
  unchanged), `--display-name` carrying the finished tab name from `_tab_title`, `--run` and its
  create `--retry-request`; then `orchestration worker-start --task <id>` with the assignment's
  start `--retry-request` and all start options (`worker-start --display-name` keeps its new-workspace
  name meaning). A refused `task-create` voids the assignment as a refused `worker-start` does; a
  refused `worker-start` also sets the unused Task to `failed` via `orchestration task-update`.
  After a lost reply `--retry` reads Orca instead of starting again: it never starts a worker.
  It returns a logged void as-is and checks Orca's `request-show` receipt for the start request as
  the proof of a start. A pending start or create request stays `start_pending`. A receipt that
  names only a Task requires one visible Dispatch for that Task. An `outcome_unknown` receipt also
  requires that readback, even if it names a Dispatch.
  While Orca's `worker-show` gives the worker stage `submit_withheld`, `pod dispatch`, `--retry`
  and `--follow-up` record the Task and Dispatch and refuse with `task_not_submitted`: Orca typed
  the task and did not submit it, so the worker has not begun. A `pod status` that
  reads Orca, while Orca still counts the worker live, shows such an assignment as `not read`, never as
  running or finished, with the same next step after its title. `now` gives that step too. With `--local` the row
  says `not read` without that step.
  `start unknown` stays the state of an assignment without a Dispatch. It keeps its paths and
  workspace until it is settled. Pod reads the stage each time, stores nothing and never types
  into the tab. Any other stage, or an unreadable worker, is answered as usual.
  An `absent` receipt can mean Orca pruned it. For fresh Git starts, Pod reads the Run's full
  Task specs as well. The frozen packet starts with the assignment heading and its
  repository-scoped request id. Pod can recover one Task only when it is the sole candidate,
  it matches both the request id and logged digest, and Orca lists one Dispatch for it. A packet
  for another request is excluded. Older packets with the matching digest, or with the exact
  assignment heading when the digest was never logged, can keep an assignment held. A Task
  with an unavailable spec can also keep it held. Titles can quote other assignments or be
  truncated, so they are never used for recovery. Pod voids a start when the receipt reports
  failure or Orca reports the Git request absent and lists no candidate Task, even if the Run
  has unrelated Tasks. When the start request is `absent` and the assignment's Task already exists
  (identified by the `task-create` receipt in a worktree or folder workspace, or as the sole
  matching Git candidate with matching request id and packet digest), is still `ready` or `pending`
  with no report, and Orca lists no worker for that Task and no unsettled worker without a Task
  (and no other candidate Task in Git), that proves no worker started: Pod sets that unused Task to
  `failed` and voids the assignment as `start_not_recorded`. Any doubt stays `start_unknown`.
  An unsettled worker without a listed Task keeps the hold in place.
  Folder starts and follow-ups require their receipt (for a folder start, a `task-create` receipt
  can only prove an unused Task with no worker, never recover a worker start).
  An unresolved start keeps its paths and workspace held. For a fresh Git start with an
  absent receipt, `pod accept aN --discarded` can void the assignment without attributing any
  Task or result. Pod reads Orca again. Each candidate Task must have settled or have a
  confirmed stopped worker, and every candidate Dispatch must have reported, been confirmed
  stopped, or settled with observed process exit. Abandonment alone leaves the hold in
  place. If settlement is unavailable, retain the hold and retry once Orca can show it. To
  end the objective while the worker remains unresolved, use `pod drop`, keep the unresolved
  worker's resources, and leave its work unassigned until there is evidence it has stopped.
  For `new-*` worktrees it derives a human `--display-name` and `--name` slug from
  the assignment title (unless `--name` is given). After a successful start it reads the worker's
  current tab title. When the tab already carries the standard name
  `<Role> │ <model>/<effort> │ <description>` (U+2502 bar with one space each side, effort `medium`
  shown as `med`, description cut to 34 characters with `…`, no marker, no assignment id, role first
  and never the raw profile name: an explicit `--tab-role NAME` (trimmed, 1–24 characters, no `│` or
  newline, kept across retries and follow-ups), else profile role labels such as `Builder`,
  `Builder (deep)`, `Builder (UI)` for `ui-*` (`Designer` for `ui-design` in a folder workspace
  objective), `Reviewer (fast)`, `Reviewer (deep)`, `Scout`, `Scout (deep)`, `Analyst` or
  `Challenger` and short model names), no `terminal rename` call is made and no `note` is emitted.
  Otherwise the rename runs as the backstop only: when the current title equals the display name Pod
  gave `task-create` (accepted by equality, such as when the started route differs from the
  requested one), or when it is empty, matches `worker-<taskId>` for the observed task,
  matches the exact `--task-title` Pod passed, is Orca's cut form of that Task title (a shorter
  prefix beginning with this assignment's `[<objective>:<ident>]` marker, a space and at least one
  further character of the Task title, ending with three ASCII dots `...`), begins with the words of
  this assignment's marker without its brackets (the short form Orca makes of a Task title), or is a
  daemon's `<Role> · <task title>` rename that begins the task title with this assignment's own
  `[<objective>:<ident>]` marker. A person's own title stays protected as before. Whenever the tab's
  title is not the standard name (kept untouched or rename refused/unknown) or cannot be read, the
  start receipt carries one `note` line naming the title found (or why it could not be read);
  nothing about it fails a started worker. Single-owner rule: Pod names only the workers it
  dispatches, once, and only from a title it gave or a default title; it never touches role or
  coordinator tabs. Downstream daemons can identify Pod dispatches by two stable markers: the Task's
  `--task-title` begins with `[<objective>:<ident>]` (objective id and assignment id, e.g.
  `[pod-…:a3]`), and request ids are derived from the repository, objective and assignment
  (`orca.request_id`, `orca.task_request_id`). Orca has no atomic conditional rename, so this
  read-then-rename guard accepts a narrow concurrent-rename window. A custom title that begins with
  those same words cannot be told apart, because Orca exposes no title provenance. Objective ids
  that humanize identically (for example `issue-696`, `issue_696` and `issue--696`) produce the same
  title and cannot be told apart by the guard; it is applied only to the worker's own new terminal.
  A start recovered by `--retry` also applies the guarded backstop rename and `note` check when its
  effective route is known.
  `pod status --json` keeps the formatted `assignments` strings and adds `assignment_records`:
  per assignment `requested_route` and `effective_route` (`{agent, model, effort, fallback_tag}`,
  plus `fallback_reason` when recorded) and `events` (`kind` is `dispatched`, `accepted` or
  `review_verdict`, `at` is epoch seconds or null, `detail`, in log order; `dispatched` needs a
  recorded Orca dispatch and `effective_route` is null where no launch was observed; both list
  keys are always present, possibly empty; a follow-up's record also has `follows`, a review has
  `review_independence`, a Claude last-fallback review has
  `claude_last_fallback: {reason, unusable_routes}`
  (each unusable route with `route`, `family`, `reason` in
  `paused`/`drained`/`quota`/`refused`/`not_allowed`, and `detail`), a settled provider
  refusal keeps its observed `effective_route` with
  `void: true` and `refusal: {kind, task, dispatch, why}`, and its refusal-hop assignment has
  `refusal_of: {assignment, task, dispatch}`), plus a
  top-level `events` list of `merged` events. All come from the objective log; Pod records no separate "reported" event.
  Each dispatch also stores `route_skips` (`[{route, code, detail}]`, with fixed text per code
  for `detail`, empty on a first-route pick; follow-ups and older records carry none) on its
  assignment for every route skipped or blocked before the selected one, surfaced inside
  `assignment_records[]` and summarised on text `pod status` assignment lines.
  When a manual Pin was in force and selected the route, the assignment records
  `pinned: "<agent/model/effort>"` (omitted when no Pin was in force, on refusal hops that
  bypass the Pin, or when an explicit `--route` chose the route). Whenever a dispatch resolves a profile, the assignment records
  `profile_routes: ["agent/model/effort", …]`—that profile's effective route list at dispatch time
  after active profile overlays—next to `profile`. Both values are captured from the resolution
  Pod actually used (never re-derived later) and surfaced inside `assignment_records[]` of
  `pod status --json`; older records without them stay valid and omit the keys.
  `pod config edit` edits a copy and saves under the same `.config.lock` as `pod models`: it
  refuses a symlinked or non-regular file, a failed or missing editor and an editor output that is
  not a regular file; under the lock it first checks the live file is the same file with the same
  bytes (`preferences_changed`, the edited copy is kept and its path reported), then that the
  result is readable if the original was, and keeps the live file's mode. Known limit: an editor that
  returns but keeps the copy open and writes again after Pod's last check is not detected.
  **Known limits (0.23.4):** the recorded `author_families` (used for the factual
  `review_independence` tag) still come from the whole objective, not the reviewed commit (tracked
  in pod#348).
- `pod dispatch --follow-up aN` sends the next step of an investigation, or a fix step for a
  returning builder (`implement`), to aN's Dispatch with
  `orchestration send --to dispatch:<id>`, under a request id derived like a start's. Orca turns
  mail to a finished worker into a follow-up Task with its own Dispatch, continuing the same
  terminal (`follow_up`), reopening a closed one (`reopened`) or starting its agent fresh
  (`started_fresh`); the receipt names the Task, the Dispatch, the Dispatch it followed
  (`followUpOf`) and the launch. Pod records a start only from a receipt with a delivery, a Task
  id and a Dispatch id (and for a builder, a new Task and Dispatch distinct from aN's), with the
  observed launch route, applies the same guarded tab rename only
  when the receipt shows the follow-up started in a new terminal (`reopened` or `started_fresh`
  plus `effects` containing exactly one agent-terminal entry with action `"created"`; `follow_up`,
  unknown deliveries, and any receipt—including `reopened`—without that created agent-terminal
  effect keep their title) using the effective route (falling back to the assignment's route; on
  both the first reply and `--retry`, leaving custom titles and existing worker titles untouched
  and reporting any failure as a `note`), and for investigations notes a fresh start (the earlier
  context is gone) or a followed Dispatch other than aN's. For a builder follow-up, when Orca names
  a `followUpOf` other than aN's Dispatch or none, the started step stays recorded and Pod refuses
  with its ids because that worker may be writing; `started_fresh` is one start and is used rather
  than repeated. A refusal, a receipt whose state is
  `failed`, or one that shows mail (a message id) and no delivery voids the assignment. Any other
  receipt, such as a delivery without both ids or an empty message, keeps it unknown, never
  suggesting a second builder while unknown. `--retry` settles the same way from
  `request-show`, and only from Orca's receipt: no title match, and a missing or
  `outcome_unknown` receipt keeps the follow-up unknown. The follow-up is a new
  assignment with `follows: aN` and aN's role, profile, `profile_routes` and `pinned` (when
  recorded on aN), worktree, paths and browser scope. The assignment
  and Task title use aN's effective route when it is a valid `agent/model/effort` route, with
  aN's requested route as the fallback. Before reading the parent's Task or logging an
  assignment, Pod refuses missing or invalid preferences with `routes_unavailable`, refuses a
  follow-up whose inherited route is no longer in the effective route list of the parent's
  profile under an active overlay (`overlay_route_changed`, directing the coordinator to a fresh
  dispatch), and checks holds against aN's effective agent and quota pool, including when Orca
  did not report an effort. An active agent or quota-pool pause or soft drain refuses the
  follow-up with `follow_up_held`, or `pinned_agent_excluded` on the pinned route.
  Investigate follow-ups keep their inherited route even if it has since been disabled or the Pin
  points elsewhere. `--retry` reads the receipt for a start already attempted and needs no new
  admission check.
  A review never follows up (`follow_up_review`): a second look by the same reviewer is not an
  independent read. A builder follow-up is admitted only when: aN is the newest step of its chain
  and the newest non-void `implement` assignment of the objective, accepted with `--integrated` and
  contained, with no other builder and no reviewer unsettled and no merge recorded after aN was
  accepted; it runs in the objective's own Git worktree (`current`, never a folder workspace or
  child worktree), the working tree is clean (untracked files included) and `HEAD` is exactly the
  commit at which aN was accepted; holds, the `implement` role hold, the Pin and worker capacity
  are checked again as for a new builder; and the packet carries the base commit, the declared
  paths and the open required findings with their ids (including when reopened or started fresh).
  While a returned builder is unsettled or its start is unknown, a new `implement` dispatch into
  the same worktree is refused. Accepting a returned builder with `--integrated` requires the
  worker's named commit to be `HEAD`, descend from the base, leave the tree clean and change only
  the declared paths (a merge of the target made by the builder does not count files brought in
  verbatim from the target as the builder's), refusing instead of writing a note while keeping
  `--discarded` possible. A returned builder counts as an author and a review in any of its
  sessions covers nothing. Two sessions on one machine share one Git identity: Pod can see an
  unexplained commit, but cannot see that somebody else typed a line which the builder then
  committed. Pod also refuses a parent a later
  step already follows (`follow_up_superseded`, naming the newest step: Orca sends mail for a
  chain to its newest Dispatch), a parent whose Task has no worker report yet (`follow_up_busy`,
  also when Orca marked it failed without one) and any flag that would change what it inherits,
  an explicit `--worktree` included (`follow_up_flags`).
- A merge is at most once because GitHub merges only the exact head Pod names, Pod writes its
  intent first, and every later call reads the pull request before acting.

## Commands

`open`, `dispatch`, `accept`, `record`, `status`, `deliver`, `resume`, `drop`
(`skills/pod/commands.py`, `skills/pod/gate.py`), plus `config`, `models`, `doctor`
and `update`. Each takes a handful of flags. A refusal has a code, a message and a `fix`.

**Worker result.** A worker finishes through Orca. Pod reads the Task's result from Orca and
takes the last JSON object in the message body that states an `outcome`:

```json
{"outcome": "succeeded", "commit": "<result commit or null>",
 "checks": [{"command": "…", "exit": 0}], "summary": "…"}
```

A review states `"verdict": "pass" | "fail"`, `"findings": [{"path", "required", "text"}]` and, in
a correction review, `"marks"` on the findings its brief lists (see Derived proof). In `findings`
each finding may carry an optional `"basis": "a" | "b" | "advisory"` (any other value is
normalised to absent, and `basis` is stored on the finding row only when given). `pod status`,
`pod resume` and `pod accept` show the basis when present, mark required findings without one as
`basis: none`, and add nothing to advisory findings without one. In a first review the basis is
only shown. Only file content in the commit closes a finding, so the brief of a review of a commit
says that a required finding is about a file of the commit, and that a remark on text outside it,
such as the pull request description, is advisory.

A review dispatched on a commit while a required finding from an earlier review of the objective
is open is a **correction review**. Pod decides this at dispatch, records the open finding ids as
`corrects` on the assignment and names them in the reviewer's task. There a required finding must
state why it blocks: `"basis"` is the id of one of those findings when its problem remains, `"a"`
when the fault can really happen here, or `"b"` when it risks a send, money, data or security.
`pod accept` records any other required finding as advisory, with its text and `lowered: true`,
and lists it under `changed_to_advisory`. Such a finding does not block by itself, but the review
does not close an earlier finding on that file (on any file, when its location is none of the
reviewed files) unless the reviewer
marks that finding fixed. The review's verdict never changes: one that failed with
no required finding left covers nothing, closes nothing and still counts as a failed round. A
folder objective has no candidate, so its reviews are always first reviews.

Without a verdict no review is recorded; without a commit nothing about content is recorded.

**Settling an unfinished worker.** When Orca has yet to mark a Task completed or failed,
only `pod accept A --discarded` or `--refused` can settle it. Pod first checks whether Orca
shows the worker `stopped`. Otherwise it asks live Orca for proof that the local worker can
no longer change files, in this order.

1. **Launching runtime ended.** The live `_meta.runtimeId` differs from
   `terminalResource.endpointId` (which survives abandonment overwriting `worker.runtimeEpoch`)
   or, if absent, `worker.runtimeEpoch`. Under that same live runtime, `orca terminal show`
   refuses the agent terminal handle as `terminal_handle_stale`. Pod records `live_runtime`,
   `launching_runtime`, `launching_field`, `handle`, `terminal_error` and, when present,
   `process_incarnation`. An abandoned worker still requires this proof.
2. **Agent terminal closed.** Even within the same runtime, `orca orchestration worker-show`
   can show a local Dispatch and worker whose IDs both match the assignment's Dispatch,
   with worker stage `process_exited`. Its live `observation` must report `status: "exited"`
   and `exactWorker: true`. Pod reads `orca terminal show` for the worker's nonempty
   `agentTerminalHandle`. Both replies must agree on the handle and any shared terminal
   and process identifiers. The terminal must have `connected: false` and an `exitCause.kind`
   of `operator_close`, `signaled` or `exited`. An unverified stop or a lost host proves
   nothing. Pod records `proof: "terminal_closed"`, `handle`, `exit_cause` (the kind)
   and `worker_stage`.
3. **Live worker without report.** When the Task has no report and fresh
   `orca orchestration worker-show --dispatch` shows matching `dispatch.id` and `worker.dispatchId`
   with `dispatch.status: "dispatched"` (or `"pending"` in worker stage `submit_withheld`), positive liveness (`projection.liveness.verdict: "live"`
   and no contradicting `observation` or disconnected `terminal`), and a live `worker.state` (not
   terminal, `stopping`, `stop_unknown` or `abandoned`, and no task report in the reply), whatever
   `projection.stage.activity` says, Pod runs `orca orchestration worker-stop --dispatch` once and
   immediately reads `worker-show` again. It settles in that same accept only when `worker-stop`
   exits 0 (`ok: true`) and the immediate `worker-show` readback shows matching `dispatch.id`,
   `worker.dispatchId` and `worker.state: "stopped"`, recording `proof: "worker_stopped"`,
   `worker_state: "stopped"` and, when present, `handle` and `activity` (`--refused` keeps
   `provider_refusal`). Any other outcome — a nonzero exit (including an `ok: true` envelope with
   exit 1), any other readback state, or a lost readback — is refused with `not_finished`, telling
   the coordinator to check `orca orchestration worker-show --dispatch` and accept again once Orca
   shows it stopped; that later accept settles through the existing Orca-stopped check without
   sending another stop. `pod status` hints on a best-effort basis when such a live unreported
   worker has `worker.state: "ready"` and `projection.stage.activity: "done"` by showing
   `idle, no report (next: pod accept aN --refused|--discarded)`.

Pod stores any of these proofs in `runtime_ended` on the `result` fact. All permit a capacity wake,
including a retry on repeated acceptance. Without a confirmed stop or proof, Pod refuses with
`not_finished`. An unreadable Orca reply gives `orca_unknown`.

## The gate

`pod deliver` (`skills/pod/gate.py`) is deterministic and makes no model call.

1. The candidate is the local branch head, with a clean tree, and the pull request's head.
2. The required checks are green on that head, read from GitHub (or the project's own list).
   When no check has reported, GitHub's own merge state must allow the merge, with the
   exception for the project's own gate status described below.
3. If the project requires review, coverage holds; no required finding is open either way.
4. Every criterion that can be proved before the merge is met or dropped.
5. An authorization covers this repository, target and candidate: the person's words recorded
   for this commit, a standing one for the objective, the coordinator's own when the person's
   preference file says `merge_authorization: coordinator`, or the host verifier's.

Then it merges with the exact head, reads the outcome back, ticks the proved criteria on the
source issue in one edit (or only comments when the issue text changed since `open`; ticking or
unticking a checklist box and trailing line breaks do not count as a change) and comments the evidence. Boxes are never unticked.

`pod deliver --check [--commit SHA]` prints the verdict and changes nothing: `pass` covers
conditions 1 to 4 and `authorized` reports the fifth separately, because a host that performs
the delivery supplies its own authorization. It is for a host
that performs delivery itself. A delivery someone else performed is recorded once the pull
request shows merged into the target at the candidate, or, for a commit the objective recorded
work or proof for, Git shows it on the target. A withdrawal of authorization holds until the
person authorizes again.

## Cleanup when an objective ends

Cleanup counts a worker as finished when Orca reports a completed dispatch with worker state
`succeeded` or `failed`, or when the assignment's `result` fact contains a `runtime_ended`
proof. Orca must still list the worker. If Orca shows it as live, cleanup keeps its terminal
and worktree even with a recorded exit proof.

Pod plans nothing and keeps no list of resources (`skills/pod/cleanup.py`). The command that
ends an objective (`deliver`, a `record` after which no criterion is open and the objective is
closed, or `drop`) reads the objective's workers from Orca and:

- asks Orca to release each finished worker whose terminal it reports as
  reclaimable and still its own to release;
- asks Orca to remove each worktree the objective itself asked Orca to create for an assignment
  (`pod dispatch --worktree new-…`), when its worker is finished, Git shows it is
  clean and every commit it holds was delivered or is on the target, no other worker,
  objective or terminal is using it, and Orca has confirmed the release of its worker's
  terminal; it then deletes that worktree's branch.

Orca keeps the terminal of a worker that got its own worktree open and reports it exactly like
one a person kept open, so that terminal goes with its worktree and is released only when the
worktree may be removed. Any other terminal kept open is never released.

Nothing is forced. A worker without proof of completion or exit, a terminal that is not
Orca's to release, a worktree with uncommitted, untracked or undelivered work or in use by
anyone else, and anything Orca cannot be read about are left exactly as they are and named
with the reason. This cleanup never considers the objective's own worktree and branch (see "What goes with an
objective") or anything belonging to another objective. A removal that fails says
what remains and never changes the delivery; `pod deliver` (or `pod drop` for a dropped
objective) run again tries again. The only record is one cleanup effect, an intent and its
outcome, saying what was released and removed. There is no cleanup command, plan, state or
host dependency; a host that manages worktrees itself still reads `pod status --all --json`,
in which a closed or dropped objective holds nothing.

## What goes with an objective

`skills/pod/ending.py` ties a folder, an issue and a GitHub branch to the objective they belong to. All that writes
is behind the person's `close_out: true` in the preference file. With it off, commands do and say
what they do without it; only a lock Pod took earlier is still given back.

**While it is open.** After `open`, `resume`, `dispatch`, `accept` or `record`, Pod locks the objective's worktree
with `git worktree lock --reason "Pod job open"`, and the worktree of the same repository that the coordinator's
terminal sits in; a folder of another repository is that repository's. The folders are recorded in the objective's
`folders` field before they are locked. A lock with exactly that text is adopted, any other lock is never touched, a
missing folder is named, and the main checkout, which Git cannot lock, is skipped. A lock that fails never fails the
command; the reply's `lock` list says what happened.

**Landed.** Only commits that hold the objective's own changes count: reviewed, checked by the gate, integrated with
changed paths, or delivered. A commit it only read, discarded, authorized or was opened on proves nothing. The newest
of them and the tip of the objective's branch must both be on the freshly fetched target: contained in it, or merging
them (`git merge-tree`) would give the target's own tree. A branch that went on since has not landed. After a squash
merge, later changes to the same lines on the target can hide the work; then the issue and the branch stay. When the
target cannot be read, nothing is deleted, the locks stay and the reply says so.

**At the end** (`deliver`, `drop`, or a `record` that closes the objective), after the workers are released:

1. Landed work that Pod did not merge is recorded as delivered by another party. The proved criteria are ticked and
   commented as at a delivery.
2. The source issue is closed, unless a criterion is not met (a dropped one is not), its text changed since `open`
   (checklist box marks and trailing line breaks aside), a box anywhere in it is not ticked, it names no criteria but a title, it has a `wait:`
   or `on-hold:` label, another open objective was opened from it or from text that names it, or Pod closed it before,
   or may have, and it is open. The reply names each reason.
3. When no other open objective uses the folder or the branch, Pod sets `branch.NAME.base` to the target, so that Orca
   can prove the local branch merged, unsets the branch's upstream when it is `refs/remotes/origin/TARGET` (reporting a
   failure and continuing), and deletes the GitHub branch with a push that GitHub refuses when the branch is
   no longer at the landed commit. A push that failed is settled by reading the branch again. The target, the default
   branch and a branch an open pull request comes from or goes into stay.
4. The paths Git ignores in the folder are listed.
5. Last, Pod removes its own lock from each recorded folder that no other open objective uses.

Work that has not landed only loses its lock; the reply and the closing mail name its branch and folder. A log that
cannot be read counts as an open objective that uses everything. When a read or a write fails on the way, the locks
stay and `next` names the command, with its objective, that finishes the rest. It does only what is missing, and
before it repeats a comment whose reply was lost it reads the issue's comments. The text an issue edit is about to
write is recorded first, so that Pod's own tick is never taken for somebody's change. Pod removes no folder and no
local branch, and leaves each folder under its parent: the lead removes the folder right after the merge or install,
and Orca's automatic cleanup (1.4.324 or later) removes it otherwise.

**From elsewhere.** `pod drop --objective ID` from another checkout of the repository also ends an objective whose work
has landed and whose Run has no coordinator, under the same authority as an orphaned one (the `drop-orphan` request or
the owner's `--words`). Git runs in the objective's own folder while it exists. When Orca shows a coordinator, the
refusal names its terminal. Seat objectives are excluded.

## Interfaces other tools may use

- **Landed but open.** `pod status --all --landed --json` returns `pod-landed/v1`: `objectives`, the open ones whose own
  recorded work is on their target (`objective`, `repository`, `commit`, `open_criteria`, and exactly one of `waits`,
  `held_by`, the coordinating terminal, or `command`, which ends it), and `unreadable` (`objective`, `repository`, the
  log namespace, and `problem`). It fetches the targets, reads Orca and writes no record, whatever the preference.
  `deliver` adds the other objectives of its repository as `landed_open` when `close_out` is on.

- **The list read.** `pod status --all --json` returns `pod-objectives/v1`. Each open
  objective includes its repository, worktree, branch, Run, pull request and the assignments whose
  results are not yet accepted. Each readable row also includes the same typed `assignment_records`
  and objective-level `events` lists as `pod status --json`. Rows with a `problem` omit both lists.
  The lists are JSON-only. The list read uses only Pod's own files, with or without `--local`.
- **Results per model.** `pod status --results` shows, per model, the reviewed jobs, how many passed
  their first review round, the mean number of rounds and the median minutes from opening to the
  last passing verdict. With `--json` it returns `pod-results/v1`: `jobs`, `wrote` and
  `coordinated` (rows of `model`, `jobs`, `first_pass`, `first_pass_rate`, `rounds`, `minutes`)
  and `unreadable`. It covers open and ended objectives on this host, from Pod's own files.
  A job is an objective with a review that counts toward `review_cap`; a round is a distinct
  reviewed commit or plan. A job belongs to the models that had written and coordinated it when
  its first review was dispatched. Only workers dispatched before that review can be its writers:
  - result integrated by then: a writer, unless the result changed nothing;
  - result discarded or refused by then, or never started by Orca: not a writer;
  - result not decided by then, or discarded after a lost start reply: an `unknown` writer,
    whatever is decided later and whether or not the review read its commit.
  A job with no writer in that list was written by its coordinator. A job two models wrote counts
  once for each of them. When workers wrote a job, changes its coordinator added are not shown. `minutes` is null when
  no job of that model ended on a pass.
  The one recorded input is `coordinator` on an assignment: the `agent/model` that the nearest agent process
  above Pod states on its own command line, because Orca does not report a coordinator's model.
  It is the model at launch; a later switch inside the session is not seen. A coordinator started
  without a model argument, a worker whose launch Orca did not report and every coordinator before
  this field existed are `unknown`.
- **The check-only verdict**, above.
- **The routing authority export.** `pod models --json` includes a stable `routing` block
  (`schema: "pod-routing/v1"`) that downstream tools such as CE Dev can render directly into
  documentation without parsing `config.yaml`:

  ```json
  {
    "schema": "pod-routing/v1",
    "status": "ok",
    "preferred": null,
    "pinned": null,
    "default_profiles": {"implement": "build-fast", "review": "review-fast", "investigate": "scout"},
    "review_agents": ["codex", "antigravity", "claude"],
    "profiles": {
      "build-fast": {"role": "implement", "mcp": false, "routes": ["..."], "refusal_routes": [], "spec": "implement ..."}
    },
    "pauses": {
      "paused_agents": [{"agent": "agy-gemini", "owner": "quota-monitor", "reason": "...", "until": null, "ttl": null, "active": true}],
      "soft_drained_agents": [{"agent": "agy-claude", "reason": "...", "until": null, "ttl": null, "active": true}]
    }
  }
  ```
  `routing.profiles` stays the effective host-scope routes (with active profile overlays applied).
  `base_profiles`, `overlays` and `temporary` (plus `notes` when a base edit is masked) are
  additive top-level fields of `pod models --json` only; `pod config --json` `profiles` keeps
  its stored base specs.
- **The verifier hook.** When the preference file names an `authorization_verifier` command,
  Pod sends it one JSON request on standard input,
  `{"schema": "pod-authorization/v1", "action": "merge", "objective", "repository", "target",
  "pr", "candidate", "tree"}`, and accepts only a verdict that repeats `schema`, `action`,
  `repository`, `target`, `pr` and `candidate` with `"verified": true`. Anything else is not an
  authorization.

For an orphaned Git objective, Pod uses the same command to verify the calling repository lead.
The host must verify the current caller against its own repository lead authority. Pod sends
`{"schema":"pod-authorization/v1","action":"drop-orphan","repository":"acme/widgets","objective":"issue-42","run":"run_123"}`.
The command must exit successfully and return a JSON object echoing every request field with
boolean `"verified": true`. Without a matching verdict, this path requires the owner's words.

### Delegated decisions

For `pod record --delegated KIND --card REF`, Pod runs the configured
`authorization_verifier` under the objective and Run locks. The host owns card eligibility,
the recommended option and the active away window. Pod uses the objective's repository slug
or its log namespace when there is no slug. A review-cap request looks like this:

```json
{"schema":"pod-authorization/v1","action":"delegated","repository":"acme/widgets","objective":"widget","kind":"one-more-round","card":"card-42","failed_reviews":["acme--widgets/widget#12"]}
```

For `--delegated scope --card REF --scope TEXT`, the request contains the trimmed scope
text in `scope` in place of `failed_reviews`:

```json
{"schema":"pod-authorization/v1","action":"delegated","repository":"acme/widgets","objective":"widget","kind":"scope","card":"card-43","scope":"Keep the current interface."}
```

Within 60 seconds, the verifier must exit successfully and return one JSON object that
echoes every request field and adds boolean `verified: true` and a window object.

```json
{
  "schema":"pod-authorization/v1", "action":"delegated", "repository":"acme/widgets",
  "objective":"widget", "kind":"scope", "card":"card-43", "scope":"Keep the current interface.",
  "verified":true, "window":{"id":"night-1","started_at":"2026-12-14T20:00:00+08:00","start_words":"Away until morning."}
}
```

The card reference is a host identifier of 1–200 visible characters without whitespace.
The three window values are nonblank strings. The id has no surrounding whitespace and the
start is an ISO 8601 timestamp with a time zone. Pod retains only the three window fields.
A missing verifier, unsuccessful exit, malformed verdict or mismatched request field
refuses with `delegation_unverified` and appends nothing. Status never calls the hook.

An open objective has a pending `review_cap` decision when the failed count has reached
the cap, the line of work has used or given up its re-scope, no automatic round remains to be
granted, used or settled, and the next review may not start after a pass (see Review rounds under
the preferences).

When the project's own rules forbid the automatic extra round for this change while
`auto_round_left` is 1, `pod record --auto-round-not-allowed WHY` gives up this line of work's
automatic round without allowing a review or clearing any failed review (see Review rounds under
the preferences). With the re-scope already used or given up, the `review_cap` decision is then
pending with its failed reviews; with the re-scope left, `--scope` and `--nothing-to-cut` work as
when no automatic round is left.

When nothing can honestly be cut, `pod record --nothing-to-cut WHY` gives the unused re-scope up.
It stands on its own, needs a reason (kept to 600 characters) and works only at the cap, with the
re-scope unused, no automatic round available or running and the next review not free to start
after a pass; otherwise it refuses with
`nothing_to_cut_unavailable`. It records a `scope` fact with `review_reset: true` and an empty
`cleared` list: the re-scope is used, every failed review still counts and no review is allowed by
it. The decision is then pending as after a used re-scope. A host card asked before the statement
names no failed reviews, so ask again after it.

- `pod record --recommend TEXT` records a trimmed proposal (1–600 characters) for the exact
  set of pending failed review ids. Status shows the latest proposal for that set. A
  proposal leaves the question pending.
- `one-more-round` and `split` require the pending review-cap decision. Both answer that
  question. `one-more-round` clears the current failures across the line of work. `split`
  leaves the count in place and the coordinator carries out the split separately. Once a
  `scope` fact is recorded on the objective after that `split` (`pod record --scope TEXT`),
  the split counts as carried out and the `review_cap` decision is pending again with the same
  failed reviews; that `scope` clears no failed review, renews no re-scope and lets no review
  start. Without a later `scope`, the `split` keeps answering the decision.
- `scope` requires the exact approved scope text (1–2000 trimmed characters) and can be
  recorded independently of a pending review cap. It records the scope answer and clears
  the current counted failures, at the cap or below it. The separate
  one-time re-scope allowance follows its existing rules.
- New records accept only those three kinds. Previously recorded `park` answers still
  resolve their original cap question while leaving the review count in place, even if a later
  `scope` is recorded. A delegated answer
  grants no merge or standing authorization, waiver or seat closure.

Each answer records a `delegated` fact with its card, answer and verified window. Scope
records keep the exact verified text. The fact carries no `words` field. Distinct cards
may be recorded in the same window. For an open objective, replaying a recorded card
with the same answer and text returns its original entry number without calling the
verifier or changing the gate. Reusing that card with another answer or scope text
refuses with `delegation_used`. Card identity is local to the objective.

Single-objective `pod status --json` always includes two top-level arrays, each
empty when there are no corresponding decisions.
`pending_decisions` contains `{"kind":"review_cap","failed_reviews":[...]}` (matching the exact `failed_reviews` list passed to the verifier) with optional `"recommendation": "<text>"`.
`decisions` lists, in log order, only the answers tied to a delegation: each delegated answer and
the first person decision after it, which supersedes it. Routine person decisions with no
delegated answer before them are left out, so status does not grow with them. A delegated row
has `by: "delegated"`, `kind` (the answer), `window` as above and boolean `superseded`. A person
row has `by: "person"`, `text` and `words`. A later `--decision TEXT --words WORDS` on the same
objective with nonblank words supersedes earlier delegated answers. A wordless decision remains
a fact and has no effect on either array or the count. Every row is bounded: `text` to 600
characters, `words` and `start_words` to 1000. A recorded decision or scope text keeps at most
2000 characters, and the verifier's window id must be at most 200 characters and `started_at`
at most 64. Plain status shows the pending question and any recommendation on one line,
and labels each answer and any supersession. `status --all` is unchanged.

## Project rules

`.pod/config.yaml` on the target branch, so a change cannot relax the gate it passes through:

```yaml
schema: pod-project/v1
review: required          # or none
final_tree_review: false  # true: the passing review must be of the exact final tree
merge_method: merge       # or squash, rebase
required_checks:          # optional; default is GitHub's required checks
- linux
ready_check: make quick   # optional; one command under 300 characters
review_risk: my-risk-check "$POD_BASE" "$POD_COMMIT"   # optional; one command under 300 characters
gate_status: main         # optional target branch for the "Pod gate" commit status
```

When Git confirms the file is absent, no rule applies. If Git cannot read the tree or file, or
Pod cannot parse the rules, Pod requires deep review and says why.

**Ready check.** When the project names one, `pod dispatch --role review` refuses with
`ready_check` until that exact command, run by `pod record --check`, exited 0 on the candidate's
tree. The latest run on that tree decides. A check a worker reported, one bound to another tree
and one run on uncommitted work do not count. The dispatch fetches the target branch to read the
rule; `--dry-run` uses the copy already here. Without a reachable remote the last known copy
applies. Folder objectives have no such rule. When the file cannot be read, no ready check is applied and the
`note` says so, so the change that repairs the file can be reviewed.

**Review depth.** When the project names a `review_risk` command, a review dispatched without
`--profile` or `--route` uses the profile it answers, and the gate runs `review_risk` itself for
the exact candidate. Pod runs it in the worktree with `POD_COMMIT`, the commit under review or
delivery, and `POD_BASE`, where that commit left the target branch; it must compare those two
commits, not the files on disk. It prints `review-deep` or `review-fast` and exits 0. Any other
answer, another exit, or more than 60 seconds means `review-deep`, and the reply's `note` says
why. Unreadable rules also mean `review-deep` at dispatch and delivery. The command comes from
the target branch and must only read. Dispatch previews run it too. Delivery (including
`pod deliver --check`) skips it when deep review already covers every changed path. Status and
`now` never run it. Status notes when delivery will decide the depth.

When `review_risk` answers `review-deep`, fails or gives no valid answer, every changed path needs
deep coverage. A `review-deep` assignment counts when its effective route (or requested route if
Orca reported none) belongs to the profile recorded at dispatch. This includes normal fallbacks
and, on a refusal hop, the recorded `on-refusal` routes. Older assignments without `profile_routes`
keep the depth of their profile. A person can also name a route with `--route` and `--words`.
The assignment log must show both. Words alone on a Preferred route give no proof of depth.

The refusal names the uncovered paths and gives a `pod dispatch` command for that objective and
commit. For a first review above five changed files, fill in its `--reason` before dispatch.
A review keeps its depth while the content is unchanged, and a review carried from another objective
counts as deep only when Pod can read that depth in that objective's own record, never because the
caller says so. The same file, context, independence and final-tree rules apply in the source
objective. A missing, damaged or circular source proves no depth. Even with `review: none`, a
deep answer requires deep coverage. A fast answer leaves the ordinary review rule in force.

A change cannot judge itself. If the risk list or risk program lives in the repository, read both
the list and the program from the base commit (`POD_BASE`), never from the working tree. For
example:

```yaml
review_risk: git show "$POD_BASE:tools/review-risk.py" | python3 - "$POD_BASE" "$POD_COMMIT"
```

where `tools/review-risk.py` also reads its risk-path list from `git show "$POD_BASE:..."` rather
than from disk. On dispatch, an explicit `--profile` or `--route` wins and `review_risk` does not
run. Delivery still enforces the depth rule. When the person's preferences do not have the chosen
profile, the dispatch refuses with `profile_unknown`, and naming a profile or route is the way on.

**Gate status.** The optional `gate_status` rule in `.pod/config.yaml` names one target branch.
It is off by default. The owner can require the `"Pod gate"` commit status on that branch in
GitHub. Only a delivery to that exact target publishes success. A stacked pull request into
another branch cannot qualify the same commit for the protected branch. Neither `pod status`
nor `pod deliver --check` publishes anything.

For the named target, Pod excludes its own status from required checks. If no other check
has reported and GitHub says `BLOCKED`, Pod reads both the branch rulesets and classic branch
protection. It names missing required checks other than `"Pod gate"` and keeps the gate closed
if neither source is readable. A ruleset 404 requires a readable branch response, even when
the branch has no classic protection. GitHub still enforces its other merge requirements.

After a pass and authorization, Pod records CI and the merge intent, including the full head
SHA and whether to publish. It then posts `success` on the 40-character commit SHA and asks
GitHub to merge that head.
The only status fields are state, context (`"Pod gate"`) and description. Descriptions are
fixed sentences with at most the target branch name. A refused or unconfirmed post stops
the merge. Even a nonzero exit from `gh` can follow a successful post, so Pod still owes a
status read. A lost merge reply leaves the intent pending until Pod can read the pull request.

When the merge fails, Pod tries to replace success with failure. Each subsequent delivery
first settles interrupted merges and retries withdrawals owed by the log on their original
heads, even after a branch moves or the rule is removed. If success reappears on a previously
withdrawn head and the gate or authorization fails, Pod records another withdrawal intent
before acting. A confirmed withdrawal or a readable status showing no success clears the
obligation. To prove absence, GitHub's integer `total_count` must match the number of statuses
returned. Pod reports a failed withdrawal and retries on the next delivery. It can still
deliver with a note when the status is off for the target.

`pod drop` tries to settle owed withdrawals and reports failures without blocking the drop.
On a dropped objective, `pod deliver` can only settle outstanding status work. It never
evaluates the gate or tries to merge. Once that work is settled, delivery refuses with
`objective_closed`.

When the gate cannot run, the owner
switching the GitHub branch-protection rule off is the only way out, never an agent. Anybody with
the GitHub login can set the status by hand. The gate stops mistakes and shortcuts, not intent.

**Job size.** An objective's first review reports `changed_files`, all the files the objective changes
against its target, also when `--paths` limits the review. Above five, `pod dispatch` refuses with
`many_files` until `--reason` says in one line why the files belong together. The assignment keeps it as
`size_reason`, and as `reason` too only when the route is outside every configured profile and needed one.
An attempt that ended without a recorded review (void, discarded or no verdict) reviewed nothing, so
the next one is still the first. Later reviews, corrections included, are not asked.

## The end of a reply

`open`, `dispatch`, `accept`, `record` and `resume` end with one field, `now`: the objective's state,
its recorded waits and the next steps in order. Pod derives it when it replies, from Orca's workers and
the local part of the gate, and stores nothing. It does not read GitHub: a delivery ends at
`pod deliver`, which does. While a worker runs, the next step is to end the turn. An objective that
ended shows only its state, and the issue update when `pod deliver` still owes it. The command has already acted by then: when something cannot be read, `now`
says so and the command does not fail. `status`, `config` and `dispatch --dry-run` do not carry it.

## Preferences

`<config home>/config.yaml` (`schema: pod/v2`) is the only authority for enabled routes,
Preferred, Pin, `profiles`, `overlays`, `ended_overlays`, `default_profiles`, `review_agents`, `paused_agents`, `soft_drained_agents`,
`role_holds`, `merge_authorization` (`person` by default, or `coordinator`), `review_cap` (1 to 20,
default 2), `review_auto_round` (`false` by default), `close_out` (`false` by default; `pod config --json` shows it only while it is
on), `max_active_workers`, `max_active_workers_by_role` and the verifier command. The
person changes it through `pod models` or an editor and can name an
owner to manage a pool or role hold, for example a quota monitor.
Coordination reads it with `skills/pod/routefile.py` and loads nothing else about models.

- **Review rounds.** `review_cap` is how many failed review rounds a piece of work may have
  before a further review waits for a re-scope or the person's decision. Pod derives the count
  from recorded facts and stores none. A round is a distinct reviewed target with a `fail`
  verdict: a commit, or the hash of a folder review's plan text (`plan` on its assignment). Two
  reviewers failing the same commit are one round. A review that covers nothing (the reviewer
  wrote, shared the implementer's session or did not complete) and a result with no verdict
  never count; a reviewer exception's review counts like any other. The count belongs to a line
  of work: every objective joined to this one by continuing, upstream and downstream, so each
  objective of a line sees the same count whether or not the one it continues is still open. An
  objective continues the one it names with `--continues` (an objective id in its own log
  namespace; a name with no log there joins nothing, and nothing is inferred for it). One that
  names none continues its issue's latest objective that had ended (dropped or closed) when it
  opened, the same second included, judged as that objective stood then (entries in that second
  count only up to the one that ended it), so a record added to it later never changes the link: when its last counting review had failed, or when it had no review
  and continued another itself. An objective that ended on a pass passes nothing on, one with no
  review passes on only what it carried, and an objective never continues one that continues it,
  so dropping and reopening keeps the count while an unreviewed umbrella objective joins nothing.
  The links are resolved without recursion, so a long line of reopens costs no more per step. Objectives open at the same time on one issue and not joined are
  separate items with separate counts, resets and re-scopes; two objectives that continue the
  same one are one line. A folder objective counts alone even when it names one it continues;
  a log that cannot be listed, read, folded or replayed joins nothing, and an objective whose own
  history cannot be replayed counts alone; the issue's repository name is compared
  without case.
  A reset names the failed reviews it cleared (`cleared`, each as the objective's log, that is its
  repository key and objective id, and entry number, so a fork's objective of the same id stays apart),
  and the count is the distinct targets of failed reviews no reset cleared, so it never depends
  on the order facts replay in. A `scope` recorded while the count is at the cap and the re-scope
  is unused, counting facts recorded earlier in the same `pod record` call, carries
  `review_reset: true` and clears them, once per line of work; a `scope` recorded below the
  cap keeps that meaning even if the cap changes later. Before or after that a `decision` carrying the
  person's nonblank `--words`, recorded while the count is at the cap, or a
  [verified delegated round or scope answer](#delegated-decisions) clears what is counted when it is
  recorded. Below the cap a decision with words is recorded with an empty `cleared` list and clears
  nothing; decisions already recorded keep what they cleared. A decision recorded
  before 0.23.17 names nothing, so it clears the failed reviews of its line of work recorded
  strictly before it. When `review_auto_round: true` is set by the person, once per line of work
  at the cap (`failed >= review_cap`, using lineage counting), whether or not the re-scope was
  used and whatever the number of open findings, the coordinator may run
  `pod record --auto-round --why "<why>"` on its own (`why` stripped,
  non-empty, ≤600 characters, stating what was corrected, appending an `auto_round` fact with
  `authority: "review_auto_round preference"`) to allow one review assignment at the cap.
  Under the exact same eligibility (while `auto_round_left` is 1, on its own, by the owning
  coordinator, with a stripped non-empty reason ≤600 characters), when the project's own rules
  forbid the automatic round for this change, the coordinator may run
  `pod record --auto-round-not-allowed "<why>"`. It appends an `auto_round` fact
  with `not_allowed: true`, never allows a review, clears no failed review and leaves the re-scope
  unchanged. An `auto_round` fact—used, unused or given up—in any objective of the same line of
  work leaves `auto_round_left` at 0 across that line, and both `--auto-round` and
  `--auto-round-not-allowed` refuse with `auto_round_unavailable` naming the objective that had it;
  a dropped objective's unused or pending grant does not start a review on another objective or
  report one as still running there.
  The next review dispatch at the cap on the objective that recorded the grant is marked on its assignment
  record with `auto_round` naming that fact (`<log>#<n>`): while that assignment is pending, any
  other review dispatch at the cap is refused with `review_cap` (saying the automatic round's
  review is still running); it frees the allowance only when void (start failed, unresolved start
  discarded, or same-session void), discarded (`--discarded`), or a provider refusal (`--refused`);
  any other recorded `result` fact for that assignment (even without a `review` fact) spends the
  allowance and normal counting applies with no automatic round left (a pass leaves the count
  unchanged, a fail leaves the work at the cap). Only that bound
  assignment's result uses the allowance. The re-scope and the automatic round are independent:
  using one neither uses up nor renews the other, and either order allows the same number of
  rounds. A re-scope recorded while the bound review runs leaves that round as it was: its
  failure belongs to the rounds before the cut and is not counted after it. When the re-scope is
  recorded in a continuing objective while that review still runs in the earlier one, its failure does
  count: that line of work gets one round fewer, never one more. `auto_round_left` is 1
  exactly when `--auto-round` would be accepted, so it is 0 below the cap and once the objective
  has ended. A late
  failure from a review dispatched before `auto_round` counts as an ordinary failure without
  spending or blocking it. Any second `--auto-round` or `--auto-round-not-allowed` on the line of
  work (or calling it when the preference is false or below the cap) is refused with
  `auto_round_unavailable`. Raising
  `review_cap` in `config.yaml` is the person's explicit edit and allows further rounds up to the
  new cap as usual. Before 0.23.18 the count followed the whole source issue. Known limit: two
  objectives open at once that continue the same line each fold under their own lock, so a
  `scope` or `--auto-round` recorded in both at the same moment can each take the one re-scope or
  automatic round (pod#364). A folder review's plan hash covers the text the reviewer
  receives; folder reviews recorded before 0.23.17 have no hash, so each failed one counts as its
  own round in the bootstrap count. `pod status` (open, closed or dropped) shows `review_rounds: {failed, cap,
  rescope_left, auto_round_left}` (plain-text status also prints the `auto_round` why when used
  or given up as not allowed);
  the `pod status --all` listing does not.
  At the cap a review may still start after a pass: when the newest counting review of the line of
  work passed, was dispatched and recorded after every failed one, and no required finding is open
  on the commit it reviewed or none is open on the candidate to be reviewed (HEAD when no commit is
  given). One of the two is enough: a later merge may touch a file that once had a finding, and the
  pass may have read another branch of the same work, where such a file has other content.
  `pod status` and `pod record` always judge HEAD, so run them from a checkout of the commit to be
  reviewed. The
  reviews of the whole line are judged together in time order, so a review in one objective can close
  a finding of another. The failed rounds stay
  counted, so a failed next review puts the work back at the cap with the same ways on, and a pass
  keeps the way open. Meanwhile no decision is pending, and such a review uses neither the re-scope
  nor a granted automatic round; a `scope` recorded then still takes the re-scope, as at any cap.
  Several reviews may start before the first of them is settled, as below the cap. A pass and a failure in the same second in two logs stay refused. A
  carried pass never opens this way. Neither does a folder review, which reads no commit.
  Otherwise a review dispatch at the cap is
  refused with `review_cap`. While the automatic round is left, its fix names `--auto-round` and
  `--auto-round-not-allowed` first. It also names two ways on, to split the job or to cut it to the parts
  that passed, and lists those paths: the changed paths a review covers and no open required
  finding touches. While an open finding has a location that is no file of the change, none is
  listed. It also names the re-scope when it is left, and
  `--nothing-to-cut` when the re-scope is left and no automatic round is; where it sends the
  question to the person, it also names the wait to record, `--wait owner:<card id>`;
  while the automatic round's review runs, it says so and names the re-scope if it is left. A review
  dispatched under a recorded reviewer exception gets `⚑ ` before the role in its tab title.

- **Profiles and role defaults.** An optional flat `profiles:` map defines one line per profile:
  `<role>[+mcp[:none|readonly|full]] <route1> [<route2> ...] [on-refusal <refusal1> [<refusal2> ...]]`.
  The first route is the default and the rest before `on-refusal` are the ordered normal fallback
  chain; the optional `on-refusal` suffix (review profiles only) names an ordered refusal route list used only when there is
  a pending refusal for the same work, until a refusal hop dispatched after that refusal settles (`pod accept aN --refused`).
  `+mcp` declares MCP access (default: no MCP), and `+mcp:<scope>` also
  declares the worker's browser scope. Pod records that scope on the assignment before Orca is asked
  to start the worker, and publishes it as `browser_scope` on each unaccepted assignment row of
  `pod status --all --json`, beside its task and dispatch, so a browser MCP inside the worker can read
  its own scope back through its Orca dispatch. Only a declared scope is forwarded: bare `+mcp`, a
  profile without `+mcp`, a raw `--route` and an unreadable value all give `none`, and `pod doctor`
  lists `+mcp` profiles without a scope (`browser_scope_missing`). Orca's worker start carries no
  environment, so Pod never sets the scope in the worker's environment. The dispatch id joins the
  row as soon as Orca's start returns, so a reader at worker start waits a bounded time for it; a
  start whose reply was lost has no dispatch on its row until `pod dispatch --retry`, and its worker
  reads none. An optional
  `default_profiles:` map sets the default profile per role; when absent, Pod reads the shipped
  role mapping (`implement: build-fast`, `review: review-fast`, `investigate: scout`) directly
  from `skills/pod/models/registry.json` whenever those profiles exist in `config.yaml`, so
  existing installs pick up the same mapping without rewriting `config.yaml`. A dispatch with
  neither `--profile` nor `--route` resolves by role to that default profile and never picks the
  highest-ranked route. An explicit `--route` outside every configured profile (including when
  `profiles` is empty or absent, or when the explicit `--route` equals `Pin`) is refused
  (`route_outside_profiles`) unless `--reason TEXT` is given, and the reason is recorded on the
  assignment row. For existing pre-profile configs or configs with only custom profile names and
  no matching `default_profiles` entry, role-only dispatch still falls back to `preferred` (or
  refuses with `route_required` when `preferred` is `null`); users can opt into role-based
  routing while preserving their file by adding profiles (`pod models --profile NAME=SPEC`) and
  defaults (`pod models --default-profile ROLE=NAME`), or by passing `--profile` on `pod dispatch`.
  Fresh dispatches, `pod dispatch --dry-run` and `pod models` What-If share the pure
  `resolve_dispatch()` function. It and follow-up admission respect active `paused_agents` and `soft_drained_agents`
  holds (by quota pool id such as `agy-gemini`, `agy-claude`, `codex`, `claude-max`, or by agent
  name, with optional reason and TTL/`until` expiry). For fresh dispatches it also respects
  `--exclude-agent` and a fail-closed Pin. Before trying routes, an `implement` dispatch refuses
  `--exclude-agent` with `exclude_agent_implement` if any excluded agent or pool matches a route
  in the effective named or default profile. Unmatched exclusions, explicit routes without a
  profile, and `investigate` and `review` dispatches follow the usual exclusion rules.
- **Temporary route overlays.** An optional `overlays` list in `config.yaml` holds active named
  temporary routing rules without rewriting base `profiles`, and a separate bounded
  `ended_overlays` list keeps the most recent 20 ended entries for audit (one batch may keep more
  than 20 rows when more overlays than that end at once, so every newly ended audit row is kept).
  Each entry records
  `name`, `kind` (`profile`), `change` (`NAME=<route> ...`
  routes-only map, where the base profile controls role, MCP and browser scope), `scope`
  (`host` default, or `objective:ID`), `until` (`manual` default for `host`, `closed:objective:ID`
  default for `objective:ID` and also accepted explicitly, `time:ISO` validated under the strict
  timestamp grammar `YYYY-MM-DDTHH:MM:SS` followed by `Z` or `+HH:MM`/`-HH:MM` with offset hours
  `00`–`23` and minutes `00`–`59` — fractional seconds and other separators are refused — and stored
  normalized as UTC `time:YYYY-MM-DDTHH:MM:SSZ` while refusing times already in the past at set, or
  `reset:POOL` where `POOL` uses the lowercase agent/pool charset `[a-z][a-z0-9_-]*`),
  `words` (required verbatim single-line text up to 2000 characters; only the person changes
  preferences), optional `reason` and `source` (also bounded to 2000 characters), `set_by`
  (derived from the user environment, never caller-supplied), `set_at`, and optional `set_run` /
  `set_handle` captured from Orca at set time, which record the conversation that set it. Malformed
  end conditions are refused clearly.
  - `pod models overlay set NAME --profile NAME='<route> [...]' … --words '…' [--scope host|objective:ID] [--until manual|time:ISO|closed:objective:ID|reset:POOL] [--reason …] [--source …]`
    validates any referenced objective exists and is open and any `time:ISO` is in the future, then
    appends an active overlay under the preference lock with staged verification and headroom
    sufficient to end it within the 256 KiB config limit; `pod models overlay end NAME --words '…'`
    or `pod models overlay end --all --words '…'` removes active overlay(s) from `overlays` and
    records the ended audit entry (`ended_by`, `ended_at`, `ended_words`, and optional
    `ended_reason`, `ended_source`) in `ended_overlays` (keeping the 20 most recent — or all newly
    ended rows when a single batch ends more than 20 at once — and preserving
    untouched lines and comments). Editing a base profile with `--profile` (including a role
    change) under an active profile overlay updates the base only and prints that the overlay still
    masks its routes.
  - Routing uses one substitution step at the top of `resolve_dispatch()` (`effective_profiles()`,
    given the dispatching objective): active profile overlays substitute covered profiles' route
    lists in scope order — `host` overlays in set order, then matching `objective:ID` overlays in
    set order (an objective overlay beats any host overlay for that objective's dispatches, and
    within one scope the last set wins per profile) — keeping each base profile's role, MCP flag,
    browser scope and `on-refusal` routes, before Pin, Preferred, pauses, drains, role holds, worker
    caps, `--disable`, `--exclude-agent`, review independence and refusal routing act as usual. Host-scope views
    (`profiles` and `routing.profiles` in `pod models --json`) stay host-effective, while `overlays`
    and `temporary` include objective-scoped overlays with their `scope`.
  - `closed:objective:ID` and `time:ISO` end without a daemon (`skills/pod/overlays.py`): every
    live preference read routes through the single loader `routefile.load()`, which runs
    `overlays.evaluate()` first — covering `dispatch` (fresh, `--dry-run`, `--follow-up`,
    `--retry`), `accept`, `record` (`--scope`, `--waive`, `--authorize`, `--auto-round`,
    `--auto-round-not-allowed`, `--nothing-to-cut`, `--recommend`, `--delegated`),
    `status` (single objective), `open`, `resume`, `deliver` (authorization check), capacity wakes,
    `config` (read and `config edit`), `models` (view, TUI reload, `models status`), and
    `models overlay list` — alongside pre-edit evaluation in `models` edits and
    `models overlay set|end`, and post-closure evaluation after `deliver`, `drop`, or `record`
    closes an objective. Plain non-evaluating reads (`routefile.load_raw()`) are restricted to reads
    that must never mutate `config.yaml` or contact Orca and never inspect routing: `pod doctor`
    (read-only installation/capability diagnostic), the installer's post-install/update probe, and
    internal locked/staged reads inside `overlays.py` and `models/edit.py`; commands that do not
    read `config.yaml` at all (`status --all`, `models refresh`, `deliver --check`, and `record`
    actions that neither read preferences nor close the objective) do not evaluate. Fast path: when
    no active overlay uses `closed:` or `time:`, evaluation returns immediately without locking or
    scanning objective logs. When an overlay's objective is closed/dropped or its UTC timestamp has
    passed (`now >= until`), the first command to observe it under `.config.lock` removes it from
    `overlays`, appends it to `ended_overlays` with `ended_by: "pod"`, `ended_reason: "objective ID
    closed"` (or `"time YYYY-MM-DDTHH:MM:SSZ"`) and `ended_words: "auto: <until>"`, verifies the
    staged file and replaces `config.yaml` atomically. A failed replace falls back as an unwritable
    preference file. Ending an overlay mails nobody and never calls Orca: `pod models overlay list`
    shows what is active and what ended. A racing command re-reads under `.config.lock` and sees the
    overlay already gone. When `config.yaml` or `.config.lock` cannot be written (for example from a
    read-only caller), evaluation derives due overlays as ended in memory for routing and views
    without writing or printing to stderr (surfacing a note in view headers/notes when available),
    and a later writable command performs the end. When an automatic end would exceed the 256 KiB
    config limit even after pruning prior `ended_overlays`, evaluation leaves the overlay active
    (still routing), prints at most one warning line to stderr per command, and
    continues loading. `manual` overlays never end by themselves.
  - `reset:POOL` host hook: Pod does not read quota windows (one owner per fact; quota belongs to
    the host). `until: reset:POOL` is an inert label that Pod never evaluates on its own. When the
    host observes a pool reset, it calls
    `pod models overlay end --when reset:POOL --at ISO --source '<host reading id>'`: `--at` (the
    instant the host observed the reset, using the same strict `YYYY-MM-DDTHH:MM:SS(Z|+HH:MM|-HH:MM)`
    grammar with no fractional seconds) and `--source` are required, `--when` is mutually exclusive
    with `NAME` and `--all` (testing argument presence, not truthiness), `--at` is refused without
    `--when`, and `--words` is not required because the host is ending an overlay the person
    explicitly opted in to end on that reset — the person's words are already recorded on the
    overlay itself, and the host has no person words (manual `end NAME` and `end --all` continue to
    require `--words`). Ordinary preflight evaluation of due `time:`/`closed:` overlays still runs
    first, while the hook's response lists only the reset matches. Under `.config.lock`, the hook
    ends every active overlay whose `until` equals `reset:POOL` and whose `set_at` is strictly
    before `--at` (so replaying an older host reading cannot end an overlay set at or after that
    reset, and `manual`, `closed:`, `time:` and other `reset:` overlays stay untouched), records
    `ended_by: "host"`, `ended_source` equal to `--source`, `ended_words: "auto: reset:POOL"`
    (unless `--words` is supplied), and `ended_reason: "pool POOL reset at YYYY-MM-DDTHH:MM:SSZ"`
    (or `"<reason> (reset at YYYY-MM-DDTHH:MM:SSZ)"` when `--reason` is supplied, recording `--at`
    without adding a field). When no active overlay matches `reset:POOL` with `set_at < --at`,
    the hook succeeds with nothing ended (idempotent on host retries). Default `until` remains
    `manual` so overlays survive resets unless the person opts in with `--until reset:POOL`.
  - `pod models overlay list` and the additive `temporary` block at the top level of `pod models --json`
    show every active overlay across all scopes (profile route overrides, each with its `scope`)
    together with Pod's other temporary settings (active pauses and
    drains with reason, owner, TTL and derived `since` when both `until` and `ttl` exist, role holds
    with owner, and worker caps), each with `what`, `scope`, `why`, `who`, `since` and `until`.
- **Pool holds.** `pod models --pause POOL` and `pod models --drain POOL` can take
  `--owner NAME`, `--reason TEXT` and either `--ttl DURATION` or `--until ISO`. `--until` takes
  a future `YYYY-MM-DDTHH:MM:SS` with `Z` or an offset and stores that instant in UTC with no
  `ttl`, so passing back an `until` read from `pod models status --json` restores the same end.
  An owned entry starts with `owner=NAME`
  in the existing pool metadata value, followed by its optional reason, `ttl=` and `until=`.
  As with role holds, the name starts with a lowercase letter followed by up to 63 lowercase
  letters, digits, dots, underscores or hyphens. A malformed owner makes the preference file invalid.
  A newly written or changed hold reason (from the CLI or staged `pod config edit` verification)
  may use only ASCII letters, digits, spaces, and `. , : ; - _ / % ( )`; anything else (including
  `#`, `=`, quotes, brackets, non-ASCII and control characters) is refused before anything is
  written (`agent_invalid` from `pod models`, `preferences_invalid` from `pod config edit`). Staged
  `pod config edit` verification runs whenever the staged file is readable (even when repairing an
  unreadable original), validates each new or changed hold line's raw source text and strict
  metadata positions before the permissive reader (forbidding trailing YAML comments, duplicate or
  misplaced metadata and quoted metadata-only values), and preserves unchanged existing reason bytes
  on metadata-only edits. Role
  and pool holds share that validator and one YAML scalar formatter (`yamlsubset.format_scalar`) so
  valid reasons round-trip cleanly; existing on-disk holds with other characters still load.
  While a hold is active, Pod requires its owner on `--unpause` or another `--pause` or `--drain`
  for the same pool or agent. A conflicting owner or a missing owner refuses the entire edit
  (`pool_hold_owned`). The same owner can change the reason, expiry or hold kind. An unowned hold
  can acquire an owner. At expiry, the hold stops blocking dispatch and another owner may take over.
  `pod config --json` and `pod models status --json` include the owner in `paused_meta` and
  `soft_drained_meta` for owned entries. What-If and the dispatch trace show the owner alongside
  the reason. The name is a CLI fence, with the same trust model as role holds. Mixed versions:
  an unowned hold already on disk whose reason starts with `owner=` is read as owned (or makes the
  file invalid if the owner name is malformed); a 0.23.24 reader reads `owner=NAME` as reason text
  (failing closed for the quota-hold fallback), and a 0.23.24 writer can clear or overwrite an
  owned hold without its owner.
- **Role holds.** `role_holds` maps `implement` or `review` to `owner=NAME [reason]`. Once
  `resolve_dispatch()` knows the effective role (from `--role`, a profile or a default profile),
  and before it walks any route, a hold on that role refuses with `role_held`. That puts
  `--route`, the Pin, a reviewer exception and every provider fallback behind it.
  - `investigate` cannot be held.
  - A hold has no expiry; it lasts until its owner releases it.
  - `pod models --hold-role ROLE --owner NAME [--reason TEXT]` sets a hold and `--release-role
    ROLE --owner NAME` clears it. Either is an edit on its own, not combined with another `pod
    models` action or flag (`--json` aside), and it rewrites only the entries it changes, so
    comments and other holds stay.
  - Under the preference-file lock, a hold owned by another name is refused (`role_hold_owned`).
    Re-applying by the same owner is idempotent.
  - A newly written or changed reason uses the same shared hold-reason character set as pool holds
    — ASCII letters, digits, spaces, and `. , : ; - _ / % ( )` — and is refused before anything is
    written when it contains any other character (`role_hold_invalid` from `pod models`,
    `preferences_invalid` from `pod config edit`). Existing on-disk holds with other characters
    still load.
  - A hand-edited hold that cannot be read makes the file invalid, like any other invalid
    preference.
  - The owner is a stated name, not an authenticated identity, and a hand edit of the file can
    still remove a hold. Running workers and `pod accept` are unaffected.
  - `pod config --json` and `pod models status --json` list `role_holds` as
    `{role, owner, reason}`, and `pod status` lists them while any is set.
- **Review agents & reviewer notes.** An optional `review_agents` list such as
  `[codex, antigravity, claude]` filters which agents are allowed for new review dispatches;
  profile order decides among allowed routes.
  For automatic and role-only review selection (`--role review` or
  `--profile review-*` without an explicit `--route` or manual `Pin`), Pod builds the candidate list
  in profile order — the `on-refusal` list followed by the untried normal chain during a pending
  refusal hop on a review profile with `on-refusal`, or the normal chain otherwise — drops unusable
  routes (held, excluded, disabled, unsupported effort, already-refused routes per resolved launch
  identity on review profiles with `on-refusal` or by agent on profiles without `on-refusal`, routes
  disallowed by `review_agents` outside `on-refusal`, normal-chain Anthropic routes without
  `--words` during a pending refusal hop, and the builder's own session), holds back eligible
  normal-chain Anthropic routes without `--words` when no refusal hop is pending
  (`claude_last_deferred`), and picks the first remaining route in chain order regardless of which
  model family authored the candidate (always in a fresh session, `same_session_review`). Only when
  no refusal hop is pending and no non-Anthropic route is usable at all, Pod picks the first
  held-back eligible Anthropic route listed in the profile's normal chain and records
  `review_independence: claude_last_fallback`, `review_fallback_reason` (noting same family when
  the work's authors include Anthropic) and `claude_last_fallback: {reason, unusable_routes}`
  (listing each unusable non-Anthropic route with `route`, `family`, `reason` in
  `paused`/`drained`/`quota`/`refused`/`not_allowed`, and `detail`), carried verbatim under the
  same observed-launch rules and surfaced only inside `assignment_records[]`. Each review records a
  factual `review_independence` tag (`cross_provider`, `cross_provider_fallback`, `same_provider`,
  `same_provider_fallback`, `claude_last_fallback`, `unknown_author`, or
  `fallback_unknown_author`) describing the chosen route relative to the authors; it never affects
  selection.
  - **Provider refusal routing.** When a provider refuses an attempt (the worker stopped or failed
    with no report), settle it with `pod accept aN --refused [--why "…"]`. Pod appends one durable
    `result` fact (`decision: "refused", refusal: "provider_refusal"`) from which routing,
    idempotency and status derive the attempt's `void: true` and refusal metadata; any attempt whose
    worker sent a report is refused (`refusal_has_report`) and never becomes void, and a refused
    attempt never counts toward `review_cap`. On the coordinator's next `pod dispatch` for that
    same work (same commit and paths, or same folder-plan spec digest for folder-plan reviews, and
    same profile, with no explicit `--route` or `--words`; Pod spawns nothing on its own), a
    settled refusal takes precedence over manual `Pin` so Pin never relaunches a refused route:
    - All `review` profiles (shipped `review-fast` and `review-deep` keep Claude out of their normal
      chains and list Claude by depth then `antigravity/gemini-4-neon/high` under `on-refusal`)
      follow the reviewer-selection rule above and record `review_independence` and
      `refusal_of: {assignment, task, dispatch}` (visible inside `assignment_records[]` of
      `pod status --json`).
    - `implement` and `investigate` profiles (which do not accept `on-refusal`) skip every route on
      the refused agent(s) and record `refusal_of`.
  Reviews must run in a separate session from any implementer, and optional reviewer `notes` (or
  partial findings on an interrupted review) are persisted in the objective log and passed into
  successor dispatches. Omit `review_agents` or use `[]` to allow any enabled non-Claude agent and
  also let enabled Anthropic routes be considered under the `claude_last_fallback` rule above. A
  manual `Pin` or explicit `--route` naming an Anthropic-family review route (on any agent), or
  using one ahead of a usable non-Anthropic route outside a settled provider refusal, requires the
  person's own `--words`. So does any agent outside `review_agents`. Older logs can hold a
  `review_exception` of kind `after`, from a flag Pod no longer has; it stays readable. A manual `Pin` or explicit non-Claude `--route` on
  an allowed agent (with `--reason` when outside configured profiles) is not filtered by author
  family and records its factual `review_independence` tag.
- **Antigravity wire format.** `routefile.wire_route()` translates model-suffix routes such as
  `antigravity/gemini-4-neon/<effort>` and `antigravity/claude-opus-5-5/<effort>` to
  `--agent antigravity --model <id>-<effort>` (omitting `--effort`), refusing efforts not listed
  for that `(agent, model)` in `registry.json`. `canonical_effective()` normalizes Orca's
  `launch.effective` back to the 3-part canonical route.
- **Implement concurrency.** At most one live `implement` assignment may run in the same worktree
  (`worktree_busy`); a second concurrent implementer requires `--worktree new-child`, which Orca
  creates from the objective's branch in the repository's main checkout (the one Orca registers),
  even when Pod runs in a linked worktree. After a successful `new-child` start, Pod reads the new
  worktree (`worktree show`) and the coordinator's worktree (`worktree show --worktree path:<root>`)
  and, when `parentWorktreeId` is absent or differs from the coordinator's worktree id, sets it with
  `orca worktree set --worktree <new> --parent-worktree <coordinator>` so the child nests under the
  coordinator in Orca's sidebar; `current`, explicit selectors and `new-top-level` are unchanged,
  and any failure reading or setting the parent prints one warning on stderr without voiding or
  failing the dispatch. Scouts and reviewers may run concurrently.
- **Host worker caps.** Optional `max_active_workers` sets the total cap. The optional
  `max_active_workers_by_role` map sets caps for `implement`, `review` and `investigate`.
  Each cap is a positive integer. Omitted caps are unlimited. The total covers implementers,
  reviewers and workers of unknown role. Setting an investigate cap also includes scouts in
  the total and makes new scouts subject to both configured caps.
  - To set caps, use `pod models --max-workers N --max-workers-role ROLE=N` or edit the
    preference file. The flag for role caps can be repeated. Use `none` with either flag to clear
    that cap. `pod config --json` and `pod models status --json` (under `status.preferences`)
    expose `max_active_workers` as an integer or null and `max_active_workers_by_role` as a map.
  - For an applicable cap, Pod pages through the `active` and `retained` terminal states with
    `orca orchestration worker-list --environment local --terminal-state STATE --limit 100`.
    Each read runs from a neutral directory without the caller's terminal or workspace identity.
    When no cap applies, Pod makes no worker census reads. Pod requires
    `scope.source: all` on every page and refuses with `orca_unknown` on an incomplete inventory,
    a repeated cursor or Dispatch within a list, a read failure or a census requiring more than
    20 pages. A Dispatch observed in both lists counts once.
  - A worker can still be running after its terminal is kept open and becomes `retained`, or
    after Orca fences its assignment without stopping the process. In either terminal state,
    Pod counts only workers whose `projection.liveness.verdict` is `live`, regardless of
    assignment state. Pod skips workers that Orca places on an identified remote execution host.
    Live workers with uncertain host identity count toward this machine's limits. Pod matches Run
    and Dispatch IDs to roles in its objective logs. Unmatched running workers count toward the total only.
  - Fresh dispatches and `--follow-up` check ownership and route admission, then refuse with
    `worker_cap` at or above either applicable cap, before logging an assignment or asking
    Orca to start it. A real refusal enrolls the objective's Run for a retry wake. If
    the objective has yet to bind a Run, Pod binds one so Orca can wake its coordinator.
    End the turn and retry on the wake. `--dry-run` previews the same cap check without
    enrolling a Run. `--retry` settles an existing assignment and skips admission.
  - The host's waiting list is `<state home>/worker-cap-waiting.json`, serialized under
    `worker-cap-waiting.lock`. Each Run waits once, retaining its original time and using
    its latest refused role. Reads prune entries at 24 hours and entries whose Pod objective
    is closed or gone. Orca's `run_not_found` response also removes a vanished Run. The same
    file records settled Dispatch IDs for 24 hours so cleanup retries and a later accept
    share one observation. Its history holds up to 4,000 IDs. At the limit, new settlements
    wait for history to expire before they can count.
  - Pod checks for a wake after accepting a report or confirmed stop (including a discard
    that proves all possible starts settled), observing a failed start or follow-up that
    names a Dispatch (including on `--retry`), observing settlement of workers still present
    during cleanup (`drop`, `record` and `deliver`), and confirming a successful dispatch, follow-up or
    recovered start. A confirmed start clears its own Run's wait and can catch up for others.
    Pod uses a fresh host census or reuses the dispatch's admission census with the newly
    started worker counted. With nobody waiting or no configured cap, there is no wake
    census.
  - Each newly settled Dispatch can wake one waiting Run, in queue order, while the census
    leaves room under the host and role caps. A successful start can wake one Run. Pod
    records a settlement after Orca confirms the wake or when no eligible Run has room.
    A failed census or unconfirmed send leaves the settlement available for a later accept
    or cleanup. Pod reads the coordinator handle with `orchestration run-show`
    when it prepares a new send. In Orca 1.4.286, the send handler's `Ri` checks an explicit
    Run against the sender's active Dispatch. Passing the terminal handle lets
    `recipient-routing`'s `J` and `E` resolve the receiver's pane binding or Run mailbox
    handle history after that check. The send handler's `aa` records the message in the
    resolved Run mailbox and calls `notifyMessageArrived` there. This path works for local
    plain and dispatched coordinators. For a Run with no handle, Pod tries the Run address
    and reports an Orca refusal on stderr.
  - Pod saves the exact recipient and request ID before sending. A later observation reads
    the `orchestration request-show` receipt and replays an absent or pending request with the
    original `--retry-request` and recipient. A receipt for the intended Run removes its
    waiter. Rarely, a coordinator takeover can move the saved handle to a different Run
    before Orca routes the handoff, and the wrong coordinator can get one harmless
    "slot free" note. If the receipt names a different Run, Pod clears the saved recipient
    and request, keeps the intended Run queued and leaves the Dispatch available for another
    wake. The next observation resolves the Run's coordinator again. Orca can refuse to replay
    a pending handoff after restart with `operation_unknown`. Pod reports the refusal, keeps the
    request and can use the observation for another eligible waiter. Pod takes only the
    waiting-list lock to select and message another Run.
    No worker slot is reserved. The active and retained inventories are read separately, and
    simultaneous dispatches can see the same available capacity.
  - A worker can settle without any Pod command seeing it, or before a concurrent refusal
    finishes enrolling its Run. Those waits can catch up on the next observed settlement or
    a later successful dispatch. Pod has no watcher or background job.

## Models

`pod models` lives in `skills/pod/models/` (interactive TUI in `skills/pod/models/tui.py`), which
only that command imports. The view, adapters and TUI are scoped strictly to Anthropic, Google and
OpenAI. Every route, profile, `default_profiles`, `paused_agents` and `soft_drained_agents` edit
has a CLI flag twin (`--enable`, `--disable`, `--preferred`, `--pin`, `--pause`, `--drain`,
`--unpause`, `--reason`, `--ttl`, `--until`, `--profile`, `--delete-profile`, `--default-profile`,
`--clear-default`, `--review-agents`). Use `--owner` with `--pause`, `--drain` or `--unpause`
for an owned pool hold. `--hold-role` and `--release-role` require `--owner` and edit `role_holds`.
`--max-workers` and `--max-workers-role` edit worker caps. `pod models overlay set|end|list`
manages temporary route overlays and shows all active temporary settings Pod owns.

| State | Source |
| --- | --- |
| Observed publicly | The last good leaderboard snapshot in the cache |
| Known to the installed adapter | The adapter's own local catalog (Codex cache, or cached `agy models` after explicit refresh), read defensively |
| Routable | `skills/pod/models/registry.json` (also the single shipped source of initial defaults) |
| Enabled | The preference file |
| No route | Everything else, with the reason |

- **Registry.** An entry is an id, the public name, the agent and the efforts. One rule maps
  leaderboard row names (`Name (effort)`, optionally "with fallback" or "non-reasoning").
  An `antigravity` model whose `id` and `provider` equal a registered model of another agent
  also matches leaderboard rows of that model's name for its own registered efforts.
  GPT-6.3 Astra uses the Codex ID `gpt-6.3-astra` with low, medium, high, xhigh and max
  efforts, and GPT-6.2 Sol uses `gpt-6.2-sol` with low, medium, high, xhigh, max and ultra
  efforts; `gpt-6.2-astra` was removed from the registry. An enabled unregistered route
  keeps its state in the preference file and can only be disabled (enabling is refused). A
  fresh install enables every registered effort except `ultra`, so all five GPT-6.3 Astra
  efforts are enabled on a fresh install. Adding a model to an existing install enables
  nothing.
- **Refresh** is explicit (`pod models refresh` or the key in the workspace): one bounded
  fetch, no retries, no credentials. Model, creator, the intelligence index and cost per task
  are required; other known columns are optional metrics that read as unavailable when absent;
  unknown columns are listed in diagnostics. A missing required column fails the whole refresh
  and the last good snapshot stays. A snapshot records the methodology the page states.
  The current public response includes the collapsed table and structured records for its
  expanded profiles. Pod reads the records as bounded JSON, retaining the release, creator,
  raw profile qualifier, full-precision measurements and units. Task duration is converted
  from seconds to minutes. An explicitly expandable table requires complete grouped data.
  Earlier standalone tables are still supported. Missing or unreadable grouped records and
  snapshots exceeding the cache read limit fail the refresh before replacing the last good copy.
  In plain and JSON output, when a route has no non-fallback leaderboard row for its model
  and effort and exactly one fallback row, that sole fallback row links to the route
  (`fallback_profile: true`, excluded from high-value) for grouped and table-only captures
  alike; a non-fallback row wins when present, and the interactive browser view
  (`separate_fallback=True`) keeps fallback profiles separate. An unpublished registry
  effort has no public measurements. Refresh leaves enabled routes, Preferred, Pin and merge
  authorization as the person configured them.
- **Workspace.** The interactive browser groups public observations and routable efforts by
  provider and model. ↑↓ moves between models. Each model starts with its first profile under
  the active sort. ←→ cycles the selected model’s exact efforts and public profiles. The
  browser shows each profile’s numeric intelligence index with a bar scaled to the largest
  visible index, and the benchmark cost per task. The selection pane shows publication and
  route state and measurements. On narrow terminals it sits below the list.
  Enter opens scrollable details and sources, `/` searches, and `?` shows all shortcuts.
  Only explicit route edits change preferences. The plain table keeps its OpenAI and Opus
  selection. JSON diagnostics can include every provider with `--all`.
- **High-value mark.** A cost is marked when no other routable route costs less while scoring
  no more than 2 index points lower, and its index is at or above the median of routable
  routes with both measurements. Rows with an estimated index or a fallback profile are left
  out. It is benchmark-relative decision support and changes no state.

## Tests and CI

Three plain `unittest` jobs, `core`, `models` and `install`, behind one job that resolves the
latest stable CPython and the required `linux` aggregate. `tests/support.py` gives every test
its own Pod homes; `tests/core/support.py` adds a repository and stand-ins for `orca` and `gh`
that reproduce the behaviours Pod relies on.
