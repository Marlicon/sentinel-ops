"""项目一指标种子与项目二指标目录的契约：名称、允许维度一致。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.common import data_paths
from app.integrations.project_one import KPI_METRICS

ROOT = Path(__file__).resolve().parents[2]
CATALOG = data_paths.METRIC_CATALOG_PATH
PROJECT_ONE_SEED = ROOT.parents[1] / "项目一" / "sql" / "gateway-seed.sql"


def test_project_one_seed_contains_kpi_metric_names():
    if not PROJECT_ONE_SEED.exists():
        pytest.skip("项目一仓库不在同级目录")
    seed = PROJECT_ONE_SEED.read_text(encoding="utf-8")
    for metric_id, _label, _unit in KPI_METRICS:
        assert f"'{metric_id}'" in seed, f"项目一指标种子缺少 {metric_id}"


def test_project_two_catalog_covers_kpi_metrics():
    catalog = {item["metricId"] for item in json.loads(CATALOG.read_text(encoding="utf-8"))}
    assert {metric_id for metric_id, _label, _unit in KPI_METRICS} <= catalog


def test_project_one_seed_matches_catalog_names_and_dimensions():
    if not PROJECT_ONE_SEED.exists():
        pytest.skip("项目一仓库不在同级目录")
    seed = PROJECT_ONE_SEED.read_text(encoding="utf-8")
    metrics = {}
    current = None
    for line in seed.splitlines():
        match = re.search(r"^\s*\('(?:SALES|SERVICE|CONTRACT)', '([a-z_]+)',", line)
        if match:
            current = match.group(1)
            continue
        if current is None:
            continue
        dimensions = re.match(r"^\s*'(\[.*?\])'", line)
        if dimensions:
            raw = dimensions.group(1).replace('\\"', '"')
            metrics[current] = json.loads(raw)
            current = None
    catalog = {
        item["metricId"]: set(item["allowedDimensions"])
        for item in json.loads(CATALOG.read_text(encoding="utf-8"))
    }
    assert set(metrics) == set(catalog)
    for metric_id, dimensions in metrics.items():
        assert set(dimensions) == catalog[metric_id], f"{metric_id} 允许维度不一致"
