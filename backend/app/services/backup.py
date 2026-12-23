"""本地数据备份与恢复：tar.gz + Fernet 加密，附内容清单和校验。"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from datetime import datetime
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class BackupError(RuntimeError):
    pass


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def create_backup(paths: list[Path], output: Path, key: str, *, now: datetime | None = None) -> dict:
    try:
        cipher = Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise BackupError("备份密钥不是合法的 Fernet key") from exc
    buffer = io.BytesIO()
    manifest: dict = {
        "created_at": (now or datetime.now()).isoformat(timespec="seconds"),
        "files": [],
    }
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for root in paths:
            root = Path(root)
            if not root.exists():
                continue
            if root.is_file():
                candidates = [root]
            else:
                candidates = [path for path in root.rglob("*") if path.is_file()]
            for path in candidates:
                arcname = str(path.relative_to(root)) if root.is_dir() else path.name
                data = path.read_bytes()
                archive.add(path, arcname=arcname)
                manifest["files"].append({
                    "path": arcname,
                    "sha256": _sha256_bytes(data),
                    "bytes": len(data),
                })
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest_bytes)
        archive.addfile(info, io.BytesIO(manifest_bytes))
    encrypted = cipher.encrypt(buffer.getvalue())
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(encrypted)
    return {
        "path": str(output),
        "files": len(manifest["files"]),
        "bytes": len(encrypted),
        "sha256": _sha256_bytes(encrypted),
    }


def restore_backup(source: Path, target: Path, key: str) -> dict:
    try:
        data = Fernet(key.encode("utf-8")).decrypt(Path(source).read_bytes())
    except InvalidToken as exc:
        raise BackupError("备份解密失败：密钥错误或文件损坏") from exc
    buffer = io.BytesIO(data)
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=buffer, mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.issym() or member.islnk():
                raise BackupError(f"备份内不允许链接文件: {member.name}")
            resolved = (target / member.name).resolve()
            if not str(resolved).startswith(str(target.resolve())):
                raise BackupError(f"备份内有越界路径: {member.name}")
        manifest_file = archive.extractfile("manifest.json")
        if manifest_file is None:
            raise BackupError("备份缺少 manifest.json")
        manifest = json.loads(manifest_file.read().decode("utf-8"))
        archive.extractall(target, filter="data")
    verified = 0
    for item in manifest.get("files", []):
        path = target / item["path"]
        if not path.is_file() or _sha256_bytes(path.read_bytes()) != item["sha256"]:
            raise BackupError(f"备份校验失败: {item['path']}")
        verified += 1
    return {"target": str(target), "files": verified, "verified": True}
