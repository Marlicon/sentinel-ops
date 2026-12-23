"""合同库 API（批次二 T007）：上传、去重、版本冲突、合同库读取与适用版本。

文件由规格现场渲染到 tmp_path，存储与上传目录都指向临时位置，不碰 data/ 下的运行数据。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.contracts import service
from app.contracts.store import ContractStore


@pytest.fixture(scope="module")
def contract_files(tmp_path_factory) -> dict[str, Path]:
    """CT-00001 的三个版本：主合同 PDF、两份补充协议（PDF + DOCX）。"""
    from corpus.contracts.render import render_document
    from corpus.contracts.specs import build_documents

    out = tmp_path_factory.mktemp("contracts_api")
    return {
        doc.version: render_document(doc, out).path
        for doc in build_documents()
        if doc.contract_no == "CT-00001"
    }


@pytest.fixture
def contract_store(tmp_path, monkeypatch) -> ContractStore:
    store = ContractStore(tmp_path / "contracts.sqlite")
    monkeypatch.setattr(service, "_STORE", store)
    monkeypatch.setattr(service, "UPLOAD_ROOT", tmp_path / "uploads")
    yield store
    store.close()


def _gold(contract_no: str, version: str) -> dict:
    path = (
        Path(__file__).resolve().parents[2]
    / "corpus" / "contracts" / "gold" / f"{contract_no}_{version}.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def _upload(client: TestClient, path: Path, filename: str | None = None, **form):
    name = filename or path.name
    mime = "application/pdf" if name.lower().endswith(".pdf") else (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    return client.post(
        "/api/v1/contracts/upload",
        files={"file": (name, path.read_bytes(), mime)},
        data=form,
    )


def test_upload_rejects_fake_type_and_too_many_pages(
    client: TestClient,
    contract_store: ContractStore,
    contract_files: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = tmp_path / "fake.pdf"
    fake.write_bytes(b"not a pdf")
    bad = _upload(client, fake)
    assert bad.status_code == 415
    assert bad.json()["error"]["reason"] == "UPLOAD_TYPE_MISMATCH"

    monkeypatch.setattr(settings, "upload_max_pages", 1)
    too_many = _upload(client, contract_files["V1.0"])
    assert too_many.status_code == 422
    assert too_many.json()["error"]["reason"] == "TOO_MANY_PAGES"


def test_upload_registers_document_and_version(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    response = _upload(client, contract_files["V1.0"])

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["created"] is True
    assert data["duplicate"] is False
    assert data["document"]["contract_no"] == "CT-00001"
    assert data["document"]["customer_name"]
    assert data["version"]["version"] == "V1.0"
    assert data["version"]["parse_status"] == "PARSED"
    assert data["version"]["page_count"] == _gold("CT-00001", "V1.0")["page_count"]
    assert data["version"]["created_by"] == "operator"
    # 落盘路径由内容哈希决定，且文件真实存在
    stored = service.UPLOAD_ROOT / data["version"]["source_path"]
    assert stored.exists()
    assert stored.name == f"{data['version']['sha256']}.pdf"

    detail = client.get("/api/v1/contracts/CT-00001/versions/V1.0").json()["data"]["version"]
    assert len(detail["clauses"]) == len(_gold("CT-00001", "V1.0")["clauses"])
    assert len(detail["clauses"]) >= 200
    assert detail["clauses"][0]["clause_no"] == "1.1"
    assert len(detail["tables"]) >= 8
    table = next(item for item in detail["tables"] if item["caption"].startswith("表 1"))
    assert (table["article_no"], table["article_title"], table["clause_no"]) == (
        4,
        "服务级别与考核",
        "4.1",
    )


def test_reupload_same_file_is_duplicate(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    first = _upload(client, contract_files["V1.0"]).json()["data"]
    second = _upload(client, contract_files["V1.0"]).json()["data"]

    assert second["duplicate"] is True
    assert second["created"] is False
    assert second["version"]["version_id"] == first["version"]["version_id"]

    document = client.get("/api/v1/contracts/CT-00001").json()["data"]["document"]
    assert len(document["versions"]) == 1


def test_same_version_with_different_content_conflicts(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    document = contract_store.upsert_document("CT-00001", customer_name="华南智造")
    contract_store.add_version(
        document["document_id"],
        version="V1.0",
        doc_type="MAIN",
        effective_from="2025-07-29",
        effective_to="2026-07-29",
        page_count=1,
        source_path="legacy/V1.0.pdf",
        source_name="CT-00001_V1.0_main.pdf",
        sha256="f" * 64,
    )

    response = _upload(client, contract_files["V1.0"])

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["reason"] == "VERSION_CONFLICT"
    assert error["details"]["existing"]["version"] == "V1.0"
    # 冲突文件进拒收区，不留在正式区冒充已登记版本
    assert Path(error["details"]["incoming"]["file"]).exists()
    assert not list((service.UPLOAD_ROOT / "uploads").rglob("*.pdf"))
    # 冲突不落新版本
    assert len(contract_store.list_versions(document["document_id"])) == 1


def test_upload_rejects_unsupported_oversize_and_empty(
    client: TestClient, contract_store: ContractStore, monkeypatch, contract_files: dict[str, Path]
) -> None:
    unsupported = client.post(
        "/api/v1/contracts/upload", files={"file": ("note.txt", b"hello", "text/plain")}
    )
    assert unsupported.status_code == 415
    assert unsupported.json()["error"]["reason"] == "UNSUPPORTED_FORMAT"

    empty = client.post(
        "/api/v1/contracts/upload", files={"file": ("empty.pdf", b"", "application/pdf")}
    )
    assert empty.status_code == 400
    assert empty.json()["error"]["reason"] == "EMPTY_FILE"

    monkeypatch.setattr(service, "MAX_UPLOAD_BYTES", 16)
    oversized = _upload(client, contract_files["V1.0"])
    assert oversized.status_code == 413
    assert oversized.json()["error"]["reason"] == "FILE_TOO_LARGE"


def test_parse_failure_is_rejected_without_registering(
    client: TestClient, contract_store: ContractStore, tmp_path: Path
) -> None:
    from reportlab.pdfgen import canvas

    scanned = tmp_path / "scan.pdf"
    pdf = canvas.Canvas(str(scanned))
    pdf.showPage()
    pdf.save()

    response = _upload(client, scanned)

    assert response.status_code == 422
    error = response.json()["error"]
    # 没有文本层的扫描件先报根因 SCANNED_PDF，NO_CLAUSES 只是它的后果
    assert error["reason"] == "SCANNED_PDF"
    assert any(item.startswith("SCANNED_PDF") for item in error["details"]["errors"])
    assert "NO_CLAUSES" in error["details"]["errors"]
    # 拒收文件进 rejected/，库里不留半条记录
    assert Path(error["details"]["file"]).exists()
    assert contract_store.list_documents() == []


def test_client_filename_cannot_escape_upload_root(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    response = _upload(client, contract_files["V1.0"], filename="../../etc/evil.pdf")

    assert response.status_code == 200, response.text
    version = response.json()["data"]["version"]
    assert version["source_name"] == "etc_evil.pdf"
    stored = (service.UPLOAD_ROOT / version["source_path"]).resolve()
    assert service.UPLOAD_ROOT.resolve() in stored.parents


def test_list_detail_and_clause_preview(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    _upload(client, contract_files["V1.0"])
    _upload(client, contract_files["V3.0"])

    listing = client.get("/api/v1/contracts", params={"q": "CT-00001"}).json()["data"]
    assert listing["total"] == 1
    item = listing["items"][0]
    assert item["version_count"] == 2
    assert item["latest_version"] == "V3.0"
    assert item["latest_parse_status"] == "PARSED"

    document = client.get("/api/v1/contracts/CT-00001").json()["data"]["document"]
    assert [v["version"] for v in document["versions"]] == ["V1.0", "V3.0"]
    assert all(v["clause_count"] for v in document["versions"])

    supplement = client.get("/api/v1/contracts/CT-00001/versions/V3.0").json()["data"]["version"]
    assert supplement["doc_type"] == "SUPPLEMENT"
    assert len(supplement["clauses"]) == len(_gold("CT-00001", "V3.0")["clauses"])
    assert len(supplement["clauses"]) >= 24

    clause = client.get(
        "/api/v1/contracts/CT-00001/versions/V3.0/clauses/1.1"
    ).json()["data"]["clause"]
    assert clause["contract_no"] == "CT-00001"
    assert clause["page"] >= 1
    assert "25%" in clause["text"]

    missing = client.get("/api/v1/contracts/CT-00001/versions/V3.0/clauses/99.9")
    assert missing.status_code == 404
    assert missing.json()["error"]["reason"] == "CLAUSE_NOT_FOUND"


def test_applicable_version_by_business_date(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    for version in ("V1.0", "V2.0", "V3.0"):
        assert _upload(client, contract_files[version]).status_code == 200

    document = client.get("/api/v1/contracts/CT-00001").json()["data"]["document"]
    starts = {v["version"]: date.fromisoformat(v["effective_from"]) for v in document["versions"]}

    before = client.get(
        "/api/v1/contracts/CT-00001/applicable",
        params={"date": (starts["V1.0"] - timedelta(days=1)).isoformat()},
    ).json()["data"]
    assert before["status"] == "MISSING"
    assert before["governing"] is None

    mid = client.get(
        "/api/v1/contracts/CT-00001/applicable",
        params={"date": (starts["V2.0"] + timedelta(days=1)).isoformat()},
    ).json()["data"]
    assert mid["status"] == "OK"
    assert mid["governing"]["version"] == "V2.0"
    assert [v["version"] for v in mid["applicable"]] == ["V1.0", "V2.0"]

    late = client.get(
        "/api/v1/contracts/CT-00001/applicable",
        params={"date": (starts["V3.0"] + timedelta(days=1)).isoformat()},
    ).json()["data"]
    assert late["governing"]["version"] == "V3.0"
    assert [v["version"] for v in late["applicable"]] == ["V1.0", "V2.0", "V3.0"]

    invalid = client.get("/api/v1/contracts/CT-00001/applicable", params={"date": "2026/01/01"})
    assert invalid.status_code == 400
    assert invalid.json()["error"]["reason"] == "INVALID_BUSINESS_DATE"


def test_same_effective_date_is_ambiguous(
    client: TestClient, contract_store: ContractStore
) -> None:
    document = contract_store.upsert_document("CT-00009", customer_name="华东能源")
    for version in ("V1.0", "V1.1"):
        contract_store.add_version(
            document["document_id"],
            version=version,
            doc_type="SUPPLEMENT",
            effective_from="2026-03-01",
            effective_to="2026-12-31",
            page_count=1,
            source_path=f"legacy/{version}.pdf",
            source_name=f"{version}.pdf",
            sha256=(version[-1] * 64),
        )

    resolved = client.get(
        "/api/v1/contracts/CT-00009/applicable", params={"date": "2026-06-01"}
    ).json()["data"]

    assert resolved["status"] == "AMBIGUOUS"
    assert resolved["governing"] is None
    assert {v["version"] for v in resolved["candidates"]} == {"V1.0", "V1.1"}


def test_library_survives_store_reopen(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path], monkeypatch
) -> None:
    _upload(client, contract_files["V1.0"])
    contract_store.close()

    reopened = ContractStore(contract_store.path)
    monkeypatch.setattr(service, "_STORE", reopened)

    document = client.get("/api/v1/contracts/CT-00001").json()["data"]["document"]
    assert len(document["versions"]) == 1
    detail = client.get("/api/v1/contracts/CT-00001/versions/V1.0").json()["data"]["version"]
    assert len(detail["clauses"]) == len(_gold("CT-00001", "V1.0")["clauses"])
    reopened.close()


def test_unknown_contract_returns_404(client: TestClient, contract_store: ContractStore) -> None:
    response = client.get("/api/v1/contracts/CT-99999")

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "CONTRACT_NOT_FOUND"


def test_cross_tenant_upload_is_rejected(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    assert _upload(client, contract_files["V1.0"], tenant="tenant-a").status_code == 200

    blocked = _upload(client, contract_files["V3.0"], tenant="tenant-b")

    assert blocked.status_code == 409
    error = blocked.json()["error"]
    assert error["reason"] == "TENANT_MISMATCH"
    assert error["details"]["expected_tenant"] == "tenant-a"

    document = client.get("/api/v1/contracts/CT-00001").json()["data"]["document"]
    assert [v["version"] for v in document["versions"]] == ["V1.0"]


def test_ingest_records_confidence_and_parse_quality(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    _upload(client, contract_files["V1.0"])

    detail = client.get("/api/v1/contracts/CT-00001/versions/V1.0").json()["data"]["version"]

    assert detail["numbering"] == "decimal"
    assert 0 < detail["quality"] <= 1
    assert isinstance(detail["parse_warnings"], list)
    for clause in detail["clauses"]:
        assert 0 < clause["confidence"] <= 1
        assert clause["source"] in {"explicit", "paren", "arabic", "decimal_mismatch", "implicit"}
        assert isinstance(clause["warnings"], list)
        assert "bbox" in clause
    # 条款预览同样带得出置信度与坐标，前端才能提示「这条需要人工看一眼」
    clause = client.get(
        "/api/v1/contracts/CT-00001/versions/V1.0/clauses/1.1"
    ).json()["data"]["clause"]
    assert clause["confidence"] > 0
    assert clause["reviewed_at"] is None


def test_clause_correction_is_audited(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    _upload(client, contract_files["V1.0"])
    url = "/api/v1/contracts/CT-00001/versions/V1.0/clauses/1.1"
    original = client.get(url).json()["data"]["clause"]

    no_reason = client.patch(url, json={"text": "改了但没写理由", "actor": "alice"})
    assert no_reason.status_code == 400
    assert no_reason.json()["error"]["reason"] == "REVIEW_NOTE_REQUIRED"

    corrected = client.patch(
        url,
        json={
            "text": "定义条款（人工校正后正文）",
            "page": original["page"] + 1,
            "actor": "alice",
            "note": "原文第二段被并进了上一条，拆回并修正页码",
        },
    )

    assert corrected.status_code == 200, corrected.text
    data = corrected.json()["data"]
    assert data["clause"]["text"] == "定义条款（人工校正后正文）"
    assert data["clause"]["page"] == original["page"] + 1
    assert data["clause"]["reviewed_by"] == "alice"
    assert data["clause"]["review_note"].startswith("原文第二段")
    assert len(data["reviews"]) == 1
    review = data["reviews"][0]
    assert review["actor"] == "alice"
    assert review["before"]["page"] == original["page"]
    assert review["after"]["page"] == original["page"] + 1
    assert review["before"]["text"] == original["text"]
    assert review["after"]["text"] == "定义条款（人工校正后正文）"

    history = client.get(f"{url}/reviews").json()["data"]
    assert history["total"] == 1
    assert history["items"][0]["review_id"] == review["review_id"]

    clause = client.get(url).json()["data"]["clause"]
    assert clause["text"] == "定义条款（人工校正后正文）"


def test_clause_renumber_conflict_and_missing_clause(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    _upload(client, contract_files["V1.0"])
    base = "/api/v1/contracts/CT-00001/versions/V1.0/clauses"
    clauses = client.get("/api/v1/contracts/CT-00001/versions/V1.0").json()["data"]["version"]["clauses"]
    taken = next(item["clause_no"] for item in clauses if item["clause_no"] != "1.1")

    clash = client.patch(
        f"{base}/1.1",
        json={"clause_no": taken, "actor": "bob", "note": f"想改成 {taken}"},
    )
    assert clash.status_code == 409
    assert clash.json()["error"]["reason"] == "CLAUSE_NO_CONFLICT"

    missing = client.patch(
        f"{base}/99.9", json={"text": "不存在", "actor": "bob", "note": "试探"}
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["reason"] == "CLAUSE_NOT_FOUND"


def test_source_file_stream_and_page_annotations(
    client: TestClient, contract_store: ContractStore, contract_files: dict[str, Path]
) -> None:
    _upload(client, contract_files["V1.0"])
    clause = client.get(
        "/api/v1/contracts/CT-00001/versions/V1.0/clauses/1.1"
    ).json()["data"]["clause"]
    page = clause["page"]

    streamed = client.get("/api/v1/contracts/CT-00001/versions/V1.0/file")
    assert streamed.status_code == 200
    assert streamed.headers["content-type"].startswith("application/pdf")
    assert streamed.content.startswith(b"%PDF")

    annotations = client.get(
        f"/api/v1/contracts/CT-00001/versions/V1.0/pages/{page}"
    ).json()["data"]
    assert annotations["page"] == page
    assert annotations["page_count"] == _gold("CT-00001", "V1.0")["page_count"]
    assert any(item["clause_no"] == "1.1" for item in annotations["clauses"])
    assert all("bbox" in item for item in annotations["clauses"])

    empty = client.get("/api/v1/contracts/CT-00001/versions/V1.0/pages/99").json()["data"]
    assert empty["clauses"] == [] and empty["tables"] == []


def test_delete_contract_removes_files_and_writes_audit(
    client: TestClient,
    contract_store: ContractStore,
    contract_files: dict[str, Path],
):
    uploaded = _upload(client, contract_files["V1.0"])
    assert uploaded.status_code == 200, uploaded.text
    assert list(service.UPLOAD_ROOT.rglob("*.pdf"))

    removed = client.delete("/api/v1/contracts/CT-00001")

    assert removed.status_code == 200, removed.text
    assert removed.json()["data"]["deleted"] is True
    assert not list(service.UPLOAD_ROOT.rglob("*.pdf"))
    assert client.get("/api/v1/contracts/CT-00001").status_code == 404
    audit = contract_store.list_delete_audit("CT-00001")
    assert audit and audit[0]["tenant"] == "default"
    assert audit[0]["confidentiality"]
