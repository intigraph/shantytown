"""Operator-named labels come from `[inbox] operators`, never from st itself.

A fresh install must not recognise a name it never configured, and a
deployment that configures its operator must get that operator's labels.
"""
import os

import pytest

from shantytown import operator_labels
from shantytown.ask_visibility import is_ask
from shantytown.directive_rank import annotate, link_query
from shantytown.inbox import is_decision, is_unfeedable
from shantytown.ruling_memory import _ruling, command


@pytest.fixture
def root(tmp_path, monkeypatch):
    store = tmp_path / ".shanty"
    store.mkdir()
    monkeypatch.setenv("SHANTY_ROOT", str(store))
    return store


def configure(root, *names):
    path = root / "shantytown.toml"
    path.write_text("[inbox]\noperators = [" + ", ".join(f'"{n}"' for n in names) + "]\n")
    # A rewrite inside one mtime tick must still be seen as a new file.
    stamp = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(stamp, stamp))


def test_unconfigured_install_knows_only_the_generic_handle(root):
    assert operator_labels.handles() == ("operator",)
    assert is_ask({"labels": ["needs-operator"]})
    # The check that can say no: an unconfigured name is an ordinary label.
    assert not is_ask({"labels": ["needs-ada"]})
    assert not is_ask({"title": "ASK Ada: pick one"})
    assert not is_decision(["decision-ada"])
    assert not is_unfeedable("work", ["needs-ada"])
    assert operator_labels.person() == "person-operator"
    assert _ruling("Ada ruling: keep the default off") is None


def test_configured_operator_names_its_labels(root):
    configure(root, "Ada")
    assert operator_labels.handles() == ("operator", "ada")
    assert is_ask({"labels": ["needs-ada"]})
    assert is_ask({"labels": ["decision-ada"]})
    assert is_ask({"title": "ASK Ada: pick one"})
    assert is_decision(["needs-ada-decision"])
    assert is_unfeedable("work", ["needs-ada"])
    assert operator_labels.person() == "person-ada"
    ruling = _ruling("[from ada] Ada decided: keep the default off")
    assert ruling == {"chose": "keep the default off"}
    assert "--by person-ada" in command(ruling)


def test_directive_labels_follow_configuration(root):
    rows = [{"id": "a", "labels": ["ada-directive"]}]
    assert annotate(rows, {})[0]["directive_links"] == []
    configure(root, "ada")
    assert annotate(rows, {})[0]["directive_links"] == ["label:ada-directive"]
    query = link_query("https://example.org/onto/", "https://example.org/g")
    assert '"ada-directive"' in query and "https://example.org/onto/ada-directive-" in query


def test_a_changed_config_is_reread(root):
    configure(root, "ada")
    assert "needs-ada" in operator_labels.needs_labels()
    configure(root, "grace")
    assert "needs-ada" not in operator_labels.needs_labels()
    assert "needs-grace" in operator_labels.needs_labels()
