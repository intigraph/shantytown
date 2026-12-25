"""A bare repo name means $GT_ROOT/<name> in EVERY cwd (aegis-k3i8t).

The resolver used to try `Path(repo).exists()` — evaluated against the CWD —
before the $GT_ROOT branch, so a bare name silently became `./<name>` whenever
the cwd held a directory of that name. That is the normal case, not a corner
one: a Python repo contains a package directory named after the repo, so
`./shantytown` exists inside every shantytown checkout and worktree. The
documented `st repo push shantytown <agent>` therefore failed specifically in the
tree you push from, and `st go --worktree` — which does not refuse, it
provisions — created a NESTED worktree and handed the agent a wrong path.

These tests run with the cwd set to a directory that contains the decoy, because
that is the only condition under which the bug is observable at all.
"""
from __future__ import annotations
import os
from pathlib import Path

import pytest

from shantytown.cli import _resolve_push_worktree, _resolve_repo


@pytest.fixture
def gt_root(tmp_path, monkeypatch):
    root = tmp_path / "gt"
    (root / "shantytown").mkdir(parents=True)
    monkeypatch.setenv("GT_ROOT", str(root))
    return root


def test_a_bare_name_resolves_under_gt_root(gt_root, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert _resolve_repo("shantytown") == gt_root / "shantytown"


def test_the_regression_a_same_named_dir_in_the_cwd_does_not_capture_it(
        gt_root, monkeypatch, tmp_path):
    """THE BUG ITSELF: standing in a worktree whose package dir shares the repo
    name. The decoy exists and is a directory — everything the old `p.exists()`
    clause asked — and it must still lose to $GT_ROOT."""
    wt = tmp_path / "shantytown-wt" / "franklin"
    (wt / "shantytown").mkdir(parents=True)     # the package dir: the decoy
    monkeypatch.chdir(wt)
    got = _resolve_repo("shantytown")
    assert got.is_absolute(), f"resolved CWD-relative: {got}"
    assert got == gt_root / "shantytown", (
        f"the cwd's ./shantytown captured the bare name: {got}")


def test_an_absolute_path_is_returned_verbatim(gt_root, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    other = tmp_path / "elsewhere" / "quipu"
    assert _resolve_repo(str(other)) == other


@pytest.mark.parametrize("spec", ["./quipu", "../quipu", "sub/quipu"])
def test_a_relative_path_still_means_that_path(gt_root, monkeypatch, tmp_path, spec):
    """The escape hatch survives, and the separator is what marks it. Without
    this the fix could have been 'bare names always win' applied too widely."""
    monkeypatch.chdir(tmp_path)
    assert _resolve_repo(spec) == Path(spec)


def test_gt_root_defaults_to_home_gt_when_unset(monkeypatch, tmp_path):
    monkeypatch.delenv("GT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert _resolve_repo("shantytown") == Path.home() / "gt" / "shantytown"


def test_a_bare_name_that_exists_NOWHERE_still_resolves_under_gt_root(
        gt_root, monkeypatch, tmp_path):
    """Resolution must not depend on the target existing — st repo worktree's whole
    job is to create it. A resolver that only answers for extant paths would
    reintroduce the same class of cwd-sensitivity one call up."""
    monkeypatch.chdir(tmp_path)
    assert _resolve_repo("not-cloned-yet") == gt_root / "not-cloned-yet"


def test_a_rig_inside_the_parent_repo_resolves_to_its_source_checkout(
        gt_root, monkeypatch, tmp_path):
    """~/gt/hank inherits ~/gt's Git context, but that does not make the rig a
    Hank checkout. Only an own .git marker may win repo-name resolution."""
    (gt_root / ".git").mkdir()
    (gt_root / "hank").mkdir()
    (gt_root / "hank" / ".beads").mkdir()
    (gt_root / "hank-src" / ".git").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    assert _resolve_repo("hank") == gt_root / "hank-src"


def test_a_real_direct_checkout_wins_over_a_source_suffix(
        gt_root, monkeypatch, tmp_path):
    """The suffix is a compatibility alias, not a blanket rename rule."""
    (gt_root / "hank" / ".git").mkdir(parents=True)
    (gt_root / "hank-src" / ".git").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    assert _resolve_repo("hank") == gt_root / "hank"


def test_push_follows_source_alias_not_archived_same_name_worktree(
        gt_root, monkeypatch, tmp_path):
    """The production regression: hank-wt is the archived repository while
    hank-src-wt belongs to active yupana. Push must apply the same source alias
    as worktree provisioning before an old same-name container can capture it.
    """
    (gt_root / ".git").mkdir()
    (gt_root / "hank").mkdir()
    (gt_root / "hank" / ".beads").mkdir()
    (gt_root / "hank-src" / ".git").mkdir(parents=True)
    archived = gt_root / "hank-wt" / "grant"
    active = gt_root / "hank-src-wt" / "grant"
    archived.mkdir(parents=True)
    active.mkdir(parents=True)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "workspace"))
    # Away from the checkout: a checkout below a deployment directory otherwise
    # finds that deployment's .shanty by walk-up and reads its checkout roots.
    monkeypatch.chdir(tmp_path)

    assert _resolve_push_worktree("hank", "grant") == active


# --- [checkouts] roots: a host whose checkouts are not under $GT_ROOT -------

def _store(tmp_path, monkeypatch, body: str) -> Path:
    store = tmp_path / "store"
    store.mkdir()
    (store / "shantytown.toml").write_text(body)
    monkeypatch.setenv("SHANTY_ROOT", str(store))
    return store


def test_without_the_key_a_checkout_outside_gt_root_is_not_found(
        gt_root, monkeypatch, tmp_path):
    """The reported failure, kept red without the key: the checkout exists, but
    only $GT_ROOT is searched, so the job has nothing to cut from."""
    (tmp_path / "src" / "quipu" / ".git").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    got = _resolve_repo("quipu")
    assert got == gt_root / "quipu" and not (got / ".git").exists()


def test_declared_roots_find_a_checkout_outside_gt_root(gt_root, monkeypatch, tmp_path):
    from shantytown.cli import _spawn_checkout
    src = tmp_path / "src"
    (src / "quipu" / ".git").mkdir(parents=True)
    _store(tmp_path, monkeypatch, f'[checkouts]\nroots = ["{tmp_path / "empty"}", "{src}"]\n')
    monkeypatch.chdir(tmp_path)
    assert _resolve_repo("quipu") == src / "quipu"
    assert _spawn_checkout({"repo": "intigraph/quipu"}) == src / "quipu"


def test_declared_roots_keep_the_source_suffix_and_root_order(gt_root, monkeypatch, tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    (first / "hank").mkdir(parents=True)                  # no own marker: not a checkout
    (first / "hank-src" / ".git").mkdir(parents=True)
    (second / "hank" / ".git").mkdir(parents=True)
    _store(tmp_path, monkeypatch, f'[checkouts]\nroots = ["{first}", "{second}"]\n')
    monkeypatch.chdir(tmp_path)
    assert _resolve_repo("hank") == first / "hank-src"


def test_declared_roots_replace_gt_root_and_an_unfound_name_stays_unfound(
        gt_root, monkeypatch, tmp_path):
    from shantytown.cli import _spawn_checkout
    (gt_root / "quipu" / ".git").mkdir(parents=True)
    src = tmp_path / "src"
    src.mkdir()
    _store(tmp_path, monkeypatch, f'[checkouts]\nroots = ["{src}"]\n')
    monkeypatch.chdir(tmp_path)
    assert _resolve_repo("quipu") == src / "quipu"
    assert _spawn_checkout({"repo": "intigraph/quipu"}) is None


def test_the_running_commands_root_is_read_before_the_environment(
        gt_root, monkeypatch, tmp_path):
    """`--root` names the store; an inherited SHANTY_ROOT must not override it."""
    from shantytown.deployment import BY_FLAG, command_environment
    src = tmp_path / "src"
    (src / "quipu" / ".git").mkdir(parents=True)
    store = tmp_path / "flagged"
    store.mkdir()
    (store / "shantytown.toml").write_text(f'[checkouts]\nroots = ["{src}"]\n')
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("SHANTY_ROOT", str(other))
    monkeypatch.chdir(tmp_path)
    with command_environment(store, BY_FLAG):
        assert _resolve_repo("quipu") == src / "quipu"
    assert _resolve_repo("quipu") == gt_root / "quipu"


@pytest.mark.parametrize("body", [
    '[checkouts]\nroots = ["relative/dir"]\n',
    '[checkouts]\nroots = "/one/path"\n',
    '[checkouts]\nroots = [""]\n',
    '[checkouts]\nroot = ["/x"]\n',
])
def test_the_key_refuses_what_could_resolve_cwd_relative_or_be_misread(tmp_path, body):
    from shantytown.config import ConfigError, load
    (tmp_path / "shantytown.toml").write_text(body)
    with pytest.raises(ConfigError, match="checkouts"):
        load(tmp_path)


def test_the_key_accepts_home_relative_roots(tmp_path):
    from shantytown.config import load
    (tmp_path / "shantytown.toml").write_text('[checkouts]\nroots = ["~/src", "/srv/c", "~/src"]\n')
    assert load(tmp_path).checkout_roots == ("~/src", "/srv/c")
