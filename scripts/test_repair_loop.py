import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import repair_loop  # noqa: E402

NOW = dt.datetime(2026, 12, 17, 3, 0, tzinfo=dt.timezone.utc)
RULES = repair_loop.load_rules()


def p(n, state, cause=None, idle=10.0, head="h", labels=(), failed=("test",)):
    return {"number": n, "title": "PR %d" % n, "branch": "b%d" % n, "base": "main", "head": head, "state": state,
            "cause": cause, "idle_hours": idle, "labels": list(labels), "failed": list(failed),
            "failed_runs": [{"name": "test", "run_id": 40 + n, "attempt": 1}]}


def report(*prs):
    return {"repos": [{"repo": "o/r", "pull_requests": list(prs)}]}


def picks(rep, state=None):
    with redirect_stdout(io.StringIO()):
        return [(k, pr["number"]) for k, _, pr in repair_loop.candidates(rep, RULES, state or {}, NOW)]


class Candidates(unittest.TestCase):
    def test_picks_stuck_prs_oldest_first_and_leaves_the_rest(self):
        rep = report(p(1, "red", "code", idle=2), p(2, "conflict", "conflict", idle=30), p(3, "red", "main-shared"),
                     p(4, "pending"), p(5, "green"), p(6, "red", "code", idle=0.1), p(7, "armed-blocked", idle=5),
                     p(8, "red", "code", labels=["needs-human"]), p(9, "held"))
        self.assertEqual(picks(rep), [("repair", 2), ("repair", 7), ("repair", 1)])

    def test_workflow_permission_is_escalated_once_and_never_repaired(self):
        rep = report(p(1, "red", "workflow-permission"))
        self.assertEqual(picks(rep), [("escalate", 1)])
        self.assertEqual(picks(rep, {"o/r#1": {"escalated": True}}), [])

    def test_a_green_workflow_permission_pr_is_not_escalated_again(self):
        for state in ("green", "pending", "held", "red"):
            rep = report(p(1, state, "workflow-permission"))
            st = {"o/r#1": {"escalated": True}}
            self.assertEqual([picks(rep, st) for _ in range(3)], [[], [], []], state)
            self.assertEqual(st, {"o/r#1": {"escalated": True}}, state)
            labelled = report(p(1, state, "workflow-permission", labels=["needs-human"]))
            self.assertEqual(picks(labelled), [], state)  # no state here: another machine escalated it

    def test_same_head_waits_and_round_cap_escalates(self):
        rep = report(p(1, "red", "code"))
        recent = {"o/r#1": {"head": "h", "rounds": 1, "last_at": "2026-12-17T01:00:00Z"}}
        self.assertEqual(picks(rep, recent), [])
        stale = {"o/r#1": {"head": "h", "rounds": 1, "last_at": "2026-12-16T01:00:00Z"}}
        self.assertEqual(picks(rep, stale), [("repair", 1)])
        moved = {"o/r#1": {"head": "old", "rounds": 2, "last_at": "2026-12-17T02:30:00Z"}}
        self.assertEqual(picks(rep, moved), [("repair", 1)])
        spent = {"o/r#1": {"head": "old", "rounds": RULES["repair"]["max_rounds_per_pr"]}}
        self.assertEqual(picks(rep, spent), [("escalate", 1)])

    def test_a_pr_that_got_through_or_was_handed_back_starts_fresh(self):
        state = {"o/r#1": {"rounds": 3}, "o/r#2": {"rounds": 5, "escalated": True, "head": "h"}}
        self.assertEqual(picks(report(p(1, "green"), p(2, "red", "code")), state), [("repair", 2)])
        self.assertEqual(state, {})


class Brief(unittest.TestCase):
    def test_carries_the_playbook_and_the_behind_main_rule(self):
        text = repair_loop.brief("o/r", p(1, "conflict", "conflict"), RULES)
        self.assertIn("bq.py", text)
        self.assertIn("only BEHIND its base is done", text)
        self.assertIn("git push origin HEAD:b1", text)
        self.assertIn("needs-human", text)
        self.assertIn("renumber", repair_loop.brief("o/r", p(1, "red", "migration-order"), RULES).lower())


class Main(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.sweep = os.path.join(self.d, "sweep.json")
        self.state = os.path.join(self.d, "state.json")

    def run_main(self, rep, agent_out, code=0):
        with open(self.sweep, "w") as fh:
            json.dump(rep, fh)
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            if argv[0] == "git" and argv[3:4] == ["rev-parse"]:
                return subprocess.CompletedProcess(argv, 0, "h\n", "")
            if argv[0] == "claude":
                return subprocess.CompletedProcess(argv, code, agent_out, "")
            return subprocess.CompletedProcess(argv, 0, "", "")
        out = io.StringIO()
        with mock.patch.object(repair_loop.subprocess, "run", fake_run), \
                mock.patch.object(repair_loop, "now_utc", lambda: NOW), redirect_stdout(out):
            repair_loop.main([self.sweep, "--state", self.state, "--workdir", self.d, "--agent-cmd", "claude -p"])
        return calls, out.getvalue(), json.load(open(self.state)) if os.path.exists(self.state) else {}

    def test_one_session_per_pass_and_the_round_is_recorded(self):
        calls, out, st = self.run_main(report(p(1, "red", "code"), p(2, "conflict", "conflict", idle=40)),
                                       "fixed\nREPAIR: merged main, resolved questions.jsonl\n")
        agents = [c for c in calls if c[0] == "claude"]
        self.assertEqual(len(agents), 1)
        self.assertIn("--allowedTools", agents[0])
        self.assertIn("pull request #2", agents[0][-1])
        self.assertEqual(st["o/r#2"]["rounds"], 1)
        self.assertIn("merged main", st["o/r#2"]["notes"][0])
        self.assertIn("repair o/r#2", out)

    def test_the_prompt_follows_a_double_dash_so_allowed_tools_cannot_swallow_it(self):
        calls, _, _ = self.run_main(report(p(1, "red", "code")), "REPAIR: fixed\n")
        agent = next(c for c in calls if c[0] == "claude")
        self.assertEqual(agent[-2], "--")
        self.assertLess(agent.index("--allowedTools"), agent.index("--"))

    def test_an_agent_that_never_ran_spends_no_round(self):
        _, out, st = self.run_main(report(p(1, "red", "code")),
                                   "Error: Input must be provided either through stdin or as a prompt argument", code=1)
        self.assertNotIn("rounds", st["o/r#1"])
        self.assertEqual(st["o/r#1"]["last_at"], "2026-12-17T03:00:00Z")
        self.assertIn("not counted as a round", out)

    def test_usage_limit_does_not_count_and_stops(self):
        calls, out, st = self.run_main(report(p(1, "red", "code")), "Claude usage limit reached; resets at 5pm")
        self.assertIn("does not count", out)
        self.assertNotIn("rounds", st.get("o/r#1", {}))

    def test_escalation_labels_and_comments_once(self):
        calls, out, st = self.run_main(report(p(1, "red", "workflow-permission")), "")
        gh = [c for c in calls if c[0] == "gh"]
        self.assertEqual([c[4] for c in gh], ["repos/o/r/issues/1/labels", "repos/o/r/issues/1/comments"])
        self.assertIn("Workflows", gh[1][-1])
        self.assertTrue(st["o/r#1"]["escalated"])

    def test_a_green_workflow_permission_pr_gets_one_comment_over_many_passes(self):
        comments = []
        for _ in range(4):
            calls, _, st = self.run_main(report(p(1, "green", "workflow-permission")), "")
            comments += [c for c in calls if c[0] == "gh" and c[4].endswith("/comments")]
        self.assertEqual(len(comments), 1)
        self.assertTrue(st["o/r#1"]["escalated"])


if __name__ == "__main__":
    unittest.main()
