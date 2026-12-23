"""运行数据路径的单一来源（sentinelops_data_v2 当前口径）。

运行时只读 ``data/baseline_v2`` 冻结包与 ``corpus_v2``；合同库、块级索引等派生资产
写到 ``data/runtime_v2``。v1 的 ``data/baseline_v1`` / ``data/runtime_v1`` / ``corpus/generated``
只保留为历史，不再作为默认运行时/评测来源。
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DATA_ROOT = ROOT / "data"


def _path(env_name: str, default: Path) -> Path:
    raw = os.getenv(env_name, "").strip()
    return Path(raw) if raw else default


# 当前 v2 冻结数据包（只读）
PACK_DIR = _path("SENTINEL_DATA_PACK_DIR", DATA_ROOT / "baseline_v2")
PACK_DB = PACK_DIR / "sentinelops_data_v2.sqlite"
METRIC_CATALOG_PATH = PACK_DIR / "catalog" / "metric_catalog.json"
DATA_DICTIONARY_PATH = PACK_DIR / "catalog" / "data_dictionary.json"
RUNTIME_ANOMALIES_PATH = PACK_DIR / "runtime_anomalies.jsonl"
LABELED_ANOMALIES_PATH = PACK_DIR / "anomaly_events.jsonl"

# v2 证据/案例语料（只读；不改写 corpus/generated）
CORPUS_DIR = ROOT / "corpus_v2"
CORPUS_PATH = _path("SENTINEL_CORPUS_PATH", CORPUS_DIR / "generated" / "corpus.jsonl")
EVIDENCE_CATALOG_PATH = CORPUS_DIR / "generated" / "evidence_catalog.jsonl"

# v2 派生运行资产（可重建，不入库；合同文本层与 v1 相同，来自独立 runtime_v2 副本）
RUNTIME_DIR = _path("SENTINEL_RUNTIME_DIR", DATA_ROOT / "runtime_v2")
CONTRACTS_DB_PATH = RUNTIME_DIR / "contracts.sqlite"
CONTRACTS_UPLOAD_ROOT = RUNTIME_DIR / "contracts"
CHUNK_INDEX_PATH = RUNTIME_DIR / "chunk_index.sqlite"

# Agent 运行状态（业务可查询的持久化状态，非图内 checkpoint）
AGENT_RUNS_DB_PATH = DATA_ROOT / "agent_runs.sqlite"

# 经验回流治理库（P1/P2 新建；独立于通用知识 overlay 与 corpus/generated）
EXPERIENCE_DB_PATH = _path("SENTINEL_EXPERIENCE_DB_PATH", DATA_ROOT / "experience" / "experience.sqlite")
