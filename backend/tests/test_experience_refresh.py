# -*- coding: utf-8 -*-
"""经验增量刷新：新 source/outcomes 只生成 draft，active 不自动改变。"""
from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from app.common import data_paths
from app.experience import service
from app.experience.schemas import ExperienceError

REPO_ROOT = Path(__file__).resolve().parents[2]
PACK_DIR = data_paths.PACK_DIR


pytestmark = pytest.mark.skipif(
    not (PACK_DIR / "eval" / "experience_outcomes.jsonl").exists(),
    reason="v2 experience source pack not present",
)


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _grown_pack(tmp_path: Path) -> tuple[Path, str, str]:
    """复制冻结包 → 追加 1 条 source case 与对应 10 条 outcomes → 返回 pack 与新增/原 case ID。"""
    pack = tmp_path / "pack"
    (pack / "eval").mkdir(parents=True)
    for rel in (
        "manifest.json",
        "anomaly_events.jsonl",
        "eval/experience_outcomes.jsonl",
        "eval/splits.json",
        "eval/mechanism_catalog.json",
        "eval/action_catalog.json",
    ):
        shutil.copy2(PACK_DIR / rel, pack / rel)
    events = _read_jsonl(pack / "anomaly_events.jsonl")
    source_single = next(
        e for e in events
        if e["ground_truth"]["split"] == "experience_source" and len(e["ground_truth"]["causes"]) == 1
    )
    old_case = source_single["case_id"]
    new_case = "CASE-901"
    new_event = copy.deepcopy(source_single)
    new_event["case_id"] = new_case
    events.append(new_event)
    _write_jsonl(pack / "anomaly_events.jsonl", events)

    outcomes = _read_jsonl(pack / "eval" / "experience_outcomes.jsonl")
    copied = [copy.deepcopy(o) for o in outcomes if o["case_id"] == old_case]
    for index, outcome in enumerate(copied, 1):
        outcome["outcome_id"] = f"OUT-90{index:04d}"
        outcome["case_id"] = new_case
        outcome["recorded_at"] = "2026-12-22T00:00:00"
    outcomes.extend(copied)
    _write_jsonl(pack / "eval" / "experience_outcomes.jsonl", outcomes)

    splits = json.loads((pack / "eval" / "splits.json").read_text(encoding="utf-8"))
    ids = sorted(set(splits["key_case_lists"]["experience_source_case_ids"]) | {new_case})
    splits["key_case_lists"]["experience_source_case_ids"] = ids
    splits["split_counts"]["experience_source"] = len(ids)
    (pack / "eval" / "splits.json").write_text(
        json.dumps(splits, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return pack, new_case, old_case


def test_incremental_refresh_creates_draft_only(tmp_path):
    pack, new_case, old_case = _grown_pack(tmp_path)
    db = tmp_path / "experience.sqlite"

    # 基线：严格封存口径（120/1200）正常建立 15 张 draft，并发布为 active
    baseline = service.rebuild_cards(db_path=db, pack_dir=PACK_DIR)
    assert len(baseline["created"]) == 15
    for item in list(service.list_cards(db_path=db, status="draft")["items"]):
        service.publish_card(
            card_version_id=item["id"], version=item["version"],
            actor="test-admin", reason="baseline", db_path=db,
        )
    active_before = {
        c["card_id"]: c["id"]
        for c in service.list_cards(db_path=db, status="active")["items"]
    }
    assert len(active_before) == 15

    # 严格模式仍拒绝 121 source / 1210 outcomes 的成长快照（防误用/误发布）
    with pytest.raises(ExperienceError):
        service.rebuild_cards(db_path=tmp_path / "strict.sqlite", pack_dir=pack)

    # 增量模式：只生成变化的 draft；既存 active 不变
    result = service.rebuild_cards(db_path=db, pack_dir=pack, actor="scheduler:test", allow_growth=True)
    assert result["counts"]["active"] == 15
    assert result["counts"]["draft"] == len(result["created"]) == 1
    assert len(result["unchanged"]) == 14
    assert result["created"][0]["status"] == "draft"
    mech = result["created"][0]["card_id"]
    active_after = {
        c["card_id"]: c["id"]
        for c in service.list_cards(db_path=db, status="active")["items"]
    }
    assert active_after == active_before
    # 新增结果确实改变了该机制卡片内容（成功/恢复/动作统计之一），而非空转
    draft = service.get_card(card_version_id=result["created"][0]["id"], db_path=db)
    old_active = service.get_card(card_version_id=active_before[mech], db_path=db)
    assert draft is not None and old_active is not None
    assert draft["card"]["content_hash"] != old_active["card"]["content_hash"]
    # 第一次增量生成的是变更草稿（不是 unchanged）
    assert result["created"][0]["reason"] == "content_changed"

    # 第二次增量重建：草稿已存在 → skipped，不覆盖
    again = service.rebuild_cards(db_path=db, pack_dir=pack, actor="scheduler:test", allow_growth=True)
    assert again["created"] == []
    assert len(again["skipped"]) == 1 and again["skipped"][0]["card_id"] == mech
    assert again["counts"]["active"] == 15
