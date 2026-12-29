"""Exercise interactive trust and headless review against one synthetic checkout."""
from pathlib import Path

import pytest

from shantytown import agy_headless, cli, ephemeral


# This isolated proof runs on the combined tree with both fixture suites.
trust = pytest.importorskip("test_agy_trust")
observe = trust.observe
review = pytest.importorskip("test_agy_headless").review


@pytest.mark.parametrize("case", ["outside", "no-post", "no-receipt", "success"])
def test_workspace_and_review_evidence(observe, review, monkeypatch, case):
    run, root, rec, reports = review
    workspace = rec["workspace"]
    launches = []
    real_run = agy_headless.subprocess.run

    def record_launch(command, **kwargs):
        launches.append(kwargs["cwd"])
        return real_run(command, **kwargs)

    monkeypatch.setattr(agy_headless.subprocess, "run", record_launch)
    wrong = trust.Pane()
    assert not observe(wrong, workspace=workspace)
    assert wrong.keys == []

    # Headless review has its own binding check even when no pane is present.
    with monkeypatch.context() as other:
        other.chdir(Path(workspace).parent)
        with pytest.raises(ValueError, match="bound workspace"):
            run()
    assert launches == []
    assert reports == []

    def screen(template):
        return template.replace("/work/long-pa\n th/checkout", workspace)

    fresh = trust.Pane(screen(trust.NO), screen(trust.YES))
    assert observe(fresh, workspace=workspace)
    assert fresh.keys == ["Down", "Enter"]
    assert not launches

    if case == "success":
        receipt = run()
        saved = ephemeral.read(root, rec["name"])
        assert receipt == saved["result"]
        assert receipt["cause"] == "report"
        assert saved["reviewed_head"] == rec["head"]
        assert len(reports) == 1
    else:
        if case == "no-receipt":
            monkeypatch.setattr(cli, "main", lambda argv: reports.append(argv) or cli.OK)
        reason = {"outside": "forbidden tool", "no-post": "read",
                  "no-receipt": "acceptance unproved"}[case]
        with pytest.raises(ValueError, match=reason):
            run(case)
        assert len(reports) == int(case == "no-receipt")
        assert ephemeral.read(root, rec["name"])["result"] is None
    assert launches == [Path(workspace)]
