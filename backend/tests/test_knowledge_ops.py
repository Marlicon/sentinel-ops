"""B3-4 知识运营台测试：CRUD、版本、灰度、影响面与回滚。"""

from __future__ import annotations

import pytest

from app.knowledge import overlay, service
from app.rag import store as rag_store


@pytest.fixture
def knowledge_env(tmp_path, monkeypatch):
    monkeypatch.setattr(overlay, "OVERLAY_DIR", tmp_path / "overrides")
    monkeypatch.setattr(overlay, "OVERLAY_PATH", tmp_path / "overrides" / "active.json")
    monkeypatch.setattr(overlay, "VERSIONS_DIR", tmp_path / "overrides" / "versions")
    rag_store.invalidate_cache()
    yield
    rag_store.invalidate_cache()


def _first_sop_id() -> str:
    return next(d["id"] for d in rag_store.load_docs(use_overlay=False) if d["kind"] == "sop")


def test_status_and_crud_with_version(knowledge_env):
    status = service.corpus_status()
    assert status["base_docs"] > 0
    assert status["by_kind"]["sop"] >= 1

    doc_id = _first_sop_id()
    original = service.get_doc(doc_id)["body"]
    service.patch_doc(doc_id, {"body": "新版本 SOP 正文，仅华南生效"}, "manager", "修订处置步骤", {"region": "华南"})
    updated = service.get_doc(doc_id)
    assert updated["body"] == "新版本 SOP 正文，仅华南生效"

    versions = overlay.list_versions()
    assert versions and versions[0]["actor"] == "manager"
    service.rollback(versions[0]["version_id"], "manager")
    assert service.get_doc(doc_id)["body"] == original
    assert service.corpus_status()["overlay_version"] >= 2


def test_gray_scope_only_changes_matching_scope(knowledge_env):
    doc_id = _first_sop_id()
    service.patch_doc(doc_id, {"body": "灰度专用正文"}, "manager", "灰度", {"region": "华南"})
    docs = rag_store.docs_for_task(scope={"region": "华南"})
    docs_other = rag_store.docs_for_task(scope={"region": "华东"})
    assert any(d["id"] == doc_id and d["body"] == "灰度专用正文" for d in docs)
    assert all(d["body"] != "灰度专用正文" for d in docs_other if d["id"] == doc_id)


def test_disable_and_impact_preview(knowledge_env):
    doc_id = _first_sop_id()
    preview = service.preview_impact(doc_id, {"body": "完全无关的文本 xyzq"})
    assert preview["doc_id"] == doc_id
    assert "prediction_accuracy" in preview
    assert preview["actual_rerun"]["sampled_cases"] > 0

    service.disable_doc(doc_id, "manager", "停用")
    assert service.get_doc(doc_id) is None
    assert doc_id in service.corpus_status()["disabled_docs"]
