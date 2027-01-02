"""Every queued row has an effective context budget. Only bound members prove grouping."""

import json

from shantytown import cli
from shantytown import ephemeral as eph


def test_queued_haul_and_ordinary_task_in_json_listing(tmp_path, capsys):
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_context_k = 300\n")
    haul = eph.ticket_for(
        eph.Request("task", "it-h", bound_members=("it-b", "it-a"), max_context_k=258),
        harness="codex", priority=1, requester="operator", now=100, token=lambda: "a" * 12,
    )
    ordinary = eph.ticket_for(
        eph.Request("task", "it-c"),
        harness="codex", priority=2, requester="operator", now=101, token=lambda: "b" * 12,
    )
    assert "max_context_k" not in ordinary
    with eph.lock(tmp_path):
        eph.enqueue(tmp_path, haul)
        eph.enqueue(tmp_path, ordinary)

    def snapshot():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = snapshot()
    assert cli.main(["--root", str(tmp_path), "agent", "spawn", "--list", "--json"]) == cli.OK
    rows = json.loads(capsys.readouterr().out)
    assert snapshot() == before

    assert len(rows) == 2
    queued = {row["item"]: row for row in rows if row["state"] == eph.QUEUED}
    assert queued["it-h"]["bound_members"] == ["it-b", "it-a"]
    assert queued["it-h"]["priority"] == 1
    assert queued["it-h"]["max_context_k"] == 258
    assert queued["it-c"]["max_context_k"] == 300
    assert "bound_members" not in queued["it-c"]
