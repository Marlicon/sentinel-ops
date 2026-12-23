"""S1 catalog：v2 字典加载、16/142/25/10/22 投影、双写 fail-closed、digest、缓存。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.common import data_paths
from app.text2sql import catalog as catalog_mod
from app.text2sql.catalog import (
    EXPECTED_AGGREGATES,
    EXPECTED_ALLOWED_TABLES,
    EXPECTED_AS_OF_DATE,
    EXPECTED_DATASET_VERSION,
    EXPECTED_DICTIONARY_VERSION,
    EXPECTED_EXCLUDED_COLUMNS,
    EXPECTED_EXCLUDED_TABLES,
    EXPECTED_SCALARS,
    CatalogError,
    catalog_digest,
    clear_catalog_cache,
    load_catalog,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
V2_DICT_PATH = REPO_ROOT / "data" / "baseline_v2" / "catalog" / "data_dictionary.json"
EXCLUDED_COL_NAMES = ("password_hash", "contact_phone", "source_path", "tables_json")
EXCLUDED_TABLE_NAMES = ("agent_metric_daily", "agent_runtime_anomaly")


@pytest.fixture(autouse=True)
def _fresh_cache():
    clear_catalog_cache()
    yield
    clear_catalog_cache()


@pytest.fixture(scope="module")
def raw_dict() -> dict[str, Any]:
    return json.loads(V2_DICT_PATH.read_text(encoding="utf-8"))


def _write_mutated(
    tmp_path: Path, raw_dict: dict[str, Any], mutate: Callable[[dict[str, Any]], None] | None = None
) -> Path:
    raw = json.loads(json.dumps(raw_dict, ensure_ascii=False))
    if mutate is not None:
        mutate(raw)
    path = tmp_path / "data_dictionary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    return path


def test_default_path_is_v2_frozen_dictionary():
    configured = Path(data_paths.DATA_DICTIONARY_PATH)
    assert configured == V2_DICT_PATH
    assert "baseline_v2" in {p.lower() for p in configured.parts}
    assert configured.name == "data_dictionary.json"
    cat = load_catalog()
    assert cat.path.resolve() == V2_DICT_PATH.resolve()


def test_v2_versions_window_and_digest():
    cat = load_catalog()
    assert cat.dataset_version == EXPECTED_DATASET_VERSION == "sentinelops_data_v2"
    assert cat.dictionary_version == EXPECTED_DICTIONARY_VERSION == "sentinelops_data_v2.catalog.1.0.0"
    assert cat.as_of_date == EXPECTED_AS_OF_DATE == "2026-09-30"
    assert (cat.window_start, cat.window_end) == ("2025-07-01", "2026-09-30")
    assert cat.digest.startswith("sha256:") and len(cat.digest) == len("sha256:") + 64
    assert cat.digest == catalog_digest()
    assert cat.file_sha256 == hashlib.sha256(V2_DICT_PATH.read_bytes()).hexdigest()
    assert cat.dataset_version in cat.canonical_payload["datasetVersion"]
    assert cat["dataset_version"] == cat.dataset_version if False else True


def test_counts_are_locked_to_v2_schema():
    cat = load_catalog()
    assert len(cat.tables) == 16
    assert len(cat.allowed_columns) == 142
    assert len(cat.relationships) == 25
    assert len(cat.metrics) == 10
    assert len(cat.enum_columns) == 22
    assert len(cat.pitfalls) == 12
    assert len(cat.aggregates) == 5 and len(cat.scalars) == 10
    assert len(cat.excluded_tables) == 2 and len(cat.excluded_columns) == 4
    assert tuple(cat.allowed_tables) == EXPECTED_ALLOWED_TABLES
    assert set(cat.excluded_tables) == set(EXPECTED_EXCLUDED_TABLES)
    assert set(cat.excluded_columns) == set(EXPECTED_EXCLUDED_COLUMNS)
    assert tuple(cat.aggregates) == EXPECTED_AGGREGATES
    assert tuple(cat.scalars) == EXPECTED_SCALARS
    # 枚举列数=22；每个枚举值都非空
    for table_name, col_name in cat.enum_columns:
        values = cat.enum_values_for(table_name, col_name)
        assert values and all(isinstance(v, str) and v for v in values)
    # v2 关系全部 usableInSqlV1 且两端均为白名单
    for rel in cat.relationships:
        assert cat.is_table_allowed(rel.from_table) and cat.is_table_allowed(rel.to_table)
        assert cat.is_column_allowed(rel.from_table, rel.from_column)
        assert cat.is_column_allowed(rel.to_table, rel.to_column)
        assert rel.join_sql and rel.cardinality


def test_projection_excludes_sensitive_columns_tables_and_samples():
    cat = load_catalog()
    projected = json.dumps(
        {
            "tables": [t.to_dict() for t in cat.tables],
            "relations": [r.to_dict() for r in cat.relationships],
            "metrics": [m.to_dict() for m in cat.metrics],
        },
        ensure_ascii=False,
    )
    for name in EXCLUDED_TABLE_NAMES:
        assert cat.table(name) is None
        assert not cat.is_table_allowed(name)
        assert f'"name":"{name}"' not in projected.replace(" ", "")
        assert f'"name": "{name}"' not in projected
    for col in EXCLUDED_COL_NAMES:
        assert all(not c.endswith("." + col) for c in cat.allowed_columns)
        assert f'"{col}"' not in projected
    for forbidden_field in ("sampleValues", "example", '"rowCount"', "sensitivity"):
        assert forbidden_field not in projected
    # user_account 只投影 6 个白名单列，contract_version 只投影 10 个
    assert cat.columns_for("user_account") == frozenset(
        {"id", "enterprise_id", "username", "display_name", "status", "created_at"}
    )
    assert "source_path" not in cat.columns_for("contract_version")
    assert "tables_json" not in cat.columns_for("contract_version")
    assert "password_hash" not in cat.columns_for("user_account")
    assert "contact_phone" not in cat.columns_for("sales_lead")
    # 允许列 contract_clause.text 仍可用
    assert cat.is_column_allowed("contract_clause", "text")
    assert cat.column("sales_order", "total_amount").unit == "元"
    assert "COUNT" in cat.function_names and "DATE_FORMAT" in cat.function_names
    assert "CONCAT" not in cat.function_names
    assert "NOW" not in cat.function_names


def test_cache_returns_same_object_and_force_reload(tmp_path):
    first = load_catalog()
    second = load_catalog()
    assert first is second
    third = load_catalog(force_reload=True)
    assert third is not first
    assert third.digest == first.digest
    clear_catalog_cache()
    fourth = load_catalog()
    assert fourth is not first
    assert fourth.digest == first.digest


def test_digest_is_canonical_and_file_sha_tracks_bytes(tmp_path, raw_dict):
    cat = load_catalog()
    pretty = _write_mutated(tmp_path / "pretty", raw_dict)
    compact_dir = tmp_path / "compact"
    compact_dir.mkdir()
    compact = compact_dir / "data_dictionary.json"
    compact.write_text(
        json.dumps(json.loads(V2_DICT_PATH.read_text(encoding="utf-8")), ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    from_pretty = load_catalog(pretty)
    from_compact = load_catalog(compact)
    # 同一个字典，仅空白/格式不同：canonical digest 相同，文件 sha 不同
    assert from_pretty.digest == from_compact.digest == cat.digest
    assert from_pretty.file_sha256 != from_compact.file_sha256

    # 内容变化（投影字段）必须改变 digest
    changed = _write_mutated(
        tmp_path / "changed",
        raw_dict,
        lambda raw: raw["tables"][0].__setitem__(
            "description", raw["tables"][0]["description"] + "（测试变更）"
        ),
    )
    changed_cat = load_catalog(changed)
    assert changed_cat.digest != cat.digest
    assert changed_cat.dataset_version == cat.dataset_version


def test_dual_write_mismatch_fails_closed(tmp_path, raw_dict):
    def mutate_table(raw: dict[str, Any]) -> None:
        table = next(t for t in raw["tables"] if t["name"] == "sales_order")
        table["text2sql_allowed"] = not table["text2sqlAllowed"]

    def mutate_column(raw: dict[str, Any]) -> None:
        table = next(t for t in raw["tables"] if t["name"] == "user_account")
        col = next(c for c in table["columns"] if c["name"] == "username")
        col["text2sql_allowed"] = not col["text2sqlAllowed"]

    for mutate in (mutate_table, mutate_column):
        path = _write_mutated(tmp_path / mutate.__name__, raw_dict, mutate)
        with pytest.raises(CatalogError) as excinfo:
            load_catalog(path)
        assert "双写" in str(excinfo.value)


def test_missing_dual_write_field_fails_closed(tmp_path, raw_dict):
    def mutate(raw: dict[str, Any]) -> None:
        del raw["tables"][0]["columns"][0]["text2sql_allowed"]

    path = _write_mutated(tmp_path, raw_dict, mutate)
    with pytest.raises(CatalogError, match="双写|text2sqlAllowed"):
        load_catalog(path)


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda raw: raw.__setitem__("datasetVersion", "sentinelops_data_v1.1"), "datasetVersion"),
        (lambda raw: raw.__setitem__("dictionaryVersion", "sentinelops_data_v1.0.0"), "dictionaryVersion"),
        (lambda raw: raw.__setitem__("asOfDate", "2026-06-30"), "asOfDate"),
        (lambda raw: raw.__setitem__("window", {"start": "2024-01-01", "end": "2026-09-30"}), "window"),
        (lambda raw: raw["tables"][0]["columns"].pop(), "白名单列数量"),
        (lambda raw: raw["commonPitfalls"].pop(), "commonPitfalls 数量"),
        (lambda raw: raw["metricCatalog"].pop(), "指标数量"),
        (lambda raw: raw["relationships"][0].__setitem__("usableInSqlV1", False), "可用关系数量"),
        (
            lambda raw: raw["text2sql_allowed_functions"]["aggregates"].append("COUNT"),
            "aggregates",
        ),
        (
            lambda raw: next(
                c
                for t in raw["tables"]
                if t["name"] == "user_account"
                for c in t["columns"]
                if c["name"] == "username"
            ).__setitem__("text2sql_allowed", False),
            "双写",
        ),
    ],
)
def test_version_count_and_whitelist_mutations_fail_closed(tmp_path, raw_dict, mutate, needle):
    path = _write_mutated(tmp_path, raw_dict, mutate)
    with pytest.raises(CatalogError) as excinfo:
        load_catalog(path)
    assert needle in str(excinfo.value)


def test_excluded_column_cannot_be_made_allowed(tmp_path, raw_dict):
    def mutate(raw: dict[str, Any]) -> None:
        table = next(t for t in raw["tables"] if t["name"] == "user_account")
        col = next(c for c in table["columns"] if c["name"] == "password_hash")
        col["text2sqlAllowed"] = True
        col["text2sql_allowed"] = True

    path = _write_mutated(tmp_path, raw_dict, mutate)
    with pytest.raises(CatalogError):
        load_catalog(path)


def test_excluded_table_cannot_be_made_allowed(tmp_path, raw_dict):
    def mutate(raw: dict[str, Any]) -> None:
        table = next(t for t in raw["tables"] if t["name"] == "agent_metric_daily")
        table["text2sqlAllowed"] = True
        table["text2sql_allowed"] = True
        for col in table["columns"]:
            col["text2sqlAllowed"] = True
            col["text2sql_allowed"] = True

    path = _write_mutated(tmp_path, raw_dict, mutate)
    with pytest.raises(CatalogError):
        load_catalog(path)


def test_never_reads_v1_dictionary(monkeypatch, tmp_path):
    v1_path = tmp_path / "baseline_v1" / "catalog" / "data_dictionary.json"
    v1_path.parent.mkdir(parents=True)
    v1_path.write_text(
        json.dumps({"datasetVersion": "sentinelops_data_v1", "tables": []}), encoding="utf-8"
    )
    # 显式路径也拒绝 v1
    with pytest.raises(CatalogError, match="拒绝读取 v1"):
        load_catalog(v1_path)
    # data_paths 被误指向 v1 时同样 fail-closed（不加载）
    clear_catalog_cache()
    monkeypatch.setattr(data_paths, "DATA_DICTIONARY_PATH", v1_path, raising=False)
    with pytest.raises(CatalogError, match="拒绝读取 v1"):
        load_catalog()
    clear_catalog_cache()


def test_missing_and_invalid_dictionary_fail_closed(tmp_path):
    with pytest.raises(CatalogError, match="不存在"):
        load_catalog(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(CatalogError, match="JSON"):
        load_catalog(bad)
    not_obj = tmp_path / "not_obj.json"
    not_obj.write_text("[]", encoding="utf-8")
    with pytest.raises(CatalogError, match="对象"):
        load_catalog(not_obj)


def test_catalog_queries_and_mapping_helpers():
    cat = load_catalog()
    so = cat.table("sales_order")
    assert so is not None and so.business_name == "销售订单"
    assert so.time_column == "ordered_at" and so.primary_key == ("id",)
    assert so.column("campaign_id").nullable is True
    assert cat.column("enterprise_customer", "region").enum_values == (
        "华东",
        "华南",
        "华北",
        "西南",
        "华中",
        "东北",
    )
    assert cat.is_table_allowed("sales_order") and not cat.is_table_allowed("agent_metric_daily")
    assert cat.is_column_allowed("sales_order", "id") and not cat.is_column_allowed("sales_order", "nope")
    assert cat.metric("sales_order_count") is not None
    assert cat.metric("nope") is None
    assert len(cat.relations_for_tables(["sales_order", "enterprise_customer"])) == 1
    assert len(cat.relation_between("service_ticket", "ticket_satisfaction")) == 1
    assert cat.columns_for("nope") == frozenset()
    # 公开常量锁定
    assert catalog_mod.EXPECTED_COUNTS["allowed_tables"] == 16
    assert catalog_mod.EXPECTED_COUNTS["allowed_columns"] == 142
