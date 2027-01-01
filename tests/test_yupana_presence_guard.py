"""Rendered yupana hook lines on a host without yupana (#1900).

`yupana hook ... || exit 0` allowed the call but left "yupana: command not found"
on stderr for every tool call. These tests RUN the rendered lines in real shells,
against invented yupana programs, because the property is what a shell does with
the line and not how the line is spelled.
"""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import tomllib
from types import SimpleNamespace

import pytest

from shantytown import cli, codex, codex_pre_edit, doctor, runtime
from shantytown import harness as harness_mod
from shantytown import hook_bundles as hb
from shantytown.provision import _workspace_capture

GUARD = "command -v yupana >/dev/null 2>&1 || exit 0; "
ROLES = ("worker", "lead", "administrator")
DENY = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                          "permissionDecision": "deny",
                                          "permissionDecisionReason": "governed"}})
SAY_DENY = f"printf '%s' '{DENY}'\n"
#: The lines as st rendered them before the guard, and as a registered bundle
#: still carries them. Literals on purpose: they are the other side of the contract.
OLD = {
    "session-start": "out=$(YUPANA_PROJECTION_HTTP_TIMEOUT_SECS=5 "
                     "YUPANA_PROJECTION_TOTAL_BUDGET_SECS=8 yupana hook session-start) "
                     '|| exit 0; printf %s "$out"',
    "pre-edit": "out=$(YUPANA_PROJECTION_HTTP_TIMEOUT_SECS=5 "
                "YUPANA_PROJECTION_TOTAL_BUDGET_SECS=20 yupana hook pre-edit) "
                '|| exit 0; printf %s "$out"',
    "post-edit": 'out=$(yupana hook post-edit) || exit 0; printf %s "$out"',
    "post-bash": "yupana hook post-bash || exit 0",
    "pre-bash": "yupana hook pre-bash || exit 0",
}
SHELLS = [s for s in ("sh", "bash", "dash", "zsh") if shutil.which(s)]


def _hook_commands(hooks: dict) -> list[str]:
    return [h["command"] for groups in hooks.values() for g in groups for h in g["hooks"]]


_RENDERED: list[str] = []


def _rendered(tmp_path) -> tuple[str, ...]:
    """Every hook command st renders, from every builder a launch goes through.

    Rendered once for the module: doing it again in each of about 110 tests added
    minutes to the suite. Filled by the first test that asks and not by a module
    fixture, which would run before conftest clears the operator's environment.
    """
    if not _RENDERED:
        _RENDERED.extend(_render(tmp_path))
    return tuple(_RENDERED)


def _render(tmp_path) -> list[str]:
    found = []
    for role in ROLES:
        found += _hook_commands(runtime.claude_settings_for_role(role, root=tmp_path)["hooks"])
        text = codex.render(codex.settings_for_role(role, root=tmp_path))
        found += _hook_commands(tomllib.loads(text)["hooks"])
        opencode = harness_mod.get("opencode").settings(role, root=tmp_path)
        found += _hook_commands(opencode["plugin"][0][1]["hooks"])
    empty = tmp_path / "role-without-hooks.json"
    empty.write_text('{"hooks": {}}')
    found += _hook_commands(json.loads(_workspace_capture("{}", tmp_path, empty))["hooks"])
    return found


def _lines(tmp_path) -> dict[str, str]:
    """{yupana event: rendered line}."""
    return {cmd.split("yupana hook ")[1].split()[0].rstrip(")"): cmd
            for cmd in _rendered(tmp_path) if "yupana hook " in cmd}


def _tool(tmp_path, body: str | None, mode: int = 0o755):
    """A PATH directory holding an invented yupana, or nothing at all."""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    if body is not None:
        (d / "yupana").write_text("#!/bin/sh\n" + body)
        (d / "yupana").chmod(mode)
    return d


def _run(shell, cmd, path_dir):
    r = subprocess.run([shutil.which(shell), "-c", cmd], input='{"tool_name":"Edit"}',
                       capture_output=True, text=True, env={"PATH": str(path_dir)}, timeout=20)
    return r.returncode, r.stdout, r.stderr


# --- what is rendered ---------------------------------------------------------

def test_every_rendered_yupana_line_is_the_old_line_behind_the_guard(tmp_path):
    assert _lines(tmp_path) == {event: GUARD + line for event, line in OLD.items()}
    for cmd in _rendered(tmp_path):
        assert "yupana hook " not in cmd or cmd.startswith(GUARD), cmd


# --- what a shell does with it --------------------------------------------------

@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("event", OLD)
def test_absent_yupana_is_a_silent_allow(tmp_path, shell, event):
    empty = _tool(tmp_path, None)
    assert _run(shell, _lines(tmp_path)[event], empty) == (0, "", "")
    # Control: the line without the guard is the one that made the noise.
    assert "yupana" in _run(shell, OLD[event], empty)[2]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("event", OLD)
@pytest.mark.parametrize("body", [
    "/bin/cat >/dev/null\necho note >&2\n" + SAY_DENY,
    "exit 0\n",
    # A stale tool: usage error, exit 2, the one code that blocks a tool call.
    "echo 'invalid value' >&2\nexit 2\n",
    # A crash after partial output.
    SAY_DENY + "exit 1\n",
    # The same arguments, budget and stdin reach it.
    'echo "$@ $YUPANA_PROJECTION_TOTAL_BUDGET_SECS $(/bin/cat)"\n',
], ids=["refuses", "allows", "stale", "crashes", "echoes"])
def test_installed_yupana_behaves_exactly_as_before(tmp_path, shell, event, body):
    bin_dir = _tool(tmp_path, body)
    new = _run(shell, _lines(tmp_path)[event], bin_dir)
    assert new == _run(shell, OLD[event], bin_dir)
    assert new[0] == 0


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("event", ["pre-edit", "pre-bash"])
def test_a_refusal_still_reaches_the_harness(tmp_path, shell, event):
    code, out, _ = _run(shell, _lines(tmp_path)[event], _tool(tmp_path, SAY_DENY))
    assert code == 0 and json.loads(out) == json.loads(DENY)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("event", OLD)
def test_present_but_not_executable_allows_and_decides_nothing(tmp_path, shell, event):
    code, out, _ = _run(shell, _lines(tmp_path)[event], _tool(tmp_path, SAY_DENY, mode=0o644))
    assert (code, out) == (0, "")


@pytest.mark.parametrize("body, mode, denied", [
    (None, 0, False), (SAY_DENY, 0o644, False), ("/bin/cat >/dev/null\n" + SAY_DENY, 0o755, True),
], ids=["absent", "not-executable", "refuses"])
def test_the_codex_patch_adapter_matches(tmp_path, monkeypatch, capfd, body, mode, denied):
    """Codex edits reach yupana through an adapter and not through a shell line."""
    monkeypatch.setenv("PATH", str(_tool(tmp_path, body, mode)))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "tool_name": "apply_patch", "cwd": str(tmp_path),
        "tool_input": {"command": "*** Begin Patch\n*** Update File: a.py\n*** End Patch\n"}})))
    codex_pre_edit.main()
    out, err = capfd.readouterr()
    assert err == ""
    assert json.loads(out) == json.loads(DENY) if denied else out == ""


# --- how the lines are compared ---------------------------------------------------

@pytest.mark.parametrize("line", [*OLD.values(), "yupana hook post-read || exit 0"])
def test_the_guard_alone_does_not_make_another_hook(line):
    assert hb.same_command_key(GUARD + line) == hb.same_command_key(line)


@pytest.mark.parametrize("a, b", [
    # Another event, budget or tail is another command, guarded or not.
    (GUARD + OLD["post-bash"], OLD["pre-bash"]),
    (GUARD + OLD["pre-edit"], OLD["pre-edit"].replace("=20", "=8")),
    (GUARD + OLD["post-bash"], "yupana hook post-bash"),
    # Near misses of the guard are not the guard.
    (GUARD.replace("yupana", "other") + OLD["post-bash"], OLD["post-bash"]),
    (GUARD.replace("exit 0", "exit 2") + OLD["post-bash"], OLD["post-bash"]),
    (GUARD.replace(" 2>&1", "") + OLD["post-bash"], OLD["post-bash"]),
    (GUARD.rstrip() + OLD["post-bash"], OLD["post-bash"]),
    ("true; " + GUARD + OLD["post-bash"], "true; " + OLD["post-bash"]),
    (GUARD + GUARD + OLD["post-bash"], OLD["post-bash"]),
    # In front of another program the guard decides whether that program runs.
    (GUARD + "other-tool record", "other-tool record"),
    (GUARD + "yupana-wrapper hook post-bash", "yupana-wrapper hook post-bash"),
    (GUARD + "X=$(other yupana hook x)", "X=$(other yupana hook x)"),
    (GUARD, ""),
])
def test_different_commands_stay_different(a, b):
    assert hb.same_command_key(a) != hb.same_command_key(b)


@pytest.fixture
def root(tmp_path):
    r = tmp_path / ".shanty"
    (r / "settings").mkdir(parents=True)
    return r


def _register(root, *hooks):
    f = root / "src.json"
    f.write_text(json.dumps({"schema": hb.SCHEMA, "name": "yupana", "version": "1", "owner": "t",
                             "roles": ["*"], "hooks": list(hooks)}))
    hb.register(root, f)


def _emit(root, harness, role="worker"):
    cli._emit_role_settings(root, {role}, harness_name=harness)
    return root / "settings" / harness_mod.get(harness).settings_name(role)


def _hooks(harness, path):
    return hb._hooks_from_bytes(harness, path.read_bytes())


@pytest.mark.parametrize("prefix", ["", GUARD], ids=["old-bundle", "guarded-bundle"])
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_bundle_line_and_sts_own_line_are_one_hook(root, harness, prefix):
    _register(root, {"event": "SessionStart", "command": prefix + OLD["session-start"]},
              {"event": "PreToolUse", "matcher": "Bash", "command": prefix + OLD["pre-bash"]},
              {"event": "PreToolUse", "matcher": "Edit|Write|MultiEdit", "harnesses": ["claude"],
               "command": prefix + OLD["pre-edit"]},
              # Control: a yupana hook st does not emit is still rendered.
              {"event": "Stop", "command": prefix + "yupana hook stop || exit 0"})
    path = _emit(root, harness)
    got = [c for c in _hook_commands(_hooks(harness, path)) if "yupana hook " in c]
    want = [GUARD + OLD["session-start"], GUARD + OLD["pre-bash"],
            prefix + "yupana hook stop || exit 0"]
    if harness == "claude":
        want.append(GUARD + OLD["pre-edit"])
    assert sorted(got) == sorted(want)
    items = hb.check(root).items
    assert items and {i["configured"] for i in items} == {"ok"}


def test_a_role_file_with_the_old_bundle_line_owns_the_workspace_hook(root):
    """Provisioning injects the post hooks; a role file that has them from a
    bundle must be their only owner, whichever spelling the bundle uses."""
    _register(root, {"event": "PostToolUse", "matcher": ".*", "command": OLD["post-edit"]},
              {"event": "PostToolUse", "matcher": "Bash", "command": OLD["post-bash"]},
              {"event": "PostToolUseFailure", "matcher": "Bash", "command": OLD["post-bash"]})
    role = _emit(root, "claude")
    workspace = json.loads(_workspace_capture("{}", root, role))["hooks"]
    for event, count in (("PostToolUse", 2), ("PostToolUseFailure", 1)):
        groups = _hooks("claude", role)[event] + workspace.get(event, [])
        merged = [c for c in _hook_commands({event: groups}) if "yupana hook " in c]
        assert len(merged) == count, merged


def test_reprovisioning_over_old_workspace_lines_does_not_stack_them(root):
    bare = root / "bare.json"
    bare.write_text('{"hooks": {}}')
    old = json.dumps({"hooks": {"PostToolUse": [
        {"matcher": ".*", "hooks": [{"type": "command", "command": OLD["post-edit"]}]},
        {"matcher": "Bash", "hooks": [{"type": "command", "command": OLD["post-bash"]},
                                      {"type": "command", "command": "operators-own"}]}]}})
    hooks = json.loads(_workspace_capture(old, root, bare))["hooks"]
    commands = _hook_commands({"PostToolUse": hooks["PostToolUse"]})
    assert [c for c in commands if "yupana" in c] == [GUARD + OLD["post-edit"],
                                                      GUARD + OLD["post-bash"]]
    assert "operators-own" in commands


def _unguard(path):
    """Put a role file back to what st rendered before the guard."""
    text = path.read_text()
    assert GUARD in text
    path.write_text(text.replace(GUARD, ""))


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_role_file_from_before_the_guard_is_updated_and_not_held(root, harness, capsys):
    """The drift sweep holds a re-render that would drop a hook. The guarded line
    replaces the bare one, so it is no drop, or no host would ever get the guard."""
    path = _emit(root, harness)
    current = path.read_text()
    _unguard(path)
    _, existing, rendered, dropped = cli._render_role_settings(root, "worker", harness)
    assert existing != current and rendered == current and dropped == []
    _emit(root, harness)
    assert path.read_text() == current
    assert "dropping hook" not in capsys.readouterr().err


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_the_old_trace_line_is_not_read_as_a_deployment_guard(root, harness):
    _unguard(_emit(root, harness))
    assert runtime.emitted_bash_guard(root, "worker", harness) == ""
    assert not runtime.is_trace_command("other-guard")


@pytest.mark.parametrize("copy, verdict", [
    (GUARD + OLD["pre-bash"], "ok"), (OLD["pre-bash"], "duplicate")])
def test_a_second_copy_is_judged_against_the_text_that_runs(root, tmp_path, copy, verdict):
    """The harness de-duplicates identical text only. st's own spelling is the one
    in the file, so the bare copy runs twice even though the bundle is bare too."""
    _register(root, {"event": "PreToolUse", "matcher": "Bash", "harnesses": ["claude"],
                     "command": OLD["pre-bash"]})
    _emit(root, "claude")
    layer = tmp_path / "user.json"
    layer.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": copy}]}]}}))
    assert [i["configured"] for i in hb.check(root, other_layers=[layer]).items] == [verdict]


# --- a missing yupana is said once, in doctor ------------------------------------

def _env(root, **values):
    (root / "shantytown.toml").write_text(
        "[env]\n" + "".join(f'{k} = "{v}"\n' for k, v in values.items()))


def _expect_bundle(root):
    _register(root, {"event": "PostToolUse", "matcher": "Bash", "command": OLD["post-bash"]})


def _expect_kit(root):
    (root / "provision").mkdir()
    (root / "provision" / "mcp.template.json").write_text(
        '{"mcpServers": {"yupana": {"url": "http://yupana.invalid/mcp"}}}')


@pytest.mark.parametrize("expect, why", [
    (_expect_bundle, "hook bundle 'yupana'"),
    (lambda r: _env(r, SHANTY_BASH_GUARD="/g.sh", SHANTY_BASH_GUARD_RUNS_YUPANA="1"),
     "SHANTY_BASH_GUARD_RUNS_YUPANA"),
    (lambda r: _env(r, SHANTY_RANKER="policy"), "SHANTY_RANKER"),
    (_expect_kit, "agent kit"),
], ids=["bundle", "bash-guard", "ranker", "kit"])
def test_doctor_names_a_missing_yupana_where_it_is_expected(root, tmp_path, monkeypatch, expect, why):
    expect(root)
    # There but not executable is as good as missing.
    monkeypatch.setenv("PATH", str(_tool(tmp_path, "exit 0\n", mode=0o644)))
    code, text = doctor.yupana_hooks(root)
    assert code == 1 and "no runnable `yupana`" in text and why in text
    _tool(tmp_path, "exit 0\n")
    assert doctor.yupana_hooks(root) == (0, "")


@pytest.mark.parametrize("env", [
    {}, {"SHANTY_BASH_GUARD_RUNS_YUPANA": "1"}, {"SHANTY_RANKER": "null"}])
def test_doctor_says_nothing_where_nothing_expects_it(root, env):
    """st renders the hooks for everybody, so rendering them is no expectation."""
    _env(root, **env)
    _emit(root, "claude")
    assert doctor.yupana_hooks(root, which=lambda _: None) == (0, "")


def test_an_unreadable_expectation_is_cannot_tell(root):
    def unreadable(_):
        raise OSError("no answer")
    code, text = doctor.yupana_hooks(root, which=lambda _: None, expected=unreadable)
    assert code == 2 and "could not tell" in text and "no answer" in text


@pytest.mark.parametrize("tool, said", [(None, 1), ("bobbin", 0)])
def test_the_doctor_command_says_it_once_on_a_full_run(root, tmp_path, monkeypatch, capsys,
                                                       tool, said):
    def unreadable(_):
        raise RuntimeError("fixture")
    _expect_bundle(root)
    monkeypatch.setenv("PATH", str(_tool(tmp_path, None)))
    monkeypatch.setattr(doctor, "detect_all", lambda *a, **k: [])
    monkeypatch.setattr(cli.selfcheck, "check_self", lambda **k: None)
    monkeypatch.setattr(cli, "_socket_check", lambda a: (doctor.SOCKET_OK, "fixture"))
    monkeypatch.setattr(cli, "_registry", unreadable)
    monkeypatch.setattr(cli, "_doctor_blocker_vocabulary", lambda root, code: code)
    monkeypatch.setattr(cli.guard_mod, "discover", lambda: [])
    monkeypatch.setattr(cli.guard_mod, "survey", lambda: [])
    code = cli._cmd_doctor(SimpleNamespace(
        tool=tool, install=False, dry_run=False, relay=False, deploy=False,
        no_latest=True, root=str(root), backend="files"))
    assert capsys.readouterr().out.count("YUPANA HOOKS") == said
    assert code >= said
