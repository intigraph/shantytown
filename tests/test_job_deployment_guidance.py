"""Source publication must not inherit deployment-only signing requirements."""
import pytest

from shantytown import ephemeral
from test_job_first_task import job


@pytest.mark.parametrize("kind", ["task", "triage", "review", "merge"])
@pytest.mark.parametrize("harness", ["claude", "codex", "opencode", "agy"])
@pytest.mark.parametrize("protected", [False, True])
def test_every_prompt_scopes_key_preflight_to_the_action(kind, harness, protected):
    text = ephemeral.prompt(job(kind, harness, protected))
    assert 'SKIPPED: per-job Shuttle key check (source-only work)' in text
    assert 'Do not run deployment preflight merely to edit, test or publish a PR.' in text
    assert 'a missing key is\nMISSING and the action stays refused' in text
    assert 'Ephemeral jobs cannot deploy/apply until\nthe separate signing broker exists' in text
    assert 'Never generate, provision, inject or borrow\na key' in text
    assert 'advisory shuttle_run error does not block source-only work' in text
