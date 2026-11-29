"""Per-job-type ephemeral bounds (aegis-za4f D5).

The deployment shortened EVERY job to 10 minutes / 2 turns for reviews; a task
job inherited it and could not read, edit, test and open a PR. A job type with
its own [ephemeral.limits.<job>] entry gets its bounds; others keep the global.
"""
import pytest

from shantytown import config as config_mod
from shantytown import ephemeral as eph


def _load(tmp_path, body):
    (tmp_path / "shantytown.toml").write_text(body)
    return config_mod.load(tmp_path).ephemeral


def test_task_limits_override_only_the_task_job(tmp_path):
    policy = _load(tmp_path, "[ephemeral]\nlifetime_minutes = 10\nmax_turns = 2\n"
                             "[ephemeral.limits.task]\nlifetime_minutes = 90\nmax_turns = 60\n")
    assert policy.limits == {"task": {"lifetime_minutes": 90, "max_turns": 60}}
    common = dict(root=tmp_path, policy=policy, actor=None, administrator="sattler",
                  host="host-a", now=1000.0, role_of=lambda _: "administrator")
    task = eph.plan(eph.Request(job="task", item="aegis-za4f", repo="scbrown/shantytown"), **common)
    review = eph.plan(eph.Request(job="review", item="aegis-za4f", repo="scbrown/shantytown",
                                  pr=1), **common)
    assert (task["deadline"], task["max_turns"]) == (1000.0 + 90 * 60, 60)
    assert (review["deadline"], review["max_turns"]) == (1000.0 + 10 * 60, 2)


@pytest.mark.parametrize("body", [
    "[ephemeral.limits.nope]\nmax_turns = 3\n",
    "[ephemeral.limits.task]\nbudget = 3\n",
    "[ephemeral.limits.task]\nmax_turns = 0\n",
    "[ephemeral.limits.task]\nmax_turns = true\n",
    "[ephemeral]\nlimits = 3\n",
])
def test_bad_limits_refuse_at_load(tmp_path, body):
    if not body.startswith("[ephemeral]"):
        body = "[ephemeral]\n" + body
    with pytest.raises(config_mod.ConfigError):
        _load(tmp_path, body)


def test_repo_limits_raise_only_that_repos_task_jobs(tmp_path):
    """aegis-js1 cause 4: quipu's full `just check` outlasts a 40-turn task bound."""
    policy = _load(tmp_path, "[ephemeral]\nlifetime_minutes = 10\nmax_turns = 2\n"
                             "[ephemeral.limits.task]\nlifetime_minutes = 90\nmax_turns = 40\n"
                             '[ephemeral.repo_limits."intigraph/quipu".task]\n'
                             "lifetime_minutes = 150\nmax_turns = 80\n")
    assert policy.repo_limits == {"intigraph/quipu": {"task": {"lifetime_minutes": 150,
                                                               "max_turns": 80}}}
    common = dict(root=tmp_path, policy=policy, actor=None, administrator="sattler",
                  host="host-a", now=1000.0, role_of=lambda _: "administrator")
    quipu = eph.plan(eph.Request(job="task", item="aegis-js1", repo="intigraph/quipu"), **common)
    other = eph.plan(eph.Request(job="task", item="aegis-js1", repo="intigraph/seeds"), **common)
    review = eph.plan(eph.Request(job="review", item="aegis-js1", repo="intigraph/quipu",
                                  pr=1), **common)
    assert (quipu["deadline"], quipu["max_turns"]) == (1000.0 + 150 * 60, 80)
    assert (other["deadline"], other["max_turns"]) == (1000.0 + 90 * 60, 40)
    assert (review["deadline"], review["max_turns"]) == (1000.0 + 10 * 60, 2)


def test_a_repo_limit_may_set_one_bound_and_inherit_the_other(tmp_path):
    policy = _load(tmp_path, "[ephemeral.limits.task]\nlifetime_minutes = 90\nmax_turns = 40\n"
                             '[ephemeral.repo_limits."intigraph/quipu".task]\nmax_turns = 80\n')
    common = dict(root=tmp_path, policy=policy, actor=None, administrator="sattler",
                  host="host-a", now=1000.0, role_of=lambda _: "administrator")
    quipu = eph.plan(eph.Request(job="task", item="x", repo="intigraph/quipu"), **common)
    assert (quipu["deadline"], quipu["max_turns"]) == (1000.0 + 90 * 60, 80)


@pytest.mark.parametrize("body", [
    '[ephemeral.repo_limits."not a repo".task]\nmax_turns = 3\n',
    '[ephemeral.repo_limits."o/n".nope]\nmax_turns = 3\n',
    '[ephemeral.repo_limits."o/n".task]\nmax_concurrent = 3\n',
    '[ephemeral.repo_limits."o/n".task]\nmax_turns = 0\n',
    '[ephemeral.repo_limits."o/n"]\ntask = 3\n',
    "[ephemeral]\nrepo_limits = 3\n",
])
def test_bad_repo_limits_refuse_at_load(tmp_path, body):
    if not body.startswith("[ephemeral]"):
        body = "[ephemeral]\n" + body
    with pytest.raises(config_mod.ConfigError):
        _load(tmp_path, body)
