#!/usr/bin/env python3
# Adapted for Shantytown from intigraph/quipu 2e91bda4 (Apache-2.0). Copyright 2026 Steve Brown.
"""Run the hold-dequeue workflow's own shell step against a stub `gh`.

The step is extracted from .github/workflows/hold-dequeue.yml verbatim. Cases:
a queued PR is dequeued, an armed PR is disarmed, a PR that is neither is left
alone, and a refused mutation fails the job and says so on the PR.
"""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/hold-dequeue.yml"

# The stub answers the labels and comments endpoints and GraphQL from a JSON
# fixture. GraphQL answers go through the step's own --jq filter with the real
# jq, so the filters are under test too. A mutation named in "refuse" fails the
# way gh does when GitHub refuses it.
STUB = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
assert args[0] == "api", args
path = args[1]
fixture = json.load(open(os.environ["HOLD_FIXTURE"]))
fields = dict(a.split("=", 1) for a in args[2:] if "=" in a and not a.startswith("query="))
def log(entry):
    with open(os.environ["HOLD_CALLS"], "a") as f:
        f.write(json.dumps(entry) + "\n")
def answer(response):
    jq = args[args.index("--jq") + 1]
    out = subprocess.run(["jq", "-r", jq], input=json.dumps(response),
                         capture_output=True, text=True)
    sys.stdout.write(out.stdout)
    sys.exit(out.returncode)
if path == "graphql":
    query = next(a for a in args if a.startswith("query="))
    for name in ("dequeuePullRequest", "disablePullRequestAutoMerge"):
        if name in query:
            log({"mutation": name, "fields": fields})
            if name in fixture.get("refuse", []):
                sys.exit("GraphQL: Resource not accessible by integration (" + name + ")")
            if name == "dequeuePullRequest":
                answer({"data": {name: {"mergeQueueEntry": {"id": "MQE_1"}}}})
            answer({"data": {name: {"pullRequest": {"autoMergeRequest": None}}}})
    log({"query": "state", "fields": fields})
    if "state_fail" in fixture:
        sys.exit(fixture["state_fail"])
    answer(fixture["state"])
elif path.endswith("/labels"):
    log({"labels": path})
    for name in fixture["labels"]:
        print(name)
elif path.endswith("/comments"):
    log({"comment": path, "body": fields["body"]})
    if fixture.get("comment_fail"):
        sys.exit("403 Forbidden")
    print("{}")
else:
    sys.exit("unexpected endpoint " + path)
"""


def pr_state(queued, armed, pr_id="PR_kw1"):
    auto = {"enabledAt": "2026-12-08T00:00:00Z"} if armed else None
    return {"data": {"repository": {"pullRequest": {
        "id": pr_id, "isInMergeQueue": queued, "autoMergeRequest": auto}}}}


def load():
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def step_script():
    (step,) = [s for s in load()["jobs"]["hold-dequeue"]["steps"] if "run" in s]
    return step["run"], step["env"]


class HoldDequeue(unittest.TestCase):
    def run_step(self, labels=("hold",), state=None, refuse=(), **extra):
        script, declared = step_script()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            gh = tmp / "gh"
            gh.write_text(STUB)
            gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
            fixture = tmp / "fixture.json"
            fixture.write_text(json.dumps({"labels": list(labels), "state": state,
                                           "refuse": list(refuse), **extra}))
            calls = tmp / "calls"
            calls.touch()
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "HOLD_FIXTURE": str(fixture),
                   "HOLD_CALLS": str(calls), "REPO": "o/r", "PR_NUMBER": "7",
                   "HOLD_LABEL": declared["HOLD_LABEL"], "TOKEN_SOURCE": "GITHUB_TOKEN",
                   "IS_FORK": str(extra.get("fork", False)).lower()}
            result = subprocess.run(["bash", "-c", script], env=env,
                                    capture_output=True, text=True, check=False)
            log = [json.loads(line) for line in calls.read_text().splitlines()]
            return result, log

    @staticmethod
    def mutations(log):
        return [c["mutation"] for c in log if "mutation" in c]

    @staticmethod
    def comments(log):
        return [c["body"] for c in log if "comment" in c]

    def test_declares_trigger_token_and_label_filter(self):
        workflow = load()
        self.assertEqual(workflow["on"], {"pull_request": {"types": ["labeled"]}})
        self.assertEqual(workflow["permissions"], {})
        job = workflow["jobs"]["hold-dequeue"]
        self.assertEqual(job["runs-on"], "ubuntu-22.04")
        self.assertEqual(job["if"], "github.event.label.name == 'hold'")
        self.assertEqual(job["permissions"], {"contents": "write", "pull-requests": "write"})
        # No PR code is ever checked out or run under the write token.
        self.assertEqual([s for s in job["steps"] if "uses" in s], [])
        env = step_script()[1]
        self.assertEqual(env["IS_FORK"],
                         "${{ github.event.pull_request.head.repo.full_name != github.repository }}")
        self.assertEqual(env["HOLD_LABEL"], "hold")
        self.assertEqual(env["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(env["TOKEN_SOURCE"], "GITHUB_TOKEN")

    def test_fork_pr_skips_before_any_api_call(self):
        result, log = self.run_step(state=pr_state(queued=True, armed=True), fork=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Skipping fork PR", result.stdout)
        self.assertEqual(log, [])

    def test_queued_pr_is_dequeued_and_told_why(self):
        result, log = self.run_step(state=pr_state(queued=True, armed=False))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.mutations(log), ["dequeuePullRequest"])
        self.assertEqual([c["fields"] for c in log if "mutation" in c], [{"id": "PR_kw1"}])
        (body,) = self.comments(log)
        self.assertIn("`hold` label was added", body)
        self.assertIn("removed it from the merge queue", body)
        self.assertIn("Token: GITHUB_TOKEN", result.stdout)
        self.assertIn("PASS", result.stdout)

    def test_queued_and_armed_pr_gets_both(self):
        result, log = self.run_step(state=pr_state(queued=True, armed=True))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.mutations(log), ["dequeuePullRequest", "disablePullRequestAutoMerge"])

    def test_armed_not_queued_pr_is_disarmed(self):
        result, log = self.run_step(state=pr_state(queued=False, armed=True))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.mutations(log), ["disablePullRequestAutoMerge"])
        (body,) = self.comments(log)
        self.assertIn("disarmed auto-merge", body)
        self.assertNotIn("merge queue", body)

    def test_neither_queued_nor_armed_is_left_alone(self):
        result, log = self.run_step(state=pr_state(queued=False, armed=False))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.mutations(log), [])
        self.assertEqual(self.comments(log), [])
        self.assertIn("neither queued nor armed", result.stdout)

    def test_label_already_removed_does_nothing(self):
        result, log = self.run_step(labels=("on-hold", "holdout"),
                                    state=pr_state(queued=True, armed=True))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(log, [{"labels": "repos/o/r/issues/7/labels"}])

    def test_refused_dequeue_fails_loudly_and_still_disarms(self):
        result, log = self.run_step(state=pr_state(queued=True, armed=True),
                                    refuse=["dequeuePullRequest"])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("::error::dequeuePullRequest was refused for #7 with GITHUB_TOKEN",
                      result.stdout)
        self.assertNotIn("PASS", result.stdout)
        self.assertEqual(self.mutations(log), ["dequeuePullRequest", "disablePullRequestAutoMerge"])
        (body,) = self.comments(log)
        self.assertIn("could NOT remove it from the merge queue", body)
        self.assertIn("disarmed auto-merge", body)
        self.assertIn("by hand", body)

    def test_refused_disarm_fails_loudly(self):
        result, log = self.run_step(state=pr_state(queued=False, armed=True),
                                    refuse=["disablePullRequestAutoMerge"])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("::error::disablePullRequestAutoMerge was refused", result.stdout)
        (body,) = self.comments(log)
        self.assertIn("could NOT disarm auto-merge", body)

    def test_state_read_failure_or_incomplete_answer_fails_closed(self):
        cases = {
            "api error": {"state_fail": "502 Bad Gateway"},
            "no PR": {"state": {"data": {"repository": {"pullRequest": None}}}},
            "unknown auto-merge": {"state": {"data": {"repository": {"pullRequest": {
                "id": "PR_kw1", "isInMergeQueue": True}}}}},
            "missing field": {"state": {"data": {"repository": {"pullRequest": {
                "id": "PR_kw1", "autoMergeRequest": None}}}}},
        }
        for name, fixture in cases.items():
            with self.subTest(name):
                state = fixture.pop("state", None)
                result, log = self.run_step(state=state, **fixture)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.mutations(log), [])
                self.assertNotIn("PASS", result.stdout)

    def test_comment_failure_fails_the_job(self):
        result, log = self.run_step(state=pr_state(queued=False, armed=True), comment_fail=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Could not comment", result.stdout)


if __name__ == "__main__":
    unittest.main()
