"""从冻结的 v2 ``experience_source`` 重算 15 张经验卡并只补草稿（不发布）。

用法（仓库根目录，PowerShell）::

    python -X utf8 scripts/build_experience_cards.py
    python -X utf8 scripts/build_experience_cards.py --db data/experience/experience.sqlite --pack data/baseline_v2

行为与 ``POST /api/v1/experience/rebuild`` 相同：

* 只读 ``data/baseline_v2``（source 120 条 / 每机制 8=5 单因+3 双因 / outcomes 1200）；
* 每机制已有 draft → 跳过（不覆盖人工草稿）；
* 否则与最新版本（任意状态）比较 content_hash：相同 → unchanged，
  不同或无版本 → 新建下一版本 draft（首次 v1）；
* 不修改 active、不发布；草稿发布请走管理 API；
* 所有写入在单个 SQLite 事务内完成，失败整体回滚。

退出码：0 成功；2 来源数据/治理校验失败（ExperienceError）；1 其他异常。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.experience.schemas import ExperienceError
from app.experience.service import rebuild_cards

DEFAULT_DB = ROOT / "data" / "experience" / "experience.sqlite"
DEFAULT_PACK = ROOT / "data" / "baseline_v2"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "确定性重算 15 张经验卡草稿并写入 SQLite 治理库；只补草稿，不发布、不打断 active。"
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB),
        help="经验治理库路径（SQLite；不存在则创建并初始化 schema）",
    )
    parser.add_argument(
        "--pack",
        default=str(DEFAULT_PACK),
        help="只读 v2 数据包目录（data/baseline_v2）",
    )
    parser.add_argument(
        "--actor",
        default="system:rebuild",
        help="写入事件的操作者（系统重建默认 system:rebuild）",
    )
    return parser


def _print_result(result: dict, db_path: Path, pack_dir: Path) -> None:
    created = result.get("created", [])
    skipped = result.get("skipped", [])
    unchanged = result.get("unchanged", [])
    counts = result.get("counts", {})

    print("经验卡重算完成（仅生成/补充草稿，不发布、不打断 active）")
    print(f"DB: {db_path}")
    print(f"Pack: {pack_dir}")
    print(
        f"created={len(created)} skipped={len(skipped)} unchanged={len(unchanged)}"
    )
    print(
        "counts: draft={draft} active={active} disabled={disabled} "
        "archived={archived} total={total}".format(**counts)
    )
    for entry in created:
        print(
            f"  [created]   {entry['id']}  status={entry['status']}  "
            f"reason={entry['reason']}"
        )
    for entry in skipped:
        print(
            f"  [skipped]   {entry['id']}  status={entry['status']}  "
            f"reason={entry['reason']}（已有草稿，不覆盖）"
        )
    for entry in unchanged:
        print(
            f"  [unchanged] {entry['id']}  status={entry['status']}  "
            f"reason={entry['reason']}（与最新版本内容哈希一致）"
        )
    print("提示：草稿不会自动上线；请由管理员在 /experience 页面或 publish API 审核发布。")


def main(argv: list[str] | None = None) -> int:
    # 兼容非 UTF-8 控制台（建议同时使用 python -X utf8）。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    args = _build_parser().parse_args(argv)
    db_path = Path(args.db)
    pack_dir = Path(args.pack)
    try:
        result = rebuild_cards(db_path=db_path, pack_dir=pack_dir, actor=args.actor)
    except ExperienceError as exc:
        print(f"[ERROR] {exc.reason}: {exc.message}", file=sys.stderr)
        if exc.details:
            print(f"[DETAIL] {exc.details}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI 边界打印可读错误；详细堆栈可用 PYTHONFAULTHANDLER
        print(f"[ERROR] 经验卡重建失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    _print_result(result, db_path, pack_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
