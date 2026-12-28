#!/usr/bin/env python3
"""Repair rounds: start one headless agent session per stuck PR, from a system timer, with no Claude schedule.

Build rule 2 says a PR is never just left red. The hourly steward and fast-builder's fixer lane only act while some
Claude account runs them, and accounts rotate, so stuck PRs that no live lane owns piled up (HPortHealth/app,
Dec 2026: ~20 a day fixed by hand). This script is the loop that does not depend on any account: launchd or systemd
runs `repair-cron.sh` every `repair.every_minutes`; it sweeps, applies the mechanical fixes (sweep_apply.py), then
calls this. Whichever account the agent CLI on that machine is signed in to does the work.

Each pass, for each sweep report:
  1. Candidates: PRs in state `red` (cause not `main-shared`, which sweep_apply re-runs once main is green),
     `conflict`, `armed-blocked`, or cause `workflow-permission`. Skipped: drafts, PRs touched in the last
     `stall.quiet_minutes` (someone is on it), PRs whose `lane:` lane is live on the bus (the sweep cannot tell, so
     the quiet window stands in for it), and PRs with a `never_lift` label (a person's).
  2. Round state per PR (--state): the head we last worked on, rounds spent, when. A PR is not tried again on the
     same head within `repair.retry_same_head_hours` (the last round changed nothing; trying again costs the same).
     After `repair.max_rounds_per_pr` rounds it is escalated ONCE: the `repair.escalate_label` label and one comment
     saying what was tried. `workflow-permission` is escalated at once (only an org admin can grant it).
  3. At most `repair.max_per_pass` sessions (oldest-stuck first), each in the repo's own clone under --workdir, on
     the PR's own branch, with a brief (`brief()`) that carries the playbook for its cause and the rules every round
     keeps: never merge the base in unless the cause needs it, never weaken a gate, never close a PR with a diff.
  4. A session that ends on the agent's usage limit does not count as a round, and stops the pass.

    python3 repair_loop.py sweep.json [--state repair-state.json] [--workdir DIR] [--dry-run]
        [--agent-cmd 'claude -p --permission-mode acceptEdits'] [--max-per-pass 1]

Every action is one printed line, so the timer's log is the record.
"""
import argparse
import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RULES_PATH = os.path.join(os.path.dirname(HERE), "rules", "build-rules.json")
CANDIDATE_STATES = ("red", "conflict", "armed-blocked")
LIMIT_RE = re.compile(r"usage limit|rate limit|limit reached|out of (?:extra )?usage|credit balance", re.I)
DEFAULT_TOOLS = ("Read Edit Write Grep Glob Bash(git:*) Bash(gh:*) Bash(npm:*) Bash(npx:*) Bash(node:*) "
                 "Bash(python3:*) Bash(bash:*) Bash(ls:*) Bash(cat:*) Bash(sed:*) Bash(grep:*) Bash(find:*)")

PLAYBOOK = {
    "conflict": (
        "The PR conflicts with its base. Merge the base into the PR branch (git merge origin/<base>), never rebase or "
        "force-push. If the only conflicts are in generated files, resolve them with the repo's own tools rather than "
        "by hand: `.claude/build-questions/questions.jsonl` with `python3 .claude/build-questions/tool/bq.py "
        "resolve-merge`, generated contract and client files with the repo's regen command (HPH: `npm run "
        "regen:generated -- --resolve`). If main already has the same feature, revert the PR's own commits for it "
        "first and then merge main (fewer conflicts than resolving them)."),
    "migration-order": (
        "The migration-order gate failed because the base gained a migration. Renumber this PR's migration above the "
        "base's newest one, in the PR's own number series, and update every comment or file that cites the old "
        "number (HPH: run `HPH_BASE_SHA=$(git rev-parse origin/main) npm run gate -w @hph/ci-gates -- "
        "migration-order`, then `npm run questions -w @hph/conventions -- --write`). Merge the base in first only if "
        "the renumber needs its files. Do this once, now that the gate is red; never renumber ahead of time."),
    "lint-gate": (
        "A lint or convention gate failed. Read its message. If the code breaks the rule, fix the code. If it is a "
        "false positive, change the code so it no longer trips the rule when that is clean; otherwise fix the lint "
        "itself in its own commit, which makes this a gate change (label it as the repo requires and say so in the "
        "PR). Never disable, skip or loosen a check to get green."),
    "revert-test-count": (
        "This is a revert, and the test-count gate fails because a revert removes the tests it reverts. Do not "
        "re-add tests to game the count and do not change the gate in this PR. Comment on the PR with what the gate "
        "reports and add the escalation label (see below): a gate rule for reverts needs a reviewed gate change."),
    "code": (
        "A real check failed. Read the first error lines of each failing job (`gh run view <run> --log-failed`), find "
        "the cause in the PR's diff, and fix it on this branch. If the failure is in code the PR does not touch, "
        "check whether the same check is red on the base: then change nothing and stop (it is re-run once the base "
        "is green). If the base has since fixed it, merge the base in."),
    "armed-blocked": (
        "Auto-merge is on and every check is green, but GitHub reports the PR as blocked. Find what it waits on: a "
        "required check that never ran (re-run the workflow that should produce it), a required review, or a "
        "ruleset. Do not merge the base in just to refresh it. If only a person can unblock it, say exactly what in "
        "a PR comment and add the escalation label."),
}

RULES_EVERY_ROUND = """Rules for every repair round:
- Work only on this PR's own branch, in this checkout. Push with `git push origin HEAD:{branch}` (never force).
  Fetch it again just before you push: someone else may have pushed meanwhile.
- A green PR that is only BEHIND its base is done. Merge the base in only for a conflict, a red check the base has
  since fixed, a migration-order failure, or code the PR needs from the base. Never to keep it current.
- Never weaken a gate: no skipped, quarantined or deleted tests, no lowered thresholds, no disabled lint rules, no
  edits to CI workflows unless the fix is exactly that and the repo's rules allow it.
- Never close the PR unless its diff against the base is empty after merging the base (the base already has it);
  then close it with a comment naming what replaced it.
- Follow the repo's CLAUDE.md (or AGENTS.md) for commit messages, checks to run before pushing and what not to do.
  Run only the light checks for the files you touched; CI runs the rest.
- Do not wait for CI. Push once, then finish with ONE line starting `REPAIR:` that says what you changed, or
  `REPAIR: nothing to change` and why, or `REPAIR: needs a person` and exactly what they must do.
"""


def load_rules(path=RULES_PATH):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    try:
        return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def read_state(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def candidates(report, rules, state, now):
    """[(kind, repo, pr)] in order, kind "repair" or "escalate"; the rest are skipped with a reason printed."""
    rep_cfg = rules.get("repair") or {}
    quiet_h = (rules.get("stall") or {}).get("quiet_minutes", 30) / 60.0
    max_rounds = rep_cfg.get("max_rounds_per_pr") or (rules.get("lanes") or {}).get("max_fix_rounds_per_pr", 5)
    same_head_h = rep_cfg.get("retry_same_head_hours", 6)
    never = set((rep_cfg.get("labels") or {}).get("never_lift") or [])
    escalate_label = rep_cfg.get("escalate_label") or "needs-human"
    out = []
    for rep in report.get("repos") or []:
        repo = rep["repo"]
        prs = sorted(rep.get("pull_requests") or [], key=lambda p: -(p.get("idle_hours") or 0))
        for pr in prs:
            key = "%s#%s" % (repo, pr["number"])
            st = state.get(key) or {}
            cause = pr.get("cause")
            stuck = pr.get("state") in CANDIDATE_STATES and cause != "main-shared"
            if cause == "workflow-permission":
                # Green or red, only a person can land it, so passing checks don't mean it got through: keep the
                # state. The label counts too, in case another machine escalated it or this one lost its state.
                if not st.get("escalated") and escalate_label not in (pr.get("labels") or []):
                    out.append(("escalate", repo, pr))
                continue
            if st and pr.get("state") in ("green", "pending", "held"):
                state.pop(key, None)  # it got through: a later red starts with fresh rounds
                continue
            if st.get("escalated") and escalate_label not in (pr.get("labels") or []):
                state.pop(key, None)  # a person took the label off: they want the rounds to try again
                st = {}
            if not stuck:
                continue
            if never & set(pr.get("labels") or []):
                continue  # a person's: escalated already, or held on purpose
            if (pr.get("idle_hours") or 0) < quiet_h:
                print("skip %s: touched %.0f min ago, someone is on it" % (key, (pr.get("idle_hours") or 0) * 60))
                continue
            if (st.get("rounds") or 0) >= max_rounds:
                out.append(("escalate", repo, pr))
                continue
            last = parse(st.get("last_at"))
            if st.get("head") == pr.get("head") and last and (now - last).total_seconds() < same_head_h * 3600:
                print("skip %s: last round left it on this head %.1f h ago" % (key, (now - last).total_seconds() / 3600))
                continue
            out.append(("repair", repo, pr))
    return out


def brief(repo, pr, rules):
    cause = pr.get("cause") or ("armed-blocked" if pr.get("state") == "armed-blocked" else "code")
    label = (rules.get("repair") or {}).get("escalate_label") or "needs-human"
    failed = ", ".join(pr.get("failed") or []) or "none"
    runs = ", ".join(str(f.get("run_id")) for f in pr.get("failed_runs") or [] if f.get("run_id")) or "none"
    return ("You are a repair round for {repo} pull request #{n} ({title}), branch `{branch}` into `{base}`. It is "
            "stuck: state `{state}`, cause `{cause}`. Failing checks: {failed} (runs: {runs}). Its labels: {labels}.\n\n"
            "The checkout is already on this PR's branch at its head {head}.\n\n"
            "What to do for this cause:\n{play}\n\n{rules_text}\n"
            "If only a person can unblock it, comment on the PR saying exactly what they must do and add the label "
            "`{label}` (`gh api -X POST repos/{repo}/issues/{n}/labels -f 'labels[]={label}'`).\n"
            ).format(repo=repo, n=pr["number"], title=pr.get("title") or "", branch=pr.get("branch"),
                     base=pr.get("base") or "main", state=pr.get("state"), cause=cause, failed=failed, runs=runs,
                     labels=", ".join(pr.get("labels") or []) or "none", head=pr.get("head"),
                     play=PLAYBOOK.get(cause, PLAYBOOK["code"]),
                     rules_text=RULES_EVERY_ROUND.format(branch=pr.get("branch")), label=label)


def escalation_text(pr, st, rules):
    if pr.get("cause") == "workflow-permission":
        return ("Build Autopilot repair rounds can't land this one: it changes a workflow file, and the app that "
                "merges PRs here needs the **Workflows** permission to do that. An org admin grants it in the app's "
                "settings (GitHub > Settings > Developer settings > GitHub Apps > the app > Permissions > "
                "Repository > Workflows: Read and write), or merges this PR by hand.")
    notes = "; ".join(st.get("notes") or [])[-900:] or "no notes"
    return ("Build Autopilot repair rounds tried this PR %d times without getting it green (cause `%s`, failing: "
            "%s). Last notes: %s. It needs a person now; the repair rounds leave it alone until its head changes."
            % (st.get("rounds") or 0, pr.get("cause") or "code", ", ".join(pr.get("failed") or []) or "none", notes))


def gh(args, dry):
    if dry:
        print("would run: gh " + " ".join(shlex.quote(a) for a in args))
        return True
    r = subprocess.run(["gh"] + args, capture_output=True, text=True)
    if r.returncode:
        print("gh %s failed: %s" % (args[:4], (r.stderr or r.stdout).strip()[:200]))
    return r.returncode == 0


def escalate(repo, pr, st, rules, dry):
    label = (rules.get("repair") or {}).get("escalate_label") or "needs-human"
    ok = gh(["api", "-X", "POST", "repos/%s/issues/%d/labels" % (repo, pr["number"]), "-f", "labels[]=" + label], dry)
    ok = gh(["api", "-X", "POST", "repos/%s/issues/%d/comments" % (repo, pr["number"]),
             "-f", "body=" + escalation_text(pr, st, rules) + "\n\n---\n_Build Autopilot repair rounds_"], dry) and ok
    print("escalate %s#%s (%s): %s" % (repo, pr["number"], pr.get("cause"), "done" if ok else "FAILED"))
    return ok


def checkout(workdir, repo, pr, dry):
    """The repo's clone under workdir, on the PR's branch at its head, with no local changes left over."""
    path = os.path.join(workdir, repo.replace("/", "__"))
    steps = []
    if not os.path.isdir(os.path.join(path, ".git")):
        steps.append(["git", "clone", "--filter=blob:none", "https://github.com/%s" % repo, path])
    steps += [["git", "-C", path, "fetch", "-q", "origin", pr["branch"], pr.get("base") or "main"],
              ["git", "-C", path, "merge", "--abort"],
              ["git", "-C", path, "reset", "-q", "--hard"],
              ["git", "-C", path, "clean", "-qfd"],
              ["git", "-C", path, "checkout", "-q", "-B", pr["branch"], "origin/" + pr["branch"]]]
    for s in steps:
        if dry:
            print("would run: " + " ".join(shlex.quote(a) for a in s))
            continue
        r = subprocess.run(s, capture_output=True, text=True)
        if r.returncode and s[3:4] != ["merge"]:
            raise RuntimeError("%s: %s" % (" ".join(s[:4]), (r.stderr or r.stdout).strip()[:200]))
    if not dry:
        head = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        if pr.get("head") and head != pr["head"]:
            raise RuntimeError("branch moved to %s since the sweep (someone pushed): next pass" % head[:10])
    return path


def run_agent(cmd, prompt, cwd, timeout_s, tools):
    argv = shlex.split(cmd)
    if tools and "--allowedTools" not in argv and os.path.basename(argv[0]) == "claude":
        argv += ["--allowedTools", tools]
    try:
        # `--` ends the options: claude's --allowedTools takes a list and would swallow the prompt as one more tool
        # name, leaving no prompt ("Input must be provided ...", Dec 17 2026).
        r = subprocess.run(argv + ["--", prompt], cwd=cwd, capture_output=True, text=True, timeout=timeout_s)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired as exc:
        return 124, ((exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes)
                     else (exc.stdout or "")) + "\n(timed out)"
    except OSError as exc:
        return 127, str(exc)


def outcome_line(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip().startswith("REPAIR:")]
    return lines[-1][len("REPAIR:"):].strip() if lines else ""


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("report", nargs="+", help="sweep reports (steward.py sweep --out)")
    ap.add_argument("--rules", default=RULES_PATH)
    ap.add_argument("--state", default=os.path.join(os.path.expanduser("~"), ".build-autopilot", "repair-state.json"))
    ap.add_argument("--workdir", default=os.path.join(os.path.expanduser("~"), ".build-autopilot", "repair-clones"))
    ap.add_argument("--agent-cmd", default=os.environ.get("REPAIR_AGENT_CMD", "claude -p --permission-mode acceptEdits"))
    ap.add_argument("--allowed-tools", default=os.environ.get("REPAIR_ALLOWED_TOOLS", DEFAULT_TOOLS))
    ap.add_argument("--max-per-pass", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    rules = load_rules(a.rules)
    cfg = rules.get("repair") or {}
    max_pass = a.max_per_pass if a.max_per_pass is not None else cfg.get("max_per_pass", 1)
    timeout_s = int(cfg.get("session_timeout_minutes", 60)) * 60
    state = read_state(a.state)
    now = now_utc()
    started = 0
    for path in a.report:
        with open(path, encoding="utf-8") as fh:
            report = json.load(fh)
        for kind, repo, pr in candidates(report, rules, state, now):
            key = "%s#%s" % (repo, pr["number"])
            st = state.setdefault(key, {})
            if kind == "escalate":
                if escalate(repo, pr, st, rules, a.dry_run) and not a.dry_run:
                    st.update(escalated=True, head=pr.get("head"), escalated_at=iso(now))
                continue
            if started >= max_pass:
                continue
            try:
                cwd = checkout(a.workdir, repo, pr, a.dry_run)
            except RuntimeError as exc:
                print("skip %s: %s" % (key, exc))
                continue
            started += 1
            print("repair %s (%s, cause %s), round %d" % (key, pr.get("state"), pr.get("cause"), (st.get("rounds") or 0) + 1))
            if a.dry_run:
                continue
            code, text = run_agent(a.agent_cmd, brief(repo, pr, rules), cwd, timeout_s, a.allowed_tools)
            said = outcome_line(text)
            if not said and LIMIT_RE.search(text[-2000:]):
                print("stop: the agent is out of usage (%s); this round does not count" % text.strip()[-160:])
                write_state(a.state, state)
                return 0
            if not said and code not in (0, 124):
                # The agent never got to the PR (bad arguments, not signed in, CLI missing): no round spent, but
                # the same head waits retry_same_head_hours so a broken setup does not spin.
                st.update(head=pr.get("head"), last_at=iso(now))
                print("  -> the agent did not run (exit %d): %s; not counted as a round"
                      % (code, text.strip().splitlines()[-1][:200] if text.strip() else "no output"))
                write_state(a.state, state)
                continue
            st.update(head=pr.get("head"), last_at=iso(now), rounds=(st.get("rounds") or 0) + 1,
                      escalated=False)
            st["notes"] = ((st.get("notes") or []) + ["round %d: %s" % (st["rounds"], said or "exit %d" % code)])[-5:]
            print("  -> %s" % (said or "no REPAIR line (exit %d)" % code))
            write_state(a.state, state)
    if not a.dry_run:
        write_state(a.state, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
