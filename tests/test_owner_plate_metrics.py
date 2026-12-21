from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace

import pytest

from shantytown import owner_plate_metrics as metrics, seeds_plate as plate
from shantytown import seeds_read_cache as cache
from test_seeds_projection_repair import changing


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "reads.json"
    monkeypatch.setattr(metrics, "_path", lambda: path)
    monkeypatch.setattr(metrics, "time", SimpleNamespace(time=lambda: 100))
    monkeypatch.setattr(cache, "projection_pause", lambda budget: True)
    return path


@pytest.mark.parametrize("mode,result,affected", [
    ("membership", "ok", 1), ("second", "ok", 1),
    ("always", "consistency", 1), ("malformed", "other_error", 0),
])
def test_logical_owner_read(changing, mode, result, affected):
    proof, state = changing
    state["mode"] = mode
    answer = plate.owner_rows(proof, "worker")
    assert answer.complete == (result == "ok")
    body = metrics.metrics(110)
    for key in metrics.RESULTS:
        assert f'st_owner_plate_reads_total{{result="{key}"}} {int(key == result)}\n' in body
    assert f"st_owner_plate_consistency_affected_total {affected}\n" in body
    assert "st_owner_plate_last_completed_timestamp_seconds 100\n" in body
    assert "st_owner_plate_export_timestamp_seconds 110\n" in body
    assert "worker" not in body and proof.graph not in body


def test_timeout_restarts_are_not_consistency_failures(monkeypatch, ledger):
    def timeout(*args, **kwargs):
        raise plate.FieldReadTimeout(1)
    monkeypatch.setattr(plate, "owner_shape_supported", timeout)
    assert not plate.owner_rows(SimpleNamespace(quipu_url="url", graph="g"), "worker",
                                shape_reads=plate.RenderShapeReads()).complete
    data = json.loads(ledger.read_text())
    assert data["other_error"] == 1 and data["affected"] == 0


def test_exceptions_remain_visible(ledger):
    with pytest.raises(ValueError, match="recovery allowance"):
        plate.owner_rows(None, None, recovery_tokens=1)
    assert json.loads(ledger.read_text())["other_error"] == 1


def test_concurrency_and_restart(ledger):
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: metrics._record("ok", False), range(40)))
    assert json.loads(ledger.read_text())["ok"] == 40
    metrics._record("other_error", True)
    body = metrics.metrics(105)
    assert 'result="ok"} 40\n' in body
    assert 'result="other_error"} 1\n' in body
    assert "st_owner_plate_last_consistency_timestamp_seconds 100\n" in body


def test_missing_or_corrupt_inputs_do_not_claim_success(ledger):
    for value in (None, "{", "{}"):
        if value:
            ledger.write_text(value)
        body = metrics.metrics(110)
        assert "st_owner_plate_export_ok 0\n" in body
        assert "st_owner_plate_reads_total" not in body
    with pytest.raises(ValueError, match="recovery allowance"):
        plate.owner_rows(None, None, recovery_tokens=1)
    assert ledger.read_text() == "{}"


def test_interrupted_write_invalidates_coverage(ledger, monkeypatch):
    metrics._record("ok", False)
    ledger.with_suffix(".tmp").write_text("{")
    assert "st_owner_plate_export_ok 0\n" in metrics.metrics(101)
    monkeypatch.setattr(metrics.time, "time", lambda: 102)
    metrics._record("ok", False)
    body = metrics.metrics(103)
    assert "st_owner_plate_started_timestamp_seconds 102\n" in body
    assert 'result="ok"} 2\n' in body


def test_rules_against_exported_names(ledger):
    from pathlib import Path
    import shutil
    import subprocess
    import yaml

    fixtures = Path(__file__).resolve().parents[1] / "examples/alerts/owner-plate.test.yml"
    healthy = yaml.safe_load(fixtures.read_text())["tests"][0]
    metrics._record("ok", False)
    expected = {row["series"].replace('instance="host",job="st_governor"', '')
                .replace('{,', '{').removesuffix('{}')
                for row in healthy["input_series"] if 'job="st_governor"' in row["series"]}
    actual = {line.split()[0] for line in metrics.metrics(110).splitlines() if not line.startswith("#")}
    assert actual == expected
    if not shutil.which("promtool"):
        pytest.skip("promtool unavailable")
    subprocess.run(["promtool", "test", "rules", str(fixtures)], check=True)
