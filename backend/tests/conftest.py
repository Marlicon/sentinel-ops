"""测试默认不调真实模型：`SENTINEL_TEST_LLM=1` 时才保留配置密钥；
在线任务测试通过注入脚本化 model_fn 覆盖；各测试使用独立的 RunStateStore。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.actions import store
from app.agent.run_state import run_state_store
from app.common import data_paths
from app.config import settings
from app.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

ANOMALIES = data_paths.LABELED_ANOMALIES_PATH


@pytest.fixture(scope="session")
def anomaly_case_ids() -> dict[str, str]:
    """按根因族取真实 case_id。

    case_id 已改为与根因族无关的不透明编号（编号会进 prompt 与语料卡 ID），
    测试不能再硬编码「CASE-FIRM-01」这类带族名前缀的编号。
    """
    if not ANOMALIES.exists():
        pytest.skip("异常事件缺失，请检查 data/baseline_v1/anomaly_events.jsonl")
    out: dict[str, str] = {}
    for line in ANOMALIES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            out.setdefault(event["ground_truth"]["root_cause_family"], event["case_id"])
    return out


@pytest.fixture(autouse=True)
def deterministic_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.getenv("SENTINEL_TEST_LLM") == "1":
        return
    monkeypatch.setattr(settings, "llm_api_key", "")


@pytest.fixture(autouse=True)
def isolated_run_state(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """所有测试使用各自临时的 RunStateStore，不污染 data/agent_runs.sqlite。"""
    monkeypatch.setattr(run_state_store, "path", tmp_path / "agent_runs.sqlite")


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    """API 冒烟使用临时整改台账，避免污染本地运行数据。"""
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "actions.db")
    with TestClient(app) as test_client:
        yield test_client
