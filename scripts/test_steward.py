import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import finish_guard  # noqa: E402
import steward  # noqa: E402

NOW = dt.datetime(2026, 11, 15, 21, 0, tzinfo=dt.timezone.utc)
REPO = "acme/app"


def run(id_, name, status="completed", conclusion="success", started="2026-11-15T20:00:00Z"):
    return {"id": id_, "name": name, "status": status, "conclusion": conclusion, "started_at": started,
            "details_url": "https://github.com/acme/app/actions/runs/1/job/%d" % id_}


def job(id_, runner, conclusion="success", step=None):
    steps = [{"name": step, "conclusion": "failure"}] if step else [{"name": "Run tests", "conclusion": conclusion}]
    return {"id": id_, "runner_name": runner, "conclusion": conclusion, "steps": steps,
            "completed_at": "2026-11-15T20:10:00Z"}


def pr(n, sha, base="main", head=None, draft=False, created="2026-11-10T00:00:00Z", updated="2026-11-15T20:00:00Z",
       labels=(), auto=False):
    return {"number": n, "title": "PR %d" % n, "draft": draft, "created_at": created, "updated_at": updated,
            "head": {"sha": sha, "ref": head or "feature/%d" % n}, "base": {"ref": base},
            "labels": [{"name": l} for l in labels], "auto_merge": {"x": 1} if auto else None}


class FakeGitHub:
    """Answers the REST paths the steward reads, from dictionaries."""

    def __init__(self, pulls, checks, jobs=None, mergeable=None, main_runs=(), wip=(), runs=(), workflows=()):
        self.pulls, self.checks, self.jobs = pulls, checks, jobs or {}
        self.workflows = list(workflows)
        self.mergeable, self.main_runs, self.wip, self.runs = mergeable or {}, list(main_runs), list(wip), list(runs)
        self.calls, self.closed, self.attempts = [], [], {}

    def __call__(self, path):
        self.calls.append(path)
        base = path.split("?")[0]
        if base == "repos/%s" % REPO:
            return {"default_branch": "main"}
        if base == "repos/%s/pulls" % REPO:
            if "state=closed" in path:
                return self.closed
            return self.pulls if path.endswith("&page=1") else []
        if base.startswith("repos/%s/pulls/" % REPO) and base.endswith("/reviews"):
            return getattr(self, "reviews", {}).get(int(base.split("/")[-2]), [])
        if base.startswith("repos/%s/pulls/" % REPO):
            n = int(base.rsplit("/", 1)[1])
            return {"mergeable_state": self.mergeable.get(n, "clean")}
        if base.endswith("/check-runs"):
            return {"check_runs": self.checks.get(base.split("/")[-2], [])}
        if base.startswith("repos/%s/actions/jobs/" % REPO):
            return self.jobs.get(int(base.rsplit("/", 1)[1]), {})
        if base == "repos/%s/actions/workflows" % REPO:
            return {"workflows": self.workflows}
        if base == "repos/%s/actions/runs" % REPO:
            if "head_sha=" in path:
                return {"workflow_runs": getattr(self, "head_runs", [])}
            if "event=push" in path:
                return {"workflow_runs": self.main_runs}
            return {"workflow_runs": [r for r, _ in self.runs]}
        if "/attempts/" in base:
            return {"jobs": self.attempts.get(int(base.split("/")[-4]), [])}
        if base.endswith("/jobs"):
            rid = int(base.split("/")[-2])
            return {"jobs": next(j for r, j in self.runs if r["id"] == rid)}
        if "matching-refs" in base:
            return [{"ref": "refs/heads/" + b} for b in self.wip]
        raise AssertionError("unexpected path " + path)


class Sweep(unittest.TestCase):
    def sweep(self, fake, **rule_overrides):
        rules = steward.load_rules()
        for k, v in rule_overrides.items():
            rules["steward"][k] = v
        with mock.patch.object(steward, "api", fake):
            rep = steward.Sweeper(rules, now=NOW).sweep_repo(REPO)
        return rep, steward.actions_for(rep, rules)

    def states(self, rep):
        return {p["number"]: p["state"] for p in rep["pull_requests"]}

    def test_sorts_each_pr_into_one_state(self):
        fake = FakeGitHub(
            pulls=[pr(1, "a"), pr(2, "b"), pr(3, "c"), pr(4, "d", draft=True, updated="2026-11-01T00:00:00Z"),
                   pr(5, "e", base="feature/1"), pr(6, "f"), pr(7, "g"), pr(8, "h", auto=True),
                   pr(9, "i", draft=True)],
            checks={"a": [run(11, "test", conclusion="failure")],
                    "b": [run(21, "build", conclusion="failure"), run(22, "gates", conclusion="failure")],
                    "c": [run(31, "test", status="queued", conclusion=None, started="2026-11-15T19:00:00Z")],
                    "f": [run(61, "test")], "g": [run(71, "test")], "h": [run(81, "test")]},
            jobs={11: job(11, "hph-ci-1", "failure", step="Run tests"),
                  21: job(21, "runner-2", "failure", step="Checkout"),
                  22: job(22, "hph-ci-1", "failure", step="Every gate green")},
            mergeable={7: "dirty"})
        rep, acts = self.sweep(fake)
        self.assertEqual(self.states(rep), {1: "red", 2: "red-infra", 3: "stalled", 4: "draft", 5: "stacked",
                                            6: "green", 7: "conflict", 8: "pending", 9: "draft-active"})
        self.assertEqual(rep["pull_requests"][0]["failed"], ["test"])
        self.assertEqual([a["do"] for a in acts], ["rerun", "restart-checks", "fix", "rebase", "land", "resume"])

    def duplicates(self, live, dead_conclusion="cancelled", mergeable="blocked"):
        """HPH #11643 as swept on 2026-12-23: run 900 was cancelled when run 901 (same head) was re-run. 901 kept
        `static-b` from its first attempt and has not created `test-legs` or `gates` yet."""
        fake = FakeGitHub(
            pulls=[pr(1, "a")],
            checks={"a": [run(11, "tests", conclusion="cancelled", started="2026-11-15T20:40:46Z"),
                          run(12, "static-b", conclusion="cancelled", started="2026-11-15T20:40:46Z"),
                          run(13, "test-legs", conclusion="cancelled", started="2026-11-15T20:41:15Z"),
                          run(14, "gates", conclusion="failure", started="2026-11-15T20:41:29Z"),
                          run(21, "tests", status="in_progress", conclusion=None, started="2026-11-15T20:41:52Z"),
                          run(22, "static-b", started="2026-11-15T20:17:40Z")]},
            jobs={n: dict(job(n, "r", "failure", step="Every gate green") if n == 14 else job(n, "r", "cancelled"),
                          run_id=900, run_attempt=2) for n in (11, 12, 13, 14)},
            mergeable={1: mergeable})
        same = {"workflow_id": 7, "event": "pull_request", "head_branch": "feature/1"}
        fake.head_runs = [dict(same, id=900, status="completed", conclusion=dead_conclusion,
                               run_started_at="2026-11-15T20:40:12Z"), dict(same, **live)]
        return fake

    def test_a_cancelled_duplicate_of_a_live_run_is_not_re_run(self):
        live = {"id": 901, "status": "in_progress", "conclusion": None, "run_started_at": "2026-11-15T20:41:12Z"}
        fake = self.duplicates(live)
        rep, acts = self.sweep(fake)
        self.assertEqual(self.states(rep), {1: "pending"})
        self.assertEqual(rep["pull_requests"][0]["infra_runs"] + rep["pull_requests"][0]["failed_runs"], [])
        self.assertEqual(acts, [])
        # Between two jobs the live run shows no running check: still pending, never green.
        fake.checks["a"] = [c for c in fake.checks["a"] if c["id"] != 21]
        self.assertEqual(self.states(self.sweep(fake)[0]), {1: "pending"})

    def test_a_live_run_of_another_event_or_workflow_does_not_excuse_a_cancelled_one(self):
        for other in ({"event": "push"}, {"workflow_id": 8}, {"head_branch": "feature/2"}):
            live = dict({"id": 901, "status": "in_progress", "conclusion": None,
                         "run_started_at": "2026-11-15T20:41:12Z"}, **other)
            self.assertEqual(self.states(self.sweep(self.duplicates(live))[0]), {1: "red-infra"}, other)

    def test_of_two_cancelled_duplicates_only_the_last_started_is_re_run(self):
        for started, state in (("2026-11-15T20:41:12Z", "pending"), ("2026-11-15T20:17:29Z", "red-infra")):
            other = {"id": 901, "status": "completed", "conclusion": "cancelled", "run_started_at": started}
            self.assertEqual(self.states(self.sweep(self.duplicates(other))[0]), {1: state}, started)

    def test_a_run_that_failed_by_itself_still_counts_beside_a_live_one(self):
        live = {"id": 901, "status": "in_progress", "conclusion": None, "run_started_at": "2026-11-15T20:41:12Z"}
        rep, _ = self.sweep(self.duplicates(live, dead_conclusion="failure"))
        self.assertEqual(rep["pull_requests"][0]["failed"], ["gates"])

    def test_a_long_check_has_its_own_running_limit(self):
        # wyset's migrate takes about two hours when healthy: at 120 minutes it is still running, not hung
        fake = FakeGitHub(pulls=[pr(1, "a"), pr(2, "b")],
                          checks={"a": [run(11, "migrate", status="in_progress", conclusion=None,
                                            started="2026-11-15T19:00:00Z")],
                                  "b": [run(21, "test", status="in_progress", conclusion=None,
                                            started="2026-11-15T19:00:00Z")]},
                          jobs={11: {"id": 11, "run_id": 1, "run_attempt": 1},
                                21: {"id": 21, "run_id": 2, "run_attempt": 1}})
        rep, _ = self.sweep(fake)
        self.assertEqual(self.states(rep), {1: "pending", 2: "stalled"})

    def test_an_unreadable_run_does_not_skip_the_repo(self):
        # 2026-12-04: one run's jobs endpoint answered 502 and every repo's sweep was skipped
        bad = [({"id": 100 + i, "name": "CI"}, [job(200 + i, "mini-2", "failure", step="Checkout"),
                                                 job(300 + i, "hph-ci-%d" % i)]) for i in range(3)]
        fake = FakeGitHub(pulls=[pr(1, "a")], checks={"a": [run(11, "test")]}, runs=bad)

        def flaky(path):
            if path.startswith("repos/%s/actions/runs/101/jobs" % REPO):
                raise steward.GhError("gh: Server Error (HTTP 502)")
            return fake(path)
        rep, _ = self.sweep(flaky)
        self.assertEqual(self.states(rep), {1: "green"})

    def test_broken_runner_is_found_and_needs_a_person(self):
        bad = [({"id": 100 + i, "name": "CI"}, [job(200 + i, "mini-2", "failure", step="Checkout"),
                                                 job(300 + i, "hph-ci-%d" % i)]) for i in range(3)]
        fake = FakeGitHub(pulls=[], checks={}, runs=bad)
        rep, acts = self.sweep(fake)
        self.assertEqual([r["runner"] for r in rep["runners"]], ["mini-2"])
        self.assertEqual(acts[0]["do"], "fix-runner")
        self.assertFalse(acts[0]["needs_person"])  # the steward repairs runners itself

    def test_a_runner_that_also_passes_is_not_broken(self):
        runs = [({"id": 1, "name": "CI"}, [job(1, "mini-1", "failure", step="Checkout"), job(2, "mini-1"),
                                           job(3, "mini-1", "failure", step="Checkout"),
                                           job(4, "mini-1", "failure", step="Checkout")])]
        rep, _ = self.sweep(FakeGitHub(pulls=[], checks={}, runs=runs))
        self.assertEqual(rep["runners"], [])

    def test_red_main_since_the_first_failure_after_the_last_green(self):
        main_runs = [{"name": "CI", "conclusion": "failure", "created_at": "2026-11-15T18:00:00Z"},
                     {"name": "Auto-merge", "conclusion": "skipped", "created_at": "2026-11-15T17:00:00Z"},
                     {"name": "CI", "conclusion": "cancelled", "created_at": "2026-11-15T16:00:00Z"},
                     {"name": "CI", "conclusion": "failure", "created_at": "2026-11-15T15:00:00Z"},
                     {"name": "CI", "conclusion": "success", "created_at": "2026-11-15T12:00:00Z"},
                     {"name": "CI", "conclusion": "failure", "created_at": "2026-11-15T10:00:00Z"}]
        rep, acts = self.sweep(FakeGitHub(pulls=[], checks={}, main_runs=main_runs))
        self.assertEqual(rep["main"]["state"], "red")
        self.assertEqual(rep["main"]["red_since"], "2026-11-15T15:00:00Z")
        self.assertEqual(rep["main"]["red_hours"], 6.0)
        self.assertEqual(acts[0]["do"], "fix-main")
        self.assertTrue(acts[0]["needs_person"])  # over main_red_hours

    def test_a_deleted_workflows_last_failure_does_not_keep_main_red(self):
        # A broken workflow file leaves one nameless startup_failure run, then GitHub marks the workflow deleted.
        main_runs = [{"name": "CI", "workflow_id": 1, "conclusion": "success", "created_at": "2026-11-15T18:00:00Z"},
                     {"name": "", "workflow_id": 9, "conclusion": "startup_failure",
                      "created_at": "2026-11-10T10:00:00Z"},
                     {"name": "Old", "workflow_id": 8, "conclusion": "failure", "created_at": "2026-11-09T10:00:00Z"},
                     {"name": "CI", "workflow_id": 1, "conclusion": "failure", "created_at": "2026-11-09T09:00:00Z"}]
        workflows = [{"id": 1, "name": "CI", "state": "active"}, {"id": 8, "name": "Old", "state": "disabled_manually"}]
        rep, acts = self.sweep(FakeGitHub(pulls=[], checks={}, main_runs=main_runs, workflows=workflows))
        self.assertEqual(rep["main"]["state"], "green")
        self.assertEqual(rep["main"]["failed"], [])
        self.assertIsNone(rep["main"]["red_hours"])
        self.assertNotIn("fix-main", [a["do"] for a in acts])

    def test_an_active_workflow_still_turns_main_red(self):
        main_runs = [{"name": "CI", "workflow_id": 1, "conclusion": "failure", "created_at": "2026-11-15T18:00:00Z"}]
        workflows = [{"id": 1, "name": "CI", "state": "active"}]
        rep, _ = self.sweep(FakeGitHub(pulls=[], checks={}, main_runs=main_runs, workflows=workflows))
        self.assertEqual(rep["main"]["failed"], ["CI"])

    def test_health_line_counts_flaky_jobs_and_merges(self):
        runs = [({"id": 5, "name": "CI", "run_attempt": 2, "conclusion": "success"}, [job(50, "hph-ci-1")])]
        fake = FakeGitHub(pulls=[pr(1, "a")], checks={"a": [run(11, "contract", conclusion="failure")]},
                          jobs={11: job(11, "x", "failure", step="Contract tests")}, runs=runs)
        fake.attempts = {5: [job(49, "hph-ci-1", "failure", step="Contract tests") | {"name": "contract"}]}
        fake.closed = [{"merged_at": "2026-11-15T20:00:00Z", "created_at": "2026-11-15T10:00:00Z"},
                       {"merged_at": None, "created_at": "2026-11-15T10:00:00Z"},
                       {"merged_at": "2026-11-10T20:00:00Z", "created_at": "2026-11-10T10:00:00Z"}]
        rep, _ = self.sweep(fake)
        health = rep["health"]
        self.assertEqual(health["failing_checks"], {"contract": 1})
        self.assertEqual(health["flaky"], {"CI / contract": {"step": "Contract tests", "count": 1}})
        self.assertEqual((health["merged_24h"], health["median_hours_to_merge"]), (1, 10.0))

    def test_leftover_wip_branches_without_a_pr(self):
        fake = FakeGitHub(pulls=[pr(1, "a", head="fast-builder/wip/core-1")], checks={"a": [run(1, "t")]},
                          wip=["fast-builder/wip/core-1", "fast-builder/wip/core-2"])
        rep, acts = self.sweep(fake)
        self.assertEqual(rep["leftover_branches"], ["fast-builder/wip/core-2"])
        self.assertEqual(acts[-1], {"do": "resume-branch", "repo": REPO, "branch": "fast-builder/wip/core-2"})

    def test_lane_comes_from_the_label(self):
        fake = FakeGitHub(pulls=[pr(1, "a", labels=["fast-builder", "lane:core"])],
                          checks={"a": [run(11, "t", conclusion="failure")]},
                          jobs={11: job(11, "x", "failure", step="Run tests")})
        rep, acts = self.sweep(fake)
        self.assertEqual(acts[0]["lane"], "core")

    def test_past_the_cap_prs_are_not_classified(self):
        fake = FakeGitHub(pulls=[pr(1, "a"), pr(2, "b", created="2026-11-11T00:00:00Z")],
                          checks={"a": [run(11, "t", conclusion="failure")], "b": [run(21, "t", conclusion="failure")]},
                          jobs={11: job(11, "x", "failure", step="Checkout"), 21: job(21, "x", "failure", step="Checkout")})
        rep, _ = self.sweep(fake, max_prs_classified=1)
        self.assertEqual(self.states(rep), {1: "red-infra", 2: "red"})
        self.assertFalse(any("/actions/jobs/21" in c for c in fake.calls))

    def test_pages_are_fetched_by_hand(self):
        calls = []

        def fake(path):
            calls.append(path)
            return [{"n": i} for i in range(100)] if path.endswith("&page=1") else [{"n": 100}]
        with mock.patch.object(steward, "api", fake):
            self.assertEqual(len(steward.paged("repos/x/pulls?state=open")), 101)
        self.assertEqual(calls, ["repos/x/pulls?state=open&per_page=100&page=1",
                                 "repos/x/pulls?state=open&per_page=100&page=2"])


def h(**kw):
    base = {"repo": REPO, "failing_checks": {}, "flaky": {}, "broken_runners": [], "main_red_hours": None,
            "median_hours_to_merge": None}
    base.update(kw)
    return base


class StuckStates(unittest.TestCase):
    """Dec 2026: the states and causes that let stuck PRs be repaired instead of read as pending or plain red."""

    def sweep(self, fake):
        rules = steward.load_rules()
        with mock.patch.object(steward, "api", fake):
            rep = steward.Sweeper(rules, now=NOW).sweep_repo(REPO)
        return rep, steward.actions_for(rep, rules)

    def by_n(self, rep):
        return {p["number"]: p for p in rep["pull_requests"]}

    def test_held_and_armed_blocked_are_not_pending_and_behind_is_not_stuck(self):
        fake = FakeGitHub(pulls=[pr(1, "a", labels=["parked"], auto=True), pr(2, "b", auto=True),
                                 pr(3, "c", auto=True), pr(4, "d")],
                          checks={k: [run(i, "test")] for i, k in enumerate("abcd")},
                          mergeable={2: "blocked", 3: "behind", 4: "behind"})
        rep, acts = self.sweep(fake)
        self.assertEqual({n: p["state"] for n, p in self.by_n(rep).items()},
                         {1: "held", 2: "armed-blocked", 3: "pending", 4: "green"})
        self.assertEqual([(a["do"], a["pr"]) for a in acts], [("unhold", 1), ("unblock", 2), ("land", 4)])

    def test_red_only_on_mains_red_checks_is_retested_not_fixed(self):
        main_runs = [{"name": "CI", "conclusion": "failure", "created_at": "2026-11-15T20:00:00Z", "head_sha": "m"}]
        fake = FakeGitHub(pulls=[pr(1, "a"), pr(2, "b")],
                          checks={"m": [run(1, "typecheck", conclusion="failure")],
                                  "a": [run(11, "typecheck", conclusion="failure")],
                                  "b": [run(21, "typecheck", conclusion="failure"), run(22, "test", conclusion="failure")]},
                          jobs={11: dict(job(11, "r", "failure", step="Run tests"), run_id=111, run_attempt=1),
                                21: job(21, "r", "failure", step="Run tests"),
                                22: job(22, "r", "failure", step="Run tests")},
                          main_runs=main_runs)
        rep, acts = self.sweep(fake)
        prs = self.by_n(rep)
        self.assertEqual(rep["main"]["failed_checks"], ["typecheck"])
        self.assertEqual((prs[1]["cause"], prs[2]["cause"]), ("main-shared", "code"))
        self.assertEqual(prs[1]["failed_runs"], [{"name": "typecheck", "run_id": 111, "attempt": 1}])
        self.assertIn(("retest-after-main", 1), [(a["do"], a.get("pr")) for a in acts])
        self.assertIn(("fix", 2), [(a["do"], a.get("pr")) for a in acts])

    def test_causes_from_the_failing_check(self):
        fake = FakeGitHub(pulls=[pr(1, "a"), pr(2, "b"), pr(3, "c", head="dependabot/github_actions/x"), pr(4, "d")],
                          checks={"a": [run(1, "static (Migration order)", conclusion="failure")],
                                  "b": [run(2, "lint", conclusion="failure")], "c": [run(3, "test")],
                                  "d": [run(4, "test")]},
                          jobs={1: job(1, "r", "failure", step="Run gate"), 2: job(2, "r", "failure", step="Lint")},
                          mergeable={4: "dirty"})
        rep, acts = self.sweep(fake)
        self.assertEqual({n: p["cause"] for n, p in self.by_n(rep).items()},
                         {1: "migration-order", 2: "lint-gate", 3: "workflow-permission", 4: "conflict"})
        esc = [a for a in acts if a["do"] == "escalate"]
        self.assertEqual([a["pr"] for a in esc], [3])
        self.assertTrue(esc[0]["needs_person"])

    def test_verdict_on_head_read_only_for_labelled_prs(self):
        fake = FakeGitHub(pulls=[pr(1, "a", labels=["parked", "needs-review"]), pr(2, "b")],
                          checks={"a": [run(1, "test")], "b": [run(2, "test")]})
        fake.reviews = {1: [{"state": "COMMENTED", "body": "VERDICT: CHANGES\n1. x", "commit_id": "old",
                             "submitted_at": "2026-11-15T10:00:00Z"},
                            {"state": "COMMENTED", "body": "VERDICT: CLEAN", "commit_id": "a",
                             "submitted_at": "2026-11-15T12:00:00Z"}]}
        rep, _ = self.sweep(fake)
        prs = self.by_n(rep)
        self.assertEqual(prs[1]["reviews"], {"any_on_head": True, "verdict": "clean", "verdict_on_head": True})
        self.assertIsNone(prs[2]["reviews"])
        self.assertEqual([c for c in fake.calls if c.endswith("/reviews?per_page=100")],
                         ["repos/%s/pulls/1/reviews?per_page=100" % REPO])

    def test_a_later_changes_verdict_holds_even_after_a_clean_one(self):
        fake = FakeGitHub(pulls=[pr(1, "a", labels=["parked"])], checks={"a": [run(1, "test")]})
        fake.reviews = {1: [{"state": "COMMENTED", "body": "VERDICT: CLEAN", "commit_id": "a",
                             "submitted_at": "2026-11-15T10:00:00Z"},
                            {"state": "DISMISSED", "body": "VERDICT: CHANGES\nCONFIRMED: y", "commit_id": "a",
                             "submitted_at": "2026-11-15T11:00:00Z"}]}
        rep, _ = self.sweep(fake)
        self.assertEqual(rep["pull_requests"][0]["reviews"]["verdict"], "changes")


class Improvements(unittest.TestCase):
    def setUp(self):
        self.rules = steward.load_rules()

    def kinds(self, history):
        return [i["kind"] for i in steward.improvements(history, self.rules)]

    def test_a_check_failing_on_many_prs_sweep_after_sweep_gets_hardened(self):
        hist = [h(failing_checks={"contract": 8}) for _ in range(3)]
        imps = steward.improvements(hist, self.rules)
        self.assertEqual([(i["kind"], i["check"]) for i in imps], [("harden-check", "contract")])
        self.assertEqual(self.kinds(hist[:1] + [h(failing_checks={"contract": 2})]), [])  # few PRs: not shared

    def test_one_bad_sweep_is_not_a_pattern(self):
        hist = [h(), h(), h(), h(failing_checks={"contract": 8})]
        self.assertEqual(self.kinds(hist), [])

    def test_flaky_jobs_runner_still_broken_and_red_main(self):
        hist = [h(flaky={"CI / contract": {"step": "Contract tests", "count": 1}}, broken_runners=["mini-2"]),
                h(flaky={"CI / contract": {"step": "Contract tests", "count": 1}}, broken_runners=["mini-2"],
                  main_red_hours=45)]
        self.assertEqual(self.kinds(hist), ["fix-flaky", "repair-runner", "fix-main-first"])

    def test_merges_getting_slower(self):
        hist = [h(median_hours_to_merge=10) for _ in range(5)] + [h(median_hours_to_merge=20)]
        self.assertEqual(self.kinds(hist), ["merge-slowing"])
        self.assertEqual(self.kinds(hist[:-1] + [h(median_hours_to_merge=11)]), [])

    def test_improvements_come_right_after_repairs(self):
        report = {"repo": REPO, "runners": [], "main": {"state": "red", "failed": ["CI"], "red_hours": 1},
                  "pull_requests": [{"number": 1, "state": "red", "lane": None, "failed": ["t"], "infra": [],
                                     "stalled": []}], "leftover_branches": [],
                  "improvements": [{"kind": "fix-flaky", "check": "CI / t"}]}
        self.assertEqual([a["do"] for a in steward.actions_for(report, self.rules)], ["fix-main", "improve", "fix"])

    def test_history_is_appended_and_read_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(3):
                steward.append_history(h(open_prs=i), tmp)
            self.assertEqual([x["open_prs"] for x in steward.read_history(REPO, tmp)], [0, 1, 2])
            self.assertEqual(steward.read_history("other/repo", tmp), [])


class GhRetry(unittest.TestCase):
    def res(self, code, err=""):
        return subprocess.CompletedProcess([], code, stdout="{}" if code == 0 else "", stderr=err)

    def test_a_server_error_is_retried(self):
        with mock.patch.object(steward.subprocess, "run",
                               side_effect=[self.res(1, "gh: Server Error (HTTP 502)"), self.res(0)]) as sp, \
                mock.patch.object(steward.time, "sleep"):
            self.assertEqual(steward.gh(["api", "x"]), "{}")
        self.assertEqual(sp.call_count, 2)

    def test_a_client_error_is_not_retried(self):
        with mock.patch.object(steward.subprocess, "run", return_value=self.res(1, "gh: Not Found (HTTP 404)")) as sp:
            with self.assertRaises(steward.GhError):
                steward.gh(["api", "x"])
        self.assertEqual(sp.call_count, 1)

    def test_a_server_error_that_persists_still_raises(self):
        with mock.patch.object(steward.subprocess, "run", return_value=self.res(1, "gh: Server Error (HTTP 502)")) as sp, \
                mock.patch.object(steward.time, "sleep"):
            with self.assertRaises(steward.GhError):
                steward.gh(["api", "x"])
        self.assertEqual(sp.call_count, 3)


class Cli(unittest.TestCase):
    def test_rules_and_session_note(self):
        out = subprocess.run([sys.executable, os.path.join(HERE, "steward.py"), "rules"], capture_output=True,
                             text=True).stdout
        self.assertEqual(json.loads(out)["questions"]["digest"]["tz"], "America/Chicago")
        note = subprocess.run([sys.executable, os.path.join(HERE, "steward.py"), "session-note"],
                              capture_output=True, text=True).stdout
        self.assertIn("4:52 pm central", note)

    def test_session_note_never_fails(self):
        res = subprocess.run([sys.executable, os.path.join(HERE, "steward.py"), "--rules", "/nonexistent",
                              "session-note"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)

    def test_sweep_reports_a_repo_it_cannot_read(self):
        def boom(path):
            raise steward.GhError("HTTP 404")
        with mock.patch.object(steward, "api", boom), tempfile.TemporaryDirectory() as tmp, \
                mock.patch("sys.stdout", new=io.StringIO()) as out:
            steward.main(["sweep", "--repo", REPO, "--out", os.path.join(tmp, "s.json")])
            with open(os.path.join(tmp, "s.json")) as fh:
                data = json.load(fh)
        self.assertEqual(data["errors"], [{"repo": REPO, "error": "HTTP 404"}])
        self.assertIn("skipped", out.getvalue())


class FinishGuard(unittest.TestCase):
    def guard(self, checks, pulls=None, env=None, session="s1"):
        fake = FakeGitHub(pulls=[], checks={"abc": checks})
        fake_pulls = [pr(7, "abc")] if pulls is None else pulls

        def api(path):
            return fake_pulls if path.startswith("repos/%s/pulls?" % REPO) else fake(path)
        with tempfile.TemporaryDirectory() as home, mock.patch.object(steward, "api", api), \
                mock.patch.object(finish_guard, "STATE_DIR", home), \
                mock.patch.object(finish_guard, "git", lambda cwd, *a: "feature/7" if a[0] == "rev-parse"
                                  else "git@github.com:acme/app.git"), \
                mock.patch.dict(os.environ, env or {}, clear=False):
            rules = steward.load_rules()
            return [finish_guard.verdict({"cwd": "/x", "session_id": session}, rules)
                    for _ in range(rules["lanes"]["max_fix_rounds_per_pr"] + 1)]

    def test_red_pr_blocks_the_stop_then_lets_go_after_the_rounds(self):
        out = self.guard([run(1, "test", conclusion="failure")])
        self.assertIn("failed checks: test", out[0])
        self.assertIn("Round 1 of 5", out[0])
        self.assertTrue(all(out[:-1]))
        self.assertIsNone(out[-1])

    def test_running_checks_block(self):
        self.assertIn("still running", self.guard([run(1, "test", status="in_progress", conclusion=None,
                                                       started="2099-01-01T00:00:00Z")])[0])

    def test_green_or_no_pr_or_switched_off_allows(self):
        self.assertIsNone(self.guard([run(1, "test")])[0])
        self.assertIsNone(self.guard([run(1, "t", conclusion="failure")], pulls=[])[0])
        self.assertIsNone(self.guard([run(1, "t", conclusion="failure")],
                                     env={"BUILD_AUTOPILOT_FINISH_GUARD": "0"})[0])

    def test_hook_allows_on_any_error(self):
        res = subprocess.run([sys.executable, os.path.join(HERE, "finish_guard.py")], input="not json",
                             capture_output=True, text=True)
        self.assertEqual((res.returncode, res.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
