"""A job record says how large its first message was, never what it said."""
from __future__ import annotations

import ast
from importlib import import_module
import inspect
import json
import textwrap
import types

import pytest

from shantytown import ephemeral as eph, launch_prompt
from tests.test_ephemeral_delivery import ClaudePane, spawn  # noqa: F401 -- fixture


@pytest.fixture(autouse=True)
def fresh_template_hash():
    launch_prompt.template_sha256.cache_clear()
    yield
    launch_prompt.template_sha256.cache_clear()


def test_a_launch_records_the_size_of_exactly_what_was_typed(spawn):  # noqa: F811
    claude = ClaudePane()
    rc, rec, _ = spawn(claude)
    assert rec["state"] == eph.LIVE
    got = rec["launch_prompt"]
    assert set(got) == {"bytes", "st", "template_sha256"}
    assert got["bytes"] == len("".join(claude.typed).encode())
    assert got["template_sha256"] == launch_prompt.template_sha256()


def test_bytes_are_utf8_bytes_and_the_text_is_not_kept():
    got = launch_prompt.measure("größe-secret")
    assert got["bytes"] == 14
    assert "secret" not in json.dumps(got)


@pytest.mark.parametrize("name", ["_COMMON", "_SLIM_TASK", "TEST_DEPS_LINE", "WORKER_READ_GUIDANCE"])
def test_a_changed_template_changes_the_hash(monkeypatch, name):
    before = launch_prompt.template_sha256()
    monkeypatch.setattr(eph, name, getattr(eph, name) + " One more rule.")
    launch_prompt.template_sha256.cache_clear()
    assert launch_prompt.template_sha256() != before


def test_a_sentence_written_inside_the_builder_counts_as_wording(monkeypatch):
    before = launch_prompt.template_sha256()
    code = eph.prompt.__code__
    changed = tuple(c + " Now." if isinstance(c, str) and c.startswith("FIRST TOOL CALL") else c
                    for c in code.co_consts)
    assert changed != code.co_consts
    monkeypatch.setattr(eph.prompt, "__code__", code.replace(co_consts=changed))
    launch_prompt.template_sha256.cache_clear()
    assert launch_prompt.template_sha256() != before


def test_a_failed_measurement_never_stops_the_launch(spawn, monkeypatch):  # noqa: F811
    def broken(text):
        raise RuntimeError("no git here")
    monkeypatch.setattr(launch_prompt, "measure", broken)
    _, rec, _ = spawn(ClaudePane())
    assert rec["state"] == eph.LIVE and "launch_prompt" not in rec


def test_crew_launches_have_no_job_record_to_write(tmp_path):
    launch_prompt.record(tmp_path, "eph-task-a1b2c3", "text")
    assert eph.read(tmp_path, "eph-task-a1b2c3") is None


# Reached from the prompt builder, but not wording an agent reads.
NOT_WORDING = {
    "alert_triage_job.alert_input": "refusals of a malformed alert; no prompt is built",
    "investigate_alert.job_identity": "refusals of an unbound alert; no prompt is built",
    "ephemeral.public_source": "an internal error, caught in the same function",
    "config.load_or_default": "a warning on the operator's terminal",
    "ephemeral._attended_rules": "permission rules in the job's settings, not in its prompt",
    "publication_providers.DEFAULT": "the forge of a record that names none; it selects a prompt",
    "publication_providers.provider_for": "refusal of an unsupported forge; no prompt is built",
    "investigate_alert.SOURCE": "a key that selects a prompt, never printed",
    "stale_blocker.SOURCE": "a key that selects a sentence, never printed",
    "job_rules._plain": "why a set was refused; it goes to the job record, not into the prompt",
    "job_rules.PRINTED": "a state on the job record that selects a text, never printed",
    "stale_draft.SOURCE": "a key that selects a sentence, never printed",
    "isolated_helper._LOAD": "code inside a command, not a sentence",
    "isolated_helper.APPLICATION": "where this host keeps the package; it differs per host",
}


def _used(function):
    """(qualified name, value) of all st globals and imports a function uses."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    package = "shantytown"
    names = {k: (f"{function.__module__}.{k}", v) for k, v in function.__globals__.items()}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.level or node.module.startswith(package)):
            base = ".".join(filter(None, (package, node.module))) if node.level else node.module
            for alias in node.names:
                module = import_module(base)
                value = (getattr(module, alias.name) if hasattr(module, alias.name)
                         else import_module(f"{base}.{alias.name}"))
                names[alias.asname or alias.name] = (f"{base}.{alias.name}", value)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in names:
            yield names[node.id]
        elif (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
              and isinstance(names.get(node.value.id, (0, 0))[1], types.ModuleType)):
            module = names[node.value.id][1]
            if module.__name__.startswith(package) and hasattr(module, node.attr):
                yield f"{module.__name__}.{node.attr}", getattr(module, node.attr)


def _is_text(value):
    values = value.values() if isinstance(value, dict) else value if isinstance(value, (tuple, list)) else [value]
    return any(isinstance(v, str) for v in values)


def _sentences(function):
    return [t for t in launch_prompt._literals(function.__code__)
            if len(t.split()) >= 3 and t != function.__doc__]


def _missing_wording():
    """Wording the listed writers use that neither list nor NOT_WORDING names.

    A function without a sentence of its own is followed too: it may only pass
    on what another one writes.
    """
    known = {*launch_prompt.CONSTANTS, *launch_prompt.WRITERS, *NOT_WORDING}
    todo, seen, missing = [launch_prompt._resolve(n) for n in launch_prompt.WRITERS], set(), set()
    while todo:
        function = todo.pop()
        if function in seen:
            continue
        seen.add(function)
        for name, value in _used(function):
            if isinstance(value, types.FunctionType):
                name = f"{value.__module__}.{value.__name__}"
                if not name.startswith("shantytown."):
                    continue
                wording = _sentences(value)
                if not wording:
                    todo.append(inspect.unwrap(value))
            else:
                wording = name.rpartition(".")[2].isupper() and _is_text(value)
            if wording and name.removeprefix("shantytown.") not in known:
                missing.add(name.removeprefix("shantytown."))
    return missing


def test_every_fixed_text_the_prompt_uses_is_in_the_hash():
    assert _missing_wording() == set()


@pytest.mark.parametrize("table,name", [
    ("CONSTANTS", "ephemeral.WORKER_READ_GUIDANCE"), ("CONSTANTS", "stale_draft.FINISH_TASK"),
    ("WRITERS", "ephemeral._boundary_read"), ("WRITERS", "bound_haul.brief")])
def test_the_walk_names_a_text_that_is_left_out(monkeypatch, table, name):
    monkeypatch.setattr(launch_prompt, table, tuple(n for n in getattr(launch_prompt, table) if n != name))
    assert name in _missing_wording()
