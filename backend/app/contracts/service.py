"""合同域服务：上传摄取、合同库读取、适用版本解析（批次二 T007）。

上传链路的三条硬规则：

1. **落盘路径由内容哈希决定**，客户端文件名只做展示。同名文件不会互相覆盖，
   ``../../x.pdf`` 这类文件名也影响不了路径。
2. **先解析，后登记**。解析失败的文件进 ``rejected/`` 并返回结构化错误，
   不会在库里留下一条「有版本、没条款」的假记录。
3. **重复与冲突分开处理**。同一份文件（sha256 相同）重复上传返回已有版本，
   状态是 ``duplicate``；同一合同同一版本但内容不同返回 409，不静默覆盖。

适用版本按「生效区间覆盖业务日期」筛选：主合同与补充协议叠加生效，
取生效日期最新的一份作为裁决版本；同一生效日出现多个版本时返回 ``AMBIGUOUS``，
交给人工确认，不猜。
"""

from __future__ import annotations

import hashlib
import re
import shlex
import shutil
import subprocess
from datetime import date
from pathlib import Path

from app.common import data_paths
from app.common.errors import ApiError
from app.config import settings
from app.contracts.parser import parse_document
from app.contracts.store import ClauseNumberConflict, ContractStore, DuplicateFile, VersionConflict

ROOT = Path(__file__).resolve().parents[3]
UPLOAD_ROOT = data_paths.CONTRACTS_UPLOAD_ROOT
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
ALLOWED_SUFFIXES = {".pdf", ".docx"}

# 失败原因按「根因优先」排序：扫描件先报没有文本层（SCANNED_PDF），它既是 NO_CLAUSES
# 的根因，也是元数据缺失的根因；顺序反了会把人引向「补元数据」这种错方向。
_PARSE_REASONS = (
    "SCANNED_PDF",
    "NO_CLAUSES",
    "MISSING_METADATA",
    "PARSE_FAILED",
    "UNSUPPORTED_FORMAT",
)
_UNSAFE_NAME = re.compile(r"[\\/\x00-\x1f]+")

_STORE: ContractStore | None = None


def get_store() -> ContractStore:
    global _STORE
    if _STORE is None:
        _STORE = ContractStore()
    return _STORE


def set_store(store: ContractStore | None) -> None:
    global _STORE
    _STORE = store


def _display_name(filename: str) -> str:
    """只保留文件名本身用于展示，路径分隔符与控制字符一律剔除。"""
    cleaned = _UNSAFE_NAME.sub("_", filename or "").strip("._ ")
    return cleaned[:120] or "upload"


def _park(source: Path, bucket: str, digest: str, suffix: str) -> Path:
    """把文件移到正式区或拒收区，返回最终路径（内容寻址，两层散列目录）。"""
    target_dir = UPLOAD_ROOT / bucket / digest[:2]
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{digest}{suffix}"
    if target.exists():
        source.unlink(missing_ok=True)
    else:
        shutil.move(str(source), str(target))
    return target


def _parse_reason(errors: list[str]) -> str:
    for code in _PARSE_REASONS:
        if any(error.startswith(code) for error in errors):
            return code
    return "PARSE_FAILED"


def _clauses_of(parsed) -> list[dict]:
    """条款落库字段。解析置信度、来源判定、页内坐标与告警都跟着条款走，
    前端据此提示「这条需要人工看一眼」，校正时才有的放矢。"""
    return [
        {
            "clause_no": item.clause_id,
            "article_no": item.article_no,
            "article_title": item.article_title,
            "text": item.text,
            "page": item.page,
            "raw_label": item.raw_label,
            "source": item.source,
            "confidence": item.confidence,
            "bbox": item.bbox,
            "warnings": list(item.warnings or []),
        }
        for item in parsed.clauses
    ]


def _validate_file_signature(suffix: str, content: bytes) -> None:
    """扩展名之外再看文件魔数，拒绝伪造扩展名的上传。"""
    if suffix == ".pdf" and b"%PDF-" not in content[:1024]:
        raise ApiError(
            "UPLOAD_TYPE_MISMATCH",
            "文件内容不是有效的 PDF",
            status_code=415,
            layer="retrieve",
        )
    if suffix == ".docx" and not content.startswith(b"PK\x03\x04"):
        raise ApiError(
            "UPLOAD_TYPE_MISMATCH",
            "文件内容不是有效的 DOCX",
            status_code=415,
            layer="retrieve",
        )


def _scan_upload(path: Path) -> None:
    """可选的病毒扫描命令；配置了就 fail-closed。"""
    command = settings.upload_scan_command.strip()
    if not command:
        return
    try:
        result = subprocess.run(
            [*shlex.split(command), str(path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ApiError(
            "UPLOAD_SCAN_UNAVAILABLE",
            "上传文件扫描服务不可用",
            status_code=503,
            layer="retrieve",
            retryable=True,
        ) from exc
    if result.returncode != 0:
        raise ApiError(
            "UPLOAD_REJECTED",
            "上传文件未通过安全检查",
            status_code=422,
            layer="retrieve",
        )


def _tables_of(parsed) -> list[dict]:
    return [
        {
            "caption": item.caption,
            "page": item.page,
            "rows": item.rows,
            "article_no": item.article_no,
            "article_title": item.article_title,
            "clause_no": item.clause_no,
            "confidence": item.confidence,
            "bbox": item.bbox,
        }
        for item in parsed.tables
    ]


def _duplicate_payload(store: ContractStore, version: dict) -> dict:
    return {
        "duplicate": True,
        "created": False,
        "document": store.get_document_by_id(version["document_id"]),
        "version": version,
    }


def ingest(
    filename: str,
    content: bytes,
    *,
    tenant: str = "default",
    actor: str = "operator",
    customer_id: str | None = None,
    store: ContractStore | None = None,
    ocr: bool | None = None,
) -> dict:
    """上传一份合同文件并登记版本。返回 ``duplicate`` / ``created`` 两种结果。

    ``customer_id`` 是可选的客户标识：解析器只能从文件里读出客户名，读不出系统里的
    客户 ID。传了就落库，检索鉴权直接用；不传则退回「按合同号查快照」的兜底路径。

    ``ocr`` 缺省跟随配置（``SENTINEL_OCR_ENABLED``）。评测与语料链路必须显式传
    ``ocr=False``：识别结果随模型版本变化，不能进要求逐字节可复现的金标。
    """
    store = store or get_store()
    name = _display_name(filename)
    suffix = Path(name).suffix.lower()

    if not content:
        raise ApiError("EMPTY_FILE", "上传内容为空", status_code=400, layer="retrieve")
    if suffix not in ALLOWED_SUFFIXES:
        raise ApiError(
            "UNSUPPORTED_FORMAT",
            f"仅支持 PDF / DOCX，收到 {suffix or '无扩展名'}",
            status_code=415,
            layer="retrieve",
            details={"allowed": sorted(ALLOWED_SUFFIXES)},
        )
    if len(content) > MAX_UPLOAD_BYTES:
        raise ApiError(
            "FILE_TOO_LARGE",
            f"文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB 上限",
            status_code=413,
            layer="retrieve",
            details={"size": len(content), "limit": MAX_UPLOAD_BYTES},
        )
    _validate_file_signature(suffix, content)

    digest = hashlib.sha256(content).hexdigest()
    existing = store.find_version_by_sha(digest)
    if existing is not None:
        return _duplicate_payload(store, existing)

    staging = UPLOAD_ROOT / ".staging" / f"{digest}{suffix}"
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_bytes(content)
    try:
        _scan_upload(staging)
    except ApiError:
        _park(staging, "rejected", digest, suffix)
        raise

    parsed = parse_document(staging, ocr=settings.ocr_enabled if ocr is None else ocr)
    if not parsed.ok:
        rejected = _park(staging, "rejected", digest, suffix)
        reason = _parse_reason(parsed.errors)
        raise ApiError(
            reason,
            f"合同解析失败：{parsed.errors[0] if parsed.errors else '未知原因'}",
            status_code=422,
            layer="retrieve",
            details={"errors": parsed.errors, "file": str(rejected), "actor": actor},
        )
    if parsed.page_count > settings.upload_max_pages:
        rejected = _park(staging, "rejected", digest, suffix)
        raise ApiError(
            "TOO_MANY_PAGES",
            f"文件页数超过 {settings.upload_max_pages} 页上限",
            status_code=422,
            layer="retrieve",
            details={"page_count": parsed.page_count, "limit": settings.upload_max_pages,
                     "file": str(rejected)},
        )

    existing_doc = store.get_document(parsed.contract_no or "")
    if existing_doc is not None and existing_doc["tenant"] != tenant:
        # 合同归属一个租户，跨租户上传不能改写别人的客户名与密级
        rejected = _park(staging, "rejected", digest, suffix)
        raise ApiError(
            "TENANT_MISMATCH",
            f"合同 {parsed.contract_no} 已归属租户 {existing_doc['tenant']}",
            status_code=409,
            layer="retrieve",
            details={
                "expected_tenant": existing_doc["tenant"],
                "incoming_tenant": tenant,
                "file": str(rejected),
            },
        )

    final = _park(staging, "uploads", digest, suffix)
    document = store.upsert_document(
        parsed.contract_no or "",
        customer_name=parsed.customer_name or "",
        customer_id=(customer_id or "").strip() or None,
        tenant=tenant,
        doc_type=parsed.doc_type or "MAIN",
        confidentiality=parsed.confidentiality or "内部",
    )
    try:
        version = store.add_version(
            document["document_id"],
            version=parsed.version or "",
            doc_type=parsed.doc_type or "MAIN",
            effective_from=parsed.effective_from,
            effective_to=parsed.effective_to,
            page_count=parsed.page_count,
            source_path=final.relative_to(UPLOAD_ROOT).as_posix(),
            source_name=name,
            sha256=digest,
            created_by=actor,
            parse_warnings=list(parsed.warnings or []),
            numbering=parsed.numbering,
            quality=parsed.quality,
            tables=_tables_of(parsed),
            clauses=_clauses_of(parsed),
        )
    except DuplicateFile as exc:
        return _duplicate_payload(store, exc.existing)
    except VersionConflict as exc:
        # 冲突文件不算入库：从正式区移到拒收区，留给人工比对版本内容
        rejected = _park(final, "rejected", digest, suffix)
        raise ApiError(
            "VERSION_CONFLICT",
            f"{parsed.contract_no} {parsed.version} 已存在内容不同的文件，需人工确认是否替换",
            status_code=409,
            layer="retrieve",
            details={
                "existing": {
                    "version": exc.existing.get("version"),
                    "sha256": exc.existing.get("sha256"),
                    "source_name": exc.existing.get("source_name"),
                },
                "incoming": {"sha256": digest, "source_name": name, "file": str(rejected)},
            },
        ) from exc

    return {"duplicate": False, "created": True, "document": document, "version": version}


def list_documents(q: str = "", tenant: str | None = None, limit: int = 50) -> dict:
    items = get_store().list_documents(q=q, tenant=tenant, limit=limit)
    return {"items": items, "total": len(items)}


def get_document(contract_no: str) -> dict:
    store = get_store()
    document = store.get_document(contract_no)
    if document is None:
        raise ApiError("CONTRACT_NOT_FOUND", f"合同 {contract_no} 不存在", status_code=404, layer="retrieve")
    document["versions"] = store.list_versions(document["document_id"])
    return document


def delete_contract(
    contract_no: str, *, actor: str, tenant: str | None, trace_id: str | None = None
) -> dict:
    """按租户删除合同并移除原文件；合同库写入删除审计。"""
    store = get_store()
    document = store.get_document(contract_no)
    if document is None:
        raise ApiError("CONTRACT_NOT_FOUND", f"合同 {contract_no} 不存在", status_code=404, layer="retrieve")
    if tenant and str(document.get("tenant")) != tenant:
        raise ApiError("CONTRACT_NOT_FOUND", f"合同 {contract_no} 不存在", status_code=404, layer="retrieve")
    versions = store.list_versions(document["document_id"])
    files: list[str] = []
    for version in versions:
        relative = str(version.get("source_path") or "")
        if not relative:
            continue
        path = (UPLOAD_ROOT / relative).resolve()
        try:
            path.relative_to(UPLOAD_ROOT.resolve())
        except ValueError:
            continue
        files.append(str(relative))
        path.unlink(missing_ok=True)
    store.delete_document(
        contract_no,
        audit={
            "tenant": document.get("tenant"),
            "confidentiality": document.get("confidentiality"),
            "actor": actor,
            "trace_id": trace_id,
            "files": files,
        },
    )
    return {
        "deleted": True,
        "contract_no": contract_no,
        "tenant": document.get("tenant"),
        "confidentiality": document.get("confidentiality"),
        "files": files,
    }


def get_version(contract_no: str, version: str) -> dict:
    store = get_store()
    document = store.get_document(contract_no)
    if document is None:
        raise ApiError("CONTRACT_NOT_FOUND", f"合同 {contract_no} 不存在", status_code=404, layer="retrieve")
    detail = store.get_version_detail(document["document_id"], version)
    if detail is None:
        raise ApiError(
            "VERSION_NOT_FOUND", f"合同 {contract_no} 没有版本 {version}", status_code=404, layer="retrieve"
        )
    detail["contract_no"] = document["contract_no"]
    detail["customer_name"] = document["customer_name"]
    detail["tenant"] = document["tenant"]
    return detail


def get_clause(contract_no: str, version: str, clause_no: str) -> dict:
    clause = get_store().get_clause(contract_no, version, clause_no)
    if clause is None:
        raise ApiError(
            "CLAUSE_NOT_FOUND",
            f"合同 {contract_no} {version} 没有条款 {clause_no}",
            status_code=404,
            layer="retrieve",
        )
    return clause


def update_clause(
    contract_no: str,
    version: str,
    clause_no: str,
    *,
    text: str | None = None,
    page: int | None = None,
    new_clause_no: str | None = None,
    article_no: int | None = None,
    article_title: str | None = None,
    actor: str = "operator",
    note: str = "",
    store: ContractStore | None = None,
) -> dict:
    """人工校正一条条款，返回校正后的条款与全部校正记录。

    校正必须留痕：没有填写理由的校正不允许落库——事后没人能判断这条为什么被改，
    审计时这份「已校正」标记比没校正更危险。
    """
    store = store or get_store()
    if not (note or "").strip():
        raise ApiError(
            "REVIEW_NOTE_REQUIRED",
            "人工校正必须填写理由，用于留痕",
            status_code=400,
            layer="retrieve",
        )
    if not (actor or "").strip():
        raise ApiError("ACTOR_REQUIRED", "人工校正必须带上操作人", status_code=400, layer="retrieve")

    current = store.get_clause(contract_no, version, clause_no)
    if current is None:
        raise ApiError(
            "CLAUSE_NOT_FOUND",
            f"合同 {contract_no} {version} 没有条款 {clause_no}",
            status_code=404,
            layer="retrieve",
        )
    if text is not None and not text.strip():
        raise ApiError("EMPTY_CLAUSE_TEXT", "条款正文不能为空", status_code=400, layer="retrieve")
    if page is not None and page < 1:
        raise ApiError("INVALID_PAGE", "页码需为正整数", status_code=400, layer="retrieve")

    try:
        updated = store.update_clause(
            current["clause_id"],
            text=text,
            page=page,
            clause_no=new_clause_no,
            article_no=article_no,
            article_title=article_title,
            actor=actor,
            note=note,
        )
    except KeyError as exc:
        raise ApiError(
            "CLAUSE_NOT_FOUND",
            f"条款 {current['clause_id']} 已不存在",
            status_code=404,
            layer="retrieve",
        ) from exc
    except ClauseNumberConflict as exc:
        raise ApiError(
            "CLAUSE_NO_CONFLICT",
            f"版本内已存在条款 {exc.clause_no}，不能改成重复编号",
            status_code=409,
            layer="retrieve",
            details={"clause_no": exc.clause_no},
        ) from exc

    return {"clause": updated, "reviews": store.list_clause_reviews(updated["clause_id"])}


def list_clause_reviews(contract_no: str, version: str, clause_no: str) -> dict:
    store = get_store()
    clause = store.get_clause(contract_no, version, clause_no)
    if clause is None:
        raise ApiError(
            "CLAUSE_NOT_FOUND",
            f"合同 {contract_no} {version} 没有条款 {clause_no}",
            status_code=404,
            layer="retrieve",
        )
    items = store.list_clause_reviews(clause["clause_id"])
    return {"items": items, "total": len(items)}


def get_source_file(contract_no: str, version: str) -> tuple[Path, str]:
    """返回版本对应的原始文件路径与展示文件名，供前端按页渲染原文。

    库里的 ``source_path`` 是入库时算出的相对路径，这里再校验一次落点必须还在
    UPLOAD_ROOT 内：存储被手改过也不能让接口把仓库外的文件读出去。
    """
    store = get_store()
    document = store.get_document(contract_no)
    if document is None:
        raise ApiError("CONTRACT_NOT_FOUND", f"合同 {contract_no} 不存在", status_code=404, layer="retrieve")
    detail = store.get_version(document["document_id"], version)
    if detail is None:
        raise ApiError(
            "VERSION_NOT_FOUND", f"合同 {contract_no} 没有版本 {version}", status_code=404, layer="retrieve"
        )
    path = (UPLOAD_ROOT / detail["source_path"]).resolve()
    if UPLOAD_ROOT.resolve() not in path.parents:
        raise ApiError("SOURCE_PATH_INVALID", "原始文件路径非法", status_code=500, layer="retrieve")
    if not path.exists():
        raise ApiError(
            "SOURCE_FILE_MISSING",
            f"合同 {contract_no} {version} 的原始文件已不在磁盘上",
            status_code=404,
            layer="retrieve",
        )
    return path, detail.get("source_name") or path.name


def get_page_annotations(contract_no: str, version: str, page: int) -> dict:
    """某一页上的条款与表格坐标，前端据此在原文页上画高亮框。"""
    store = get_store()
    document = store.get_document(contract_no)
    if document is None:
        raise ApiError("CONTRACT_NOT_FOUND", f"合同 {contract_no} 不存在", status_code=404, layer="retrieve")
    detail = store.get_version(document["document_id"], version)
    if detail is None:
        raise ApiError(
            "VERSION_NOT_FOUND", f"合同 {contract_no} 没有版本 {version}", status_code=404, layer="retrieve"
        )
    clauses = [
        {
            "clause_no": item["clause_no"],
            "text": item["text"],
            "bbox": item.get("bbox"),
            "confidence": item.get("confidence"),
            "source": item.get("source"),
        }
        for item in store.list_clauses(detail["version_id"])
        if int(item.get("page") or 0) == page
    ]
    tables = [
        {"caption": item.get("caption"), "bbox": item.get("bbox"), "rows": item.get("rows")}
        for item in (detail.get("tables") or [])
        if int(item.get("page") or 0) == page
    ]
    return {
        "contract_no": contract_no,
        "version": version,
        "page": page,
        "page_count": int(detail.get("page_count") or 0),
        "clauses": clauses,
        "tables": tables,
    }


def resolve_applicable(
    contract_no: str,
    business_date: str,
    *,
    store: ContractStore | None = None,
) -> dict:
    """按业务日期确定适用版本。返回 OK / MISSING / AMBIGUOUS，空结果不猜。"""
    store = store or get_store()
    try:
        day = date.fromisoformat(business_date).isoformat()
    except ValueError as exc:
        raise ApiError(
            "INVALID_BUSINESS_DATE", "业务日期需为 YYYY-MM-DD", status_code=400, layer="retrieve"
        ) from exc

    document = store.get_document(contract_no)
    if document is None:
        raise ApiError("CONTRACT_NOT_FOUND", f"合同 {contract_no} 不存在", status_code=404, layer="retrieve")

    covering = store.covering_versions(document["document_id"], day)
    base = {"contract_no": contract_no, "business_date": day, "applicable": covering}
    if not covering:
        return {
            **base,
            "status": "MISSING",
            "governing": None,
            "message": "业务日期不在任何已解析版本的有效期内",
        }

    governing = covering[-1]
    tied = [item for item in covering if item["effective_from"] == governing["effective_from"]]
    if len(tied) > 1:
        return {
            **base,
            "status": "AMBIGUOUS",
            "governing": None,
            "candidates": tied,
            "message": f"{governing['effective_from']} 同时存在 {len(tied)} 个生效版本，需要人工确认适用版本",
        }
    return {
        **base,
        "status": "OK",
        "governing": governing,
        "message": "补充协议叠加生效，以生效日期最新的版本为准",
    }
