"""快照采集单测（T013/T020）：真实数据上的确定性、指纹语义与授权边界。

这里不打桩数据源：指标、异常、合同联动都读 ``data/`` 下的真实运行产物，
因为快照的价值就在于「换个时间跑一遍，结论不变」。缺数据时整组跳过。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.actions import store as action_store
from app.common import data_paths
from app.config import settings
from app.contracts import service as contract_service
from app.integrations import project_one
from app.report import snapshot as snap

ROOT = Path(__file__).resolve().parents[2]
ANOMALIES = data_paths.LABELED_ANOMALIES_PATH
SNAPSHOT_DB = data_paths.PACK_DB

pytestmark = pytest.mark.skipif(
    not (ANOMALIES.exists() and SNAPSHOT_DB.exists()),
    reason="缺少 baseline_v1 数据包，请检查 data/baseline_v1",
)


@pytest.fixture(autouse=True)
def isolated_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """整改台账指向临时库：报告测试不该依赖本机 actions.db 里恰好有什么。"""
    monkeypatch.setattr(action_store, "DB_PATH", tmp_path / "actions.db")


@pytest.fixture(scope="module")
def period() -> tuple[str, str]:
    """取异常事件所在的那个自然月，保证窗口里一定有案例。"""
    for line in ANOMALIES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            break
    else:  # pragma: no cover - pytestmark 已经挡掉空文件
        pytest.skip("异常事件文件为空")
    day = date.fromisoformat(event["detected_at"][:10])
    start = day.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return start.isoformat(), end.isoformat()


@pytest.fixture(scope="module")
def case_id() -> str:
    for line in ANOMALIES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            return json.loads(line)["case_id"]
    pytest.skip("异常事件文件为空")


def test_default_period_is_previous_full_month() -> None:
    assert snap.default_period(date(2026, 12, 14)) == ("2026-11-01", "2026-11-30")
    assert snap.default_period(date(2026, 3, 1)) == ("2026-02-01", "2026-02-28")
    assert snap.default_period(date(2026, 1, 1)) == ("2025-12-01", "2025-12-31")


def test_period_must_be_ordered() -> None:
    with pytest.raises(ValueError):
        snap.collect_snapshot("2026-11-30", "2026-11-01")


def test_repeat_collection_is_identical(period: tuple[str, str]) -> None:
    first = snap.collect_snapshot(*period)
    second = snap.collect_snapshot(*period)
    assert first["snapshot_digest"] == second["snapshot_digest"]
    assert first["snapshot_digest"] == snap.snapshot_digest(first)
    assert first == {**second, "collected_at": first["collected_at"]}


def test_digest_ignores_collected_at(period: tuple[str, str]) -> None:
    snapshot = snap.collect_snapshot(*period)
    baseline = snap.snapshot_digest(snapshot)
    snapshot["collected_at"] = "1999-01-01T00:00:00"
    assert snap.snapshot_digest(snapshot) == baseline


def test_digest_changes_when_data_changes(period: tuple[str, str]) -> None:
    snapshot = snap.collect_snapshot(*period)
    baseline = snap.snapshot_digest(snapshot)
    snapshot["kpis"][0]["value"] = (snapshot["kpis"][0]["value"] or 0) + 1
    assert snap.snapshot_digest(snapshot) != baseline


def test_snapshot_carries_no_wall_clock_state(period: tuple[str, str]) -> None:
    """SLA 只记到期时刻，不记「此刻是否超期」——否则同窗口两次采集指纹必变。"""
    snapshot = snap.collect_snapshot(*period)
    dumped = json.dumps(snapshot, ensure_ascii=False)
    assert "sla_countdown" not in dumped
    assert "already_breached" not in dumped


def test_kpi_refs_match_catalog(period: tuple[str, str]) -> None:
    snapshot = snap.collect_snapshot(*period)
    catalog = snapshot["metric_catalog"]
    for kpi in snapshot["kpis"]:
        meta = catalog.get(kpi["metric_id"])
        assert meta is not None, f"指标目录缺 {kpi['metric_id']}"
        assert kpi["metric_version"] == meta["version"]
        assert kpi["ref"] == f"metric#{kpi['metric_id']}@v{meta['version']}"


def test_ratio_metrics_share_one_scale(period: tuple[str, str]) -> None:
    """比率型指标：KPI 卡与趋势图同口径放大到百分数，不会出现 0.08 与 8 两套数。"""
    snapshot = snap.collect_snapshot(*period)
    for kpi in snapshot["kpis"]:
        if kpi["unit"] != "%" or not kpi["value"]:
            continue
        points = snapshot["trends"].get(kpi["metric_id"], [])
        assert points, f"{kpi['metric_id']} 有本期值却没有日序列"
        # 趋势与卡同量纲即可：日均值允许波动，但不该差出两个数量级（那是漏乘或重复乘 100）。
        mean = sum(point["value"] for point in points) / len(points)
        assert 0.1 * kpi["value"] <= mean <= 10 * kpi["value"], (
            f"{kpi['metric_id']} 趋势均值 {mean} 与 KPI 值 {kpi['value']} 不同量纲"
        )


def test_versions_block_is_complete(period: tuple[str, str]) -> None:
    snapshot = snap.collect_snapshot(*period)
    versions = snapshot["versions"]
    assert set(versions) == {"corpus", "metric_catalog", "contract_store", "snapshot_latest_date"}
    assert all(versions[key] for key in versions)


def test_report_metrics_can_come_from_project_one(period: tuple[str, str], monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(snap, "SNAPSHOT_DB", tmp_path / "missing-snapshot.db")

    def fake_query(metric_id, start, end, group_by=None, filters=None, limit=1000):
        if group_by == ["stat_date"]:
            return [{"stat_date": start, "total": 5.0}]
        return [{"1": 1, "total": 5.0}]

    monkeypatch.setattr(project_one, "query_metric", fake_query)
    monkeypatch.setattr(project_one, "runtime_anomalies", list)
    monkeypatch.setattr(project_one, "contract", lambda number: {
        "id": 1, "contractNo": number, "orderId": 10, "enterpriseId": 1,
        "startDate": "2025-01-01", "endDate": "2027-01-01", "amount": 1, "status": "ACTIVE",
    })
    monkeypatch.setattr(project_one, "all_tickets", lambda **kwargs: [])
    snapshot = snap.collect_snapshot(*period)
    assert snapshot["metric_source"] == "project_one"
    assert all(kpi["data_source"] == "project_one" for kpi in snapshot["kpis"])
    assert snapshot["trends"]["ticket_count"]


def test_anomalies_carry_refs(period: tuple[str, str], case_id: str) -> None:
    snapshot = snap.collect_snapshot(*period)
    assert snapshot["anomalies"], "所选窗口内应当至少有一个异常案例"
    for event in snapshot["anomalies"]:
        assert event["ref"] == f"anomaly#{event['case_id']}"
        assert period[0] <= event["detected_at"][:10] <= period[1]
    assert any(event["case_id"] == case_id for event in snapshot["anomalies"])


def test_clause_refs_absent_without_principal(
    period: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有演示授权时不得带出任何合同条款引用，赔付一律标未测算。"""
    monkeypatch.setattr(snap, "configured_demo_principal", lambda: None)
    store = contract_service.get_store()
    minutes = {document["contract_no"]: 30 for document in store.list_documents(limit=200)}
    snapshot = snap.collect_snapshot(*period, unavailable_minutes=minutes or None)
    assert snapshot["contract_principal_configured"] is False
    for contract in snapshot["contracts"]:
        assert contract["clause_refs"] == []
        assert contract["clause_note"]
        assert contract["penalty"]["status"] == "NOT_CALCULATED"
