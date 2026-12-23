"""Text2SQL v2 小型真实 smoke（S4，可选）。

用途：在已就绪的环境里用真实 OPS token + 真实模型跑前 3 道 **pilot** 题（默认），
快速确认 lock/oracle → 核心 → 项目一 v2 执行 → 结果落盘整条 wiring。它**不是**
40 题正式评测，不进入正式分母，也不改正式 `text2sql_*` 产物。

前置（缺一不可，不伪造、不自动降级）：
- `SENTINEL_LLM_API_KEY`（或后端 `.env` 中配置）——缺 Key 时直接失败退出，不写 skipped 充数；
- 项目一 v2 可访问且 OPS 账号可登录：优先 `TEXT2SQL_OPS_TOKEN`，否则用
  `PROJECT_ONE_OPS_USER` / `PROJECT_ONE_OPS_PASSWORD`（默认 demo 账号）登录
  `PROJECT_ONE_BASE_URL`（默认 `http://127.0.0.1:8080`）。token 不打印、不落盘。

运行（在 sentinel-ops 根目录）：
    python -X utf8 scripts/smoke_text2sql.py --limit 3
    python -X utf8 scripts/smoke_text2sql.py --limit 2 --verify-mysql

产物：默认 `eval/text2sql_pilot_smoke_{metrics.jsonl,summary.json,report.md}`。
退出码：0 全部完成；1 有失败/未完成；2 前置/校验/环境不满足。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = ROOT / "eval"
BACKEND_DIR = ROOT / "backend"
for entry in (str(EVAL_DIR), str(BACKEND_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import text2sql_eval as runner
from app.config import settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Text2SQL v2 小型真实 smoke（真实模型，非 40 题正式评测）")
    parser.add_argument("--limit", type=int, default=3, help="只跑 pilot 前 N 题（1..6，默认 3）")
    parser.add_argument("--tag", default="smoke", help="产物 tag（默认 smoke → text2sql_pilot_smoke_*）")
    parser.add_argument("--throttle-seconds", type=float, default=1.5, help="串行节流（默认 1.5s）")
    parser.add_argument("--verify-mysql", action="store_true", help="同时经项目一 v2 核验 pilot 参考 SQL")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.limit < 1 or args.limit > runner.PILOT_TOTAL:
        print(f"[smoke] --limit 必须在 1..{runner.PILOT_TOTAL} 之间（pilot 只有 6 题）", file=sys.stderr)
        return 2
    if not settings.llm_configured:
        print(
            "[smoke] 未配置模型密钥（SENTINEL_LLM_API_KEY 为空）；真实 smoke 必须调用真实模型，"
            "不会写 skipped/假结果。请先配置 .env 或环境变量后重试。",
            file=sys.stderr,
        )
        return 2
    try:
        token, source, user = runner.acquire_ops_token(base_url=settings.project_one_base_url)
    except runner.TokenError as exc:
        print(f"[smoke] 无法获取项目一 OPS token：{exc}（不打印/不落盘凭据）", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"[smoke] 获取 OPS token 异常：{type(exc).__name__}", file=sys.stderr)
        return 2
    print(f"[smoke] 环境就绪：model={settings.llm_model} token_source={source} ops_user={user or 'env-token'}")

    def reuse_token(**_kwargs):
        return token, source, user

    try:
        code, summary, _records = runner.run_evaluation(
            pilot=True, repeats=1, limit=args.limit, tag=args.tag,
            throttle_seconds=args.throttle_seconds, verify_mysql=args.verify_mysql,
            acquire_token_fn=reuse_token,
        )
    except KeyboardInterrupt:
        print("[smoke] interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"[smoke] 运行失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if summary is None:
        print("[smoke] 未取得 summary（校验或环境失败）", file=sys.stderr)
        return 2 if code else 1
    metrics = summary.get("metrics") or {}
    print(
        f"[smoke] status={summary.get('status')} pilot={summary.get('pilot')} "
        f"cases={summary.get('scope', {}).get('selected_cases')}/{summary.get('scope', {}).get('total_cases')} "
        f"answer_acc={metrics.get('answer_acc')} result_acc={metrics.get('result_acc')} "
        f"zero_acc={metrics.get('zero_acc')} clarify_acc={metrics.get('clarify_acc')} refuse_acc={metrics.get('refuse_acc')}"
    )
    artifacts = summary.get("artifacts") or {}
    print(f"[smoke] summary: {artifacts.get('summary')}")
    print(f"[smoke] report:  {artifacts.get('report')}")
    print(f"[smoke] metrics: {artifacts.get('metrics_jsonl')}")
    if summary.get("status") == "skipped":
        print("[smoke] 不应出现 skipped：真实 smoke 要求 key 与 OPS token 都就绪。", file=sys.stderr)
        return 2
    return 0 if code == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
