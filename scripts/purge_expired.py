"""按保留策略清理项目二本地运行数据。默认只预演，加 --apply 才删除。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.services.retention import run_retention  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正删除；不传时只统计")
    args = parser.parse_args()
    result = run_retention(apply=args.apply)
    mode = "applied" if args.apply else "dry-run"
    print(f"retention {mode}: " + ", ".join(f"{key}={value}" for key, value in result.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
