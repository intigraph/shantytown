"""Prime contract: real CLI in isolated roots plus shared-anchor and deadline controls."""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from shantytown import cli, prime

ROOT = Path(__file__).resolve().parents[1]
# Allow interpreter startup in CLI contract tests. Probe tests below check
# the shipping deadline and the deduction for time already spent launching.
ENTRY = ("from shantytown import prime; prime.DEADLINE = 20; "
         "from shantytown.cli import main; raise SystemExit(main())")


def snapshot(root):
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns,
            p.read_bytes() if p.is_file() else None) for p in root.rglob("*")}


def run(root, args):
    home = root / "home"
    home.mkdir(exist_ok=True)
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / "config"),
           "XDG_CACHE_HOME": str(home / "cache"), "XDG_DATA_HOME": str(home / "data"),
           "PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT),
           "PYTHONDONTWRITEBYTECODE": "1", "SHANTY_AGENT": "worker"}
    return subprocess.run([sys.executable, "-B", "-c", ENTRY, *args],
                          cwd=root, env=env, capture_output=True, text=True, timeout=30)


def value(result):
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def world(root, *, count=2):
    store = root / "store"
    crew = store / "crew"
    crew.mkdir(parents=True)
    for i in range(count):
        name = "worker" if i == 0 else f"peer-{i:03d}"
        (crew / f"{name}.json").write_text(json.dumps({
            "role": "worker", "harness": "codex"}))
    items = store / "items"
    items.mkdir()
    (items / "task.json").write_text(json.dumps({"title": "Fixture work", "status": "open",
                                               "assignee": "worker", "priority": 1}))
    return store


def test_missing_store_keeps_primer_and_creates_nothing(tmp_path):
    (tmp_path / "home").mkdir()
    before = snapshot(tmp_path)
    v = value(run(tmp_path, ["--root", str(tmp_path / "absent"), "prime", "--json"]))
    assert v["schema"] == "stack-prime/1" and v["tool"] == "st" and v["version"]
    assert v["live"]["status"] == "absent" and v["status"] == "degraded"
    assert "## Agent workflow" in v["primer"]["text"]
    assert "Camayoc skill" in v["primer"]["text"]
    assert "cy prime --static" in v["primer"]["text"]
    assert v["live"]["summary"]["crew"] is None
    assert snapshot(tmp_path) == before


def test_actual_cli_is_read_only_and_caps_roster(tmp_path):
    store = world(tmp_path, count=24)
    (tmp_path / "home").mkdir()
    before = snapshot(tmp_path)
    v = value(run(tmp_path, ["--root", str(store), "--registry", "files", "--backend", "files",
                             "prime", "--json"]))
    live = v["live"]
    assert live["status"] == "ok", v
    summary = live["summary"]
    assert summary["crew"]["total"] == 24 and summary["crew"]["truncated"]
    assert len(summary["crew"]["members"]) == prime.MEMBER_CAP
    assert summary["anchor"]["agent"] == "worker"
    assert summary["anchor"]["current_work"]["id"] == "task"
    assert summary["lead"] is None
    assert snapshot(tmp_path) == before, "prime published plate or changed bytes/mtime/paths"


@pytest.mark.parametrize("tail", [[], ["--static"]])
def test_brief_is_five_to_ten_lines(tmp_path, tail):
    result = run(tmp_path, ["--root", str(tmp_path / "absent"), "prime", "--brief", *tail])
    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert "Camayoc (`cy`)" in result.stdout
    assert 5 <= len(lines) <= 10
    assert lines[0].startswith("st ") and lines[-1] == "Run `st prime` for the full primer."


def test_brief_json_omits_text_and_static_ignores_broken_configuration(tmp_path):
    store = world(tmp_path)
    (store / "shantytown.toml").write_text("not = [valid")
    v = value(run(tmp_path, ["--root", str(store), "prime", "--static", "--brief", "--json"]))
    assert v["live"]["status"] == "skipped" and v["status"] == "ok"
    assert "text" not in v["primer"]
    assert v["live"]["elapsed_ms"] == 0


def test_section_is_static_prefix_matched_and_usage_errors_are_two(tmp_path):
    v = value(run(tmp_path, ["prime", "--section", "aGeNt", "--json"]))
    assert v["primer"]["text"].startswith("## Agent workflow\n")
    assert "## Core commands" not in v["primer"]["text"]
    assert v["live"]["status"] == "skipped"
    for args in [["--section", "missing"], ["--unsupported"], ["--brief", "--section", "What"]]:
        result = run(tmp_path, ["prime", *args])
        assert result.returncode == 2


def worker_response(monkeypatch, store, registry=None, backend=None):
    import io

    # Process startup can exhaust the probe deadline before the worker
    # classifies the error. The slow-child test covers that deadline.
    payload = {"root": str(store), "registry": registry, "backend": backend,
               "repo": None, "me": "worker"}
    output = io.BytesIO()
    monkeypatch.setattr(prime.sys, "stdin", SimpleNamespace(
        buffer=io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(prime.sys, "stdout", SimpleNamespace(buffer=output))
    assert prime._worker() == 0
    return json.loads(output.getvalue())


def test_unreachable_registry_is_named_without_falling_back(tmp_path, monkeypatch):
    from shantytown.quipu import QuipuRegistry, QuipuUnreachable

    store = world(tmp_path)
    calls = []

    def unreachable(self):
        calls.append(self)
        raise QuipuUnreachable("fixture registry unavailable")

    monkeypatch.setattr("shantytown.actor_identity.authenticated_actor", lambda: None)
    monkeypatch.setenv("SHANTY_ONTO_NS", "https://example.test/crew/")
    monkeypatch.setattr(QuipuRegistry, "all", unreachable)
    live = worker_response(monkeypatch, store, "quipu", "files")
    assert len(calls) == 1, live
    assert live["status"] == "unreachable", live
    assert live["reason"] == "QuipuUnreachable"
    assert live["summary"]["anchor"] is None, "fell back to available files card"
    assert live["summary"]["crew"] is None


def test_live_config_error_is_not_clean_empty_state(tmp_path, monkeypatch):
    store = world(tmp_path)
    (store / "shantytown.toml").write_text("not = [valid")
    live = worker_response(monkeypatch, store)
    assert live["status"] == "unreadable", live
    assert live["reason"] == "ValueError"
    assert live["summary"]["crew"] is None


def test_static_does_not_probe_git_config_identity_or_anchor(monkeypatch, capsys):
    import shantytown
    from shantytown import deployment, actor_identity

    def forbidden(*args, **kwargs):
        raise AssertionError("static orientation ran a live probe")

    monkeypatch.setattr(shantytown, "deployed_sha", forbidden)
    monkeypatch.setattr(deployment, "resolve_root", forbidden)
    monkeypatch.setattr(actor_identity, "authenticated_actor", forbidden)
    monkeypatch.setattr(cli, "_resolve_anchor", forbidden)
    assert cli.main(["prime", "--static", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["live"]["status"] == "skipped"


def test_version_probes_git_only_when_requested(monkeypatch, capsys):
    import shantytown
    calls = []
    monkeypatch.setattr(shantytown, "deployed_sha", lambda: calls.append(True) or "fixture")
    cli.build_parser()
    assert calls == []
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(["--version"])
    assert exc.value.code == 0 and calls == [True]
    assert "(fixture)" in capsys.readouterr().out


def test_prime_reuses_startup_anchor_read_and_never_publication(tmp_path, monkeypatch):
    from shantytown import actor_identity
    from shantytown.tmux import NullPanes
    store = world(tmp_path)
    args = argparse.Namespace(root=store, registry="files", backend="files", repo=None, me="worker")
    monkeypatch.setattr(actor_identity, "authenticated_actor", lambda: None)
    monkeypatch.setattr(cli, "_panes", lambda a: NullPanes())
    (store / "crew/worker.json").write_text(json.dumps({
        "role": "worker", "harness": "codex", "reports_to": "lead"}))
    (store / "crew/lead.json").write_text(json.dumps({"role": "administrator"}))
    monkeypatch.setattr(cli, "_lead_status", lambda *a: lambda name: True)

    def forbidden(*args, **kwargs):
        raise AssertionError("prime published the plate")

    monkeypatch.setattr(cli.plate_publish, "publish", forbidden)
    calls = []
    resolve = cli._resolve_anchor

    def shared(a, me, **kwargs):
        calls.append(me)
        return resolve(a, me, **kwargs)

    monkeypatch.setattr(cli, "_resolve_anchor", shared)
    anchored, _, _ = resolve(args, "worker")
    before = snapshot(tmp_path)
    result = prime.live_snapshot(args)
    assert calls == ["worker"]
    assert result["summary"]["anchor"]["current_work"]["id"] == anchored.item.id
    assert result["summary"]["anchor"]["role"] == anchored.me.role
    assert result["summary"]["lead"]["agent"] == anchored.lead.name
    assert result["summary"]["lead"]["reachable"] == anchored.lead_up is True
    assert result["summary"]["administrator"] == anchored.admin == "lead"
    assert snapshot(tmp_path) == before


def test_slow_child_is_cut_short_and_reaped(monkeypatch, tmp_path):
    actual = subprocess.Popen
    children = []

    def slow(*args, **kwargs):
        child = actual([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(prime.subprocess, "Popen", slow)
    args = argparse.Namespace(root=tmp_path, registry="files", backend="files", repo=None, me="worker")
    clock = Mock(monotonic=Mock(side_effect=[0, .25, .65]))
    monkeypatch.setattr(prime, "time", clock)
    waits = []

    class Responses(queue.Queue):
        def get(self, *, timeout):
            waits.append(timeout)
            return super().get(timeout=timeout)

    monkeypatch.setattr(prime, "queue", SimpleNamespace(Queue=Responses, Empty=queue.Empty))
    result = prime.probe(args)
    assert result["status"] == "partial" and result["summary"]["anchor"] is None
    assert result["reason"] == "live deadline"
    assert waits == [pytest.approx(.4)]
    assert result["elapsed_ms"] == 650
    assert children[0].poll() is not None


def test_oversize_protocol_response_is_not_an_empty_success(monkeypatch, tmp_path):
    actual = subprocess.Popen
    children = []

    def noisy(*args, **kwargs):
        child = actual([sys.executable, "-c", "import sys; sys.stdout.write('x' * 100000)"], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(prime.subprocess, "Popen", noisy)
    monkeypatch.setattr(prime, "DEADLINE", 20)
    result = prime.probe(argparse.Namespace(root=tmp_path, registry=None, backend=None, repo=None, me=None))
    assert result["status"] == "unreadable" and result["summary"]["crew"] is None
    assert children[0].poll() is not None


def test_generated_skill_docs_and_packaged_primer_match():
    spec = importlib.util.spec_from_file_location("sync_primer", ROOT / "scripts/sync-primer.py")
    sync = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync)
    source = (ROOT / "shantytown/primer.md").read_text()
    assert prime.primer() == source
    assert prime.sections(source) == ["What Shantytown is", "Stack orientation", "Agent workflow", "Core commands",
                                      "MCP tools", "Next steps"]
    for path, depth in [(ROOT / "docs/prime.md", 1), (ROOT / "skills/shantytown/SKILL.md", 2)]:
        text = path.read_text()
        assert sync.generated(text, source, depth) == text, "run python3 scripts/sync-primer.py"
    import tomllib
    package = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]
    assert "primer.md" in package["shantytown"]



def test_actual_cli_times_out_a_slow_registry(tmp_path, monkeypatch, capsys):
    import socket
    store = world(tmp_path)
    monkeypatch.setenv("SHANTY_AGENT", "worker")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(20)
        port = listener.getsockname()[1]
        (store / "shantytown.toml").write_text(
            f'[env]\nQUIPU_SERVER = "http://127.0.0.1:{port}"\n'
            'SHANTY_ONTO_NS = "https://example.test/crew/"\n')

        # Expire the wait only once the real worker reaches the blocked
        # registry. Keep the socket open until probe has reaped the worker.
        held = []

        class Responses(queue.Queue):
            def get(self, *, timeout):
                conn, _ = listener.accept()
                held.append(conn)
                conn.settimeout(20)
                assert conn.recv(8192)
                return super().get(timeout=0)

        monkeypatch.setattr(prime, "queue", SimpleNamespace(Queue=Responses, Empty=queue.Empty))
        try:
            assert cli.main(["--root", str(store), "--registry", "quipu",
                             "prime", "--json"]) == 0
            live = json.loads(capsys.readouterr().out)["live"]
            assert held and live["status"] == "partial", live
            assert live["reason"] == "live deadline"
            assert live["summary"]["crew"] is None
        finally:
            for conn in held:
                conn.close()


def test_prime_disables_seeds_read_cache_writes(tmp_path, monkeypatch):
    from shantytown import actor_identity, seeds_read_cache
    from shantytown.anchor import Anchoring
    from shantytown.files import FilesRegistry
    from shantytown.protocols import Agent
    store = world(tmp_path)
    monkeypatch.setattr(actor_identity, "authenticated_actor", lambda: None)
    touched = []

    def directory():
        touched.append(True)
        raise OSError("cache directory would be created")

    monkeypatch.setattr(seeds_read_cache, "_directory", directory)

    def resolve(a, me, *, require_complete):
        assert require_complete
        assert seeds_read_cache.read(
            "http://example.test", "SELECT", 1, opener=None,
            fetch=lambda: {"rows": []}, validate=lambda v: None) == {"rows": []}
        return Anchoring(Agent(name=me), None, None, None, [], []), None, FilesRegistry(store / "crew")

    monkeypatch.setattr(cli, "_resolve_anchor", resolve)
    result = prime.live_snapshot(argparse.Namespace(root=store, registry="files", backend="files",
                                                    repo=None, me="worker"))
    assert result["status"] == "ok" and not touched


@pytest.fixture
def completed_worker(monkeypatch):
    # Cleanup starts after a valid reply here. Interpreter startup racing the
    # live deadline belongs to the separate real-process timeout tests.
    reply = {"status": "absent", "summary": prime.empty_summary()}
    worker = Mock(pid=12345, stdin=io.BytesIO(), stdout=io.BytesIO(json.dumps(reply).encode()))
    worker.wait.return_value = 0
    monkeypatch.setattr(prime.subprocess, "Popen", Mock(return_value=worker))
    return worker


@pytest.mark.parametrize("error", [PermissionError, ProcessLookupError])
def test_completed_worker_cleanup_error_keeps_successful_cli_result(
        tmp_path, monkeypatch, capsys, error, completed_worker):
    # macOS reports EPERM for an exited/zombie-only group; Linux ESRCH.
    killpg = Mock(side_effect=error("worker group is already gone"))
    monkeypatch.setattr(prime.os, "killpg", killpg)
    assert cli.main(["--root", str(tmp_path / "absent"), "prime", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["live"]["status"] == "absent"
    killpg.assert_called_once_with(completed_worker.pid, prime.signal.SIGKILL)
    completed_worker.wait.assert_called_once_with()
