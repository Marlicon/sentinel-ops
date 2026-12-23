"""下载/放置公开 Release 数据资产（v2 SQLite、runtime 派生包、经验治理库种子）。

用法：
    python scripts/fetch_public_data.py --base-url "<Release 资产基础 URL 或本地目录>"
    python scripts/fetch_public_data.py --base-url "<...>" --only baseline,runtime,experience --force

资产命名约定（与 docs/DATA.md 一致）：
    sentinelops_data_v2.sqlite      -> data/baseline_v2/sentinelops_data_v2.sqlite
    sentinelops_runtime_v2.tar.gz   -> 解压到 data/，含 runtime_v2/...
    experience.sqlite               -> data/experience/experience.sqlite

不下载、不包含任何真实密钥或本地运行库；若资产不存在/网络失败，直接报错退出。
"""
from __future__ import annotations

import argparse
import shutil
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
ASSETS = {
    "baseline": ("sentinelops_data_v2.sqlite", DATA / "baseline_v2" / "sentinelops_data_v2.sqlite"),
    "runtime": ("sentinelops_runtime_v2.tar.gz", None),
    "experience": ("experience.sqlite", DATA / "experience" / "experience.sqlite"),
}


def _is_url(base: str) -> bool:
    return base.lower().startswith(("http://", "https://"))


def _source(base: str, name: str) -> str:
    if _is_url(base):
        return base.rstrip("/") + "/" + urllib.parse.quote(name)
    return str(Path(base) / name)


def _download(base: str, name: str, dest: Path, force: bool) -> None:
    if dest.exists() and not force:
        label = _label(dest)
        print(f"[skip] {label} 已存在（--force 覆盖）")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = _source(base, name)
    tmp = dest.with_name(dest.name + ".part")
    try:
        if _is_url(base):
            print(f"[get] {src}")
            with urllib.request.urlopen(src, timeout=120) as resp, tmp.open("wb") as fh:
                shutil.copyfileobj(resp, fh)
        else:
            p = Path(src)
            if not p.is_file():
                raise FileNotFoundError(f"资产不存在：{p}")
            print(f"[copy] {p}")
            shutil.copy2(p, tmp)
        tmp.replace(dest)
        print(f"[ok] {_label(dest)}  ({dest.stat().st_size / 1e6:.1f} MB)")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _label(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def _extract_runtime(base: str, name: str, force: bool) -> None:
    runtime_dir = DATA / "runtime_v2"
    if runtime_dir.exists() and not force:
        print(f"[skip] {runtime_dir.relative_to(ROOT)}/ 已存在（--force 覆盖）")
        return
    with tempfile.TemporaryDirectory(prefix="sentinelops-runtime-") as td:
        archive = Path(td) / name
        _download(base, name, archive, force=True)
        staging = DATA / ".runtime_v2.extracting"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        root_resolved = staging.resolve()
        try:
            with tarfile.open(archive, "r:*") as tf:
                for member in tf.getmembers():
                    target = (staging / member.name).resolve()
                    if root_resolved not in target.parents and target != root_resolved:
                        raise RuntimeError(f"压缩包含不安全路径：{member.name}")
                tf.extractall(staging, filter="data")
            inner = staging / "runtime_v2"
            if not inner.is_dir():
                raise RuntimeError("压缩包内应包含 runtime_v2/ 目录（docs/DATA.md）")
            if runtime_dir.exists():
                shutil.rmtree(runtime_dir)
            inner.replace(runtime_dir)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        print(f"[ok] {runtime_dir.relative_to(ROOT)}/ 已解压")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="下载/放置 SentinelOps 公开数据资产")
    ap.add_argument("--base-url", default="", help="Release 资产基础 URL 或本地目录（必填）")
    ap.add_argument("--only", default="baseline,runtime,experience", help="逗号分隔：baseline,runtime,experience")
    ap.add_argument("--force", action="store_true", help="已存在时覆盖")
    args = ap.parse_args(argv)
    base = args.base_url.strip()
    if not base:
        print("错误：必须提供 --base-url（Release 资产基础 URL 或本地目录）。详见 docs/DATA.md", file=sys.stderr)
        return 2
    only = [x.strip() for x in args.only.split(",") if x.strip()]
    bad = [x for x in only if x not in ASSETS]
    if bad:
        print(f"错误：--only 含未知资产 {bad}；可选 {list(ASSETS)}", file=sys.stderr)
        return 2
    failed: list[str] = []
    for key in only:
        name, dest = ASSETS[key]
        try:
            if key == "runtime":
                _extract_runtime(base, name, args.force)
            else:
                assert dest is not None
                _download(base, name, dest, args.force)
        except Exception as exc:  # noqa: BLE001
            print(f"[fail] {key}: {type(exc).__name__}: {exc}", file=sys.stderr)
            failed.append(key)
    if failed:
        print(f"未完成资产：{failed}；可稍后用 --only 重试。", file=sys.stderr)
        return 1
    print("数据资产准备完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
