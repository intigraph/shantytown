"""Read declarations cross real HTTP/subprocess boundaries without env leaks."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from shantytown import host_identity, seeds_plate
from shantytown.query_identity import declared_query_identity, declared_read_operation, read_headers, sdk_subprocess_options


@pytest.fixture
def clean_context(monkeypatch):
    for key in list(os.environ):
        if key.startswith(("QUIPU_", "SEEDS_", "SHANTY_", "CODEX_", "CLAUDE")):
            monkeypatch.delenv(key)


@pytest.fixture
def transport():
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((dict(self.headers), body))
            response = json.dumps({"result": False}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(response)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port), seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def query(url):
    return seeds_plate._query(SimpleNamespace(quipu_url=url), "ASK {}", 5)


def lower(headers):
    return {k.lower(): v for k, v in headers.items()}


def test_real_http_explicit_context_wins_and_preserves_task(clean_context, monkeypatch, transport):
    url, seen = transport
    for key, value in {"QUIPU_AGENT": "declared-reader", "QUIPU_TASK": "test-work",
                       "QUIPU_SESSION": "declared-session", "SEEDS_TASK": "old-work",
                       "SEEDS_SESSION": "old-session"}.items():
        monkeypatch.setenv(key, value)
    before = dict(os.environ)
    with declared_query_identity("nested-reader", source="st-tend", operation="tend"):
        assert query(url) == {"result": False}
    h = lower(seen[0][0])
    assert h["x-quipu-agent"] == "declared-reader"
    assert h["x-quipu-task"] == "test-work"
    assert h["x-quipu-session"] == "declared-session"
    assert h["x-quipu-source"] == "st-tend"
    assert h["x-quipu-operation"] == "tend"
    # st's own tend SPARQL is attributed to st-tend, not to sd's "seeds".
    assert h["x-quipu-client"] == "st-tend"
    assert len(seen) == 1 and seen[0][1] == {"query": "ASK {}"}
    assert dict(os.environ) == before


def test_only_tend_reads_leave_the_seeds_client_label(clean_context, transport):
    url, seen = transport
    with declared_query_identity("reader", source="st-anchor"):
        assert query(url) == {"result": False}
    assert query(url) == {"result": False}
    assert [lower(headers)["x-quipu-client"] for headers, _ in seen] == ["seeds", "seeds"]


def test_missing_caller_and_stale_inherited_identity_are_not_crew(clean_context, monkeypatch, transport):
    url, seen = transport
    monkeypatch.setenv("SHANTY_AGENT", "stale-crew")
    with declared_query_identity(None, source="st-tend", operation="tend"):
        query(url)
    h = lower(seen[0][0])
    # aegis-yc6f: a session-less st names its producer, never the inherited crew.
    assert h["x-quipu-agent"] == "shantytown" and "x-quipu-task" not in h
    assert h["x-quipu-source"] == "st-tend"
    monkeypatch.setenv("CODEX_HOME", "declared-harness")
    query(url)
    assert lower(seen[1][0])["x-quipu-agent"] == "stale-crew"


def test_real_child_receives_known_metadata_parent_and_write_actor_unchanged(clean_context, monkeypatch):
    monkeypatch.setenv("SEEDS_TASK", "test-work")
    monkeypatch.setenv("SEEDS_SESSION", "declared-session")
    monkeypatch.setenv("SEEDS_ACTOR", "writer-control")
    before = dict(os.environ)
    code = "import json,os;print(json.dumps({k:v for k,v in os.environ.items() if k.startswith(('QUIPU_', 'SEEDS_'))}))"
    with declared_query_identity("declared-reader", source="st-tend"):
        child = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                               check=True, **sdk_subprocess_options(read_operation="ready"))
    values = json.loads(child.stdout)
    assert values["QUIPU_AGENT"] == "declared-reader"
    assert values["QUIPU_TASK"] == "test-work"
    assert values["QUIPU_SESSION"] == "declared-session"
    assert values["QUIPU_SOURCE"] == "st-tend"
    assert values["QUIPU_OPERATION"] == "ready"
    assert values["SEEDS_ACTOR"] == "writer-control"
    assert dict(os.environ) == before


def test_invalid_task_not_reassigned_and_nested_context_restored(clean_context, monkeypatch):
    monkeypatch.setenv("QUIPU_TASK", "bad task")
    monkeypatch.setenv("SEEDS_TASK", "other-task")
    with declared_query_identity(None, source="st-tend", operation="tend"):
        assert "X-Quipu-Task" not in read_headers()
        with pytest.raises(ValueError), declared_query_identity("nested", source="child", operation="ready"):
            raise ValueError("control")
        assert read_headers()["X-Quipu-Source"] == "st-tend"
        # Legacy write provenance stays identical to the pre-cut tend contract.
        assert sdk_subprocess_options()["env"]["QUIPU_AGENT"] == "st-tend"
    assert read_headers()["X-Quipu-Source"] == "shantytown"


def test_operation_scope_restores_caller_source_and_parent_operation(clean_context):
    with declared_query_identity("declared-reader", source="st-tend", operation="tend"):
        with declared_read_operation("ready-count"):
            headers = read_headers()
            assert headers["X-Quipu-Agent"] == "declared-reader"
            assert headers["X-Quipu-Source"] == "st-tend"
            assert headers["X-Quipu-Operation"] == "ready-count"
        assert read_headers()["X-Quipu-Operation"] == "tend"


def test_malformed_explicit_caller_stays_unknown_not_a_different_reader(clean_context, monkeypatch):
    monkeypatch.setenv("QUIPU_AGENT", "bad\nreader")
    monkeypatch.setenv("SEEDS_AGENT_NAME", "other-reader")
    with declared_query_identity("nested-reader"):
        assert "X-Quipu-Agent" not in read_headers()


@pytest.mark.parametrize("declared,local,pinned,expected", [
    (None, "local-host", None, "local-host"),
    ("declared-host", "local-host", None, "declared-host"),
    ("EXPLICIT.EXAMPLE", "local-host", None, "explicit.example"),
    ("bad\nhost", "local-host", None, None),
    ("", "local-host", None, None),
    (None, "bad host", None, None),
    (None, "display-host", "physical-host", "physical-host"),
    ("declared-host", "display-host", "physical-host", "declared-host"),
])
def test_host_header_crosses_http_without_inventing_caller(
        clean_context, monkeypatch, transport, declared, local, pinned, expected):
    monkeypatch.setattr(host_identity.socket, "gethostname", lambda: local)
    if pinned is not None:
        monkeypatch.setenv(host_identity.ENV, pinned)
    if declared is not None:
        monkeypatch.setenv("QUIPU_HOST", declared)
    before = dict(os.environ)
    url, seen = transport
    assert query(url) == {"result": False}
    headers = lower(seen[0][0])
    assert headers.get("x-quipu-host") == expected
    assert headers["x-quipu-client"] == "seeds"
    assert headers["x-quipu-agent"] == "shantytown"  # producer, not a crew member (aegis-yc6f)
    assert seen[0][1] == {"query": "ASK {}"}
    assert dict(os.environ) == before


def test_hostname_failure_stays_unknown(clean_context, monkeypatch, transport):
    def unavailable():
        raise OSError("no local hostname")
    monkeypatch.setattr(host_identity.socket, "gethostname", unavailable)
    url, seen = transport
    query(url)
    assert "x-quipu-host" not in lower(seen[0][0])
    monkeypatch.setenv("QUIPU_HOST", "declared-host")
    query(url)
    assert lower(seen[1][0])["x-quipu-host"] == "declared-host"


@pytest.mark.parametrize('command', ['anchor', 'plate', 'inbox', 'stop_policy', 'tend',
                                     'crew', 'crewid', 'task', 'events', 'harness',
                                     'stats', 'go', 'status', 'census'])
def test_default_command_reaches_http_and_sdk_child(command, clean_context, monkeypatch, transport):
    from shantytown.query_identity import declared_command
    url, seen = transport
    # An inherited producer label cannot hide the actual finite command.
    monkeypatch.setenv('QUIPU_SOURCE', 'inherited-producer')
    monkeypatch.setenv('QUIPU_HOST', 'declared-host')
    monkeypatch.setenv('SEEDS_ACTOR', 'writer-control')
    before = dict(os.environ)
    with declared_command(command):
        query(url)
        code = "import json,os; print(json.dumps({k:os.environ.get(k) for k in ('QUIPU_SOURCE','QUIPU_OPERATION','SEEDS_ACTOR')}))"
        child = subprocess.run([sys.executable, '-c', code], capture_output=True,
                               text=True, check=True,
                               **sdk_subprocess_options(read_operation='list'))
    headers = lower(seen[0][0])
    assert headers['x-quipu-source'] == 'st-' + command
    assert headers['x-quipu-host'] == 'declared-host'
    assert headers['x-quipu-client'] == 'seeds'
    assert json.loads(child.stdout) == {'QUIPU_SOURCE': 'st-' + command,
                                     'QUIPU_OPERATION': 'list', 'SEEDS_ACTOR': 'writer-control'}
    assert dict(os.environ) == before
    assert read_headers()['X-Quipu-Source'] == 'inherited-producer'


def test_command_scope_never_emits_arguments_and_restores_after_nested_error(clean_context):
    from shantytown.query_identity import declared_command
    with declared_command('stop_policy'):
        with pytest.raises(RuntimeError), declared_command('inbox'):
            assert read_headers()['X-Quipu-Source'] == 'st-stop_policy'
            raise RuntimeError('control')
        assert read_headers()['X-Quipu-Source'] == 'st-stop_policy'
    for untrusted in ('secret-message', '/private/file', 'anchor\r\nAuthorization: secret', ''):
        with declared_command(untrusted):
            assert read_headers()['X-Quipu-Source'] == 'st-other'
    assert read_headers()['X-Quipu-Source'] == 'shantytown'


def test_cli_dispatch_default_command_scope(clean_context, monkeypatch):
    from shantytown import cli
    seen = []
    monkeypatch.setattr(cli, '_parse_args', lambda argv: SimpleNamespace(cmd='anchor', root=None))
    monkeypatch.setattr(cli, 'resolve_root', lambda *a, **k: (None, None))
    monkeypatch.setattr(cli, '_warn_if_no_store', lambda a: None)
    from contextlib import nullcontext
    from shantytown import deployment
    monkeypatch.setattr(deployment, 'command_environment', lambda *a, **k: nullcontext())
    monkeypatch.setattr(cli, '_run_command', lambda a: seen.append(read_headers()['X-Quipu-Source']) or 0)
    assert cli.main(['anchor']) == 0
    assert seen == ['st-anchor']
    assert read_headers()['X-Quipu-Source'] == 'shantytown'


def test_stop_entrypoints_and_sdk_preflight_preserve_outer_command(clean_context, monkeypatch):
    from shantytown.query_identity import declared_command
    from shantytown import stop_event, stop_policy
    seen = []
    monkeypatch.setattr(stop_event, '_main', lambda argv: seen.append(read_headers()['X-Quipu-Source']) or 0)
    assert stop_event.main(['haul']) == 0
    assert seen == ['st-haul']
    with declared_command('stop_policy'):
        assert stop_event.main(['send']) == 0
        values = sdk_subprocess_options()['env']
        assert values['QUIPU_SOURCE'] == 'st-stop_policy'
        assert values['QUIPU_AGENT'] == 'shantytown'  # session-less producer (aegis-yc6f)
    assert seen[-1] == 'st-stop_policy'
    assert read_headers()['X-Quipu-Source'] == 'shantytown'
    # Invalid hook invocation exits before any registry/board read, restoring context.
    assert stop_policy.main([]) == 1
    assert read_headers()['X-Quipu-Source'] == 'shantytown'


def test_unlisted_command_still_reports_other(clean_context):
    from shantytown.query_identity import declared_command
    with declared_command('some-new-command'):
        assert read_headers()['X-Quipu-Source'] == 'st-other'


@pytest.mark.parametrize('argv,label', [
    (['work', 'item', 'show', 'aegis-x'], 'st-work-item'),
    (['work', 'cost', '--sync'], 'st-work-cost'),
    (['cost', '--sync'], 'st-work-cost'),            # old spelling, same leaf
    (['fleet', 'hold', 'gaming', '--status'], 'st-fleet-hold'),
    (['fleet', 'watch'], 'st-fleet-watch'),
    (['inbox', 'sattler'], 'st-inbox'),              # known labels unchanged
    (['fleet', 'tend'], 'st-tend'),
    (['agent', 'stats', '--begin-task', 'aegis-x'], 'st-stats'),
])
def test_registered_leaf_gets_group_label_not_other(argv, label, clean_context):
    # aegis-z29i: `st work item show` canonicalised to the leaf "item", which
    # was not a known label, so the crew's whole work-item traffic read as
    # "st-other" and a quipu 408 burst could not be attributed.
    from shantytown import cli
    from shantytown.query_identity import declared_command
    a = cli._parse_args(argv)
    with declared_command(a.cmd, a.group, registered=True):
        assert read_headers()['X-Quipu-Source'] == label
        assert sdk_subprocess_options()['env']['QUIPU_SOURCE'] == label


def test_unregistered_or_unbounded_names_stay_other(clean_context):
    from shantytown.query_identity import command_label
    assert command_label('secret-message') == 'other'                       # not registered
    assert command_label('item', 'work') == 'other'                         # not registered
    assert command_label('Item', 'work', registered=True) == 'other'        # outside the shape
    assert command_label('x' * 40, 'work', registered=True) == 'other'      # too long
    assert command_label('a\nb', None, registered=True) == 'other'
    assert command_label('item', 'work', registered=True) == 'work-item'


def test_context_map_keeps_the_command_label_in_executor_workers(clean_context):
    from concurrent.futures import ThreadPoolExecutor
    from shantytown.query_identity import declared_command, context_map
    seen_plain, seen_ctx = [], []
    with declared_command('item', 'work', registered=True):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: seen_plain.append(read_headers()['X-Quipu-Source']), range(4)))
            list(context_map(pool, lambda _: seen_ctx.append(read_headers()['X-Quipu-Source']), range(4)))
    assert set(seen_ctx) == {'st-work-item'}
    assert set(seen_plain) == {'shantytown'}   # the defect context_map fixes


def test_session_less_child_names_the_producer_and_never_overrides_a_declaration(clean_context, monkeypatch):
    """aegis-yc6f: timers, cron and launchers sent sd children with no agent.

    Both child paths now carry one agent: an explicit QUIPU_AGENT (a unit's own
    name) wins unchanged, a session uses its crew member, and otherwise the
    producer is named. An inherited SHANTY_AGENT outside a session is never
    credited.
    """
    monkeypatch.setenv("SHANTY_AGENT", "stale-crew")
    for kwargs in ({}, {"read_operation": "list"}):
        assert sdk_subprocess_options(**kwargs)["env"]["QUIPU_AGENT"] == "shantytown"
    monkeypatch.setenv("QUIPU_AGENT", "st-tend-timer")
    for kwargs in ({}, {"read_operation": "list"}):
        env = sdk_subprocess_options(**kwargs).get("env") or os.environ
        assert env["QUIPU_AGENT"] == "st-tend-timer"
    monkeypatch.delenv("QUIPU_AGENT")
    monkeypatch.setenv("CLAUDECODE", "1")
    for kwargs in ({}, {"read_operation": "list"}):
        assert sdk_subprocess_options(**kwargs)["env"]["QUIPU_AGENT"] == "stale-crew"
