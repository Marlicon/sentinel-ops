"""语料覆盖层：base 语料只读，所有变更走带版本的 overlay。

灰度按 scope 生效：命中灰度的请求看到新版本，其他请求仍看到 base。
任意版本可一键回滚；回滚只改 overlay，不动生成脚本与 source。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
OVERLAY_DIR = ROOT / "corpus" / "overrides"
OVERLAY_PATH = OVERLAY_DIR / "active.json"
VERSIONS_DIR = OVERLAY_DIR / "versions"


def _empty() -> dict:
    return {"version": 0, "patches": {}, "added": [], "disabled": [], "gray": {}, "changes": []}


def read_overlay() -> dict:
    if not OVERLAY_PATH.exists():
        return _empty()
    data = json.loads(OVERLAY_PATH.read_text(encoding="utf-8"))
    for key, value in _empty().items():
        data.setdefault(key, value)
    return data


def write_overlay(data: dict) -> None:
    OVERLAY_DIR.mkdir(parents=True, exist_ok=True)
    OVERLAY_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def save_version(data: dict, actor: str, reason: str) -> dict:
    """每次变更先快照当前状态，再写入新 overlay。"""
    VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
    version_id = f"v{data['version']:03d}"
    snapshot = {
        "version_id": version_id,
        "version": data["version"],
        "actor": actor,
        "reason": reason,
        "at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "overlay": copy.deepcopy(data),
    }
    (VERSIONS_DIR / f"{version_id}.json").write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return snapshot


def list_versions() -> list[dict]:
    if not VERSIONS_DIR.exists():
        return []
    items = []
    for path in sorted(VERSIONS_DIR.glob("v*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        items.append({k: v for k, v in data.items() if k != "overlay"})
    return list(reversed(items))


def load_version(version_id: str) -> dict | None:
    path = VERSIONS_DIR / f"{version_id}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def rollback(version_id: str, actor: str, reason: str = "回滚") -> dict | None:
    snapshot = load_version(version_id)
    if snapshot is None:
        return None
    overlay = copy.deepcopy(snapshot["overlay"])
    # 版本号单调递增，回滚本身也是一次可审计变更
    overlay["version"] = read_overlay()["version"] + 1
    overlay.setdefault("changes", []).append({
        "action": "rollback", "actor": actor, "reason": reason,
        "from_version": snapshot["version"], "at": snapshot["at"],
    })
    write_overlay(overlay)
    return overlay


def _scope_match(gray_scope: dict | str, scope: dict | None) -> bool:
    if not gray_scope or scope is None:
        return True
    target = gray_scope if isinstance(gray_scope, dict) else {"region": gray_scope}
    return all(scope.get(key) == value for key, value in target.items())


def apply_overlay(
    docs: list[dict],
    overlay: dict | None = None,
    scope: dict | None = None,
) -> list[dict]:
    """把 overlay 应用到 base 文档；灰度未命中时保留 base。"""
    overlay = overlay or read_overlay()
    disabled = set(overlay.get("disabled", []))
    patches: dict[str, dict] = overlay.get("patches", {})
    gray: dict[str, Any] = overlay.get("gray", {})
    result: list[dict] = []
    for doc in docs:
        if doc["id"] in disabled:
            continue
        item = copy.deepcopy(doc)
        if item["id"] in patches and _scope_match(gray.get(item["id"], {}), scope):
            item.update(patches[item["id"]])
        result.append(item)
    for item in overlay.get("added", []):
        if item["id"] in disabled:
            continue
        if item["id"] in gray and not _scope_match(gray[item["id"]], scope):
            continue
        result.append(copy.deepcopy(item))
    return result
