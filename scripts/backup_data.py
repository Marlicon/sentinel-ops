"""本地数据加密备份/恢复。

用法：
  python scripts/backup_data.py backup --output data/backups/sentinel.tar.gz.enc
  python scripts/backup_data.py restore --source data/backups/sentinel.tar.gz.enc --target resolved-data

密钥从 SENTINEL_BACKUP_KEY 读取，必须是 Fernet key（不要提交到仓库）。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.services.backup import BackupError, create_backup, restore_backup  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    backup = sub.add_parser("backup")
    backup.add_argument("--output", required=True)
    backup.add_argument("--path", action="append", default=[])
    restore = sub.add_parser("restore")
    restore.add_argument("--source", required=True)
    restore.add_argument("--target", required=True)
    args = parser.parse_args()
    key = os.getenv("SENTINEL_BACKUP_KEY", "").strip()
    if not key:
        print("缺少 SENTINEL_BACKUP_KEY", file=sys.stderr)
        return 2
    try:
        if args.command == "backup":
            paths = [Path(item) for item in args.path] or [ROOT / "data", ROOT / "corpus" / "overrides"]
            print(create_backup(paths, Path(args.output), key))
        else:
            print(restore_backup(Path(args.source), Path(args.target), key))
    except BackupError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
