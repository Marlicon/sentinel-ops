"""sqlite-vec 低层适配：加载扩展、向量序列化、可用性检测。

sqlite-vec 把向量检索做成 SQLite 的虚表，索引与元数据同库同事务，作用域条件
（租户、密级、生效区间、文档类型）可以直接写进 MATCH 查询下推过滤。
未安装扩展时调用方退回 numpy + npz 离线实现。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import numpy as np


def sqlite_vec_available() -> bool:
    """检测 sqlite_vec 扩展是否可导入（加载是否成功在 connect 时验证）。"""
    try:
        import sqlite_vec  # noqa: F401
    except Exception:  # noqa: BLE001 - 可选的本地扩展，任何导入失败都退回 numpy
        return False
    return True


def connect(path: str | Path) -> sqlite3.Connection:
    """打开带 sqlite-vec 扩展的 SQLite 连接；失败抛 RuntimeError。"""
    import sqlite_vec

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)
    return conn


def to_blob(vector: Any) -> bytes:
    """float32 小端向量序列化，sqlite-vec 的二进制输入格式。"""
    return np.asarray(vector, dtype=np.float32).tobytes()


def cosine_to_score(distance: float) -> float:
    """sqlite-vec 的 cosine 距离 = 1 - 余弦相似度。"""
    return float(1.0 - float(distance))


def sqlite_version(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT vec_version()").fetchone()
    return str(row[0]) if row else ""
