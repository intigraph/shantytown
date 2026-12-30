"""No provider, host sign-in, or live session is needed for these checks."""
from dataclasses import replace
import stat
import time

import pytest

from shantytown import agy_auth, config, ephemeral
from shantytown.agy_job import TOKEN_PATH
from shantytown.protocols import Agent

FAKE = b"synthetic-oauth-value\n"


@pytest.fixture
def launch(tmp_path, monkeypatch):
    root = tmp_path / "store"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    rec = dict(name="eph-review-abcdef", harness="agy", model="fixture", workspace=str(workspace),
               administrator="boss", identity_version=1,
               state=ephemeral.LIVE, job="review", deadline=time.time() + 120)
    card = Agent(rec["name"], **ephemeral.card_for(rec, unattended=False))
    ephemeral.write(root, rec)
    source = tmp_path / "private-fixture"
    token = source / TOKEN_PATH
    token.parent.mkdir(parents=True)
    token.write_bytes(FAKE)
    token.chmod(0o600)
    (token.parent / "memory").write_text("host conversations")
    (source / ".gemini/settings.json").write_text("host settings")
    monkeypatch.setenv("HOME", str(tmp_path / "unrelated"))
    monkeypatch.setattr(agy_auth.job_launch, "local_job", lambda: None)
    return root, card, rec, source


@pytest.mark.parametrize("mode", ["pane", "print"])
def test_minimal_handoff(launch, mode, monkeypatch, capsys, caplog):
    root, card, _, source = launch
    checks = []
    monkeypatch.setattr(agy_auth.agy_headless, "_binding", lambda *args: checks.append(args))
    with agy_auth.isolated_home(root, card, mode=mode, source_home=source) as home:
        assert checks == ([(root, card.name)] if mode == "print" else [])
        token = home / TOKEN_PATH
        assert set(home.rglob("*")) == {token, token.parent, token.parent.parent}
        for path in (home, token.parent.parent, token.parent):
            assert stat.S_IMODE(path.stat().st_mode) == 0o700 and not path.is_symlink()
        assert stat.S_IMODE(token.stat().st_mode) == 0o600
        assert not token.is_symlink() and not token.samefile(source / TOKEN_PATH)
        assert token.read_bytes() == FAKE
        token.write_bytes(b"rotated")
        (home / "conversation").touch()
        with agy_auth.isolated_home(root, card, mode="pane", source_home=source) as other:
            assert other != home and (other / TOKEN_PATH).read_bytes() == FAKE
        assert not other.exists()
    assert not home.exists() and (source / TOKEN_PATH).read_bytes() == FAKE
    assert FAKE.decode().strip() not in repr((capsys.readouterr(), caplog.text, checks, home))


def test_child_error_cleans_home(launch):
    root, card, _, source = launch
    with pytest.raises(RuntimeError, match="child failed"):
        with agy_auth.isolated_home(root, card, mode="pane", source_home=source) as home:
            raise RuntimeError("child failed")
    assert not home.exists()


@pytest.mark.parametrize("case", ["missing", "public", "empty", "large", "fifo",
                                  "leaf", "parent", "ancestor", "hardlink", "foreign"])
def test_refuses_unsafe_source(launch, case, monkeypatch, capsys, caplog):
    root, card, _, source = launch
    token = source / TOKEN_PATH
    if case in ("leaf", "parent", "ancestor"):
        link = {"leaf": token, "parent": token.parent, "ancestor": source}[case]
        link.symlink_to(link.rename(link.with_name("moved")))
    elif case == "hardlink":
        (source / "alias").hardlink_to(token)
    elif case == "public":
        token.chmod(0o644)
    elif case == "foreign":
        uid = token.stat().st_uid + 1
        monkeypatch.setattr(agy_auth.os, "getuid", lambda: uid)
        monkeypatch.setattr(agy_auth.os, "geteuid", lambda: uid)
        monkeypatch.setattr(agy_auth, "_admit", lambda *args: None)
    elif case in ("empty", "large"):
        token.write_bytes(b"" if case == "empty" else b"x" * (1024 * 1024 + 1))
    else:
        token.unlink()
        if case == "fifo":
            agy_auth.os.mkfifo(token, 0o600)
    with pytest.raises(ValueError, match="^isolated agy authentication unavailable$") as error:
        with agy_auth.isolated_home(root, card, mode="pane", source_home=source):
            pytest.fail("unsafe credential staged")
    output = repr((error.value, capsys.readouterr(), caplog.text))
    assert FAKE.decode().strip() not in output and str(source) not in output


@pytest.mark.parametrize("case", ["crew", "uid", "expired", "finished", "alert", "workspace",
                                  "model", "account", "harness", "mode", "principal",
                                  "role", "protected", "verified", "managed", "delivery", "policy"])
def test_scope_checked_before_token_access(launch, monkeypatch, case):
    root, card, rec, source = launch
    changes = {"uid": {"uid_binding": {}}, "expired": {"deadline": 0},
               "finished": {"result": {}}, "alert": {"alert_event": "fixture"},
               "workspace": {"workspace": str(root)}, "model": {"model": "other"},
               "harness": {"harness": "other"}}
    if case in changes:
        ephemeral.write(root, dict(rec, **changes[case]))
    elif case == "crew":
        card = replace(card, name="standing")
    elif case == "role":
        card = replace(card, role="administrator")
    elif case == "account":
        card = replace(card, account="other")
    elif case == "protected":
        monkeypatch.setattr(agy_auth.job_launch, "local_job", lambda: ("protected",))
    elif case == "managed":
        monkeypatch.setattr(agy_auth.crew_credentials, "selection", lambda *_: ({}, {}))
    elif case in ("verified", "delivery", "policy"):
        cfg = config.Config(ephemeral=config.Ephemeral(require_verified_identity=case == "verified"),
                            credentials=({"to": ("jobs",)},) if case == "delivery" else ())
        monkeypatch.setattr(config, "load_or_default", lambda _: (cfg, "invalid" if case == "policy" else None))
    mode = {"mode": "shared", "principal": "print"}.get(case, "pane")
    monkeypatch.setattr(agy_auth, "_stage", lambda *_: pytest.fail("opened credential"))
    with pytest.raises(ValueError, match="authentication unavailable"):
        with agy_auth.isolated_home(root, card, mode=mode, source_home=source):
            pytest.fail("unsupported scope")
