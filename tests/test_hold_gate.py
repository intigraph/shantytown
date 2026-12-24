#!/usr/bin/env python3
# Adapted for Shantytown from intigraph/quipu 2e91bda4 (Apache-2.0). Copyright 2026 Steve Brown.
"""Run the hold-gate workflow's own shell step against a stub `gh`.

The step is extracted from .github/workflows/hold-gate.yml verbatim, so these
cases exercise the exact script CI runs: red while any PR in scope carries the
hold label, green otherwise, and labels read live rather than from the payload.
"""
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/hold-gate.yml"

# The stub answers the three endpoints the step calls, from a JSON fixture. A
# GraphQL or compare call is answered by running the step's own --jq filter
# through the real jq over the fixture's response, so the filter itself is under
# test.
STUB = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
assert args[0] == "api", args
path = args[1]
fixture = json.load(open(os.environ["HOLD_GATE_FIXTURE"]))
with open(os.environ["HOLD_GATE_CALLS"], "a") as log:
    log.write(path + "\n")
if path == "graphql":
    if "graphql_fail" in fixture:
        sys.exit(fixture["graphql_fail"])
    fields = dict(a.split("=", 1) for a in args if "=" in a and not a.startswith("query="))
    assert fields == {"owner": "o", "name": "r", "branch": "main"}, fields
    jq = args[args.index("--jq") + 1]
    out = subprocess.run(["jq", "-r", jq], input=json.dumps(fixture["graphql"]),
                         capture_output=True, text=True)
    sys.stdout.write(out.stdout)
    sys.exit(out.returncode)
elif "/compare/" in path:
    assert path == "repos/o/r/compare/" + os.environ["QUEUE_BASE"] + "..." + os.environ["QUEUE_HEAD"], path
    if "compare_fail" in fixture:
        sys.exit(fixture["compare_fail"])
    jq = args[args.index("--jq") + 1]
    out = subprocess.run(["jq", "-r", jq], input=json.dumps(fixture["compare"]),
                         capture_output=True, text=True)
    sys.stdout.write(out.stdout)
    sys.exit(out.returncode)
elif path.endswith("/labels"):
    number = path.split("/")[-2]
    if number not in fixture["labels"]:
        sys.exit("404 Not Found")
    for name in fixture["labels"][number]:
        print(name)
else:
    sys.exit("unexpected endpoint " + path)
"""

HEAD = "b" * 40
BASE = "0" * 40


def queue(*entries, total=None):
    """A mergeQueue GraphQL response: entries are (position, head oid, PR)."""
    nodes = [{"position": pos, "headCommit": {"oid": oid}, "pullRequest": {"number": pr}}
             for pos, oid, pr in entries]
    count = len(nodes) if total is None else total
    return {"data": {"repository": {"mergeQueue": {"entries": {
        "totalCount": count, "nodes": nodes}}}}}


def compare(*chain, behind=0, total=None, extra=()):
    """A compare response for BASE...HEAD whose first-parent chain runs from
    the first commit given (the group's head) down to BASE."""
    commits = [{"sha": sha, "parents": [{"sha": parent}]}
               for sha, parent in zip(chain, list(chain[1:]) + [BASE])]
    commits = list(reversed(commits)) + [dict(c) for c in extra]
    count = len(commits) if total is None else total
    return {"status": "ahead" if not behind else "diverged", "behind_by": behind,
            "total_commits": count, "commits": commits}


def group(pr):
    return {"EVENT": "merge_group", "QUEUE_REF": f"refs/heads/gh-readonly-queue/main/pr-{pr}-ffff",
            "QUEUE_BASE_REF": "refs/heads/main", "QUEUE_HEAD": HEAD, "QUEUE_BASE": BASE}


def step_script():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["hold-gate"]["steps"]
    (step,) = [s for s in steps if "run" in s]
    return step["run"], step["env"]


class HoldGate(unittest.TestCase):
    def run_gate(self, env, labels, graphql=None, graphql_fail=None, cmp=None,
                 compare_fail=None):
        script, declared = step_script()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            gh = tmp / "gh"
            gh.write_text(STUB)
            gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
            fixture = tmp / "fixture.json"
            data = {"labels": labels, "graphql": graphql,
                    "compare": cmp if cmp is not None else compare(HEAD)}
            if graphql_fail is not None:
                data["graphql_fail"] = graphql_fail
            if compare_fail is not None:
                data["compare_fail"] = compare_fail
            fixture.write_text(json.dumps(data))
            calls = tmp / "calls"
            calls.touch()
            full = {"PATH": f"{tmp}:{os.environ['PATH']}", "HOLD_GATE_FIXTURE": str(fixture),
                    "HOLD_GATE_CALLS": str(calls), "REPO": "o/r",
                    "HOLD_LABEL": declared["HOLD_LABEL"], "PR_NUMBER": "",
                    "QUEUE_REF": "", "QUEUE_BASE_REF": "", "QUEUE_HEAD": "",
                    "QUEUE_BASE": ""}
            full.update(env)
            result = subprocess.run(["bash", "-c", script], env=full,
                                    capture_output=True, text=True, check=False)
            return result, calls.read_text().split()

    def test_declares_label_triggers_and_merge_group(self):
        workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        events = workflow["on"]
        self.assertTrue({"labeled", "unlabeled", "opened", "synchronize", "reopened"}
                        <= set(events["pull_request"]["types"]))
        self.assertIn("merge_group", events)
        self.assertEqual(workflow["permissions"], {"contents": "read", "pull-requests": "read"})
        self.assertEqual(workflow["jobs"]["hold-gate"]["name"], "hold-gate")
        job = workflow["jobs"]["hold-gate"]
        self.assertEqual(job["runs-on"], "ubuntu-22.04")
        self.assertFalse(any("uses" in step for step in job["steps"]))
        env = step_script()[1]
        self.assertEqual(env["HOLD_LABEL"], "hold")
        self.assertEqual(env["QUEUE_BASE_REF"], "${{ github.event.merge_group.base_ref }}")
        self.assertEqual(env["QUEUE_HEAD"], "${{ github.event.merge_group.head_sha }}")
        self.assertEqual(env["QUEUE_BASE"], "${{ github.event.merge_group.base_sha }}")

    def test_held_pr_fails(self):
        result, calls = self.run_gate({"EVENT": "pull_request", "PR_NUMBER": "7"},
                                      {"7": ["bug", "hold"]})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("#7 carries the 'hold' label", result.stdout)
        self.assertEqual(calls, ["repos/o/r/issues/7/labels"])

    def test_unheld_pr_passes(self):
        result, _ = self.run_gate({"EVENT": "pull_request", "PR_NUMBER": "7"},
                                  {"7": ["bug", "on-hold", "holdout"]})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_merge_group_reads_current_labels_of_ref_pr(self):
        q = queue((1, HEAD, 1561))
        result, calls = self.run_gate(group(1561), {"1561": ["hold"]}, q)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(calls, ["graphql", f"repos/o/r/compare/{BASE}...{HEAD}",
                                 "repos/o/r/issues/1561/labels"])
        result, _ = self.run_gate(group(1561), {"1561": []}, q)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_batched_group_fails_when_an_entry_ahead_is_held(self):
        # Held #19 sits ahead of unheld #20; nothing about #19 depends on a
        # commit subject naming it (a merge commit or custom squash need not).
        q = queue((1, "a" * 40, 19), (2, HEAD, 20), (3, "c" * 40, 21))
        result, calls = self.run_gate(group(20), {"19": ["hold"], "20": [], "21": ["hold"]}, q,
                                      cmp=compare(HEAD, "a" * 40))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("#19 carries", result.stdout)
        self.assertNotIn("PASS", result.stdout)
        self.assertNotIn("repos/o/r/issues/21/labels", calls)

    def test_entries_behind_the_group_do_not_block_it(self):
        q = queue((1, "a" * 40, 19), (2, HEAD, 20), (3, "c" * 40, 21))
        result, calls = self.run_gate(group(20), {"19": [], "20": [], "21": ["hold"]}, q,
                                      cmp=compare(HEAD, "a" * 40))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, ["graphql", f"repos/o/r/compare/{BASE}...{HEAD}",
                                 "repos/o/r/issues/19/labels",
                                 "repos/o/r/issues/20/labels"])

    def test_pending_later_head_does_not_hide_a_known_group(self):
        data = queue((1, HEAD, 20), (2, None, 21))
        data["data"]["repository"]["mergeQueue"]["entries"]["nodes"][1]["headCommit"] = None
        result, calls = self.run_gate(group(20), {"20": []}, data)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, ["graphql", f"repos/o/r/compare/{BASE}...{HEAD}",
                                 "repos/o/r/issues/20/labels"])

    def test_headless_entry_ahead_outside_the_group_does_not_fail_it(self):
        # Main went red this way: a group built alone on main failed because
        # an entry listed ahead of it had no head commit yet, though nothing of
        # that entry was in the group's commits.
        data = queue((1, None, 19), (2, HEAD, 20))
        result, calls = self.run_gate(group(20), {"19": ["hold"], "20": []}, data,
                                      cmp=compare(HEAD))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("repos/o/r/issues/19/labels", calls)
        self.assertIn("PASS", result.stdout)

    def test_group_commit_no_entry_claims_fails_closed(self):
        # The group carries a commit below its own head, but the entry ahead
        # has no head to claim it: the member cannot be named, so refuse.
        data = queue((1, None, 19), (2, HEAD, 20))
        result, calls = self.run_gate(group(20), {"19": [], "20": []}, data,
                                      cmp=compare(HEAD, "a" * 40))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not the head of a single queue entry", result.stdout)
        self.assertNotIn("PASS", result.stdout)
        self.assertFalse([c for c in calls if c.endswith("/labels")])

    def test_merge_commit_members_are_walked_by_first_parent(self):
        # A merge commit's second parent carries the PR's own commits; they
        # are in the comparison but are no entry's head and must not be read
        # as members.
        q = queue((1, "a" * 40, 19), (2, HEAD, 20))
        side = {"sha": "d" * 40, "parents": [{"sha": BASE}]}
        result, calls = self.run_gate(group(20), {"19": ["hold"], "20": []}, q,
                                      cmp=compare(HEAD, "a" * 40, extra=[side]))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("#19 carries", result.stdout)

    def test_unreadable_or_incomplete_comparison_fails_closed(self):
        q = queue((1, HEAD, 20))
        cases = {
            "read failure": dict(compare_fail="502 Bad Gateway"),
            "group behind its base": dict(cmp=compare(HEAD, behind=1)),
            "truncated commit list": dict(cmp=compare(HEAD, total=2)),
            "over one page": dict(cmp=compare(HEAD, total=251)),
            "chain misses the base": dict(cmp={"behind_by": 0, "total_commits": 1, "commits": [
                {"sha": HEAD, "parents": [{"sha": "e" * 40}]}]}),
            "root commit": dict(cmp={"behind_by": 0, "total_commits": 1, "commits": [
                {"sha": HEAD, "parents": []}]}),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                result, calls = self.run_gate(group(20), {"20": []}, q, **kwargs)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertNotIn("PASS", result.stdout)
                self.assertNotIn("repos/o/r/issues/20/labels", calls)

    def test_invalid_group_base_fails_closed(self):
        for base in ("", "main", HEAD):
            with self.subTest(base=base):
                env = dict(group(20), QUEUE_BASE=base)
                result, _ = self.run_gate(env, {"20": []}, queue((1, HEAD, 20)))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Invalid merge group base", result.stdout)

    def test_queue_read_failure_fails_closed_even_if_ref_pr_unheld(self):
        result, calls = self.run_gate(group(20), {"19": ["hold"], "20": []},
                                      graphql_fail="502 Bad Gateway")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Cannot read the merge queue", result.stdout)
        self.assertNotIn("PASS", result.stdout)
        self.assertNotIn("repos/o/r/issues/20/labels", calls)

    def test_incomplete_queue_answer_fails_closed(self):
        cases = {
            "duplicate group head": queue((1, HEAD, 19), (2, HEAD, 20)),
            "duplicate position": queue((1, HEAD, 20), (1, "a" * 40, 21)),
            "duplicate PR": queue((1, HEAD, 20), (2, "a" * 40, 20)),
            "truncated page": queue((1, HEAD, 20), total=2),
            "over one page": queue((1, HEAD, 20), total=101),
            "entry without a PR": {"data": {"repository": {"mergeQueue": {"entries": {
                "totalCount": 1, "nodes": [{"position": 1, "headCommit": {"oid": HEAD},
                                            "pullRequest": None}]}}}}},
            "no queue": {"data": {"repository": {"mergeQueue": None}}},
        }
        for name, q in cases.items():
            with self.subTest(name):
                result, _ = self.run_gate(group(20), {"19": [], "20": [], "21": []}, q,
                                          cmp=compare(HEAD, "a" * 40))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertNotIn("PASS", result.stdout)

    def test_group_missing_from_queue_fails_closed(self):
        result, _ = self.run_gate(group(20), {"20": []}, queue((1, "a" * 40, 19)))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("No single queue entry", result.stdout)

    def test_queue_entry_must_match_the_ref_pr(self):
        result, _ = self.run_gate(group(20), {"20": [], "22": []}, queue((1, HEAD, 22)))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("but the ref names #20", result.stdout)

    def test_unresolvable_queue_ref_fails_closed(self):
        result, _ = self.run_gate({"EVENT": "merge_group", "QUEUE_REF": "refs/heads/main",
                                   "QUEUE_BASE_REF": "refs/heads/main", "QUEUE_HEAD": HEAD}, {})
        self.assertEqual(result.returncode, 1)
        self.assertIn("Cannot resolve the PR", result.stdout)

    def test_label_api_failure_fails_closed(self):
        result, _ = self.run_gate({"EVENT": "pull_request", "PR_NUMBER": "9"}, {})
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("PASS", result.stdout)


def render(value, **github):
    """Evaluate the workflow's `${{ a == 'b' && c || d }}` expressions."""
    def expression(match):
        code = match[1].strip().replace("&&", " and ").replace("||", " or ")
        return str(eval(code, {"__builtins__": {}}, {"github": SimpleNamespace(**github)}))
    return re.sub(r"\$\{\{(.*?)\}\}", expression, value)


class HoldGateConcurrencyTest(unittest.TestCase):
    """A cancelled run reports a failed required check, so supersession must
    stay within one pull request and never touch a merge group."""

    def setUp(self):
        self.concurrency = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["concurrency"]

    def group(self, **github):
        return render(self.concurrency["group"], **github)

    def cancels(self, event):
        return render(self.concurrency["cancel-in-progress"], event_name=event).lower() == "true"

    def test_a_newer_label_event_supersedes_the_same_pr_only(self):
        same = {self.group(event_name="pull_request", ref="refs/pull/17/merge", run_id=run)
                for run in (201, 202)}
        other = self.group(event_name="pull_request", ref="refs/pull/18/merge", run_id=203)
        self.assertEqual(len(same), 1)
        self.assertNotIn(other, same)
        self.assertTrue(self.cancels("pull_request"))

    def test_merge_groups_never_cancel_each_other(self):
        # Two groups built for the same base share a ref prefix but not a run.
        groups = {self.group(event_name="merge_group",
                             ref="refs/heads/gh-readonly-queue/main/pr-1-abc", run_id=run)
                  for run in (301, 302)}
        self.assertEqual(len(groups), 2)
        self.assertFalse(self.cancels("merge_group"))

    def test_a_merge_group_never_shares_a_group_with_its_pull_request(self):
        pr = self.group(event_name="pull_request", ref="refs/pull/1/merge", run_id=401)
        queued = self.group(event_name="merge_group",
                            ref="refs/heads/gh-readonly-queue/main/pr-1-abc", run_id=402)
        self.assertNotEqual(pr, queued)


if __name__ == "__main__":
    unittest.main()
