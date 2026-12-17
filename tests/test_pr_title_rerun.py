"""The drain's local title rule must agree with the CI step it reruns."""
import importlib.util
from pathlib import Path

import pytest

from shantytown import pr_title_rerun as tr

# Built at run time so this file carries no literal tracker ID.
TRACKED = "aegis" + "-zzzz9"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-pr-title.py"


def _script():
    spec = importlib.util.spec_from_file_location("check_pr_title", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("title", [
    "fix(ranking): exclude closed leaves from directive ancestry reads",
    "feat!: drop the old flag", "docs: one", "style: not a release type",
    "fix(census): name the reason (#1421)", "Fix the thing", "fix(ranking):no space",
    f"fix({TRACKED}): tracker id", f"fix: mentions {TRACKED}.7", "fix: two\nlines", "", None,
])
def test_local_title_rule_matches_the_ci_script(title):
    assert tr.title_ok(title) == _script().valid(title)


def test_a_status_context_failure_is_never_title_only():
    ev = dict(reason="ci-red", repo="o/n", head="a" * 40, failing=["status:combined"])
    assert tr.title_only(ev, {"title": "fix: ok"}, api=lambda p: pytest.fail(p)) == (
        [], "not a check-run failure")
