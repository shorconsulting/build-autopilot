# build-autopilot

A Claude Code plugin that finds where your builds wait on a person, and lets each repo choose how far a change may
go without one.

Most of the delay in an AI-built project isn't the build. It's the gap after the tests pass, while a person gets
around to merging, releasing, or answering a question. The people running these projects often aren't engineers,
so a human "review" step is a click with no real check behind it. Build Autopilot replaces that click with an AI
review and keeps people for the decisions they can actually make: spending money, deleting real data, messaging
customers, credentials, legal and pricing text.

Works for anyone with GitHub repos: each person gets their own page on first run and chooses which repos it tracks.
Nothing about any particular person's repos is built in.

## The parts

| Part | What it does |
|---|---|
| `scripts/audit.py` | Read-only. For each repo: how long changes wait after tests pass, how long tests take, repeat test runs, how releases happen, which automation GitHub has turned on, and how often Claude sessions stopped to ask (counts only; no transcript text leaves your computer). Ends with recommendations, each with pros, cons, risk and hours saved. |
| The Build Autopilot page | Shows each repo's audit, lets you turn recommendations on, and holds each repo's settings, plus each builder's own interruption preferences. One page per person or team; its link is kept in `~/.build-autopilot/config.json`. Pick a repo from the list; copy its settings to other repos in one step. |
| `/build-autopilot:setup`, `:install`, `:audit`, `:apply`, `:settings` | `setup` makes or connects your page and picks your repos; `install` takes a repo through every remaining step; `audit` fills the page; `apply` writes a repo's settings into `.github/autopilot.json` with one pull request; `apply --me` saves your own preferences on this computer. |
| `autopilot-policy` skill | Makes every Claude session in a repo follow that repo's settings. |
| `build-rules` skill and `rules/build-rules.json` | The rules every build follows in every repo, with no per-repo switch: questions go in the build-questions list and reach the person's phone once a day (4:52 pm Central); a lane is not done until its pull requests are merged and green; stalled CI and lanes are restarted; a lane that runs out of work asks the steward for the next batch. A `SessionStart` note reminds every session, and a `Stop` hook (`scripts/finish_guard.py`) holds a session whose branch's PR is still red or running. |
| `scripts/steward.py` and `/build-autopilot:steward` | The always-on steward. Every hour it sweeps the tracked repos for red pull requests (machine failures apart from real ones), stalled checks, conflicts, green PRs nobody is landing, idle drafts, `fast-builder/wip/*` branches with no PR, broken self-hosted runners and a red default branch, then re-runs, restarts, hands back or resumes them. Each sweep also records a CI health line, and what keeps coming back (a check failing on many PRs, a flaky job, a runner still broken, merges slowing) becomes a fix rather than another re-run. `--install` sets up the hourly sweep and the daily questions digest. |
| `scripts/repair-cron.sh` and `scripts/install-repair-timer.sh` | Repair rounds that need no Claude schedule: a launchd or systemd timer on an always-on machine sweeps, re-runs PRs that were red only because main was (once main is green), lifts `parked` on a CLEAN head and `needs-review` on a reviewed one, then starts one headless repair session per stuck PR with the playbook for why it is stuck (conflict, migration order, lint gate, blocked auto-merge, code). After five rounds, or at once when only a person can fix it, it labels the PR `needs-human` with one comment. Whichever account the CLI there is signed in to does the work. |
| `scripts/lanes.py` | Change types (`policy`, `ci`, `light`, `normal`: how much CI and review a pull request gets, and drafts get none until marked ready). Phases and test lanes: what each phase sets, which `tests.suites` a set of changed files runs (so the mobile suite runs when the app or the database changes, and not otherwise), and rewriting a workflow's `paths:` list from the policy. Waves (`phase: prelaunch`, the `wave` test lane) are the default. |
| Context efficiency (in `scripts/audit.py` and the page) | Per repo, from the same transcripts: Read and Bash results over 20k characters, the Opus / Sonnet / Haiku mix, weighted token spend and the subagent share, tool-error rate, with fixed recommendations (counts only). |
| History and deltas (in `scripts/audit.py`) | Every audit appends one line per repo to `~/.build-autopilot/history/` (`--history-dir` to move it); the next audit shows what changed since, next to each number on the page, and which settings were changed. |
| Proposals (in `scripts/audit.py` and the page) | Four fixed rules over the history propose a settings change or a `CLAUDE.md` line, with evidence and a Turn on choice; they land only through the `apply` pull request a person merges (`docs/policy.md`, "Proposals"). |
| `scripts/ci_cost.py` and `/build-autopilot:cost` | Read-only. What CI costs over 7, 14 and 30 days -- by workflow, by trigger, by job, by runner, and on cancelled or failed runs -- billed the way GitHub bills (each job rounded up to a minute), and the standard CI cost rules each workflow breaks, with the dollars each fix saves. The rules are on for every repo by default (`ci_cost` in `docs/policy.md`); `apply` makes the fixes. Also `audit.py --cost`. |
| `scripts/read_cap.py` (hook, opt-in) | Refuses a `Read` with no `limit` on a file over 300 lines when the repo's `.github/autopilot.json` has `"read_cap": true`; allows everything else and never fails closed. |
| `docs/policy.md` | The settings, field by field, and what enforces each one today. |
| `templates/github/` (v2) | The GitHub gate: a workflow that reviews every pull request with Claude, adds a second security review for sensitive files, and turns on auto-merge when the settings allow. Installed by `/build-autopilot:apply` following `docs/v2-install.md`; design and threat model in `docs/v2-report.md`. |

## Install (once per Mac login)

```bash
claude plugin marketplace add shorconsulting/build-autopilot
```

```bash
claude plugin install build-autopilot@build-autopilot
```

Updates: `claude plugin marketplace update build-autopilot`, then restart Claude.

Needs `python3` (3.9+), `git`, and `gh` logged in with read access to the repos you audit. Then run `/build-autopilot:setup`:
it asks whether you already have a page (for example one a teammate shared with you as an Editor) or makes you a new
one, then lists the repos you've pushed to lately and asks which to track.

## Use

```
/build-autopilot:setup                         # first run: your page and which repos it tracks
/build-autopilot:install                       # take the current repo through every remaining step
/build-autopilot:audit                         # the current repo, last 30 days
/build-autopilot:audit owner/repo              # add or refresh one repo
/build-autopilot:audit --org my-org            # every repo in an org pushed to in the window
/build-autopilot:cost                          # CI cost, 7/14/30 days, and the standard rules it breaks
/build-autopilot:settings                      # open the page
/build-autopilot:apply                         # put the page's choices into the current repo
/build-autopilot:apply --me                    # your own preferences, on this computer
/build-autopilot:steward                       # sweep for red and unfinished work and resume it
/build-autopilot:steward --install             # the hourly sweep and the daily 5 pm questions digest
```

### Without Claude

```bash
python3 scripts/audit.py --repo owner/repo --since 30d --out audit.json
python3 scripts/audit.py --org my-org --tz America/New_York --out audit.json
python3 scripts/ci_cost.py --repo owner/repo --out cost.json
```

## Safe by default

- A repo with no settings behaves exactly as it does today.
- The audit and the steward's sweep never change anything; the steward acts only within each repo's settings.
- Settings reach a repo only through a pull request that a person merges. That pull request is never auto-merged.
- Claude sessions never edit `.github/autopilot.json`.
- Sign-in, payments, health data, database changes and the automation rules themselves get two independent AI
  reviews by default (or wait for a person, if you choose).
- Claude Code's own safety rules still apply on top of the settings.
