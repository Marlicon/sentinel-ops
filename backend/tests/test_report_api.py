"""报告 API 单测（T018/T020）：生成幂等、导出门禁、文件流与会话内生成。

走真实数据与真实合同库（``data/``），只把报告库、导出目录、会话库和整改台账
指向临时路径：这样既不会污染本机运行产物，又能验证真实链路上的引用解析。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agent.conversation import ConversationStore
from app.api import chat as chat_api
from app.common import data_paths
from app.report import store as report_store
from app.report.monthly import build_monthly_report
from app.report.schema import EvidenceEntry
from tests.report_fixture import build_snapshot

ROOT = Path(__file__).resolve().parents[2]
ANOMALIES = data_paths.LABELED_ANOMALIES_PATH
SNAPSHOT_DB = data_paths.PACK_DB

pytestmark = pytest.mark.skipif(
    not (ANOMALIES.exists() and SNAPSHOT_DB.exists()),
    reason="缺少 baseline_v1 数据包，请检查 data/baseline_v1",
)


def _first_event() -> dict:
    for line in ANOMALIES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            return json.loads(line)
    pytest.skip("异常事件文件为空")


@pytest.fixture(scope="module")
def window() -> tuple[str, str]:
    day = date.fromisoformat(_first_event()["detected_at"][:10])
    start = day.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return start.isoformat(), end.isoformat()


@pytest.fixture(scope="module")
def sample_case() -> str:
    return _first_event()["case_id"]


@pytest.fixture(autouse=True)
def report_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(report_store, "DB_PATH", tmp_path / "reports.db")
    monkeypatch.setattr(report_store, "EXPORT_DIR", tmp_path / "report_exports")


@pytest.fixture
def chat_store(tmp_path: Path):
    store = ConversationStore(tmp_path / "conversations.sqlite")
    chat_api.set_store(store)
    yield store
    chat_api.set_store(None)
    store.close()


def _create(client: TestClient, **body) -> dict:
    response = client.post("/api/v1/reports", json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _error(response) -> dict:
    return response.json()["error"]


def test_create_monthly_report(client: TestClient, window: tuple[str, str]) -> None:
    doc = _create(client, period_start=window[0], period_end=window[1])
    assert doc["report_id"].startswith("RPT-M-")
    assert doc["template_id"] == "monthly_service"
    assert doc["citation_coverage"] == 1.0
    assert doc["unresolved_refs"] == []
    assert len(doc["snapshot_digest"]) == 16
    assert [chapter["key"] for chapter in doc["chapters"]] == [
        "executive_summary",
        "kpi_overview",
        "incidents",
        "contract_sla",
        "rectification",
        "next_month",
        "evidence_appendix",
    ]
    assert doc["evidence_appendix"], "附录不能为空"
    assert all(entry["resolved"] and entry["locator"] for entry in doc["evidence_appendix"])


def test_repeat_create_returns_same_report(client: TestClient, window: tuple[str, str]) -> None:
    first = _create(client, period_start=window[0], period_end=window[1])
    second = _create(client, period_start=window[0], period_end=window[1])
    assert second["report_id"] == first["report_id"]
    listing = client.get("/api/v1/reports").json()["data"]
    assert listing["total"] == 1
    assert listing["items"][0]["unresolved_count"] == 0


def test_export_markdown_is_idempotent(client: TestClient, window: tuple[str, str]) -> None:
    doc = _create(client, period_start=window[0], period_end=window[1])
    report_id = doc["report_id"]

    first = client.post(f"/api/v1/reports/{report_id}/exports", json={"format": "markdown"})
    assert first.status_code == 200, first.text
    record = first.json()["data"]
    assert record["reused"] is False
    assert record["snapshot_digest"] == doc["snapshot_digest"]

    download = client.get(record["download_url"])
    assert download.status_code == 200
    assert download.text.startswith("#")
    assert report_id in download.text

    second = client.post(f"/api/v1/reports/{report_id}/exports", json={"format": "markdown"})
    assert second.json()["data"]["export_id"] == record["export_id"]
    assert second.json()["data"]["reused"] is True

    exports = client.get(f"/api/v1/reports/{report_id}/exports").json()["data"]
    assert exports["total"] == 1


def test_export_docx_streams_a_zip_package(client: TestClient, window: tuple[str, str]) -> None:
    doc = _create(client, period_start=window[0], period_end=window[1])
    record = client.post(
        f"/api/v1/reports/{doc['report_id']}/exports", json={"format": "docx"}
    ).json()["data"]
    download = client.get(record["download_url"])
    assert download.status_code == 200
    assert download.content[:2] == b"PK"
    assert len(download.content) == record["bytes"]


def test_unknown_report_is_404(client: TestClient) -> None:
    response = client.get("/api/v1/reports/RPT-M-NOPE")
    assert response.status_code == 404
    assert _error(response)["reason"] == "REPORT_NOT_FOUND"


def test_unknown_template_is_400(client: TestClient, window: tuple[str, str]) -> None:
    response = client.post(
        "/api/v1/reports",
        json={"template_id": "weekly", "period_start": window[0], "period_end": window[1]},
    )
    assert response.status_code == 400
    assert _error(response)["reason"] == "REPORT_TEMPLATE_UNKNOWN"


def test_attribution_requires_case(client: TestClient, window: tuple[str, str]) -> None:
    response = client.post(
        "/api/v1/reports",
        json={
            "template_id": "single_attribution",
            "period_start": window[0],
            "period_end": window[1],
        },
    )
    assert response.status_code == 400
    assert _error(response)["reason"] == "REPORT_CASE_REQUIRED"


def test_case_outside_period_is_404(client: TestClient, window: tuple[str, str]) -> None:
    response = client.post(
        "/api/v1/reports",
        json={
            "template_id": "single_attribution",
            "period_start": window[0],
            "period_end": window[1],
            "case_id": "CASE-NOT-IN-PERIOD",
        },
    )
    assert response.status_code == 404
    assert _error(response)["reason"] == "REPORT_CASE_NOT_IN_PERIOD"


def test_attribution_report_is_citable(
    client: TestClient, window: tuple[str, str], sample_case: str
) -> None:
    doc = _create(
        client,
        template_id="single_attribution",
        period_start=window[0],
        period_end=window[1],
        case_id=sample_case,
    )
    assert doc["report_id"].startswith(f"RPT-A-{sample_case}-")
    assert doc["citation_coverage"] == 1.0
    assert doc["unresolved_refs"] == []
    assert [chapter["key"] for chapter in doc["chapters"]][-1] == "evidence_appendix"


def test_export_refused_when_refs_unresolved(
    client: TestClient, window: tuple[str, str]
) -> None:
    """带悬空引用的报告只能留在库里，不能导出。"""
    doc = _create(client, period_start=window[0], period_end=window[1])
    tampered = report_store.get_doc(doc["report_id"]).model_copy(deep=True)
    tampered.report_id = "RPT-M-TAMPERED-000000"
    dangling = "service_ticket#TK-DOES-NOT-EXIST"
    tampered.evidence_appendix.append(
        EvidenceEntry(
            ref=dangling,
            kind="service_ticket",
            label="未解析：本期快照中没有工单 TK-DOES-NOT-EXIST",
            locator={"reason": "本期快照中没有工单 TK-DOES-NOT-EXIST"},
            resolved=False,
        )
    )
    tampered.unresolved_refs = [dangling]
    report_store.save_doc(tampered)

    response = client.post(
        f"/api/v1/reports/{tampered.report_id}/exports", json={"format": "markdown"}
    )
    assert response.status_code == 409
    error = _error(response)
    assert error["reason"] == "REPORT_EVIDENCE_UNRESOLVED"
    assert dangling in error["details"]["unresolved_refs"]


def test_conversation_report_appends_message_and_artifact(
    client: TestClient, chat_store, window: tuple[str, str]
) -> None:
    conversation = client.post("/api/v1/chat/conversations", json={"title": "月报"}).json()["data"]
    conversation_id = conversation["conversation_id"]

    response = client.post(
        f"/api/v1/chat/conversations/{conversation_id}/reports",
        json={"period_start": window[0], "period_end": window[1]},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["message"]["role"] == "assistant"
    assert data["artifact"]["type"] == "report"
    assert data["report"]["report_id"].startswith("RPT-M-")
    assert data["report"]["citation_coverage"] == 1.0
    assert "evidence_appendix" not in [item["key"] for item in data["report"]["chapters"]]

    detail = client.get(f"/api/v1/chat/conversations/{conversation_id}").json()["data"]
    assert any(item["type"] == "report" for item in detail["artifacts"])
    # 正文留在 /reports，卡片只带目录与摘要
    assert data["report"]["detail_url"] == f"/api/v1/reports/{data['report']['report_id']}"
    assert client.get(data["report"]["detail_url"]).status_code == 200


def test_conversation_report_unknown_conversation_is_404(client: TestClient, chat_store) -> None:
    response = client.post("/api/v1/chat/conversations/conv-nope/reports", json={})
    assert response.status_code == 404


def test_report_records_are_scoped_by_tenant() -> None:
    doc = build_monthly_report(build_snapshot(), generated_by="tester", trace_id="t")
    report_store.save_doc(doc, tenant="1")

    assert [item["report_id"] for item in report_store.list_docs(tenant="1")] == [doc.report_id]
    assert report_store.get_doc(doc.report_id, tenant="2") is None
    assert report_store.get_doc(doc.report_id, tenant="1") is not None


def test_natural_language_monthly_report_uses_existing_report_service(
    client: TestClient, chat_store, window: tuple[str, str], monkeypatch
) -> None:
    """一句话生成月报：真实 graph → generate_report → 真实报告服务 → report 工件。"""
    import json as _json

    from langgraph.checkpoint.memory import InMemorySaver

    from app.agent.agentic_graph import run_agentic_task
    from app.api import chat as chat_api
    from app.llm.client import LlmResponse

    def _resp(text: str) -> LlmResponse:
        return LlmResponse(
            text=text, model="mock", prompt_tokens=5, completion_tokens=5, latency_ms=1,
        )

    # 故意让模型只给一个普通查询步骤、漏掉 generate_report：验证确定性兜底
    # 仍会把明确写出的月份解析成报告参数，并生成真实报告卡。
    year = window[0][:4]
    month = int(window[0][5:7])

    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return _resp(_json.dumps({
                "task_type": "compose", "complexity": "composite",
                "confidence": 0.95, "reason": "生成月报",
            }))
        return _resp(_json.dumps({
            "steps": [{"id": "s1", "tool": "list_dimensions", "args": {}, "depends_on": []}],
            "rationale": "先看可用维度",
        }))

    def run_with_fake_model(text, session_id=None, **kwargs):
        return run_agentic_task(
            text, session_id, model_fn=model, checkpointer=InMemorySaver(), **kwargs
        )

    monkeypatch.setattr(chat_api, "run_task", run_with_fake_model)
    response = client.post(
        "/api/v1/chat/messages",
        json={"text": f"生成{year}年{month}月的运营月报"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["message"]["status"] == "done"
    assert "已生成报告" in data["message"]["content"]
    report = next(item for item in data["artifacts"] if item["type"] == "report")
    payload = report["payload"]
    assert payload["report_id"].startswith("RPT-M-")
    assert payload["period_start"] == window[0]
    assert payload["period_end"] == window[1]
    assert payload["detail_url"] == f"/api/v1/reports/{payload['report_id']}"
    assert client.get(payload["detail_url"]).status_code == 200
    # 报告与 compose 步骤都在会话里，报告卡可导出
    assert any(item["type"] == "compose" for item in data["artifacts"])

    detail = client.get(
        f"/api/v1/chat/conversations/{data['conversation_id']}"
    ).json()["data"]
    assert any(item["type"] == "report" for item in detail["artifacts"])
    assert detail["messages"][-1]["meta"]["trace"]
