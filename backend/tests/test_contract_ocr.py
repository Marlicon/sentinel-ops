"""扫描件 OCR（批次四 T021）。

分三层，前两层不需要装 OCR 引擎：

1. 归一化与排序：纯函数，改错了会直接体现在条款编号上；
2. 降级路径：引擎不可用、超过页数上限时，仍然显式拒收并说明原因，不假装识别成功；
3. 真实识别（需要 ``rapidocr-onnxruntime``，没装自动跳过）：扫描件能读出条款，
   OCR 条款带告警且置信度封顶，上传链路不再因为「没有文本层」拒收。

扫描件样张由合成合同栅格化得到：把正常 PDF 每页渲染成图片再存成 PDF，
得到的就是一份「有内容、没文本层」的文件，和手机扫描出来的东西是同一类。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pdfplumber
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.contracts import ocr as ocr_module
from app.contracts import service
from app.contracts.parser import CONF_OCR_CAP, ParsedDocument, parse_document
from app.contracts.store import ContractStore

needs_engine = pytest.mark.skipif(
    not ocr_module.available(),
    reason=f"未安装 {ocr_module.ENGINE_NAME}，跳过真实识别用例",
)


# ---------- 归一化与排序（不需要引擎）----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("１．１ 乙方应在收到通知后 5 个工作日内修复。", "1.1 乙方应在收到通知后 5 个工作日内修复。"),
        ("甲方 应 当 支付 服务 费用", "甲方应当支付服务费用"),
        ("1.1乙方应保证服务可用性。", "1.1 乙方应保证服务可用性。"),
        # 两位数条款号不能被拆开
        ("1.15乙方应保证服务可用性。", "1.15 乙方应保证服务可用性。"),
        ("第—条服务内容", "第一条服务内容"),
        ("1.l 乙方应保证服务可用性。", "1.1 乙方应保证服务可用性。"),
        ("1. l 乙方应保证服务可用性。", "1.1 乙方应保证服务可用性。"),
        ("1,2 乙方应保证服务可用性。", "1.2 乙方应保证服务可用性。"),
        ("1、乙方应保证服务可用性。", "1、 乙方应保证服务可用性。"),
        # 正文里的数字不碰
        ("乙方应在 1,2 小时内响应，逾期按 0.5% 计费。", "乙方应在 1,2 小时内响应，逾期按 0.5% 计费。"),
        ("", ""),
    ],
)
def test_normalize_text(raw: str, expected: str) -> None:
    assert ocr_module.normalize_text(raw) == expected


def test_order_lines_groups_rows_then_sorts_left_to_right() -> None:
    lines = [
        ocr_module.OcrLine("第二行右", (300.0, 120.0, 500.0, 132.0), 0.9),
        ocr_module.OcrLine("第一行右", (300.0, 100.0, 500.0, 112.0), 0.9),
        ocr_module.OcrLine("第一行左", (72.0, 101.0, 280.0, 113.0), 0.9),
        ocr_module.OcrLine("第二行左", (72.0, 121.0, 280.0, 133.0), 0.9),
    ]

    assert [item.text for item in ocr_module.order_lines(lines)] == [
        "第一行左",
        "第一行右",
        "第二行左",
        "第二行右",
    ]


def test_available_is_a_plain_bool() -> None:
    assert isinstance(ocr_module.available(), bool)


@pytest.fixture
def contract_store(tmp_path, monkeypatch: pytest.MonkeyPatch) -> ContractStore:
    store = ContractStore(tmp_path / "contracts.sqlite")
    monkeypatch.setattr(service, "_STORE", store)
    monkeypatch.setattr(service, "UPLOAD_ROOT", tmp_path / "uploads")
    yield store
    store.close()


# ---------- 样张 ----------


@pytest.fixture(scope="module")
def text_pdf(tmp_path_factory) -> Path:
    """一份有文本层的正常合同。"""
    from corpus.contracts.render import render_document
    from corpus.contracts.specs import build_documents

    out = tmp_path_factory.mktemp("ocr_text")
    doc = next(item for item in build_documents() if item.contract_no == "CT-00001")
    return render_document(doc, out).path


@pytest.fixture(scope="module")
def scanned_pdf(tmp_path_factory, text_pdf: Path) -> Path:
    """把正常合同逐页栅格化后存成 PDF：内容还在，文本层没了。"""
    from PIL import Image

    images: list[Image.Image] = []
    with pdfplumber.open(text_pdf) as pdf:
        for page in pdf.pages:
            images.append(page.to_image(resolution=150).original.convert("RGB"))

    out = tmp_path_factory.mktemp("ocr_scan") / "scanned.pdf"
    images[0].save(out, "PDF", save_all=True, append_images=images[1:])
    return out


# ---------- 降级路径（不需要引擎）----------


def test_scanned_pdf_is_still_rejected_without_ocr(scanned_pdf: Path) -> None:
    parsed = parse_document(scanned_pdf)

    assert parsed.ok is False
    assert parsed.scanned is True
    assert parsed.ocr_pages == []
    assert any(error.startswith("SCANNED_PDF") for error in parsed.errors)


def test_text_pdf_is_untouched_when_ocr_is_enabled(text_pdf: Path) -> None:
    """有文本层的合同不该因为开了 OCR 而多出任何东西。"""
    plain = parse_document(text_pdf)
    with_ocr = parse_document(text_pdf, ocr=True)

    assert with_ocr.ocr_pages == []
    assert with_ocr.warnings == plain.warnings
    assert [item.clause_id for item in with_ocr.clauses] == [
        item.clause_id for item in plain.clauses
    ]
    assert [item.confidence for item in with_ocr.clauses] == [
        item.confidence for item in plain.clauses
    ]


def test_unavailable_engine_degrades_to_rejection(
    scanned_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args, **kwargs):
        raise ocr_module.OcrUnavailable("没装引擎")

    monkeypatch.setattr(ocr_module, "recognize_page", boom)
    parsed = parse_document(scanned_pdf, ocr=True)

    assert parsed.ok is False
    assert any(error.startswith("SCANNED_PDF") for error in parsed.errors)
    assert "OCR" in parsed.errors[0]
    assert any(warning.startswith("OCR_UNAVAILABLE") for warning in parsed.warnings)


def test_page_cap_skips_ocr_and_says_so(
    scanned_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def spy(page, **kwargs):
        calls.append(1)
        return []

    monkeypatch.setattr(ocr_module, "recognize_page", spy)
    monkeypatch.setattr(settings, "ocr_max_pages", 0)
    parsed = parse_document(scanned_pdf, ocr=True)

    assert calls == []
    assert any(warning.startswith("OCR_SKIPPED") for warning in parsed.warnings)
    assert parsed.ocr_pages == []


# ---------- 真实识别（需要引擎）----------


@pytest.fixture(scope="module")
def ocr_parsed(scanned_pdf: Path) -> Iterator[ParsedDocument]:
    """整份扫描件只识别一次：一页一秒级，别让每个断言都重跑一遍。"""
    original_dpi = settings.ocr_dpi
    # 与样张栅格化分辨率一致：再放大只是多花时间，不会多读出信息
    settings.ocr_dpi = 150
    try:
        yield parse_document(scanned_pdf, ocr=True)
    finally:
        settings.ocr_dpi = original_dpi


@needs_engine
def test_scanned_pdf_is_read_with_ocr(ocr_parsed: ParsedDocument) -> None:
    parsed = ocr_parsed

    assert parsed.ocr_pages == list(range(1, parsed.page_count + 1))
    assert not any(error.startswith("SCANNED_PDF") for error in parsed.errors), parsed.errors
    assert parsed.clauses, parsed.warnings
    for clause in parsed.clauses:
        assert "OCR_DERIVED" in clause.warnings
        assert clause.confidence <= CONF_OCR_CAP
        assert clause.bbox is not None
        assert clause.bbox[0] < clause.bbox[2] and clause.bbox[1] < clause.bbox[3]
    assert any(warning.startswith("OCR_PAGE:") for warning in parsed.warnings)
    assert f"OCR_ENGINE:{ocr_module.ENGINE_NAME}" in parsed.warnings


@needs_engine
def test_ocr_clause_bbox_falls_inside_the_page(
    ocr_parsed: ParsedDocument, scanned_pdf: Path
) -> None:
    with pdfplumber.open(scanned_pdf) as pdf:
        sizes = {index: (page.width, page.height) for index, page in enumerate(pdf.pages, start=1)}

    assert ocr_parsed.clauses
    for clause in ocr_parsed.clauses:
        width, height = sizes[clause.page]
        x0, top, x1, bottom = clause.bbox
        assert -1 <= x0 <= width + 1 and -1 <= top <= height + 1
        assert x1 <= width + 1 and bottom <= height + 1


@needs_engine
def test_upload_of_scanned_pdf_is_registered(
    client: TestClient,
    contract_store: ContractStore,
    scanned_pdf: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端：扫描件上传后不再因「没有文本层」被拒，能查到带 OCR 告警的条款。

    显式打开开关：这份用例不该受本机 .env 里 ``SENTINEL_OCR_ENABLED`` 的影响。
    """
    monkeypatch.setattr(settings, "ocr_enabled", True)
    monkeypatch.setattr(settings, "ocr_max_pages", 10)

    response = client.post(
        "/api/v1/contracts/upload",
        files={"file": ("scan.pdf", scanned_pdf.read_bytes(), "application/pdf")},
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    version = data["version"]
    assert any(item.startswith("OCR_PAGE:") for item in version["parse_warnings"])

    detail = service.get_version(data["document"]["contract_no"], version["version"])
    clauses = detail["clauses"]
    assert clauses
    assert all("OCR_DERIVED" in (item["warnings"] or []) for item in clauses)
    assert all(item["confidence"] <= CONF_OCR_CAP for item in clauses)
