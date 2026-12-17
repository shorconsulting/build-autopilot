#!/usr/bin/env bash
# One repair pass, run by a system timer (launchd on a Mac, systemd on Linux), never by a Claude scheduled task:
# accounts rotate, the timer and this machine's CLI and gh logins stay. install-repair-timer.sh installs it.
#
#   1. steward.py sweep        read-only: every open PR's state and cause (oldest-stuck included)
#   2. sweep_apply.py          no AI: re-run machine failures, re-run PRs that were red only because main was (once
#                              main is green), lift `parked` on a CLEAN head, take `needs-review` off a reviewed head
#   3. repair_loop.py          at most repair.max_per_pass headless agent sessions, one stuck PR each, with the
#                              playbook for its cause; escalates a PR once after repair.max_rounds_per_pr rounds
#
# Config: ~/.build-autopilot/repair.env (or $REPAIR_ENV), shell assignments:
#   REPOS="owner/repo owner/repo2"   required
#   AGENT_CMD="claude -p --permission-mode acceptEdits"   the headless agent (whichever account it is signed in to)
#   MAX_PER_PASS=1    MAX_PRS=150    DRY_RUN=1 (print only; do one dry pass first)
#   NO_AI=1           mechanical steps only (no agent sessions)
#   AUTO_UPDATE=0     don't move this checkout forward to origin/main before the pass
# gh must be signed in (or GH_TOKEN set) with push access to the repos: repairs push to PR branches and edit labels.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
BASE="${REPAIR_HOME:-$HOME/.build-autopilot}"
ENV_FILE="${REPAIR_ENV:-$BASE/repair.env}"
REPOS=""
AGENT_CMD="claude -p --permission-mode acceptEdits"
MAX_PER_PASS=""
MAX_PRS=150
DRY_RUN=""
NO_AI=""
AUTO_UPDATE=1
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  . "$ENV_FILE"
fi
# launchd and systemd start with a bare PATH: find gh, git, node and the agent CLI where installers put them.
PATH="$HOME/.local/bin:$HOME/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export PATH
mkdir -p -m 700 "$BASE"

if [ -z "$REPOS" ]; then
  echo "repair: no REPOS in $ENV_FILE: nothing to do"
  exit 0
fi

# One pass at a time: a repair session can outlast the timer's interval.
LOCK="$BASE/repair.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +180 2>/dev/null)" ]; then
    echo "repair: removing a lock older than 3 hours (a pass that died)"
    rmdir "$LOCK" 2>/dev/null || true
    mkdir "$LOCK"
  else
    echo "repair: another pass is running; skipping"
    exit 0
  fi
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT

# Forward-only self-update, as capacity-cron.sh does: a merged fix goes live on the next pass.
if [ "$AUTO_UPDATE" = 1 ] && [ -z "${REPAIR_UPDATED:-}" ] && [ -z "$DRY_RUN" ] && git -C "$ROOT" rev-parse --git-dir >/dev/null 2>&1; then
  before="$(git -C "$ROOT" rev-parse HEAD)"
  if git -C "$ROOT" fetch -q origin main 2>/dev/null && git -C "$ROOT" merge-base --is-ancestor HEAD FETCH_HEAD \
      && [ "$(git -C "$ROOT" rev-parse FETCH_HEAD)" != "$before" ] && git -C "$ROOT" checkout -q --detach FETCH_HEAD; then
    if bash -n "$HERE/repair-cron.sh"; then
      echo "self-update: $before -> $(git -C "$ROOT" rev-parse HEAD)"
      rmdir "$LOCK" 2>/dev/null || true
      trap - EXIT
      REPAIR_UPDATED=1 exec bash "$HERE/repair-cron.sh" "$@"
    fi
    echo "self-update: the new script does not parse; staying on $before"
    git -C "$ROOT" checkout -q --detach "$before"
  fi
fi

dry=""
[ -z "$DRY_RUN" ] || dry="--dry-run"
repo_args=""
for r in $REPOS; do
  repo_args="$repo_args --repo $r"
done
echo "repair pass $(date -u +%Y-%m-%dT%H:%M:%SZ) on $(hostname) for $REPOS"
SWEEP="$BASE/repair-sweep.json"
# shellcheck disable=SC2086
if ! python3 "$HERE/steward.py" sweep $repo_args --max-prs "$MAX_PRS" --no-history --min-rate 500 --out "$SWEEP"; then
  echo "repair: the sweep failed; nothing acted on"
  exit 1
fi
python3 "$HERE/sweep_apply.py" "$SWEEP" $dry --state "$BASE/retest-state.json" \
  || echo "repair: some mechanical steps failed (see above)"
if [ -n "$NO_AI" ]; then
  exit 0
fi
per=""
[ -z "$MAX_PER_PASS" ] || per="--max-per-pass $MAX_PER_PASS"
# shellcheck disable=SC2086
python3 "$HERE/repair_loop.py" "$SWEEP" $dry $per --state "$BASE/repair-state.json" \
  --workdir "$BASE/repair-clones" --agent-cmd "$AGENT_CMD"
