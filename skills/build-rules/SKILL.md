---
name: build-rules
description: The global build rules every build follows, in every repo, with no per-repo setting - where questions go and when the person hears about them, that a lane is not done until its pull requests are merged and green, restarting stalled CI and lanes, asking the steward for more work, and the hourly steward sweep for red and unfinished work. Use at the start of any build, fix or lane work, when CI is red or stuck, when a lane runs out of work, and before you finish.
---

# Global build rules

These rules apply to every build, in every repo, for everyone with this plugin. They are not chosen per repo and
there is no setting to turn them off. Their numbers (times, limits) live in one place,
`${CLAUDE_PLUGIN_ROOT}/rules/build-rules.json` (`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/steward.py" rules` prints
it); change them there, in this plugin, and every build follows.

They sit under the repo's own autopilot policy (the `autopilot-policy` skill): that still decides what may merge,
release, or must go to a person (`always_ask`). These rules decide how long work keeps going and where questions go.
Where a repo runs fast-builder, its lanes, lander, fixer and conductor are how these rules are carried out; the
commands below are fast-builder's (`$FB` is its `fb.py`).

## 1. Questions go in the build-questions list, and the person hears once a day

- Every product question goes into the repo's one list, `.claude/build-questions/questions.jsonl`, by the
  build-questions plugin's rules (its `build-questions` skill): AskUserQuestion is captured by its hook; anything else
  is `bq.py record`. Never keep questions in chat, plans, PR bodies or pages of your own.
- Don't stop to wait for an answer that is not an `always_ask` item. With `questions: decide-reversible` or `batch`,
  decide, record it with `--source decided`, list it under "Decided without you", and keep building. A question only
  a person can answer is recorded open (with options and a recommendation), and the lane works on what it doesn't
  block.
- The person hears about open questions once a day, at the time in `questions.digest` (every day at 4:52 pm Central,
  America/Chicago). That is a scheduled cloud routine running `/build-questions:run all-linked --steps
  organize,sync,check,digest`, which ends with `PushNotification` so it reaches their phone through the Claude app,
  and also sends the digest by the build-questions `email_method`. `/build-autopilot:steward --install` sets it up.
  Don't send question notifications at other times; an `always_ask` decision is the only exception.

## 2. A lane is not done until its pull requests are merged and green

Done means `lanes.done_means`: every pull request the lane opened is merged (or deliberately closed, with the reason),
its CI is green, and nothing it started is left on a branch without a pull request. Opening a PR is the middle of the
work, not the end.

- After you push, wait for the checks (`gh run watch`, or `$FB pr-wait <n> --seconds 540`), never by re-reading the PR
  in a loop. Green and allowed to merge by the policy: land it. Red: read the first error lines and fix it on the
  same branch. In conflict: merge the base in and resolve it. Only BEHIND its base and green: it is done, leave it.
  Never merge the base in just to keep a PR current (every such merge re-runs all of CI and sends the PR to the back
  of the queue: HPH #10156 and #10220 were re-merged every hour and never landed, Dec 2026). Merge the base in only
  for a conflict, a red check the base has since fixed, a migration-order failure (renumber once, when that gate is
  red), or code the PR needs (`repair.base_merge_only_when`).
- A failure at checkout, job setup, a download or the runner is the machine's, not the change's: re-run the failed
  jobs (`gh run rerun <id> --failed`), up to `lanes.infra_reruns_per_pr` times, and don't change code for it.
- After `lanes.max_fix_rounds_per_pr` rounds on one PR without green, hand it on rather than stop: in fast-builder,
  `$FB stuck` to the fixer lane; otherwise record a build question saying what is failing and what you tried, and
  move to the next item. A PR is never just left red.
- The plugin's Stop hook (`scripts/finish_guard.py`) holds a session that tries to finish while its branch's PR is
  red or still running, up to that many rounds. Treat its message as the next step, not as an obstacle.

## 3. Stalled CI and stalled lanes are restarted, not waited on

Build Autopilot is self-healing (David, 2026-11-19). Down or stalled runners, hung jobs, stalled checks and stalled
PRs are fixed without asking the person first (each fix is listed in the run's summary afterwards): restart the runner's service or container,
restart the runner VM (Colima) when restarting its runners didn't help, no runner on it is busy
(`machine_restart_ok`) and nothing but runner containers runs in it, cancel a hung job and re-run it once, cancel queued runs nobody needs. Never ask "should I
restart / cancel / re-run this?". The person hears only about what needs their hands: no way in (SSH access, a
missing credential or token), billing, or a fix that would delete data, a runner registration or a branch, change
rulesets or secrets, or reboot a physical server.

The limits are in `stall`. A check queued over `check_queued_minutes` or running over `check_running_minutes` is
stalled: cancel and re-run it. A check named in `check_running_minutes_by_check` is long when healthy and has that
limit instead. Before cancelling a running check by hand, look at its steps: one that moved to a new step within the
limit is not hung, and a full suite running on the default branch is cancelled only when one step has run past the
limit (cancelling it costs main its whole run). A lane with no commit, push, heartbeat or check progress for `quiet_minutes` is
stalled: in fast-builder the conductor frees it and a listener restarts it from its handoff; outside it, the steward
sweep picks its work up (rule 5).

- A self-hosted runner whose jobs fail at checkout or setup `broken_runner_failures` times with none passing is
  broken. Every PR it picks up goes red, so re-running onto it only adds red. Fixing it is the steward's job, not the
  person's: pull it from the pool at once (remove its custom label, which is undone by adding it back), repair it on
  its machine (clean its work folder, fix the mount or ownership, restart it), put the label back once a job passes,
  and re-run what it failed. The person hears only if the machine can't be reached or a repair needs a credential.
- Idle runners while jobs queue are the steward's job too, checked every `capacity.cron` (10 minutes), not hourly.
  GitHub never moves a job to a runner whose labels don't match, so nothing reroutes by itself. The steward cancels
  queued runs nobody needs (closed pull request, superseded head, older duplicate), restarts offline or hung runners
  on their machine, and moves light jobs (auto-merge, sweeps, labelling, mark-done) to idle labels with a pull
  request. A no-op job that only joins a concurrency group still takes a runner: do that work with API calls in a
  job that already runs.
- The default branch red for over `main_red_hours`: fixing it comes before any other work for the steward lane, and
  the person hears once.

## 4. A lane that runs out of work asks the steward, and the steward starts its next batch

- A lane that clears its list does not finish. It asks the steward for more: in fast-builder, read the plan's
  Overflow, then `$FB send --to conductor --kind request --body "lane <lane> has cleared its list: what next?"` and
  `$FB wait`, still `working`, for up to `refill.steward_answers_within_minutes`.
- The steward answers with a new batch for that lane, in that lane's paths: the oldest unfinished work for it from the
  sweep (red PRs, drafts, leftover branches), then open issues and plan items it owns, then the next items from the
  most loaded lane (moving ownership only by fast-builder's rule, never for paths with an open PR). A lane already
  marked done gets it with `$FB reopen --lane <lane> --body "..."`, so a listener starts it again.
- "Nothing more" is an answer only when the sweep, the issues and the plan hold nothing for that lane.

## 5. The steward sweeps every hour for unfinished work

New builds don't go back for old work on their own, so the steward does. Every hour (`steward.cron`), a routine
runs `/build-autopilot:steward`: `scripts/steward.py sweep` reads every tracked repo and lists, oldest first, red
pull requests (machine failures apart from real ones), stalled checks, conflicts, green PRs nobody is landing,
drafts idle over `steward.idle_hours`, stacked PRs, `fast-builder/wip/*` branches with no PR, broken runners and a
red default branch. The steward then acts on up to `steward.max_resumes_per_sweep` items: re-runs machine failures,
restarts stalled checks, hands red and conflicting PRs back to their lane (the `lane:` label) or the fixer lane,
lands green ones the policy allows, and resumes drafts and leftover branches. It tells the person only about what
needs a person.

### Repair rounds run from a system timer, not from a Claude account

Accounts rotate, so nothing that must keep happening may depend on one account's scheduled task. On a machine that
is always on and signed in to `gh` and an agent CLI (the Mac Mini, or a Linux box), `scripts/install-repair-timer.sh`
installs a launchd or systemd timer that runs `scripts/repair-cron.sh` every `repair.every_minutes`. Each pass:

- sweeps (`steward.py sweep`), which now reads the PRs untouched longest as well as the newest, reports `held`
  (green but `parked`) and `armed-blocked` instead of `pending`, and gives every red or conflicting PR a `cause`;
- applies the mechanical fixes with no AI (`sweep_apply.py`): machine failures re-run; a PR red only on checks that
  were red on main too is re-run once main is green (never updated, never "fixed"); a hold label comes off a green
  PR whose latest verdict review is CLEAN on its current head; `needs-review` comes off a head that has its review;
- starts at most `repair.max_per_pass` headless repair sessions (`repair_loop.py`), one stuck PR each, oldest
  first, with the playbook for its cause (conflict, migration-order, lint-gate, revert-test-count, armed-blocked,
  code). A PR touched in the last `stall.quiet_minutes` is left to whoever touched it. After
  `repair.max_rounds_per_pr` rounds, or at once when only a person can fix it (a workflow-file PR needing the
  Workflows permission), it gets `repair.escalate_label` and one comment, and the rounds leave it alone until a
  person takes the label off. A session that hits the agent's usage limit does not count as a round.

Whichever account the CLI is signed in to does the work. The hourly steward and fast-builder's fixer lane still run
when an account runs them; the timer is the floor that keeps repairs going when none does.

## 6. CI gets better, not just back to green

Re-running the same failure every hour keeps CI up but never better. Every sweep records one line of CI health per
repo (`~/.build-autopilot/steward-history/`): open PRs by state, hours main has been red, broken runners, the checks
failing most, jobs that passed only on a re-run, merges in the last day and the median hours from open to merge.
Fixed rules over the last `improve.sweeps` sweeps turn what keeps coming back into an `improve` item, worked right
after the repairs and before the PR queue:

- `harden-check`: one check fails on `improve.recurring_check_prs`+ PRs in `improve.recurring_sweeps` sweeps. Find
  the shared cause (a slow or order-dependent test, a stale fixture, a timeout too tight for the runners) and fix it
  in one PR, so every PR it blocked can go green on a re-run.
- `fix-flaky`: a job passed only on a re-run `improve.flaky_reruns` times. Fix the cause (fixed clock, isolated
  state, a realistic timeout); never skip, quarantine or delete the test.
- `repair-runner`: a runner still broken a sweep after it was pulled. Repair it, as in rule 3.
- `fix-main-first`: main red over `stall.main_red_hours`: the steward lane does nothing else first.
- `merge-slowing`: the median open-to-merge time is `improve.slower_merge_pct`% above its recent median. Find the
  stage that grew (review, CI time, queue, rebases) from the sweep and say it in the summary, with the fix.

Each one is filed once as a GitHub issue in that repo (look for an open one with the same title first) and built as
a normal change by the repo's policy. `steward.py health --repo owner/name` prints the history's latest line and what
it says to improve.

## Before you finish

Check rule 2 for every PR you opened, rule 4 if your list is empty, and that every question you raised is in the
build-questions list. Then finish with the autopilot-policy summary.
