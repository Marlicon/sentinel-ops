"""异常事件读取：运行态与评测标注分离。

``data/baseline_v1/runtime_anomalies.jsonl`` 是运行态输入，不含答案标注；
``data/baseline_v1/anomaly_events.jsonl`` 只用于离线评测、门禁和语料构建。
运行时模块统一经本模块读取，避免各自直连标注文件。
"""

from __future__ import annotations

import json
from pathlib import Path

from app.common import data_paths
from app.config import settings
from app.domain.anomaly import AnomalyEvent

ROOT = Path(__file__).resolve().parents[3]
RUNTIME_PATH = data_paths.RUNTIME_ANOMALIES_PATH
LABELED_PATH = data_paths.LABELED_ANOMALIES_PATH
FORBIDDEN_RUNTIME_KEYS = {"ground_truth", "leakage_group"}


def runtime_events(path: Path | None = None) -> list[dict]:
    """返回去标注后的运行态异常事件；运行态文件缺失时对标注文件做同样的剥离。"""
    if path is None and settings.data_source == "project_one":
        from app.integrations import project_one

        return [
            {k: v for k, v in event.items() if k not in FORBIDDEN_RUNTIME_KEYS}
            for event in project_one.runtime_anomalies()
        ]
    source = path or (RUNTIME_PATH if RUNTIME_PATH.exists() else LABELED_PATH)
    if not source.exists():
        return []
    return [
        {k: v for k, v in json.loads(line).items() if k not in FORBIDDEN_RUNTIME_KEYS}
        for line in source.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def runtime_event_models(path: Path | None = None) -> list[AnomalyEvent]:
    return [AnomalyEvent.model_validate(event) for event in runtime_events(path)]
