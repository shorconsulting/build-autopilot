#!/usr/bin/env python3
"""Act on a `steward.py sweep --out` report without an agent, on an always-on runner box (cron / systemd timer).

Self-healing (build rules, rule 3: a stalled check is restarted, not waited on). Plain code, no AI, two mechanical
repairs only:

  rerun           a PR whose checks failed before reaching the code (checkout, setup, a runner that vanished, a
                  cancel with nothing else of that name): re-run the failed jobs of that workflow run, at most
                  `lanes.infra_reruns_per_pr` times (counted by the run's attempt number), so a real break is not
                  re-run forever.
  restart-checks  a check RUNNING far past `stall.check_running_minutes`: cancel its run. The next pass sees it
                  cancelled, with nothing else of that name, and re-runs it under the rule above.

  retest          a PR red only on checks that were red on main too (`cause: main-shared`): remembered in the
                  --state file, and once main is green again its failed jobs are re-run once, on the same head.
                  Nothing in the PR changes, and its branch is never updated to pick main up.
  unhold          a green PR held by a hold label (`repair.labels.hold`, e.g. `parked`) whose latest verdict
                  review is CLEAN and on its current head: the label comes off, so auto-merge can land it.
  unrequest       a PR with the review-request label (`needs-review`) that already has a review on its current
                  head: the label comes off, so the next push does not buy another paid review.

Right before a re-run, the PR's head is read again: a sweep takes minutes, and re-running the run of a head the PR has
since left would cancel the CI of its current head (one concurrency group per PR). Such a run is left alone.

A check stalled while QUEUED is left alone: it is waiting for a runner, and cancelling it only sends it to the back
of the queue. Capacity (`steward.py capacity`) deals with queues. A PR labelled parked / do-not-merge / hold is
skipped for re-runs. Red code, conflicts and the rest go to repair rounds (repair_loop.py): they need judgement.
Labels in `repair.labels.never_lift` (needs-human, do-not-merge, ...) are a person's and never come off here.

Every action is printed as one line, so the timer's journal is the record.

  python3 sweep_apply.py sweep.json [--dry-run] [--max-actions 20] [--max-attempts 3] [--state retest.json]
"""
import argparse
import json
import os
import re
import subprocess
import sys

SKIP_LABELS = {"parked", "do-not-merge", "hold", "blocked"}


def _rules(rules_path=None):
    path = rules_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rules", "build-rules.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def load_cap(rules_path=None):
    try:
        return int(_rules(rules_path)["lanes"]["infra_reruns_per_pr"])
    except (KeyError, TypeError, ValueError):
        return 3


def load_labels(rules_path=None):
    labels = (_rules(rules_path).get("repair") or {}).get("labels") or {}
    return {"hold": list(labels.get("hold") or ["parked"]), "review_request": labels.get("review_request"),
            "never_lift": set(labels.get("never_lift") or [])}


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


def retest_plan(report, state, max_attempts=3):
    """[(kind, argv, why)] re-runs owed to PRs that were red only because main was, and the new state.

    state: {"<repo>#<pr>": {"head": sha, "runs": [run ids]}}, PRs seen red on main's checks. An entry is paid (its
    runs re-run) on the first pass that finds main green with the PR still on that head, then dropped. An entry whose
    PR moved to another head or closed is dropped unpaid: the new head's own CI decides."""
    out, new = [], {}
    for rep in report.get("repos") or []:
        repo, main = rep["repo"], (rep.get("main") or {}).get("state")
        prs = {str(pr["number"]): pr for pr in rep.get("pull_requests") or []}
        for key, owed in state.items():
            r, _, n = key.rpartition("#")
            if r != repo:
                continue
            pr = prs.get(n)
            if not pr or pr.get("head") != owed.get("head"):
                continue
            if main != "green":
                new[key] = owed
                continue
            if pr.get("state") != "red":
                continue  # green or in flight already: nothing owed
            for f in pr.get("failed_runs") or []:
                if f.get("run_id") in (owed.get("runs") or []) and (f.get("attempt") or 1) <= max_attempts:
                    out.append(("retest", ["gh", "api", "-X", "POST",
                                           "repos/%s/actions/runs/%d/rerun-failed-jobs" % (repo, int(f["run_id"]))],
                                "%s#%s %s was red on main too; main is green now (attempt %d)"
                                % (repo, n, f.get("name"), f.get("attempt") or 1)))
        for n, pr in prs.items():
            if pr.get("cause") == "main-shared" and pr.get("head"):
                runs = sorted({f["run_id"] for f in pr.get("failed_runs") or [] if f.get("run_id")})
                if runs:
                    new["%s#%s" % (repo, n)] = {"head": pr["head"], "runs": runs}
    seen, dedup = set(), []
    for a in out:
        if a[1][-1] not in seen:
            seen.add(a[1][-1])
            dedup.append(a)
    return dedup, new


def label_plan(report, labels):
    """[(kind, argv, why)]: hold labels lifted from green PRs with a CLEAN verdict on their head, and review-request
    labels taken off PRs already reviewed on their head. Reads only what the sweep recorded (`reviews`)."""
    out = []
    hold = [l for l in labels["hold"] if l not in labels["never_lift"]]
    for rep in report.get("repos") or []:
        repo = rep["repo"]
        for pr in rep.get("pull_requests") or []:
            have, rv = set(pr.get("labels") or []), pr.get("reviews") or {}
            if labels["never_lift"] & have or not rv:
                continue

            def drop(label, kind, why):
                out.append((kind, ["gh", "api", "-X", "DELETE",
                                   "repos/%s/issues/%d/labels/%s" % (repo, int(pr["number"]), label)],
                            "%s#%s: %s" % (repo, pr["number"], why)))
            if pr.get("state") == "held" and rv.get("verdict") == "clean" and rv.get("verdict_on_head"):
                for label in hold:
                    if label in have:
                        drop(label, "unhold", "green, latest verdict CLEAN on its head: lift `%s`" % label)
            req = labels.get("review_request")
            if req and req in have and rv.get("any_on_head"):
                drop(req, "unrequest", "already reviewed on its head: take `%s` off" % req)
    return out



def load_hold(paths):
    """{"<repo lowercase> <run>"} from state files of the capacity pass (admit_apply's parked runs): cancelled on
    purpose, so never re-run as a machine failure here; the capacity pass admits them in turn."""
    held = set()
    for path in paths or []:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            held |= {k.lower() for k in data if isinstance(k, str)}
    return held


def plan(report, max_attempts=3, max_actions=20, hold=frozenset()):
    """[(kind, argv, why)]: re-runs for machine failures, cancels for hung running checks. Each run once per pass."""
    out, seen = [], set()
    for rep in report.get("repos") or []:
        repo = rep["repo"]
        for pr in rep.get("pull_requests") or []:
            if SKIP_LABELS & set(pr.get("labels") or []):
                continue
            if pr.get("state") == "red-infra":
                for f in pr.get("infra_runs") or []:
                    rid, attempt = f.get("run_id"), f.get("attempt") or 1
                    if not rid or (repo, rid) in seen:
                        continue
                    seen.add((repo, rid))
                    if ("%s %s" % (repo, rid)).lower() in hold:
                        print("leave %s#%s run %s (%s): parked by the capacity pass, which admits it in turn"
                              % (repo, pr["number"], rid, f.get("name")))
                        continue
                    if attempt > max_attempts:
                        print("leave %s#%s run %s (%s): already on attempt %d, past the %d re-run cap; a lane or "
                              "person looks at it" % (repo, pr["number"], rid, f.get("name"), attempt, max_attempts))
                        continue
                    out.append(("rerun", ["gh", "api", "-X", "POST",
                                          "repos/%s/actions/runs/%d/rerun-failed-jobs" % (repo, int(rid))],
                                "%s#%s %s failed before the code ran (attempt %d)"
                                % (repo, pr["number"], f.get("name"), attempt)))
            elif pr.get("state") == "stalled":
                for s in pr.get("stalled") or []:
                    rid = s.get("run_id")
                    if s.get("status") != "in_progress" or not rid or (repo, rid) in seen:
                        continue
                    seen.add((repo, rid))
                    out.append(("cancel", ["gh", "api", "-X", "POST",
                                           "repos/%s/actions/runs/%d/cancel" % (repo, int(rid))],
                                "%s#%s %s running %d min, hung: cancel, the next pass re-runs it"
                                % (repo, pr["number"], s.get("name"), s.get("minutes") or 0)))
    return out[:max_actions]


def _gh_value(path, jq):
    r = subprocess.run(["gh", "api", path, "--jq", jq], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def superseded(argv, why, read=_gh_value):
    """Why this re-run must not happen, or None. The run's head must still be the open PR's head; when either can't be
    read the re-run waits for the next pass, because a wrong one cancels the PR's live CI."""
    m = re.match(r"repos/([^/]+/[^/]+)/actions/runs/(\d+)/", argv[-1])
    n = re.match(r"\S+#(\d+)", why)
    if not m or not n:
        return "can't tell which pull request it belongs to"
    repo, rid = m.groups()
    run_sha = read("repos/%s/actions/runs/%s" % (repo, rid), ".head_sha")
    pr_sha = read("repos/%s/pulls/%s" % (repo, n.group(1)), 'select(.state == "open") | .head.sha')
    if not run_sha or not pr_sha:
        return "the run's or the open pull request's head can't be read"
    if run_sha != pr_sha:
        return "run is for %s, the pull request is at %s now" % (run_sha[:8], pr_sha[:8])
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("report", nargs="+", help="one or more sweep reports")
    ap.add_argument("--dry-run", action="store_true", help="print what it would do and change nothing")
    ap.add_argument("--max-actions", type=int, default=20, help="cap per report per pass (default 20)")
    ap.add_argument("--max-attempts", type=int, default=None,
                    help="re-run a run only while its attempt is at most this (default lanes.infra_reruns_per_pr)")
    ap.add_argument("--rules", help="build-rules.json (default: the plugin's)")
    ap.add_argument("--hold", action="append", default=[],
                    help="a capacity-pass state file (admit-<owner>.json): its runs are never re-run here")
    ap.add_argument("--state", help="retest state file: PRs red only because main was, re-run once main is green")
    ap.add_argument("--no-labels", action="store_true", help="never lift hold or review-request labels")
    a = ap.parse_args(argv)
    hold = load_hold(a.hold)
    cap = a.max_attempts if a.max_attempts is not None else load_cap(a.rules)
    labels = load_labels(a.rules)
    state = read_state(a.state) if a.state else None
    failed = 0
    for path in a.report:
        with open(path, encoding="utf-8") as fh:
            report = json.load(fh)
        acts = plan(report, cap, a.max_actions, hold)
        if state is not None:
            owed, state = retest_plan(report, state, cap)
            acts += owed[:a.max_actions]
        if not a.no_labels:
            acts += label_plan(report, labels)[:a.max_actions]
        for kind, argv_, why in acts:
            if a.dry_run:
                print("would %s: %s" % (kind, why))
                continue
            stale = superseded(argv_, why) if kind in ("rerun", "retest") else None
            if stale:
                print("leave: %s: %s" % (why, stale))
                continue
            r = subprocess.run(argv_, capture_output=True, text=True)
            if r.returncode == 0:
                print("%s: %s" % (kind, why))
            else:
                failed += 1
                print("%s failed: %s (%s)" % (kind, why, (r.stderr or r.stdout).strip()[:200]))
    if state is not None and not a.dry_run:
        write_state(a.state, state)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
