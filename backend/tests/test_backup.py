"""加密备份与恢复验证。"""

from __future__ import annotations

import pytest

from app.services.backup import BackupError, create_backup, restore_backup

cryptography = pytest.importorskip("cryptography")
from cryptography.fernet import Fernet


def test_backup_encrypts_and_restores(tmp_path):
    source = tmp_path / "data"
    (source / "sub").mkdir(parents=True)
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    (source / "sub" / "b.txt").write_text("beta", encoding="utf-8")
    output = tmp_path / "backup.tar.gz.enc"
    key = Fernet.generate_key().decode()

    result = create_backup([source], output, key)
    assert result["files"] == 2
    assert output.read_bytes()[:8] != b"alpha"  # 已加密
    assert result["sha256"]

    restored = restore_backup(output, tmp_path / "restored", key)
    assert restored["verified"] is True
    assert (tmp_path / "restored" / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert (tmp_path / "restored" / "sub" / "b.txt").read_text(encoding="utf-8") == "beta"


def test_wrong_key_rejected(tmp_path):
    source = tmp_path / "data"
    source.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    output = tmp_path / "backup.enc"
    create_backup([source], output, Fernet.generate_key().decode())
    with pytest.raises(BackupError):
        restore_backup(output, tmp_path / "restored", Fernet.generate_key().decode())
