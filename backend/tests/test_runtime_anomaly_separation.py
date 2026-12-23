"""运行态异常与评测标注分离：运行链路不读取 ground_truth。"""

from __future__ import annotations

import json

from app.common.anomalies import (
    FORBIDDEN_RUNTIME_KEYS,
    LABELED_PATH,
    RUNTIME_PATH,
    runtime_events,
)


def test_runtime_anomaly_file_has_no_eval_labels():
    assert RUNTIME_PATH.exists()
    assert LABELED_PATH.exists()
    runtime = runtime_events()
    assert runtime
    assert not any(FORBIDDEN_RUNTIME_KEYS & set(event) for event in runtime)
    labeled = [json.loads(line) for line in LABELED_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any("ground_truth" in event for event in labeled)


def test_runtime_loader_strips_labels_from_fallback(tmp_path):
    path = tmp_path / "labeled.jsonl"
    path.write_text(
        json.dumps({
            "case_id": "C1",
            "metric_id": "ticket_count",
            "ground_truth": {"root_cause_family": "SLA_BREACH"},
            "leakage_group": "SLA_BREACH",
        }) + "\n",
        encoding="utf-8",
    )
    events = runtime_events(path)
    assert events == [{"case_id": "C1", "metric_id": "ticket_count"}]
