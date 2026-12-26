"""Readiness refusals run before allocation; overrides do not grant capabilities."""
from types import SimpleNamespace
from pathlib import Path
import os
import pytest

from shantytown import cli, ephemeral as eph, spawn_preflight as pre, publication_text, config
from test_ephemeral import store, _task, _st, _rec, _forge, BASE


def declaration(source, name="SERVICE_TOKEN", to=("jobs",)):
    return dict(name=name, source=source, deliver="env", to=to)


def test_presence_never_opens_files_or_executes_resolvers(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("fixture-secret")
    empty = tmp_path / "empty"
    empty.touch()
    link = tmp_path / "link"
    link.symlink_to(token)
    monkeypatch.setattr(Path, "open", lambda *a, **k: pytest.fail("credential opened"))
    monkeypatch.setattr(pre.shutil, "which", lambda command, **k: "/bin/resolver" if command == "resolve-token" else None)
    assert pre.credential_presence([declaration("file:" + str(token))]) == ("", [])
    for source in ("file:" + str(empty), "file:" + str(link), "file:" + str(tmp_path),
                   "file:" + str(tmp_path / "absent"), "env:MISSING", "command:no-resolver"):
        reason, unknown = pre.credential_presence([declaration(source)], environ={})
        assert reason == "required credential source absent: SERVICE_TOKEN" and not unknown
        assert "fixture-secret" not in reason
    assert pre.credential_presence([declaration("env:PRESENT")], environ={"PRESENT": "fixture-secret"}) == ("", [])
    assert pre.credential_presence([declaration("command:resolve-token --private")]) == ("", ["SERVICE_TOKEN"])
    assert pre.credential_presence([declaration("env:MISSING", to=("crew",))]) == ("", [])


def configure_credential(root):
    with (root / "shantytown.toml").open("a") as stream:
        stream.write('\n[[credentials]]\nname="SERVICE_TOKEN"\nsource="env:PREFLIGHT_TEST_TOKEN"\ndeliver="env"\nto=["jobs"]\n')


def test_missing_credential_refuses_before_queue_or_launch(store, monkeypatch, capsys):
    root, panes, launched = store
    configure_credential(root)
    monkeypatch.delenv("PREFLIGHT_TEST_TOKEN", raising=False)
    assert _task(root, "it-1") == cli.REFUSED
    assert "credential preflight: required credential source absent: SERVICE_TOKEN" in capsys.readouterr().err
    assert not launched and not eph.records(root) and not eph.tickets(root)


def test_present_credential_launches_without_exposing_value(store, monkeypatch, capsys):
    root, panes, launched = store
    configure_credential(root)
    monkeypatch.setenv("PREFLIGHT_TEST_TOKEN", "fixture-secret")
    assert _task(root, "it-1") == cli.OK
    captured = capsys.readouterr()
    assert "fixture-secret" not in captured.out + captured.err
    assert "fixture-secret" not in (eph.ledger_dir(root) / (launched[0].name + ".json")).read_text()


@pytest.mark.parametrize("gate", ["credential", "publication", "governor", "red-base"])
def test_blank_override_refuses_before_launch(store, gate):
    root, panes, launched = store
    assert _task(root, "it-1", "--despite-" + gate, " ") == cli.REFUSED
    assert not launched and not eph.records(root) and not eph.tickets(root)


def test_credential_override_is_recorded_without_changing_delivery(store, monkeypatch, capsys):
    root, panes, launched = store
    configure_credential(root)
    monkeypatch.delenv("PREFLIGHT_TEST_TOKEN", raising=False)
    # The fixture stubs the launcher; test the real delivery resolver separately.
    assert _task(root, "it-1", "--despite-credential", "operator provisioned replacement") == cli.OK
    from shantytown.credentials import resolve, DeliveryError
    with pytest.raises(DeliveryError, match="source unavailable"):
        resolve(root, "jobs")
    rec, = eph.records(root)
    assert rec["preflight_overrides"] == {"credential": "operator provisioned replacement"}


def test_publication_known_refusal_and_override_keep_ledger_reason(store, monkeypatch, capsys):
    root, panes, launched = store
    monkeypatch.setattr(pre, "publication_readiness", lambda *a, **k: ("configured guard unavailable", None))
    assert _task(root, "it-1") == cli.REFUSED
    assert "--despite-publication REASON" in capsys.readouterr().err
    assert not launched and not eph.records(root) and not eph.tickets(root)
    assert _task(root, "it-1", "--despite-publication", "repair guard configuration") == cli.OK
    rec, = eph.live(root)
    assert rec["preflight_overrides"] == {"publication": "repair guard configuration"}
    assert rec["preflight_override_by"] == "boss"


@pytest.mark.parametrize("reason, allowed", [(pre.GovernorExclusion("governor: usage exclusion"), True),
    ("governor: account exclusion text cannot impersonate a typed result", False),
    ("governor admission could not be established (OSError)", False),
    ("account identity unproved", False)])
def test_governor_override_cannot_admit_unaccounted_launch(store, monkeypatch, reason, allowed):
    root, panes, launched = store
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda *a: reason)
    assert _task(root, "it-1", "--despite-governor", "priority incident") == (cli.OK if allowed else cli.REFUSED)
    assert bool(launched) == allowed
    if allowed:
        rec, = eph.live(root)
        assert rec["governor_preflight_refusal"] == reason
        assert rec["preflight_overrides"] == {"governor": "priority incident"}


def test_red_base_retry_refuses_before_ending_original(store, monkeypatch):
    root, panes, launched = store
    old = _rec(root, state=eph.LIVE, repo="o/n", checkout=str(cli._resolve_repo("n")))
    _forge(monkeypatch, [("unit", "FAILURE")])
    monkeypatch.setattr(cli, "_spawn_end", lambda *a, **k: pytest.fail("retry released before preflight"))
    assert _st(root, "--retry", old["name"]) == cli.REFUSED
    assert eph.read(root, old["name"])["state"] == eph.LIVE and not launched


def test_publication_uses_selected_root_not_ambient_policy(tmp_path, monkeypatch):
    (tmp_path / "shantytown.toml").write_text('[publication]\npublic_forgejo_repos=["o/n"]\n')
    monkeypatch.setattr(publication_text, "policy", lambda: pytest.fail("ambient root used"))
    req = eph.Request("task", "it-1", repo="o/n", forge="forgejo")
    api = lambda path: {"full_name": "o/n", "private": False, "internal": False}
    from shantytown import publication_providers
    monkeypatch.setattr(publication_providers, "_writer_target",
                        lambda *a: dict(api(""), permissions={"push": True}))
    assert pre.publication_readiness(req, api=api, root=tmp_path) == ("", None)
    (tmp_path / "shantytown.toml").write_text("broken config = [")
    reason, unknown = pre.publication_readiness(req, api=lambda p: pytest.fail("forge before config"), root=tmp_path)
    assert reason == "publication guard configuration unreadable" and unknown is None


def test_publication_transport_unknown_is_never_content_clearance(tmp_path):
    (tmp_path / "shantytown.toml").write_text("")
    def offline(path):
        raise OSError("secret transport detail")
    reason, unknown = pre.publication_readiness(eph.Request("task", "it-1", repo="o/n"), api=offline, root=tmp_path)
    assert not reason and unknown == "target metadata read failed (github) (publication readiness UNKNOWN)"


@pytest.mark.parametrize("fields, reason", [
    ({"archived": True}, "archived or a read-only mirror"),
    ({"mirror": True}, "archived or a read-only mirror"),
    ({"permissions": {"push": False}}, "denies push permission"),
])
def test_publication_target_known_refusal_before_launch(store, monkeypatch, capsys, fields, reason):
    root, panes, launched = store
    def api(path):
        assert path == "repos/o/n"
        return {"full_name": "o/n", "visibility": "public", **fields}
    monkeypatch.setattr(cli, "_lifecycle_api", lambda rec: api)
    assert _task(root, "it-1") == cli.REFUSED
    assert reason in capsys.readouterr().err
    assert not launched and not eph.records(root) and not eph.tickets(root)


def test_queued_override_survives_drain_and_checks_run_again(store, monkeypatch):
    root, panes, launched = store
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    assert _task(root, "it-1") == cli.OK
    calls = []
    def refuse(*a, **k):
        calls.append(True)
        return "configured guard unavailable", None
    monkeypatch.setattr(pre, "publication_readiness", refuse)
    assert _task(root, "it-2", "--despite-publication", "repair readiness") == cli.OK
    ticket, = eph.tickets(root)
    assert ticket["preflight_overrides"] == {"publication": "repair readiness"}
    first, = eph.live(root)
    assert _st(root, "--stop", first["name"]) == cli.OK
    assert _st(root, "--drain") == cli.OK
    second, = eph.live(root)
    assert len(calls) == 2
    assert second["preflight_overrides"] == ticket["preflight_overrides"]


def test_newly_red_base_is_rechecked_on_queue_drain(store, monkeypatch, capsys):
    root, panes, launched = store
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    assert _task(root, "it-1") == cli.OK
    assert _task(root, "it-2") == cli.OK
    first, = eph.live(root)
    assert _st(root, "--stop", first["name"]) == cli.OK
    _forge(monkeypatch, [("unit", "FAILURE")])
    # Red passes, so the ticket waits for it instead of being dropped.
    assert _st(root, "--drain") == cli.OK
    assert "main is red" in capsys.readouterr().err
    assert len(launched) == 1 and not eph.live(root)
    assert "main is red" in eph.tickets(root)[0]["held"]


def test_unsupported_publication_provider_refuses_before_read(tmp_path):
    req = eph.Request("task", "it-1", repo="o/n", forge="gitlab")
    result = pre.publication_readiness(req, api=lambda path: pytest.fail(path), root=tmp_path)
    assert result == ("unsupported publication forge", None)


@pytest.mark.parametrize("permissions, reason", [
    ({}, ""), ({"push": True}, ""), ({"push": False}, "target repository denies push permission"),
])
def test_github_checks_writer_on_same_read(tmp_path, permissions, reason):
    calls = []

    def api(path):
        calls.append(path)
        return {"full_name": "o/n", "visibility": "private", "permissions": permissions}

    req = eph.Request("task", "it-1", repo="o/n", forge="github")
    assert pre.publication_readiness(req, api=api, root=tmp_path) == (reason, None)
    assert calls == ["repos/o/n"]
