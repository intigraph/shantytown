"""A read-only job was told to run `git merge`, was refused, and could only end
blocked. Such a launch now refuses. A brief that only forbids the command, or
talks about it, must still start, so both sides are tested on real launches."""
import time

import pytest

from shantytown import brief_orders, cli, ephemeral as eph, read_only_job as ro
from test_ephemeral import _st, _two_slots
from test_ephemeral import store  # noqa: F401 - fixture
from test_read_only_task_jobs import BRIEF, TASK, _brief_in, live  # noqa: F401 - fixture

ORDERS = [
    ("Run git merge origin/main, then report what is red.", "git merge"),
    ("Fetch both heads and run `git merge --no-commit FETCH_HEAD`.", "git merge"),
    ("Steps:\n1. git fetch origin\n2. git merge origin/main\n3. run the tests", "git merge"),
    ("Do this:\n```\ngit fetch origin\ngit cherry-pick abc1234\n```", "git cherry-pick"),
    ("Assess it. Do not push, but run git merge origin/main first.", "git merge"),
    ("Do not publish. Use git commit to keep the state.", "git commit"),
    ("You must git -C sub push the result.", "git -C sub push"),
    ("If the branch is not current, merge main into it.", "git merge"),
    ("Merge the two branches locally and run the tests.", "git merge"),
    ("Check out the head and\nmerge origin/main into the worktree.", "git merge"),
    ("Update the worktree by running git merge origin/main.", "git merge"),
    ("Run git fetch and git merge origin/main.", "git merge"),
    ("IN: (1) read the log; (2) git tag the head.", "git tag"),
    ("Apply the patch with git am.", "git am"),
    ("Fix the typo and commit the change.", "git commit"),
    ("Push the branch when the tests pass.", "git push"),
    ("Cherry-pick abc1234 and run the suite.", "git cherry-pick"),
    ("Tag the release.", "git tag"),
    ("Do not forget to run git commit.", "git commit"),
    ("Read the item, then run sd update it-1 --notes done.", "sd update"),
    ("Please run gh pr create at the end.", "gh pr create"),
    ("Change nothing in the repository, push nothing.\n1. Write down the main SHA. Merge abc1234 into it"
     " LOCALLY in your own worktree.\n2. Run the tests on it.", "git merge"),
    ("- st repo pr\n- read the answer", "st repo"),
]

STARTS = [
    # forbidden
    "Assess it. Do not run git merge, git commit or git push.",
    "Assess it. Never push the branch, commit the change or tag the release.",
    "Assess it.\nDo not run\ngit merge here.",
    "Assess it.\nNOT WANTED:\n- git push\n- git merge origin/main",
    "Assess it.\nDo not run any of these:\n```\ngit commit -m x\ngit push\n```",
    "Assess it.\nNever run these commands.\n- git push\n- git commit",
    "Assess it.\nFORBIDDEN\n- git push",
    "Assess it. OUT: git push, git tag, gh pr create.",
    "Assess it. git push and git tag are refused here.",
    "Assess it. git commit: not allowed.",
    "Assess it without git merge.",
    "Assess it. Don’t commit it, e.g. git commit -a.",
    "Assess it. Do not write anything, e.g. git push.",
    "Compare the heads instead of running git merge.",
    # mentioned
    "Find out why git push failed in the last job.",
    "Explain how to run git merge in a job.",
    "Check that git push is refused.",
    "Explain git fetch and git merge.",
    "If git merge was refused, name the step.",
    "The lead will review and merge the PR afterwards.",
    "Compare it with the list in the file (git merge, commit, push, cherry-pick, am, tag and so on).",
    # other commands and other meanings
    "Run git merge-base origin/main HEAD and git log --merges.",
    "Run git diff and st agent stats, then sd show it-1.",
    "Collect the numbers and merge the findings into one table.",
    "Assess the branch and merge conflicts on main.",
    "Look at commit messages and the merge queue.",
    "New: one merge of main abc1234, two solved conflicts.",
    "The merge of main into the branch lost nothing.",
    "5. Merge with origin/main as it is now: anything new?",
    "The push hook: is what it leaves out said in its output?",
    "A push of your own branch starts no checks.",
    BRIEF,
]


@pytest.mark.parametrize("brief, command", ORDERS)
def test_an_order_is_found(brief, command):
    assert [name for name, _ in brief_orders.find(brief)] == [command]


@pytest.mark.parametrize("brief", STARTS)
def test_a_prohibition_or_a_mention_is_no_order(brief):
    assert brief_orders.refusal(brief) == ""


def test_every_command_the_harness_refuses_is_known():
    """The list grows in one place: a new entry is found here without a second edit."""
    for program, *rest in ro.CODEX_FORBID:
        for last in [rest[-1]] if isinstance(rest[-1], str) else rest[-1]:
            command = " ".join([program, *rest[:-1], last])
            assert brief_orders.find(f"Run `{command} x`."), command


@pytest.mark.parametrize("unit", ["git merge ", " -a", "git push, ", "merge a ", "- git push\n"])
def test_the_longest_brief_is_read_in_bounded_time(unit):
    """The check runs in front of every read-only launch: no pattern may run away."""
    brief = "git" + (unit * ro.BRIEF_MAX_BYTES)[:ro.BRIEF_MAX_BYTES - 3]
    start = time.process_time()
    brief_orders.find(brief)
    assert time.process_time() - start < 20


@pytest.mark.parametrize("harness", ro.HARNESSES)
def test_a_launch_refuses_an_order_and_names_it(live, capsys, harness):  # noqa: F811
    root, _panes, typed = live
    args = [harness if value == "claude" else value for value in TASK]
    assert _st(root, *args, "it-1", "--no-pr", "--read-only",
               "--summary", "Fetch main. Run git merge origin/main.") == cli.REFUSED
    err = capsys.readouterr().err
    for words in ("`git merge`", "Run git merge origin/main", "nothing launched", "--no-read-only"):
        assert words in err
    assert typed == [] and eph.records(root) == [] and eph.tickets(root) == []


def test_a_launch_with_a_prohibition_starts(live):  # noqa: F811
    root, _panes, typed = live
    brief = "Assess it. Do not run git merge, git commit or git push."
    assert _st(root, *TASK, "it-1", "--no-pr", "--read-only", "--summary", brief) == cli.OK
    assert _brief_in(typed[0]) == brief and eph.live(root)[0]["read_only"] is True


def test_an_ordinary_task_may_be_told_to_merge(live):  # noqa: F811
    root, _panes, typed = live
    assert _st(root, *TASK, "it-1", "--no-pr", "--summary", "Run git merge origin/main.") == cli.OK
    assert len(typed) == 1


def test_a_queued_request_is_refused_before_it_waits(live):  # noqa: F811
    root, _panes, _typed = live
    assert _st(root, *TASK, "it-0") == cli.OK
    assert _st(root, *TASK, "it-1", "--no-pr", "--read-only", "--summary", "Run git merge x.") == cli.REFUSED
    assert eph.tickets(root) == []


def test_a_retry_as_read_only_is_checked_too(live, capsys):  # noqa: F811
    root, _panes, _typed = live
    _two_slots(root)
    assert _st(root, *TASK, "it-1", "--no-pr", "--summary", "Run git merge origin/main.") == cli.OK
    (rec,) = eph.live(root)
    assert _st(root, "--retry", rec["name"], "--read-only") == cli.REFUSED
    assert "`git merge`" in capsys.readouterr().err
