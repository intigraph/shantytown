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
    task = eph.plan(eph.Request(job="task", item="demo-za4f", repo="legacy-owner/shantytown"), **common)
    review = eph.plan(eph.Request(job="review", item="demo-za4f", repo="legacy-owner/shantytown",
                                  pr=1), **common)
    assert (task["deadline"], task["max_turns"]) == (1000.0 + 90 * 60, 60)
    assert (review["deadline"], review["max_turns"]) == (1000.0 + 10 * 60, 2)


@pytest.mark.parametrize("body", [
    "[ephemeral.limits.nope]\nmax_turns = 3\n",
    "[ephemeral.limits.task]\nbudget = 3\n",
    "[ephemeral.limits.task]\nmax_turns = -1\n",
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
    '[ephemeral.repo_limits."o/n".task]\nmax_turns = -1\n',
    '[ephemeral.repo_limits."o/n"]\ntask = 3\n',
    "[ephemeral]\nrepo_limits = 3\n",
])
def test_bad_repo_limits_refuse_at_load(tmp_path, body):
    if not body.startswith("[ephemeral]"):
        body = "[ephemeral]\n" + body
    with pytest.raises(config_mod.ConfigError):
        _load(tmp_path, body)


@pytest.mark.parametrize("scope", ["ephemeral", "ephemeral.limits.task",
                                   'ephemeral.repo_limits."owner/repo".task'])
@pytest.mark.parametrize("minutes,turns", [(0, 0), (0, 2), (10, 0)])
def test_zero_lifetime_keeps_controller_ceiling(tmp_path, scope, minutes, turns):
    policy = _load(tmp_path, f"[{scope}]\nlifetime_minutes = {minutes}\nmax_turns = {turns}\n")
    rec = eph.plan(eph.Request(job="task", item="work-1", repo="owner/repo"),
                   root=tmp_path, policy=policy, actor=None, administrator="boss",
                   host=None, now=1000.0, role_of=lambda _: "administrator")
    assert rec["deadline"] == 1000.0 + (minutes or 360) * 60
    assert rec["max_turns"] == turns
    eph.write(tmp_path, rec)
    assert eph.on_stop(tmp_path, rec["name"], 1, 1001) == ""
    if minutes:
        assert eph.on_stop(tmp_path, rec["name"], 1, rec["deadline"]) == "timeout"
    elif turns:
        assert eph.on_stop(tmp_path, rec["name"], 1, 1002) == "turn budget"
    else:
        assert eph.on_stop(tmp_path, rec["name"], 1, 1002) == ""
        assert eph.on_stop(tmp_path, rec["name"], rec["max_context_k"], 1003) == "context budget"


@pytest.mark.parametrize("harness", ["claude", "codex", "opencode"])
@pytest.mark.parametrize("deadline,turns", [(None, 0), (None, 2), (1600, 0), (1600, 2)])
def test_prompts_describe_only_enabled_bounds(harness, deadline, turns):
    rec = dict(job="task", item="work-1", name="worker", administrator="boss",
               harness=harness, deadline=deadline, max_turns=turns, repo="owner/repo")
    text = eph.prompt(rec)
    assert ("Bounds: you end" in text) == (deadline is not None or turns > 0)
    assert ("after 2 turns" in text) == (turns > 0)
    assert ("1970-01-01T00:26 UTC" in text) == (deadline is not None)


def test_ceiling_only_job_still_subject_to_idle_and_dead_pane_checks(tmp_path):
    policy = _load(tmp_path, "[ephemeral]\nlifetime_minutes = 0\nmax_turns = 0\n")
    rec = eph.plan(eph.Request(job="task", item="work-1", repo="owner/repo"),
                   root=tmp_path, policy=policy, actor=None, administrator="boss",
                   host=None, now=1000.0, role_of=lambda _: "administrator")
    rec["state"] = eph.LIVE
    eph.write(tmp_path, rec)
    ended = []
    eph.reap(tmp_path, pane_alive=lambda _: True, end=lambda *a: ended.append(a), now=2800)
    assert ended.pop() == (rec["name"], "failed", "idle timeout")
    assert "no deadline" not in " ".join(eph.render([rec], 10**10))
    eph.reap(tmp_path, pane_alive=lambda _: False, end=lambda *a: ended.append(a), now=3000)
    assert ended == [(rec["name"], "failed", "died")]


@pytest.mark.parametrize("value", ["0", "-1", "361", "true", "1.5", '"30"'])
def test_invalid_controller_ceiling(tmp_path, value):
    with pytest.raises(config_mod.ConfigError, match="max_lifetime_minutes"):
        _load(tmp_path, f"[ephemeral]\nmax_lifetime_minutes = {value}\n")


def _planner(tmp_path, monkeypatch, body):
    monkeypatch.setenv("HOME", str(tmp_path))
    policy = _load(tmp_path, body)

    def plan(now, ticket=None, item="work-1"):
        return eph.plan(eph.Request(job="task", item=item, repo="owner/repo"),
                        root=tmp_path, policy=policy, actor=None, administrator="boss",
                        host=None, now=now, role_of=lambda _: "administrator", ticket=ticket)
    return plan


def test_ceiling_caps_the_job_lifetime(tmp_path, monkeypatch):
    plan = _planner(tmp_path, monkeypatch, "[ephemeral]\nmax_lifetime_minutes = 5\n"
                                           "[ephemeral.limits.task]\nlifetime_minutes = 10080\n")
    assert plan(1000)["deadline"] == 1300


def test_a_ticket_held_past_the_job_lifetime_launches_with_a_full_deadline(tmp_path, monkeypatch):
    plan = _planner(tmp_path, monkeypatch, "[ephemeral.limits.review]\nlifetime_minutes = 60\n"
                                           "[ephemeral.limits.task]\nlifetime_minutes = 60\n")
    # Claimed at 1000, the launch found no capacity and handed the ticket back.
    ticket = {"id": "q-000000000001", "enqueued_at": 1000.0}
    eph.carry_scope(ticket, plan(1000))
    assert "deadline" not in ticket
    # Held 94 minutes, well past the 60-minute job lifetime, then admitted.
    later = 1000 + 94 * 60
    assert plan(later, ticket)["deadline"] == later + 60 * 60
    # A ticket queued by an older controller still carries the stale deadline.
    stale = dict(ticket, deadline=1000.0 + 60 * 60)
    assert plan(later, stale)["deadline"] == later + 60 * 60
    eph.carry_scope(stale, {"deadline": 1.0})
    assert "deadline" not in stale


def test_an_expired_terminal_window_names_that_limit(tmp_path, monkeypatch):
    plan = _planner(tmp_path, monkeypatch,
                    '[ephemeral.terminal_verifiers.work-1]\nend = 1200\n'
                    'adapter = "x"\nspec = "y"\n')
    assert plan(1000)["deadline"] == 1200
    with pytest.raises(eph.Refused, match="terminal verification window ended"):
        plan(1200)


@pytest.mark.parametrize("value", ["800", "{claude = true}", "{claude = 0}", "{claude = 1.5}"])
def test_invalid_context_override_ceiling(tmp_path, value):
    with pytest.raises(config_mod.ConfigError, match="max_context_k_override"):
        _load(tmp_path, f"[ephemeral]\nmax_context_k_override = {value}\n")


def test_mailbox_uses_task_context_override(tmp_path):
    policy = _load(tmp_path, "[ephemeral]\nmax_context_k_override = {claude = 800}\n")
    request = eph.Request("task", "work-1", harness="claude", repo="owner/repo", max_context_k=800)
    rec = eph.plan(request, root=tmp_path, policy=policy, actor=None, administrator="boss",
                   host=None, now=1000, role_of=lambda _: "administrator")
    rec["uid_binding"] = {"uid": 51001, "sha256": "a" * 64}
    eph.write(tmp_path, rec)
    state = {"version": 1, **rec["uid_binding"], "turns": {"b" * 64: 300}, "result": None}
    assert eph.apply_mailbox(tmp_path, rec["name"], state, 1001)[1] == ""
    state["turns"]["c" * 64] = 800
    assert eph.apply_mailbox(tmp_path, rec["name"], state, 1002)[1] == "context budget"
