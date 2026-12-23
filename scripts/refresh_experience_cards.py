"""经验维护批处理：把新沉淀的 source/outcomes 合入 staging 快照，重建草稿并写刷新摘要。

真实运营中的批量刷新入口（demo 不接线上流量，也不会伪造数据）：

    # 1) 只对当前冻结快照重建（内容未变时只返回 unchanged）
    python -X utf8 scripts/refresh_experience_cards.py

    # 2) 接入新一批已审核的 source 事件 + outcomes（追加，不改冻结原包）
    python -X utf8 scripts/refresh_experience_cards.py \\
        --incoming-events <new_source_events.jsonl> \\
        --incoming-outcomes <new_outcomes.jsonl> \\
        --report data/experience/refresh_reports/latest.json

约束（与真实运营边界一致）：
- 只生成/更新 draft，**不发布 active**；是否发布、停用、回滚仍由管理员在 `/experience` 决定；
- 默认直接读冻结包做重建；有增量时在 `data/experience/staging/` 复制轻量 JSON 做 staging，
  不修改 `data/baseline_v2` 原包；
- 新 source case / outcomes 必须保持相同 schema 与引用一致性；`learner` 的成长模式只放宽
  "固定 120 例 / 每例 10 条 / 每动作 5 trial" 的封存口径，其余校验不降级；
- 每次刷新都记录数据版本、文件哈希、输入计数、created/skipped/unchanged 明细，便于复核。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.common import data_paths  # noqa: E402
from app.experience.schemas import ExperienceError  # noqa: E402
from app.experience.service import rebuild_cards  # noqa: E402

DEFAULT_PACK = data_paths.PACK_DIR
DEFAULT_DB = data_paths.EXPERIENCE_DB_PATH
DEFAULT_STAGING = data_paths.DATA_ROOT / "experience" / "staging"
DEFAULT_REPORT_DIR = data_paths.DATA_ROOT / "experience" / "refresh_reports"
PACK_FILES = (
    "manifest.json",
    "anomaly_events.jsonl",
    "eval/experience_outcomes.jsonl",
    "eval/splits.json",
    "eval/mechanism_catalog.json",
    "eval/action_catalog.json",
)


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", f"{path.name} 第 {i} 行不是合法 JSON：{exc}") from None
        if not isinstance(obj, dict):
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", f"{path.name} 第 {i} 行应为 JSON 对象")
        rows.append(obj)
    return rows


def _case_num(case_id: str) -> int:
    try:
        return int(str(case_id).split("-")[-1])
    except ValueError:
        return 0


def _prepare_staging(
    pack: Path,
    staging_root: Path,
    incoming_events_path: Path | None,
    incoming_outcomes_path: Path | None,
) -> tuple[Path, dict[str, Any]]:
    """复制轻量快照、追加新 source/outcomes、更新 splits；返回 staging 路径与输入摘要。"""
    new_events = _read_jsonl(incoming_events_path) if incoming_events_path else []
    new_outcomes = _read_jsonl(incoming_outcomes_path) if incoming_outcomes_path else []
    base_events = _read_jsonl(pack / "anomaly_events.jsonl")
    base_outcomes = _read_jsonl(pack / "eval" / "experience_outcomes.jsonl")
    base_ids = {str(e.get("case_id")) for e in base_events}
    base_outcome_ids = {str(o.get("outcome_id")) for o in base_outcomes}
    new_ids: list[str] = []
    for e in new_events:
        cid = str(e.get("case_id") or "")
        if not cid:
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", "incoming event 缺少 case_id")
        if cid in base_ids or cid in new_ids:
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", f"incoming source case_id 重复/已存在：{cid}")
        if (e.get("ground_truth") or {}).get("split") != "experience_source":
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", f"incoming event {cid} 必须属于 experience_source")
        new_ids.append(cid)
    if new_outcomes and not (new_events or new_outcomes):
        raise ExperienceError("EXPERIENCE_REFRESH_INVALID", "incoming outcomes 必须对应 source case")
    incoming_outcome_ids: list[str] = []
    known_cases = base_ids | set(new_ids)
    for o in new_outcomes:
        oid = str(o.get("outcome_id") or "")
        cid = str(o.get("case_id") or "")
        if not oid:
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", "incoming outcome 缺少 outcome_id")
        if oid in base_outcome_ids or oid in incoming_outcome_ids:
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", f"incoming outcome_id 重复/已存在：{oid}")
        if cid not in known_cases:
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", f"incoming outcome {oid} 的 case_id 不在 source 快照：{cid}")
        if o.get("split") != "experience_source":
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", f"incoming outcome {oid} 必须属于 experience_source")
        incoming_outcome_ids.append(oid)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    staging = staging_root / f"refresh-{stamp}-{uuid.uuid4().hex[:6]}"
    (staging / "eval").mkdir(parents=True, exist_ok=False)
    copied: dict[str, str] = {}
    for rel in PACK_FILES:
        src = pack / rel
        if not src.exists():
            if rel == "manifest.json":
                continue
            raise ExperienceError("EXPERIENCE_REFRESH_INVALID", f"基础快照缺少文件：{src}")
        dst = staging / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied[rel] = _sha(dst)

    if new_events:
        with (staging / "anomaly_events.jsonl").open("a", encoding="utf-8") as fh:
            for e in new_events:
                fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    if new_outcomes:
        with (staging / "eval" / "experience_outcomes.jsonl").open("a", encoding="utf-8") as fh:
            for o in new_outcomes:
                fh.write(json.dumps(o, ensure_ascii=False) + "\n")

    if new_ids:
        splits_path = staging / "eval" / "splits.json"
        splits = json.loads(splits_path.read_text(encoding="utf-8"))
        key = splits.setdefault("key_case_lists", {})
        ids = list(key.get("experience_source_case_ids") or [])
        ids = sorted(set(ids) | set(new_ids), key=_case_num)
        key["experience_source_case_ids"] = ids
        key.setdefault("dev_case_ids", [])
        key.setdefault("locked_test_case_ids", [])
        key.setdefault("robustness_case_ids", [])
        counts = splits.setdefault("split_counts", {})
        counts["experience_source"] = len(ids)
        splits["total_main"] = int(splits.get("total_main") or 240) + len(new_ids)
        splits_path.write_text(json.dumps(splits, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {
        "base_events": len(base_events),
        "base_outcomes": len(base_outcomes),
        "incoming_events": len(new_events),
        "incoming_outcomes": len(new_outcomes),
        "incoming_event_ids": sorted(new_ids, key=_case_num),
        "incoming_outcome_ids": incoming_outcome_ids,
        "base_file_sha256": copied,
        "staging_dir": str(staging),
    }
    return staging, summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="经验卡批量刷新：新 source/outcomes → staging → 草稿 → 刷新摘要（不自动发布）")
    ap.add_argument("--pack", default=str(DEFAULT_PACK), help="冻结/当前经验数据包目录")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="经验治理库路径")
    ap.add_argument("--incoming-events", default="", help="新增 source 事件 JSONL（可选，schema 同 anomaly_events.jsonl 的 source）")
    ap.add_argument("--incoming-outcomes", default="", help="新增 outcomes JSONL（可选，schema 同 experience_outcomes.jsonl）")
    ap.add_argument("--staging-root", default=str(DEFAULT_STAGING), help="staging 快照根目录（不修改冻结原包）")
    ap.add_argument("--report", default="", help="刷新摘要输出路径；默认 data/experience/refresh_reports/refresh-<timestamp>.json")
    ap.add_argument("--actor", default="system:refresh", help="写入事件的 actor")
    args = ap.parse_args(argv)

    pack = Path(args.pack).resolve()
    db = Path(args.db).resolve()
    inc_events = Path(args.incoming_events).resolve() if args.incoming_events else None
    inc_outcomes = Path(args.incoming_outcomes).resolve() if args.incoming_outcomes else None
    for p, label in ((inc_events, "incoming-events"), (inc_outcomes, "incoming-outcomes")):
        if p is not None and not p.exists():
            print(f"[ERROR] {label} 不存在：{p}", file=sys.stderr)
            return 2

    started = time.time()
    try:
        staging: Path | None = None
        input_summary: dict[str, Any] = {"incoming_events": 0, "incoming_outcomes": 0}
        if inc_events or inc_outcomes:
            staging, input_summary = _prepare_staging(
                pack, Path(args.staging_root).resolve(), inc_events, inc_outcomes
            )
            result = rebuild_cards(db_path=db, pack_dir=staging, actor=args.actor, allow_growth=True)
        else:
            result = rebuild_cards(db_path=db, pack_dir=pack, actor=args.actor, allow_growth=False)
    except ExperienceError as exc:
        print(f"[ERROR] {exc.reason}: {exc.message}", file=sys.stderr)
        if getattr(exc, "details", None):
            print(f"[DETAIL] {exc.details}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    report = {
        "status": "ok",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "duration_seconds": round(time.time() - started, 1),
        "actor": args.actor,
        "pack": str(pack),
        "db": str(db),
        "growth_mode": bool(staging),
        "input": input_summary,
        "created": result.get("created", []),
        "skipped": result.get("skipped", []),
        "unchanged": result.get("unchanged", []),
        "counts": result.get("counts"),
        "note": "仅生成/更新 draft；不发布 active、不自动上线。发布/停用/回滚由管理员审核。",
    }
    report_path = Path(args.report).resolve() if args.report else (
        DEFAULT_REPORT_DIR / f"refresh-{time.strftime('%Y%m%d-%H%M%S')}.json"
    )
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if staging is not None:
        (staging / "refresh_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("经验刷新完成（只产出草稿，未发布）")
    print(f"  db:     {db}")
    print(f"  pack:   {staging or pack}")
    print(f"  growth: {bool(staging)} | incoming events={input_summary.get('incoming_events', 0)} outcomes={input_summary.get('incoming_outcomes', 0)}")
    print(f"  created={len(report['created'])} skipped={len(report['skipped'])} unchanged={len(report['unchanged'])}")
    print(f"  counts: {report['counts']}")
    print(f"  report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
