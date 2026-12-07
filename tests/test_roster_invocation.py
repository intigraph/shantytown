"""Count registry transport reads through the real command handlers."""
import json

import pytest

from shantytown import cli
from shantytown.quipu import QuipuRegistry
from shantytown.tmux import NullPanes
from shantytown.answer import Answer, PartialAnswer
from shantytown.routing_identity import RosterRead
from types import SimpleNamespace


def test_partial_roster_cannot_be_reused_as_exact():
    registry = SimpleNamespace(all=lambda: Answer.capped(
        [], how="fixture", caveat="truncated roster"))
    with pytest.raises(PartialAnswer, match="truncated roster"):
        RosterRead(registry)


@pytest.mark.parametrize("command", [["anchor", "worker"], ["anchor", "admin"],
                                     ["anchor", "worker", "--json"],
                                     ["start", "--mode", "heavy", "--dry-run"]])
def test_one_roster_per_invocation(tmp_path, monkeypatch, capsys, command):
    namespace = "http://fixture.example/"
    (tmp_path / "shantytown.toml").write_text(
        f'[env]\nSHANTY_ONTO_NS="{namespace}"\n')
    requests = []

    class Response:
        def __init__(self, rows):
            self.rows = rows

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"rows": self.rows}).encode()

    roster_query = QuipuRegistry(server="http://fixture.invalid", root=tmp_path)._all

    def urlopen(request, **kwargs):
        requests.append(request.full_url)
        query = json.loads(request.data)["query"]
        return Response([{"s": namespace + "admin"},
                         {"s": namespace + "worker", "rt": namespace + "admin"}]
                        if query == roster_query else [])

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.setattr(cli, "Tmux", lambda *a, **k: NullPanes())
    monkeypatch.setattr(cli, "_runtime", lambda *a, **k: object())
    argv = ["--root", str(tmp_path), "--registry", "quipu", "--backend", "files", *command]
    for invocation in range(2):
        requests.clear()
        expected = cli.CANNOT_TELL if command[0] == "start" else cli.OK
        assert cli.main(argv) == expected
        capsys.readouterr()
        assert len(requests) == 2, (command, invocation, requests)
