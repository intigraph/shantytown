"""st agent new — bring up a HOOKED agent session. shantytown #5.

The command chains the two seams: new_session (empty pane) -> Runtime.start
(compose w/ --settings, send) -> verify PROCESS live -> 0/1/2. Every exit code
has a both-outcomes test; the negative control that matters is arnold's: a launch
that never comes up MUST be 2, not 0.
"""
from __future__ import annotations
import json
import shlex
from pathlib import Path

import pytest

from shantytown import cli
from shantytown import harness as harness_mod
from shantytown.inbox import FilesInbox
from shantytown.tmux import NullPanes


READY = "… Welcome to Claude Code …\n? for shortcuts"


class _NonBlockingHarness:
    """Registered but cannot deliver blocking stop hooks — lets the capability gate
    be exercised end-to-end through `st agent new` on a program the CARD names. That path
    is the one aegis-85ox says a directly-constructed StoplessRuntime never covers."""
    name = "stopless-test"

    def launch(self, card, settings_path, root=None):
        return f"SHANTY_AGENT={card.name} stopless-test --settings {settings_path}"

    def settings(self, role, root=None):
        return {}

    # The artifact half of the seam: a harness names its own settings file, so a
    # double that goes through the real resolver has to answer too. These borrow
    # Claude Code's names because _world() writes that file — what is under test
    # is the capability gate, not a second file format.
    def settings_name(self, role):
        return f"{role}.settings.json"

    def agent_settings_name(self, agent):
        return f"agent-{agent}.settings.json"

    def carries_settings(self, launch, settings_path):
        return "--settings" in launch

    def hooks(self, card):
        from shantytown.runtime import HookSpec
        return HookSpec(blocking_stop=False)


def _world(tmp_path: Path, *, role="worker", pane="crew-ellie", settings=True,
           **card_fields):
    """A crew card, and (optionally) the role's settings file — the thing #6
    emits. Present = compose can materialize; absent = compose refuses."""
    crew = tmp_path / "crew"; crew.mkdir()
    card = {"role": role}
    card.update({k: v for k, v in card_fields.items() if v is not None})
    if pane is not None:
        card["pane"] = pane
    (crew / "ellie.json").write_text(json.dumps(card))
    if settings:
        sdir = tmp_path / "settings"; sdir.mkdir()
        from shantytown.runtime import claude_settings_for_role
        (sdir / f"{role}.settings.json").write_text(
            json.dumps(claude_settings_for_role(role, root=tmp_path)))
    return tmp_path


class _Args:
    def __init__(self, **kw):
        self.root = kw.pop("root")
        self.agent = kw.pop("agent", "ellie")
        self.dry_run = kw.pop("dry_run", False)
        self.backend = "files"; self.repo = None
        for k, v in kw.items():
            setattr(self, k, v)


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    # a real launch takes seconds; a test must not wait.
    monkeypatch.setattr(cli, "_LIVE_ATTEMPTS", 1)
    monkeypatch.setattr(cli, "_LIVE_DELAY", 0)


# --- exit 0: session created, --settings composed, runtime observed live ----

def test_new_starts_and_verifies_live(tmp_path, monkeypatch, capsys):
    root = _world(tmp_path)
    panes = NullPanes(screen=READY, live=set())   # banner already up -> live
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root))
    assert rc == cli.OK
    out = capsys.readouterr().out
    assert "started ellie" in out
    # the seam actually delivered a launch carrying --settings + identity
    assert panes.sent, "st agent new claimed started but sent nothing"
    launches = [text for _, text in panes.sent if "--settings" in text]
    assert len(launches) == 1
    text = launches[0]
    assert "SHANTY_AGENT=ellie" in text and "--settings" in text
    assert panes.exists("crew-ellie")


def test_startup_inbox_closes_exactly_the_messages_verified_in_context(
        tmp_path, monkeypatch, capsys):
    root = _world(tmp_path)
    box = FilesInbox(root / "inbox")
    mine = box.deliver("ellie", "first offline message", frm="arnold")
    other = box.deliver("franklin", "not for ellie", frm="sattler")
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)

    assert cli._cmd_new(_Args(root=root)) == cli.OK

    startup = panes.sent[-1][1]
    assert mine.id in startup and mine.body in startup
    assert other.id not in startup and other.body not in startup
    assert box.unread("ellie") == []
    assert [m.id for m in box.unread("franklin")] == [other.id]
    assert "delivered and closed 1 verified pointer" in capsys.readouterr().out


def test_startup_inbox_keeps_every_pointer_when_complete_context_is_not_observed(
        tmp_path, monkeypatch, capsys):
    root = _world(tmp_path)
    box = FilesInbox(root / "inbox")
    first = box.deliver("ellie", "first offline message")
    second = box.deliver("ellie", "second offline message")
    # The ready banner proves launch liveness, while drops=True models the startup
    # prompt being swallowed/truncated before its final receipt marker appears.
    panes = NullPanes(screen=READY, drops=True, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)

    assert cli._cmd_new(_Args(root=root)) == cli.CANNOT_TELL

    assert {m.id for m in box.unread("ellie")} == {first.id, second.id}
    err = capsys.readouterr().err
    assert "delivery not verified" in err and "2 pointer(s) remain open" in err


def test_sanctioned_new_clears_retired_with_transition_provenance(
        tmp_path, monkeypatch, capsys):
    """The incident: st launched a retired card but left the durable ledger
    saying stopped, so every tend pass called the healthy process RESURRECTED."""
    root = _world(tmp_path, retired=True, retired_by="sattler",
                  retired_at="2026-08-01T00:00:00+00:00")
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    monkeypatch.setenv("SHANTY_AGENT", "franklin")

    assert cli._cmd_new(_Args(root=root)) == cli.OK
    card = json.loads((root / "crew" / "ellie.json").read_text())
    assert card["retired"] is False
    assert card["retired_by"] == "franklin"
    assert card["retired_at"] != "2026-08-01T00:00:00+00:00"
    assert "sanctioned launch cleared RETIRED" in capsys.readouterr().out


def test_dry_run_never_clears_retired(tmp_path, monkeypatch):
    root = _world(tmp_path, retired=True, retired_by="sattler",
                  retired_at="2026-08-01T00:00:00+00:00")
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: NullPanes(live=set()))

    assert cli._cmd_new(_Args(root=root, dry_run=True)) == cli.OK
    card = json.loads((root / "crew" / "ellie.json").read_text())
    assert card["retired"] is True
    assert card["retired_by"] == "sattler"


def test_refused_new_never_clears_retired(tmp_path, monkeypatch):
    root = _world(tmp_path, settings=False, retired=True,
                  retired_by="sattler", retired_at="2026-08-01T00:00:00+00:00")
    panes = NullPanes(live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)

    assert cli._cmd_new(_Args(root=root)) == cli.REFUSED
    card = json.loads((root / "crew" / "ellie.json").read_text())
    assert card["retired"] is True
    assert card["retired_by"] == "sattler"
    assert not panes.sent


# --- exit 2: launched but never observed live (THE negative control) --------

def test_new_returns_2_when_runtime_never_comes_up(tmp_path, monkeypatch, capsys):
    """A launch that never comes up MUST be could-not-tell, never a cheerful 0.
    NullPanes with no banner: send lands, but the ready marker never appears."""
    root = _world(tmp_path)
    panes = NullPanes(screen="user@host:~$", live=set())   # bare shell, no banner
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root))
    assert rc == cli.CANNOT_TELL
    assert "could not tell" in capsys.readouterr().err
    # it DID try to launch (this is could-not-confirm, not refuse)
    assert panes.sent


# --- exit 1: refusals, each creating NOTHING --------------------------------

def test_new_refuses_unknown_agent(tmp_path, monkeypatch, capsys):
    root = _world(tmp_path)
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: NullPanes(live=set()))
    rc = cli._cmd_new(_Args(root=root, agent="nobody"))
    assert rc == cli.REFUSED
    assert "refused" in capsys.readouterr().err


def test_new_refuses_a_card_naming_an_unknown_harness(tmp_path, monkeypatch, capsys):
    """The traceback bug (aegis-85ox): an unimplemented harness is a REFUSAL, so
    st agent new must exit 1 with `refused:` like every other refusal, never crash with a
    stack trace. --dry-run, the bead's stated verification — and it must still
    create and launch nothing."""
    root = _world(tmp_path, harness="nonesuch")
    panes = NullPanes(live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root, dry_run=True))
    assert rc == cli.REFUSED
    assert "refused" in capsys.readouterr().err
    assert panes.sent == [], "a refusal must launch nothing"


def test_new_refuses_role_harness_policy_mismatch_before_tmux(tmp_path, monkeypatch,
                                                               capsys):
    root = _world(tmp_path, role="worker", harness="claude")
    (root / "shantytown.toml").write_text(
        '[harness.required_by_role]\nworker = "codex"\n')
    panes = NullPanes(live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)

    assert cli._cmd_new(_Args(root=root, dry_run=True)) == cli.REFUSED
    err = capsys.readouterr().err
    assert "refused:" in err and "requires 'codex'" in err
    assert panes.sent == []


def test_new_refuses_a_lead_on_a_non_blocking_harness(tmp_path, monkeypatch, capsys):
    """The capability gate THROUGH THE CLI, on the harness the card selects. Before
    aegis-85ox the CLI's hardcoded ClaudeRuntime (blocking_stop=True) rubber-stamped
    this lead and emitted lead settings for a tier that would absorb nothing."""
    monkeypatch.setitem(harness_mod._HARNESSES, "stopless-test", _NonBlockingHarness())
    root = _world(tmp_path, role="lead", harness="stopless-test")
    panes = NullPanes(live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root))
    assert rc == cli.REFUSED
    err = capsys.readouterr().err
    assert "refused" in err and "blocking stop hooks" in err
    assert panes.sent == [], "a refused lead must launch nothing"


def test_new_ALLOWS_a_worker_on_a_non_blocking_harness(tmp_path, monkeypatch, capsys):
    """The gate OPENS too: a worker needs no stop delivery, so the same non-blocking
    harness hosts it — and the composed launch names the CARD's program, proving
    compose went through card.harness rather than claude's argv."""
    monkeypatch.setitem(harness_mod._HARNESSES, "stopless-test", _NonBlockingHarness())
    root = _world(tmp_path, role="worker", harness="stopless-test")
    panes = NullPanes(live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root, dry_run=True))
    assert rc == cli.OK
    assert "stopless-test --settings" in capsys.readouterr().out


def test_new_refuses_when_settings_cannot_be_materialized(tmp_path, monkeypatch, capsys):
    """No settings file (not yet emitted) -> compose refuses -> NOTHING created.
    The invariant: no --settings, no launch."""
    root = _world(tmp_path, settings=False)
    panes = NullPanes(live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root))
    assert rc == cli.REFUSED
    assert "refused" in capsys.readouterr().err
    assert not panes.exists("crew-ellie"), "refuse must create no session"
    assert panes.sent == [], "refuse must launch nothing"


def test_first_launch_names_a_working_settings_repair(tmp_path, monkeypatch, capsys):
    """A fresh root needs an actionable refusal, including its shell-quoted root."""
    root = tmp_path / "new host's store"
    root.mkdir()
    _world(root, settings=False)
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    args = ["--root", str(root), "--backend", "files"]

    assert cli.main([*args, "agent", "new", "ellie", "-n"]) == cli.REFUSED
    err = capsys.readouterr().err
    repair = next(part for part in err.split("`") if "fleet roles set" in part)
    assert shlex.split(repair) == [
        "st", "--root", str(root), "fleet", "roles", "set", "ellie", "worker",
    ]
    assert not (root / "settings").exists()
    assert not panes.sent
    assert not panes.exists("crew-ellie")

    # Execute the exact advice, then retry through the public launch command.
    assert cli.main(shlex.split(repair)[1:]) == cli.OK
    assert (root / "settings" / "worker.settings.json").is_file()
    assert cli.main([*args, "agent", "new", "ellie", "-n"]) == cli.OK
    assert "--settings" in capsys.readouterr().out
    assert not panes.sent


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_memory_ceiling_notice_distinguishes_macos_from_a_failed_linux_bound(
        monkeypatch, capsys, platform):
    from shantytown import panemem
    from shantytown.tmux import Tmux

    panes = Tmux()
    attempts = []
    notes = []
    monkeypatch.setattr(cli.sys, "platform", platform)
    monkeypatch.setattr(panes, "pane_pid", lambda _: 123)
    monkeypatch.setattr(panes, "_panemem_note", lambda *args: notes.append(args))

    def cannot_bound(pid):
        attempts.append(pid)
        return panemem.Applied(False, scope=None, reason="test scope unavailable")

    monkeypatch.setattr(panemem, "bound_pane", cannot_bound)
    panes._bound_memory("crew-ellie")
    err = capsys.readouterr().err
    assert "memory ceiling NOT applied" in err
    assert notes, "the limitation must still be recorded durably"
    if platform == "darwin":
        assert attempts == [], "macOS must not wait for an impossible systemd scope"
        assert "expected on this platform" in err
    else:
        assert attempts == [123]
        assert "test scope unavailable" in err
        assert "expected on this platform" not in err


def test_new_explains_a_store_without_mcp_provisioning(tmp_path, monkeypatch, capsys):
    ws = tmp_path / "workspace"
    ws.mkdir()
    root = _world(tmp_path, workspace=str(ws))
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    monkeypatch.setattr(cli, "_refresh_clone", lambda _: None)
    assert cli._cmd_new(_Args(root=root)) == cli.OK
    out = capsys.readouterr().out
    assert "NO MCP kit" in out
    assert "This store has not configured MCP provisioning" in out
    assert "add a template there" in out


def test_new_refuses_to_clobber_a_live_session(tmp_path, monkeypatch, capsys):
    """The clobber guard — never replace a running agent."""
    root = _world(tmp_path)
    panes = NullPanes(screen=READY, live={"crew-ellie"})   # already live
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root))
    assert rc == cli.REFUSED
    assert "already exists" in capsys.readouterr().err
    assert panes.sent == [], "clobber-refuse must launch nothing"


# --- the workspace leg: ensure the dir, or refuse -------------

def test_new_refuses_when_the_workspace_does_not_exist(tmp_path, monkeypatch, capsys):
    """The launch string `cd`s into card.workspace. If that directory is missing
    and the card carries no source to clone it from, REFUSE — before tmux. Before
    this, compose cd'd into nothing and the break surfaced downstream, as shell
    noise inside a session that had already been created."""
    root = _world(tmp_path, workspace=str(tmp_path / "gone"))
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root))
    assert rc == cli.REFUSED
    assert "does not exist" in capsys.readouterr().err
    assert not panes.exists("crew-ellie"), "refuse must create no session"
    assert panes.sent == [], "refuse must launch nothing"


def test_new_clones_an_absent_workspace_then_launches(tmp_path, monkeypatch, capsys):
    ws = tmp_path / "ws" / "ellie"
    root = _world(tmp_path, workspace=str(ws), workspace_source="src")
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    monkeypatch.setattr(cli, "ensure_workspace",
                        lambda card: (ws.mkdir(parents=True), str(ws))[1])
    rc = cli._cmd_new(_Args(root=root))
    assert rc == cli.OK
    assert ws.is_dir()
    assert any(f"cd {ws} &&" in text for _, text in panes.sent)


def test_new_dry_run_does_not_ensure_the_workspace(tmp_path, monkeypatch, capsys):
    """Dry-run composes and prints; it must not clone. A dry-run that touches the
    disk is the thing design.md says must never happen."""
    root = _world(tmp_path, workspace=str(tmp_path / "gone"), workspace_source="src")
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: NullPanes(live=set()))
    called = []
    monkeypatch.setattr(cli, "ensure_workspace", lambda card: called.append(card))
    rc = cli._cmd_new(_Args(root=root, dry_run=True))
    assert rc == cli.OK
    assert called == [], "dry-run cloned"


def test_new_launches_and_stamps_the_repaired_private_settings(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    root = _world(tmp_path, workspace=str(ws), harness="claude")
    role = root / "settings/worker.settings.json"
    stale = json.dumps({"autoMemoryEnabled": True,
                        "env": {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "0"},
                        "hooks": {"StopFailure": [{"hooks": [
                            {"command": "python -m shantytown.stop_failure --root old"},
                            {"command": "operator-failure"}]}]}})
    role.write_text(stale)
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    args = _Args(root=root)
    assert cli._cmd_new(args) == cli.OK
    argv = shlex.split(next(text for _, text in panes.sent if "--settings" in text))
    effective = Path(argv[argv.index("--settings") + 1])
    assert role.read_text() == stale
    assert cli._launches(args).get("ellie").settings == str(effective)
    assert cli._launches(args).snapshot("ellie") == effective.read_bytes()
    settings = json.loads(effective.read_text())
    assert settings["autoMemoryEnabled"] is False
    assert settings["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    commands = [h["command"] for group in settings["hooks"]["StopFailure"]
                for h in group["hooks"]]
    assert "operator-failure" in commands
    from shantytown.runtime import stop_failure_hooks
    assert [c for c in commands if "shantytown.stop_failure" in c] == [
        stop_failure_hooks(root)[0]["hooks"][0]["command"]]


def test_dry_run_does_not_regenerate_capture_settings(tmp_path, monkeypatch):
    root = _world(tmp_path, harness="claude")
    marker = root / "settings/.operator-capture-ellie"
    marker.write_text("previous")
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: NullPanes(live=set()))
    assert cli._cmd_new(_Args(root=root, dry_run=True)) == cli.OK
    assert marker.read_text() == "previous"
    assert not (marker.parent / "agent-ellie.settings.json").exists()


@pytest.mark.parametrize("missing", [None, "missing.json"])
def test_unobservable_launch_does_not_inherit_a_previous_stamp(tmp_path, missing):
    args = _Args(root=_world(tmp_path))
    launches = cli._launches(args)
    assert launches.record("ellie", tmp_path / "settings/worker.settings.json")
    cli._launched_now(args, "ellie", missing)
    assert launches.get("ellie") is None


def test_new_dry_run_prints_and_creates_nothing(tmp_path, monkeypatch, capsys):
    root = _world(tmp_path)
    role = root / "settings/worker.settings.json"
    stale = '{"autoMemoryEnabled":true,"env":{"CLAUDE_CODE_DISABLE_AUTO_MEMORY":"0"}}'
    role.write_text(stale)
    panes = NullPanes(live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root, dry_run=True))
    assert list(role.parent.iterdir()) == [role]
    assert role.read_text() == stale
    assert rc == cli.OK
    out = capsys.readouterr().out
    assert "would launch" in out and "--settings" in out
    assert not panes.exists("crew-ellie"), "dry-run must create no session"
    assert panes.sent == [], "dry-run must launch nothing"


# --- launch-time HOOK verification (aegis-8p0j gap 1, aegis-05up) ------------
#
# arnold: "the NEGATIVE control is the deliverable here. A test that only proves
# the happy path is not evidence." That is literal — while this bug was live,
# `st agent new` returned 0 and every happy-path test was green. The bug WAS the
# happy path. So each test below launches an agent whose graph position REQUIRES
# a direction, and varies only what the live process actually carries.

def _hooked_world(tmp_path, *, directions=("send",), role="worker"):
    """A crew where ellie REPORTS TO lead (so the graph requires `send`), and the
    role's settings carry exactly `directions`."""
    crew = tmp_path / "crew"; crew.mkdir()
    (crew / "ellie.json").write_text(json.dumps(
        {"role": role, "pane": "crew-ellie", "reports_to": "lead"}))
    (crew / "lead.json").write_text(json.dumps({"role": "lead"}))
    sdir = tmp_path / "settings"; sdir.mkdir()
    hooks = [{"hooks": [{"command": f"python -m shantytown.stop_event {d}"}]}
             for d in directions]
    from shantytown.runtime import claude_settings_for_role
    (sdir / f"{role}.settings.json").write_text(
        json.dumps({"hooks": {"Stop": hooks, "StopFailure":
            claude_settings_for_role(role, root=tmp_path)["hooks"]["StopFailure"]}}))
    return tmp_path


def test_new_FAILS_when_the_live_process_came_up_hookless(tmp_path, monkeypatch, capsys):
    """THE aegis-05up FAILURE MODE. The pane is live, the process is running, and
    it carries no stop hooks. Before this, that was exit 0 and the word
    'started'."""
    root = _hooked_world(tmp_path, directions=())        # settings emit NOTHING
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)

    rc = cli._cmd_new(_Args(root=root))

    err = capsys.readouterr().err
    assert rc == cli.REFUSED, "a hookless launch reported success"
    assert "WITHOUT the stop hooks" in err
    assert "send" in err, "did not name the missing direction"
    # dearing's 0v97 correction: never claim "no hooks at all" — say what it HAS.
    assert "no `stop_event` hook" in err
    assert "NO stop hooks at all" not in err


def test_new_FAILS_naming_only_the_direction_that_is_MISSING(tmp_path, monkeypatch, capsys):
    """A lead that can send but cannot drain strands its reports, not itself.
    The message must name drain — the one that is missing — not just 'hooks'."""
    crew = tmp_path / "crew"; crew.mkdir()
    (crew / "ellie.json").write_text(json.dumps(
        {"role": "lead", "pane": "crew-ellie", "reports_to": "admin"}))
    (crew / "admin.json").write_text(json.dumps({"role": "admin"}))
    (crew / "w1.json").write_text(json.dumps({"role": "worker", "reports_to": "ellie"}))
    sdir = tmp_path / "settings"; sdir.mkdir()
    (sdir / "lead.settings.json").write_text(json.dumps(
        {"hooks": {"Stop": [{"hooks": [{"command": "python -m shantytown.stop_event send"}]}]}}))
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)

    rc = cli._cmd_new(_Args(root=tmp_path))

    err = capsys.readouterr().err
    assert rc == cli.REFUSED
    assert "drain" in err
    assert "['send']" in err, "did not report what it DOES carry"


def test_new_is_OK_when_the_live_process_carries_what_the_graph_needs(tmp_path, monkeypatch, capsys):
    """The positive control. Same code path, same graph requirement — the only
    difference is that the process really is hooked."""
    root = _hooked_world(tmp_path, directions=("send",))
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)

    rc = cli._cmd_new(_Args(root=root))

    assert rc == cli.OK
    assert "VERIFIED" in capsys.readouterr().out


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_new_is_CANNOT_TELL_when_the_hooks_cannot_be_READ(tmp_path, monkeypatch, capsys, platform):
    """Unreadable is not hookless, and must never be reported as either a pass
    or a failure — the same contract live_stop_directions already holds."""
    root = _hooked_world(tmp_path)
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    monkeypatch.setattr(panes, "cmdline", lambda pane: None)   # cannot look
    monkeypatch.setattr(cli.sys, "platform", platform)

    rc = cli._cmd_new(_Args(root=root))

    err = capsys.readouterr().err
    assert rc == cli.CANNOT_TELL
    assert "UNVERIFIED" in err
    assert ("expected verification limitation" in err) == (platform == "darwin")
    assert "WITHOUT the stop hooks" not in err, "reported a cannot-tell as a definite failure"


def test_a_FAILED_verification_still_leaves_the_pane_for_inspection(tmp_path, monkeypatch, capsys):
    """Documented choice, pinned so it cannot change silently: we do NOT reap on
    a verdict. The pane is the evidence of what went wrong, and a launcher that
    kills on a bad verdict is one bad verdict away from killing healthy agents.
    The operator is told to run `st agent stop`."""
    root = _hooked_world(tmp_path, directions=())
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)

    assert cli._cmd_new(_Args(root=root)) == cli.REFUSED
    assert panes.exists("crew-ellie"), "reaped the evidence"
    assert "st agent stop ellie" in capsys.readouterr().err, "did not name the remedy"

def test_new_falls_back_to_an_st_prefixed_session_when_the_card_names_no_pane(
        tmp_path, monkeypatch, capsys):
    """A card without a `pane` still has to land somewhere, and WHERE matters.

    The fallback name is the one thing `st agent new` invents rather than reads, so it
    is the one name that can collide with a session somebody else's tooling is
    already running under. `st-` is reserved for sessions st created; anything
    more generic (or borrowed from whatever crew convention happens to be local)
    puts a live agent one name-match away from being targeted.
    """
    root = _world(tmp_path, pane=None)
    panes = NullPanes(live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    rc = cli._cmd_new(_Args(root=root, dry_run=True))
    assert rc == cli.OK
    assert "st-ellie" in capsys.readouterr().out


# --- bounded startup inbox: a large backlog must DRAIN (aegis-t876k) ---------
#
# The unbounded batch was SAFE and unrecoverable at the same time: the end
# marker correctly refused to acknowledge a block too large to land, and then
# refused identically on every subsequent launch. Nothing was ever lost and
# nothing ever drained. These tests pin the property the ruling actually asked
# for, which is PROGRESS -- not a higher chance of delivery.

from shantytown.protocols import Agent   # noqa: E402


def _deliver(a, panes, session="crew-ellie", name="ellie"):
    cli._deliver_startup_inbox(a, Agent(name=name, pane=session,
                                        workspace="/ws/ellie"), panes, session)


@pytest.fixture(autouse=True)
def _no_delivery_sleep(monkeypatch):
    # _deliver_startup_inbox sleeps 0.35s between send and capture to let a real
    # pane paint. Across a multi-launch drain that is seconds of nothing.
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)


def test_a_backlog_too_large_for_one_prompt_drains_across_launches(
        tmp_path, monkeypatch, capsys):
    """THE DEFECT, stated as a test: an oversized backlog used to fail
    verification identically for ever. Draining is the whole point."""
    root = _world(tmp_path)
    box = FilesInbox(root / "inbox")
    sent = [box.deliver("ellie", "x" * 2000, frm="arnold") for _ in range(10)]
    a = _Args(root=root)

    launches, seen = 0, len(box.unread("ellie"))
    assert seen == 10
    while box.unread("ellie") and launches < 20:
        panes = NullPanes(screen=READY, live=set())
        before = len(box.unread("ellie"))
        _deliver(a, panes)
        after = len(box.unread("ellie"))
        assert after < before, "a launch that closes no pointer cannot drain"
        launches += 1

    assert box.unread("ellie") == [], "the backlog never drained"
    # It genuinely batched -- one launch would mean the bound never engaged and
    # this test would be proving nothing about the fix.
    assert launches > 1, f"expected several bounded batches, took {launches}"
    # FIFO: the oldest message drained, rather than being skipped over.
    assert sent[0].id not in {m.id for m in box.unread("ellie")}


def test_the_held_remainder_is_named_in_the_delivered_prompt(tmp_path, capsys):
    """sattler's condition on the ruling: the remainder is VISIBLE to the agent
    that received the batch, so an inbox refilling faster than it drains reads
    as a finding instead of an ordinary delivery."""
    root = _world(tmp_path)
    box = FilesInbox(root / "inbox")
    for _ in range(10):
        box.deliver("ellie", "y" * 2000, frm="arnold")
    panes = NullPanes(screen=READY, live=set())

    _deliver(_Args(root=root), panes)

    prompt = panes.sent[-1][1]
    held = len(box.unread("ellie"))
    assert held, "this test needs a remainder to be held back"
    assert f"{held} more message(s) held" in prompt
    assert "next launch" in prompt
    assert "st inbox ellie" in prompt
    # and the operator sees it too
    assert f"{held} held for the next launch" in capsys.readouterr().out


def test_the_bound_never_splits_a_message(tmp_path):
    """A partial body under a marker asserting the block is COMPLETE is exactly
    the false acknowledgement the marker exists to prevent."""
    root = _world(tmp_path)
    box = FilesInbox(root / "inbox")
    bodies = [f"MSG{i}-" + ("z" * 1500) for i in range(8)]
    for b in bodies:
        box.deliver("ellie", b, frm="arnold")
    panes = NullPanes(screen=READY, live=set())

    _deliver(_Args(root=root), panes)

    prompt = panes.sent[-1][1]
    delivered = [b for b in bodies if b[:8] in prompt]
    assert delivered, "nothing was delivered"
    for b in delivered:
        assert b in prompt, "a message was split by the character bound"


def test_the_marker_lists_exactly_the_batch_not_the_whole_backlog(tmp_path):
    """The per-batch id list became load-bearing when the batch stopped being
    everything: the marker now proves THIS batch, so it must name only it."""
    root = _world(tmp_path)
    box = FilesInbox(root / "inbox")
    for _ in range(10):
        box.deliver("ellie", "w" * 2000, frm="arnold")
    panes = NullPanes(screen=READY, live=set())

    _deliver(_Args(root=root), panes)

    prompt = panes.sent[-1][1]
    marker = [ln for ln in prompt.splitlines()
              if ln.startswith("ST-STARTUP-INBOX-COMPLETE:")][0]
    named = set(marker.split(":", 1)[1].split(","))
    still_open = {m.id for m in box.unread("ellie")}
    assert named, "the marker named no messages"
    assert not (named & still_open), "the marker claimed a message it left open"


def test_one_oversized_message_is_still_attempted_and_named_when_it_blocks(
        tmp_path, capsys):
    """Head-of-line blocking. Dropping a message bigger than the bound would
    relocate the original defect rather than fix it: it would stall everything
    behind it on every launch, silently. It is sent ALONE, and if it does not
    land it is named against the per-message escape hatch."""
    root = _world(tmp_path)
    box = FilesInbox(root / "inbox")
    huge = box.deliver("ellie", "H" * 20000, frm="arnold")
    box.deliver("ellie", "behind it", frm="arnold")
    # drops=True models the prompt not landing: the marker never appears.
    panes = NullPanes(screen=READY, drops=True, live=set())

    _deliver(_Args(root=root), panes)

    # It was attempted -- alone, and whole.
    assert panes.sent, "an oversized head message was silently skipped"
    prompt = panes.sent[-1][1]
    assert huge.body in prompt
    # Nothing acknowledged, and the block is named rather than left to silence.
    assert len(box.unread("ellie")) == 2, "an unverified pointer was closed"
    err = capsys.readouterr().err
    assert "did not land ALONE" in err and huge.id in err
    assert f"st inbox --read-id {huge.id}" in err


def test_the_splitter_takes_whole_messages_within_the_budget(tmp_path):
    """The bound itself, away from tmux and pointers."""
    class _M:
        def __init__(self, i, n): self.id, self.body = f"id{i}", "q" * n
    msgs = [_M(i, 100) for i in range(10)]
    batch, held = cli._startup_inbox_batch(msgs, budget=cli._STARTUP_INBOX_RESERVE + 350)
    assert [m.id for m in batch] == ["id0", "id1", "id2"]
    assert [m.id for m in held] == [f"id{i}" for i in range(3, 10)]
    # a budget smaller than the head message still yields it, never an empty batch
    solo, rest = cli._startup_inbox_batch(msgs, budget=1)
    assert [m.id for m in solo] == ["id0"] and len(rest) == 9
    # everything fits -> nothing held
    all_in, none = cli._startup_inbox_batch(msgs, budget=100000)
    assert len(all_in) == 10 and none == []


# --- why message-level chunking is NOT built (aegis-1dtg3f) ------------------

def test_the_delivery_bound_can_never_be_smaller_than_a_message(tmp_path):
    """aegis-t876k left one case named but unfixed: a message larger than the
    startup delivery bound is sent ALONE, and if it still does not land it
    blocks the queue behind it on every launch. aegis-1dtg3f was filed to design
    message-level chunking for it.

    IT IS UNREACHABLE, and this test is what keeps it that way.

    A durable message cannot exceed the tracker's title cap. That is enforced
    TWICE, independently: `inbox._deliver` refuses an over-cap body, and the
    store itself refuses the write (measured against the real `br`:
    "Validation failed: title: exceeds 500 characters", nothing created). So the
    largest message that can exist is ~493 bytes and the smallest batch budget
    is 7,700 — a factor of fifteen.

    But that safety is a RELATIONSHIP BETWEEN TWO CONSTANTS IN DIFFERENT
    MODULES, and nothing asserted it. Lower `_STARTUP_INBOX_MAX_CHARS` to a few
    hundred and the wedge becomes reachable again, with no test failing and no
    reviewer likely to connect the two numbers. A chunking protocol -- partial
    delivery state, per-chunk receipts, crash semantics, reassembly -- is a
    large amount of machinery to make an unreachable case safe. This assertion
    is the cheap thing that does the same job.
    """
    from shantytown import inbox as inbox_mod
    from shantytown.beads import BeadsTracker

    cap = BeadsTracker._TITLE_MAX
    largest_body = cap - len(inbox_mod.PREFIX) - 1
    # the per-message cost _startup_inbox_batch charges, with a generous id
    largest_cost = largest_body + 32 + 4
    smallest_budget = cli._STARTUP_INBOX_MAX_CHARS - cli._STARTUP_INBOX_RESERVE

    assert largest_cost < smallest_budget, (
        f"a single durable message ({largest_cost} chars at the {cap}-byte title "
        f"cap) no longer fits the startup batch budget ({smallest_budget}). The "
        f"head-of-line wedge aegis-t876k names is now REACHABLE: raise "
        f"_STARTUP_INBOX_MAX_CHARS, or build the chunking of aegis-1dtg3f.")


def test_a_message_at_the_cap_is_delivered_whole_in_one_batch(tmp_path, capsys):
    """The invariant above, exercised rather than computed: a body at the
    largest size the tracker permits still lands in a single batch."""
    from shantytown import inbox as inbox_mod
    from shantytown.beads import BeadsTracker

    root = _world(tmp_path)
    box = FilesInbox(root / "inbox")
    body = "z" * (BeadsTracker._TITLE_MAX - len(inbox_mod.PREFIX) - 1)
    msg = box.deliver("ellie", body, frm="arnold")
    panes = NullPanes(screen=READY, live=set())

    _deliver(_Args(root=root), panes)

    assert box.unread("ellie") == [], "the largest legal message did not land"
    assert body in panes.sent[-1][1], "it was split or dropped"


def test_launch_provisions_capture_against_selected_agent_settings(tmp_path, monkeypatch):
    """A per-agent override, not the role file, decides which fallback is needed."""
    from shantytown import runtime
    ws = tmp_path / "workspace"
    ws.mkdir()
    root = _world(tmp_path, workspace=str(ws))
    cli._emit_role_settings(root, {"worker"}, harness_name="claude")
    override = root / "settings" / "agent-ellie.settings.json"
    # The override is missing metrics capture, but still has the mandatory
    # API-error notification hook. A hookless override must now refuse launch.
    emitted = runtime.claude_settings_for_role("worker", root)
    override.write_text(json.dumps({"hooks": {"StopFailure": emitted["hooks"]["StopFailure"]}}))
    panes = NullPanes(screen=READY, live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    assert cli._cmd_new(_Args(root=root)) == cli.OK
    local = json.loads((ws / ".claude" / "settings.local.json").read_text())
    assert any("shantytown.stats capture" in h["command"]
               for g in local["hooks"]["PostToolUse"] for h in g["hooks"])
    # Regenerate that override and start again: the workspace duplicate retires.
    override.write_text(json.dumps(runtime.claude_settings_for_role("worker", root)))
    panes = NullPanes(screen=READY, live=set())
    assert cli._cmd_new(_Args(root=root)) == cli.OK
    local = json.loads((ws / ".claude" / "settings.local.json").read_text())
    assert not any("shantytown.stats capture" in h["command"]
                   for g in local["hooks"]["PostToolUse"] for h in g["hooks"])

class CodexStartupPanes(NullPanes):
    """Only these startup fixtures model an adapter that observed a new turn."""
    def capture(self, *args, **kwargs):
        from test_codex_0177_composer import capture
        return capture() if kwargs.get("attrs") else super().capture(*args, **kwargs)

    def send(self, pane, text, **kwargs):
        import hashlib
        from shantytown.protocols import SubmissionObserved
        super().send(pane, text, **kwargs)
        if not self._drops:
            return SubmissionObserved(pane, hashlib.sha256(text.encode()).hexdigest())


# Codex Remote Control can omit SessionStart context. Launch-time delivery
# must work without mail and combine with mail into exactly one verified turn.
@pytest.fixture
def codex_startup(tmp_path, monkeypatch):
    from shantytown import session_anchor
    root = _world(tmp_path, harness="codex")
    args = _Args(root=root)
    card = Agent(name="ellie", pane="crew-ellie", workspace="/ws/ellie", harness="codex")
    plate = ("\n  You are ellie — worker, reports to boss.\n\n  ON YOUR PLATE\n"
             "    ▶ x-1  actual assigned work\n\n  YOUR LEAD\n    boss — up.\n")
    monkeypatch.setattr(session_anchor, "_run_anchor", lambda r, a: (0, plate))
    return args, card, FilesInbox(root / "inbox")


def test_codex_gets_verified_anchor_even_with_no_unread_mail(codex_startup, capsys):
    args, card, box = codex_startup
    panes = CodexStartupPanes(screen=READY)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert len(panes.sent) == 1
    prompt = panes.sent[0][1]
    assert "[st anchor — session start]" in prompt
    assert "You are ellie" in prompt and "ON YOUR PLATE" in prompt
    assert "YOUR LEAD" in prompt and "STARTUP" in prompt
    assert "[st stack primer — stack-prime/1]" in prompt
    assert "Camayoc skill" in prompt and "cy prime --static" in prompt
    assert "map_question" in prompt and "jev_dry_run" in prompt
    assert "ST-STARTUP-ANCHOR-COMPLETE:ellie:" in prompt
    assert "verified context" in capsys.readouterr().out
    assert box.unread("ellie") == []


@pytest.mark.parametrize("role", ["administrator", "lead", "worker"])
def test_claude_empty_inbox_gets_one_verified_first_turn(
        codex_startup, role, capsys):
    from dataclasses import replace
    args, original, box = codex_startup
    card = replace(original, harness="claude", role=role, reports_to=None)
    panes = CodexStartupPanes(screen=READY)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert len(panes.sent) == 1
    prompt = panes.sent[0][1]
    assert "[st anchor — session start]" in prompt
    assert "ON YOUR PLATE" in prompt and "STARTUP" in prompt
    assert "ST-STARTUP-ANCHOR-COMPLETE:ellie:" in prompt
    assert "verified context" in capsys.readouterr().out
    assert box.unread("ellie") == []


def test_administrator_anchor_and_mail_share_one_turn(codex_startup):
    from dataclasses import replace
    args, original, box = codex_startup
    card = replace(original, harness="claude", role="administrator", reports_to=None)
    msg = box.deliver("ellie", "administrator queued work")
    panes = CodexStartupPanes(screen=READY)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert len(panes.sent) == 1
    prompt = panes.sent[0][1]
    assert prompt.index("[st anchor") < prompt.index(msg.body)
    assert box.unread("ellie") == []


def test_codex_anchor_and_mail_are_one_turn_with_verified_ack(codex_startup):
    args, card, box = codex_startup
    msg = box.deliver("ellie", "offline facts")
    panes = CodexStartupPanes(screen=READY)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert len(panes.sent) == 1
    prompt = panes.sent[0][1]
    assert prompt.index("[st anchor") < prompt.index(msg.body)
    assert msg.id in prompt and "STARTUP" in prompt
    assert box.unread("ellie") == []


def test_codex_dropped_context_keeps_mail_unread(codex_startup, capsys):
    args, card, box = codex_startup
    msg = box.deliver("ellie", "must survive failed delivery")
    panes = CodexStartupPanes(screen=READY, drops=True)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert [m.id for m in box.unread("ellie")] == [msg.id]
    error = capsys.readouterr().err
    assert "startup inbox delivery failed for ellie (RuntimeError)" in error
    assert "1 pointer(s) remain open" in error and "submission not observed" not in error


def test_codex_empty_mail_marker_cannot_match_an_old_delivery(codex_startup):
    args, card, _ = codex_startup
    panes = CodexStartupPanes(screen=READY)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert panes.sent[0][1].splitlines()[-1] != panes.sent[1][1].splitlines()[-1]


def test_codex_failed_anchor_lookup_delivers_visible_recovery(codex_startup, monkeypatch):
    from shantytown import session_anchor
    args, card, _ = codex_startup
    monkeypatch.setattr(session_anchor, "_run_anchor", lambda r, a: (2, ""))
    panes = CodexStartupPanes(screen=READY)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert "could not read your plate" in panes.sent[0][1]
    assert "Run `st anchor`" in panes.sent[0][1]


def test_codex_inbox_unread_failure_still_delivers_anchor(codex_startup, monkeypatch):
    args, card, _ = codex_startup
    monkeypatch.setattr(cli, "_inbox", lambda *_a, **_k: (_ for _ in ()).throw(OSError("unread unavailable")))
    panes = CodexStartupPanes(screen=READY)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert len(panes.sent) == 1
    assert "ON YOUR PLATE" in panes.sent[0][1]


def test_codex_marker_without_anchor_or_submission_cannot_ack_mail(codex_startup):
    args, card, box = codex_startup
    msg = box.deliver("ellie", "preserve if context is incomplete")

    class TailOnlyPanes(NullPanes):
        # A marker echo without the exact-body turn receipt is not delivery.
        def capture(self, session, history=None, **kwargs):
            return self.sent[-1][1].splitlines()[-1] if self.sent else "› "

    panes = TailOnlyPanes(screen=READY)
    cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert [m.id for m in box.unread("ellie")] == [msg.id]


@pytest.mark.parametrize("evidence", ["missing", "wrong-pane", "wrong-body", "exception"])
def test_codex_echoed_startup_without_exact_submission_keeps_mail(
        codex_startup, evidence, capsys):
    from shantytown.protocols import SubmissionObserved
    args, card, box = codex_startup
    msg = box.deliver("ellie", "must survive echoed unsubmitted input")

    class EchoOnlyPanes(CodexStartupPanes):
        def send(self, pane, text, **kwargs):
            super().send(pane, text, **kwargs)
            if evidence == "exception":
                from shantytown.tmux import PaneSubmissionUnverified
                raise PaneSubmissionUnverified("stranded input remains")
            if evidence == "wrong-pane":
                return SubmissionObserved("other", "irrelevant")
            if evidence == "wrong-body":
                return SubmissionObserved(pane, "irrelevant")
            return None

    assert not cli._deliver_startup_inbox(args, card, EchoOnlyPanes(), card.pane)
    assert [m.id for m in box.unread("ellie")] == [msg.id]
    assert "delivery failed" in capsys.readouterr().err


@pytest.mark.parametrize("mail", [False, True])
def test_codex_exact_startup_submission_survives_marker_scrolling_off(
        codex_startup, mail, capsys):
    args, card, box = codex_startup
    if mail:
        box.deliver(card.name, "startup mail must be acknowledged once")

    class WorkingTurnPanes(CodexStartupPanes):
        def capture(self, session, history=None, **kwargs):
            if not self.sent:
                return super().capture(session, **kwargs)
            # Natural launch: the complete 37k body reached its user turn,
            # then ordinary work displaced the marker from history=200.
            return "• Working on the requested task (esc to interrupt)\n›"

    panes = WorkingTurnPanes(screen=READY)
    assert cli._deliver_startup_inbox(args, card, panes, card.pane) is True
    assert len(panes.sent) == 1
    assert box.unread(card.name) == []
    assert "not verified" not in capsys.readouterr().err


def test_other_adapter_still_requires_visible_complete_startup_marker(codex_startup):
    from dataclasses import replace
    args, original, box = codex_startup
    card = replace(original, harness="claude")
    msg = box.deliver(card.name, "keep until the adapter-specific check passes")

    class HiddenMarkerPanes(CodexStartupPanes):
        def capture(self, session, history=None):
            return "ordinary work without the complete startup marker"

    assert not cli._deliver_startup_inbox(
        args, card, HiddenMarkerPanes(screen=READY), card.pane)
    assert [m.id for m in box.unread(card.name)] == [msg.id]


@pytest.mark.parametrize('frames,delivered', [
    (['unknown', 'busy', 'idle'], True),
    (['busy', 'busy', 'idle'], True),
    (['foreign'], False),
    (['busy'], False),
    (['busy', 'foreign'], False),
    (['unknown'], False),
])
@pytest.mark.parametrize("job", [False, True])
def test_codex_waits_for_anchor_idle_before_startup(
        codex_startup, monkeypatch, frames, delivered, job):
    from dataclasses import replace
    from shantytown import ephemeral
    args, original, _ = codex_startup
    card = replace(original, name='eph-review-abc123') if job else original
    monkeypatch.setattr(ephemeral, 'read', lambda *a: {'name': card.name})
    monkeypatch.setattr(ephemeral, 'prompt', lambda rec: 'the exact job')
    monkeypatch.setattr(cli.time, 'sleep', lambda _: None)
    screens = {
        'busy': 'ST-STARTUP-ANCHOR-COMPLETE\nWorking (1s) · Running hooks\n› \n  model · esc to interrupt',
        'idle': 'ST-STARTUP-ANCHOR-COMPLETE\n› \n  model · context left',
        'foreign': '› operator text\n  model · context left',
        'unknown': 'redrawing; composer not visible',
    }

    class Pane(CodexStartupPanes):
        looks = 0
        def capture(self, *a, **kw):
            frame = frames[min(self.looks, len(frames)-1)]
            self.looks += 1
            return screens[frame]
        def send(self, *a, **kw):
            assert self.looks > 0, 'job typed before observing the startup turn'
            assert frames[min(self.looks-1, len(frames)-1)] == 'idle'
            return super().send(*a, **kw)

    pane = Pane(screen=READY)
    result = cli._deliver_startup_inbox(args, card, pane, card.pane)
    assert bool(result) is delivered
    assert len(pane.sent) == int(delivered)
    assert pane.looks <= 121
    if not delivered:
        assert 'startup' in args._startup_failure


_PROMPT = "\x1b[1m›\x1b[0m "
_DIM = "\x1b[2msuggestion\x1b[0m"
_WORKING = "Working (1s) · esc to interrupt\n"


@pytest.mark.parametrize("frames,refusal", [
    ([_PROMPT], None),
    ([_PROMPT + _DIM], None),
    (["loading", _PROMPT], None),
    ([_WORKING + _PROMPT + _DIM, _PROMPT], None),
    ([_PROMPT + "private"], "queued capture=observed-attributes"),
    ([_PROMPT + "private" + _DIM], "queued capture=observed-attributes"),
    ([_WORKING + _PROMPT + "private"], "queued capture=observed-attributes"),
    (["› suggestion"], "unknown capture=no-attributes"),
    ([_PROMPT + "private\n" + _PROMPT], "unknown capture=observed-attributes"),
    (["\x1b[K\n› private"], "unknown capture=indeterminate"),
    (["loading"] * 120 + ["› private"], "unknown capture=no-attributes"),
])
def test_codex_startup_composer_matrix(codex_startup, monkeypatch, frames, refusal):
    args, card, _ = codex_startup
    panes = CodexStartupPanes()
    waits, looks = [], []
    monkeypatch.setattr(cli.time, "sleep", waits.append)
    monkeypatch.setattr(cli.time, "monotonic", lambda: 1)

    def capture(session, *, history, attrs, timeout):
        looks.append((history, attrs, timeout))
        return frames[len(looks) - 1]

    monkeypatch.setattr(panes, "capture", capture)
    delivered = cli._deliver_startup_inbox(args, card, panes, card.pane)
    assert delivered is (refusal is None)
    assert looks == [(200, True, 2)] * len(frames)
    assert waits == [0.5] * (len(frames) - 1)
    assert len(panes.sent) == int(delivered)
    if refusal:
        assert not panes.controls and not panes.picked
        assert not getattr(panes, "submits", []) and not getattr(panes, "selects", [])
        assert args._startup_failure == (
            "startup composer is not confirmed empty; nothing typed"
            f" (state={refusal} look={len(frames)})")


def test_codex_startup_sign_out_precedes_composer_refusal(codex_startup, monkeypatch):
    from shantytown import codex_auth
    args, card, _ = codex_startup
    panes = CodexStartupPanes()
    marked = []
    monkeypatch.setattr(panes, "capture", lambda *a, **kw: _PROMPT + "private")
    monkeypatch.setattr(codex_auth, "signed_out", lambda screen: True)
    monkeypatch.setattr(cli, "_mark_codex_signed_out", lambda a, job, pane: marked.append(pane))
    assert cli._deliver_startup_inbox(args, card, panes, card.pane) is False
    assert marked == [card.pane]
    assert args._startup_failure.startswith("Codex is signed out")
    assert not panes.sent and not panes.controls and not panes.picked
    assert not getattr(panes, "submits", []) and not getattr(panes, "selects", [])


def test_unverified_ephemeral_startup_records_failure_before_return(codex_startup, monkeypatch):
    from dataclasses import replace
    from shantytown import ephemeral
    from shantytown.tmux import PaneSubmissionUnverified
    from test_codex_submission import READY as codex_ready
    args, original, _ = codex_startup
    name = 'eph-task-abc123'
    card = replace(original, name=name, pane='st-' + name)
    ephemeral.write(args.root, {'name': name, 'spawned_at': 1, 'state': 'running'})
    monkeypatch.setattr(cli, '_spawn_job_prompt', lambda rec: 'assigned work')
    sent = []
    class Panes:
        def capture(self, *args, **kwargs):
            return codex_ready
        def send(self, *args, **kwargs):
            sent.append(args[1])
            raise PaneSubmissionUnverified('UNVERIFIED: typed input not observed')
    assert cli._deliver_startup_inbox(args, card, Panes(), card.pane) is None
    assert args._startup_unverified is True
    diagnostic = ephemeral.read(args.root, name)['submission_unverified']
    assert diagnostic['pane_tail'] is not None
    assert diagnostic['prompt_chars'] == len(sent[0])
    assert diagnostic['prompt_bytes'] == len(sent[0].encode('utf-8'))


@pytest.mark.parametrize("kind, message, refused", [
    ("PaneSubmissionUnverified", "UNVERIFIED: typed Codex input not observed before initial submission", True),
    ("PaneSubmissionUnverified", "UNVERIFIED: empty composer in st-x not confirmed; nothing added", True),
    ("PaneSubmissionUnverified", "UNVERIFIED: Codex submission in st-x not observed", False),
    ("PaneBusyDeferred", "UNVERIFIED: empty composer in st-x not confirmed; nothing added", False),
])
def test_redacted_startup_failure_keeps_composer_verdict(codex_startup, monkeypatch, kind, message, refused):
    from dataclasses import replace
    from shantytown import ephemeral, queue_startup, tmux
    from test_codex_submission import READY as codex_ready
    args, original, _ = codex_startup
    name = 'eph-task-abc123'
    card = replace(original, name=name, pane='st-' + name)
    ephemeral.write(args.root, {'name': name, 'spawned_at': 1, 'state': 'running'})
    monkeypatch.setattr(cli, '_spawn_job_prompt', lambda rec: 'assigned work')

    class Panes:
        def capture(self, *args, **kwargs):
            return codex_ready

        def send(self, *args, **kwargs):
            raise getattr(tmux, kind)(message)

    assert cli._deliver_startup_inbox(args, card, Panes(), card.pane) is None
    assert args._startup_failure == f"startup delivery failed ({kind})"
    # The redacted text alone is ambiguous and must never count.
    assert not queue_startup.composer_refused(args._startup_failure)
    assert args._startup_composer_refused is refused


def test_refresh_tracks_mcp_before_claude_send(tmp_path, monkeypatch):
    import subprocess
    from shantytown import provision
    from shantytown.protocols import Agent

    ws = tmp_path / "ws"
    ws.mkdir()
    root = _world(tmp_path)
    kit = root / "provision"
    kit.mkdir()
    (kit / provision.MCP_TEMPLATE).write_text(
        '{"mcpServers":{"example":{"command":"example"}}}')
    card = Agent("eph-task-abc123", role="worker", workspace=str(ws), harness="claude")
    from shantytown import ephemeral
    ephemeral.write(root, {"name": card.name, "spawned_at": 1, "state": "launching",
                           "workspace": str(ws), "harness": card.harness})
    args = _Args(root=root)
    panes = NullPanes(screen=READY, live=set())
    runtime = cli._runtime(args, panes)
    assert "--strict-mcp-config" not in runtime.compose(card, preview=True)

    def refresh(workspace):
        subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
        (ws / ".mcp.json").write_text('{"mcpServers":{"repo":{}}}')
        subprocess.run(["git", "add", ".mcp.json"], cwd=workspace, check=True)

    monkeypatch.setattr(cli, "_refresh_clone", refresh)
    monkeypatch.setattr(cli, "_job_trust_guard", lambda *args: None)
    monkeypatch.setattr(cli, "_verify_live_hooks", lambda *args: cli.OK)
    monkeypatch.setattr(cli, "_deliver_job_startup", lambda *args: True)
    assert cli._launch_admitted(args, card, panes, runtime) == cli.OK
    wrapper = shlex.split(panes.sent[0][1])
    argv = shlex.split(wrapper[wrapper.index("--command") + 1])
    shadow = ws / ".shantytown-mcp.json"
    assert "example" in json.loads(shadow.read_text())["mcpServers"]
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--mcp-config") + 1] == str(shadow)


@pytest.mark.parametrize("conflict", [False, True])
def test_refused_restart_preserves_capture_settings(tmp_path, monkeypatch, capsys, conflict):
    from types import SimpleNamespace

    root = _world(tmp_path, harness="claude")
    marker = root / "settings/.operator-capture-ellie"
    marker.write_text("previous")
    settings = marker.parent / "agent-ellie.settings.json"
    env = {"EXAMPLE": "previous"}
    if conflict:
        (root / "shantytown.toml").write_text(
            '[env]\nDESIRE_PATH_METRICS_PUSHGATEWAY="https://metrics.invalid"\n'
            'DESIRE_PATH_METRICS_PASSWORD_FILE="/fixture/password"\n')
        env["DESIRE_PATH_METRICS_PUSHGATEWAY"] = "https://previous.invalid"
    settings.write_text(json.dumps({"env": env}))
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in marker.parent.iterdir()}
    args = _Args(root=root)
    panes = NullPanes(live={"crew-ellie"})
    card = cli._registry(args).get("ellie")
    stopped = []
    monkeypatch.setattr(cli, "_cmd_stop", lambda a: stopped.append(a) or cli.REFUSED)
    rc, _ = cli._restart_cycle(args, card, card.name, card.pane, panes,
        cli._runtime(args, panes), SimpleNamespace(mode=cli.cycle_mod.RELAUNCH),
        SimpleNamespace(checkpoint="ready"))
    assert rc == cli.REFUSED and not panes.sent
    assert bool(stopped) is not conflict
    if conflict:
        assert "DP metrics migration required" in capsys.readouterr().err
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in marker.parent.iterdir()} == before
