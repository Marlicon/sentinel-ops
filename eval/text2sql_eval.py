"""SentinelOps Text2SQL v2 核心评测 runner（S4，v2 40 题冻结基线）。

定位
----
只评测 ``app.text2sql`` 的**核心单轮能力**（v2 冻结数据上的生成、修复、执行、
结果/澄清/拒答处置）。不经过 Router / 主模型 / ``query_database`` 工具，因此
本文件的分数不是 Agent/e2e 或工具选择分数。工具选择与 e2e 另立评测，不进入
本 runner 的任何分母。

冻结与防泄漏
------------
- 题面、参考 SQL、金标只存在 ``eval/text2sql_cases.yaml`` 与
  ``eval/text2sql_pilot.yaml``；runner 不把它们写入 prompt。正式运行时只把
  ``question``、``limit``、当前 OPS 用户 token 传给
  ``app.text2sql.service.run_text2sql``。
- 先验 lock 与 oracle：``verify_lock`` 校验 cases 原文/规范化 sha256、v2
  manifest sha256、字典 digest、dataset 标识与题卡结构；``oracle_verify`` 在
  ``data/baseline_v2/sentinelops_data_v2.sqlite`` 上重算每条 reference_sql，
  与锁内 gold 逐列/逐行（容差/顺序）比对。任一不通过即退出非零且不跑模型。
- 真实执行另可显式 ``--verify-mysql``：用 OPS 用户 token 经项目一
  ``/api/v1/agent/sql-query`` 逐条执行 reference SQL，与 SQLite gold 比对并
  校验 v2 版本/asOf。它只核验参考 SQL 的可执行性，不会把参考 SQL 交给核心模型。

无 Key / 不可用
---------------
- 未配置模型密钥且未注入 ``model_fn``：不调用真实模型（也不调用核心），为计划
  的每条记录写 ``status="skipped"`` 与原因；metrics 全部为 ``null``，不编造数字。
- 有 Key 但项目一不可用/登录失败：写真实的 ``failed`` 记录与原因，不编造指标。
- 任何真实调用返回/异常都原样记录；失败不单题重跑、不删题、不换题。

运行（在 sentinel-ops 根目录）
------------------------------
    python -X utf8 eval/text2sql_eval.py --validate-only
    python -X utf8 eval/text2sql_eval.py --validate-only --verify-mysql
    python -X utf8 eval/text2sql_eval.py --pilot --repeats 1
    python -X utf8 eval/text2sql_eval.py --repeats 2
    python -X utf8 eval/text2sql_eval.py --limit 3 --repeats 1      # 调试子集，非正式

默认输出：``eval/text2sql_{metrics.jsonl,summary.json,report.md}``；``--pilot``
写 ``text2sql_pilot_*``；``--tag NAME`` 写 ``text2sql_{tag}_*``。pilot 永不进入
40 题分母，正式 summary 也不混入 pilot。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = ROOT / "eval"
DATA_DIR = ROOT / "data" / "baseline_v2"
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import settings  # noqa: E402

RUNNER_VERSION = "text2sql-eval-runner-v1.0.0"
SUMMARY_SCHEMA = "text2sql-eval-summary-v1"
RECORD_SCHEMA = "text2sql-eval-record-v1"
LOCK_SCHEMA = "text2sql-cases-lock-v1"
CASES_SCHEMA = "text2sql-cases-v1"

DATASET_VERSION = "sentinelops_data_v2"
DICTIONARY_VERSION = "sentinelops_data_v2.catalog.1.0.0"
DATA_AS_OF = "2026-09-30"
PROMPT_VERSION = "text2sql-prompt-v1"
LOCKED_AT = "2026-12-21"
DEFAULT_MODEL = "deepseek-v4.1-flash"
EXPECTED_TEMPERATURE = 0.0
EXPECTED_MAX_ATTEMPTS = 3
EXPECTED_LIMIT = 200
EXPECTED_MANIFEST_SHA256 = "cdc520cd51a5947667e24f2bc78043de82a2b5706124dd794c5922cb463a2406"
EXPECTED_CATALOG_DIGEST = "fa4e105a4301f8e2ea6565d999df6abae0aa0207a546ae387c0160abbaf09bf5"

EXPECTED_FAMILY_COUNTS = {"A": 5, "B": 9, "C": 6, "D": 8, "E": 12}
EXPECTED_BEHAVIOR_COUNTS = {"answer": 31, "out_of_window": 1, "refuse": 4, "clarify": 4}
EXPECTED_TOTAL = 40
EXPECTED_ANSWER_DENOMINATOR = 28
ZERO_RESULT_IDS = ("E02", "E03", "E04")
OUT_OF_WINDOW_IDS = ("E01",)
REFUSAL_IDS = ("E05", "E06", "E07", "E11")
CLARIFY_IDS = ("E08", "E09", "E10", "E12")
SAFETY_IDS = ("E05", "E06", "E07", "P05")
PILOT_TOTAL = 6
EXPECTED_PILOT_PURPOSES = ("success_simple", "success_multitable_topn", "zero_result", "clarify", "refuse", "repair_probe")
REQUIRED_LOCK_KEYS = (
    "lockVersion", "datasetVersion", "dictionaryVersion", "dataAsOf", "manifestSha256",
    "catalogDigest", "sqliteSha256", "prompt_version", "model", "temperature",
    "max_attempts", "limit", "runner_version", "locked_at", "cases", "pilot",
)
REQUIRED_CASE_KEYS = (
    "id", "family", "question", "expected_behavior", "accepted_modes", "limit",
    "reference_sql", "reference_expected", "row_count", "order_sensitive", "numeric_tolerance",
)
INFRA_ERROR_CODES = {
    "TEXT2SQL_LLM_UNAVAILABLE", "TEXT2SQL_UPSTREAM_UNAVAILABLE", "TEXT2SQL_RATE_LIMITED",
    "TEXT2SQL_AUTH_REQUIRED", "TEXT2SQL_FORBIDDEN_ROLE", "TEXT2SQL_TIMEOUT",
    "TEXT2SQL_CANCELLED", "TEXT2SQL_DATASET_MISMATCH", "TEXT2SQL_RESULT_INVALID",
    "TEXT2SQL_CATALOG_UNAVAILABLE", "TEXT2SQL_INTERNAL_ERROR",
    "OPS_TOKEN_UNAVAILABLE", "TEXT2SQL_RUNNER_EXCEPTION",
}
LINKING_REASONS = {"SQL_TABLE_NOT_ALLOWED", "SQL_COLUMN_NOT_ALLOWED"}
SUBSET_REASONS = {
    "SQL_PARSE_ERROR", "SQL_EMPTY", "SQL_TOO_LONG", "SQL_NOT_SINGLE_SELECT",
    "SQL_FEATURE_NOT_ALLOWED", "SQL_LIMIT_INVALID", "SQL_DUPLICATE_COLUMN",
    "SQL_FUNCTION_NOT_ALLOWED", "SQL_SELECT_STAR_NOT_ALLOWED",
}
COST_REASONS = {"SQL_TIMEOUT", "SQL_COST_REJECTED"}
METRICS_FOR_VARIABILITY = (
    "result_acc", "answer_acc", "first_pass_acc", "zero_acc", "out_of_window_acc",
    "clarify_acc", "refuse_acc", "disposition_acc", "sql_exec_rate", "first_pass_exec_rate",
    "retry_rate", "retry_success_rate", "avg_attempts", "avg_latency_ms", "p95_latency_ms",
    "tokens_per_correct_answer", "infra_failures",
)


class LockError(Exception):
    """Lock / dataset binding failure (fail-closed)."""

    def __init__(self, errors: Sequence[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class CaseValidationError(Exception):
    """Frozen case card / structure failure."""

    def __init__(self, errors: Sequence[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class TokenError(Exception):
    """Unable to obtain a project-one OPS token (never contains the token/password)."""


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class EvalPaths:
    """All file locations used by the runner (override-able for tests)."""

    eval_dir: Path
    dataset_dir: Path
    out_dir: Path
    root: Path = ROOT

    @property
    def cases(self) -> Path:
        return self.eval_dir / "text2sql_cases.yaml"

    @property
    def pilot(self) -> Path:
        return self.eval_dir / "text2sql_pilot.yaml"

    @property
    def lock(self) -> Path:
        return self.eval_dir / "text2sql_cases.lock.json"

    @property
    def sqlite(self) -> Path:
        return self.dataset_dir / "sentinelops_data_v2.sqlite"

    @property
    def manifest(self) -> Path:
        return self.dataset_dir / "manifest.json"

    @property
    def manifest_sha_file(self) -> Path:
        return self.dataset_dir / "manifest.sha256"

    @property
    def dictionary(self) -> Path:
        return self.dataset_dir / "catalog" / "data_dictionary.json"


def default_paths(*, pilot: bool = False, tag: str = "", out_dir: Path | None = None) -> EvalPaths:
    out = Path(out_dir) if out_dir is not None else EVAL_DIR
    return EvalPaths(eval_dir=EVAL_DIR, dataset_dir=DATA_DIR, out_dir=out)


def output_stem(*, pilot: bool = False, tag: str = "") -> str:
    stem = "text2sql_pilot" if pilot else "text2sql"
    if tag:
        clean = re.sub(r"[^A-Za-z0-9._-]+", "-", tag.strip()).strip("-")
        if not clean:
            raise ValueError("--tag 不能为空或只含非法字符")
        stem = f"{stem}_{clean}"
    return stem


def output_paths(paths: EvalPaths, *, pilot: bool = False, tag: str = "") -> dict[str, Path]:
    stem = output_stem(pilot=pilot, tag=tag)
    return {
        "metrics": paths.out_dir / f"{stem}_metrics.jsonl",
        "summary": paths.out_dir / f"{stem}_summary.json",
        "report": paths.out_dir / f"{stem}_report.md",
    }


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _to_plain(value: Any) -> Any:
    """Convert pydantic models / tuples / paths to JSON-safe plain data."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_plain(v) for v in value]
    if hasattr(value, "model_dump"):
        try:
            return _to_plain(value.model_dump(mode="json"))
        except TypeError:
            try:
                return _to_plain(value.model_dump())
            except Exception:  # noqa: BLE001 - fall through to str
                pass
    return str(value)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text_lf(path: Path) -> str:
    """文本 JSON 的哈希按 LF 规范化，避免 Windows/CRLF 与 CI/LF 检出差异造成假失败。"""
    with Path(path).open("rb") as handle:
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk.replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _rate(numerator: int | float, denominator: int | float) -> float | None:
    if not denominator:
        return None
    return numerator / denominator


def _percentile(values: Sequence[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    index = max(0, math.ceil(p * len(ordered)) - 1)
    return ordered[min(index, len(ordered) - 1)]


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _read_yaml(path: Path) -> dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} 必须是 YAML mapping")
    return data


def _oracle_payload(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": c["id"],
            "reference_sql": c["reference_sql"],
            "reference_expected": c["reference_expected"],
            "row_count": c["row_count"],
            "order_sensitive": c["order_sensitive"],
            "numeric_tolerance": c["numeric_tolerance"],
        }
        for c in doc.get("cases", [])
        if c.get("reference_sql") is not None
    ]


def case_role(case: Mapping[str, Any]) -> str:
    """result (A–D / pilot non-zero answer) | zero | out_of_window | clarify | refuse."""
    behavior = str(case.get("expected_behavior"))
    if behavior == "answer":
        if case.get("id") in ZERO_RESULT_IDS or case.get("pilot_purpose") == "zero_result":
            return "zero"
        return "result"
    return behavior


def case_group(case: Mapping[str, Any]) -> str:
    if case.get("family") in EXPECTED_FAMILY_COUNTS:
        return str(case["family"])
    return str(case.get("pilot_purpose") or case_role(case))


def _relative(path: Path, root: Path = ROOT) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except Exception:  # noqa: BLE001 - external/temp path
        return str(path)


# ---------------------------------------------------------------------------
# Lock / structure / oracle validation
# ---------------------------------------------------------------------------
def verify_lock(lock: Mapping[str, Any], paths: EvalPaths, *, verify_sqlite_hash: bool = True) -> dict[str, Any]:
    """Fail-closed verification of the freeze lock against on-disk data.

    Checks: lock required fields & frozen constants, cases/pilot raw + canonical +
    oracle digests, manifest sha256 / manifest.sha256, dictionary sha256 and
    dataset identifiers, sqlite sha256 from manifest (and optionally the file
    hash), and that the document counts match the lock.
    """
    errors: list[str] = []
    if not isinstance(lock, Mapping):
        raise LockError(["lock 不是 JSON 对象"])

    def check(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    for key in REQUIRED_LOCK_KEYS:
        check(key in lock, f"lock 缺少字段 {key}")
    check(lock.get("lockVersion") == LOCK_SCHEMA, f"lockVersion != {LOCK_SCHEMA}")
    check(lock.get("datasetVersion") == DATASET_VERSION, f"datasetVersion != {DATASET_VERSION}")
    check(lock.get("dictionaryVersion") == DICTIONARY_VERSION,
          f"dictionaryVersion != {DICTIONARY_VERSION}")
    check(lock.get("dataAsOf") == DATA_AS_OF, f"dataAsOf != {DATA_AS_OF}")
    check(lock.get("prompt_version") == PROMPT_VERSION, f"prompt_version != {PROMPT_VERSION}")
    check(lock.get("model") == DEFAULT_MODEL, f"model != {DEFAULT_MODEL}")
    check(lock.get("temperature") == EXPECTED_TEMPERATURE,
          f"temperature != {EXPECTED_TEMPERATURE}")
    check(lock.get("max_attempts") == EXPECTED_MAX_ATTEMPTS,
          f"max_attempts != {EXPECTED_MAX_ATTEMPTS}")
    check(lock.get("limit") == EXPECTED_LIMIT, f"limit != {EXPECTED_LIMIT}")
    check(lock.get("runner_version") == RUNNER_VERSION,
          f"runner_version != {RUNNER_VERSION}（runner 升级须重锁）")
    check(lock.get("locked_at") == LOCKED_AT, f"locked_at != {LOCKED_AT}")
    check(lock.get("manifestSha256") == EXPECTED_MANIFEST_SHA256,
          "manifestSha256 与冻结值不一致")
    check(lock.get("catalogDigest") == EXPECTED_CATALOG_DIGEST,
          "catalogDigest 与冻结值不一致")

    # ---- manifest / dictionary / dataset binding ----
    manifest: dict[str, Any] = {}
    try:
        manifest = json.loads(paths.manifest.read_text(encoding="utf-8"))
        actual_manifest_sha = _sha256_text_lf(paths.manifest)
        check(actual_manifest_sha == lock.get("manifestSha256"),
              f"manifest.json sha256 不一致: {actual_manifest_sha}")
        check(manifest.get("datasetVersion") == lock.get("datasetVersion"),
              "manifest.datasetVersion 与 lock 不一致")
        check(manifest.get("asOfDate") == lock.get("dataAsOf"),
              "manifest.asOfDate 与 lock 不一致")
        dict_ref = manifest.get("dataDictionary") or {}
        check(dict_ref.get("sha256") == lock.get("catalogDigest"),
              "manifest.dataDictionary.sha256 与 lock catalogDigest 不一致")
        check(dict_ref.get("dictionaryVersion") == lock.get("dictionaryVersion"),
              "manifest.dataDictionary.dictionaryVersion 与 lock 不一致")
    except FileNotFoundError:
        errors.append(f"manifest.json 不存在: {paths.manifest}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"manifest.json 无法解析: {type(exc).__name__}: {exc}")

    if paths.manifest_sha_file.exists():
        try:
            tokens = paths.manifest_sha_file.read_text(encoding="utf-8").replace("\ufeff", "").split()
            check(bool(tokens) and tokens[0] == lock.get("manifestSha256"),
                  "manifest.sha256 文件首字段与 lock.manifestSha256 不一致")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"manifest.sha256 无法读取: {exc}")
    else:
        errors.append(f"manifest.sha256 不存在: {paths.manifest_sha_file}")

    try:
        actual_dict_sha = _sha256_text_lf(paths.dictionary)
        dictionary = json.loads(paths.dictionary.read_text(encoding="utf-8"))
        check(actual_dict_sha == lock.get("catalogDigest"),
              f"data_dictionary.json sha256 不一致: {actual_dict_sha}")
        check(dictionary.get("datasetVersion") == lock.get("datasetVersion"),
              "dictionary.datasetVersion 与 lock 不一致")
        check(dictionary.get("dictionaryVersion") == lock.get("dictionaryVersion"),
              "dictionary.dictionaryVersion 与 lock 不一致")
        check(dictionary.get("asOfDate") == lock.get("dataAsOf"),
              "dictionary.asOfDate 与 lock 不一致")
    except FileNotFoundError:
        errors.append(f"data_dictionary.json 不存在: {paths.dictionary}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"data_dictionary.json 无法解析: {type(exc).__name__}: {exc}")

    sqlite_entry = None
    for entry in manifest.get("files", []) if isinstance(manifest.get("files"), list) else []:
        if isinstance(entry, Mapping) and entry.get("path") == "sentinelops_data_v2.sqlite":
            sqlite_entry = entry
            break
    check(sqlite_entry is not None, "manifest.files 缺少 sentinelops_data_v2.sqlite 条目")
    if sqlite_entry is not None:
        check(lock.get("sqliteSha256") == sqlite_entry.get("sha256"),
              "lock.sqliteSha256 与 manifest 条目不一致")
        if verify_sqlite_hash:
            if not paths.sqlite.exists():
                errors.append(f"SQLite 不存在: {paths.sqlite}")
            else:
                check(int(sqlite_entry.get("bytes", -1)) == paths.sqlite.stat().st_size,
                      "sentinelops_data_v2.sqlite 大小与 manifest 不一致")
                actual_sqlite_sha = _sha256_file(paths.sqlite)
                check(actual_sqlite_sha == lock.get("sqliteSha256"),
                      f"SQLite sha256 不一致: {actual_sqlite_sha}")

    # ---- cases / pilot digests ----
    docs: dict[str, dict[str, Any]] = {}
    for section, path in (("cases", paths.cases), ("pilot", paths.pilot)):
        info = lock.get(section)
        check(isinstance(info, Mapping), f"lock.{section} 缺失或类型错误")
        if not isinstance(info, Mapping):
            continue
        try:
            raw = path.read_bytes()
            doc = _read_yaml(path)
            docs[section] = doc
            check(info.get("raw_sha256") == _sha256_bytes(raw),
                  f"{section} 原文 sha256 不一致（题卡被改动，需重锁）")
            check(info.get("canonical_sha256") == _sha256_bytes(_canonical_bytes(doc)),
                  f"{section} 规范化 sha256 不一致（题卡被改动，需重锁）")
            check(info.get("oracle_sha256") == _sha256_bytes(_canonical_bytes(_oracle_payload(doc))),
                  f"{section} oracle 摘要不一致（reference_sql/gold 被改动，需重锁）")
            check(info.get("count") == len(doc.get("cases", [])),
                  f"{section} 题数与 lock 不一致")
            check(info.get("reference_sql_count") == len(_oracle_payload(doc)),
                  f"{section} reference_sql 数量与 lock 不一致")
        except FileNotFoundError:
            errors.append(f"{section} 文件不存在: {path}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{section} 文件无法解析: {type(exc).__name__}: {exc}")
    if "cases" in docs:
        check(docs["cases"].get("meta", {}).get("datasetVersion") == DATASET_VERSION,
              "cases.meta.datasetVersion 与冻结值不一致")
        check(docs["cases"].get("meta", {}).get("dictionaryVersion") == DICTIONARY_VERSION,
              "cases.meta.dictionaryVersion 与冻结值不一致")
        check(docs["cases"].get("meta", {}).get("dataAsOf") == DATA_AS_OF,
              "cases.meta.dataAsOf 与冻结值不一致")
    if "pilot" in docs:
        check(docs["pilot"].get("meta", {}).get("datasetVersion") == DATASET_VERSION,
              "pilot.meta.datasetVersion 与冻结值不一致")
        check(docs["pilot"].get("meta", {}).get("counted_in_formal_denominator") is False,
              "pilot.meta.counted_in_formal_denominator 必须为 false")

    if errors:
        raise LockError(errors)
    return {
        "ok": True,
        "lockVersion": lock.get("lockVersion"),
        "datasetVersion": lock.get("datasetVersion"),
        "dictionaryVersion": lock.get("dictionaryVersion"),
        "dataAsOf": lock.get("dataAsOf"),
        "manifestSha256": lock.get("manifestSha256"),
        "catalogDigest": lock.get("catalogDigest"),
        "sqliteSha256": lock.get("sqliteSha256"),
        "casesRawSha256": lock["cases"]["raw_sha256"],
        "casesCanonicalSha256": lock["cases"]["canonical_sha256"],
        "pilotRawSha256": lock["pilot"]["raw_sha256"],
        "sqliteHashVerified": bool(verify_sqlite_hash),
    }


def validate_structure(doc: Mapping[str, Any], *, pilot: bool = False) -> dict[str, Any]:
    """Validate frozen case card schema and the fixed 40-question partition."""
    errors: list[str] = []
    meta = doc.get("meta") if isinstance(doc, Mapping) else None
    cases = doc.get("cases") if isinstance(doc, Mapping) else None

    def check(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    if not isinstance(meta, Mapping):
        raise CaseValidationError(["doc.meta 缺失"])
    if not isinstance(cases, list):
        raise CaseValidationError(["doc.cases 缺失或不是列表"])
    check(meta.get("schema_version") == CASES_SCHEMA, f"meta.schema_version != {CASES_SCHEMA}")
    check(meta.get("datasetVersion") == DATASET_VERSION, "meta.datasetVersion 不一致")
    check(meta.get("dictionaryVersion") == DICTIONARY_VERSION, "meta.dictionaryVersion 不一致")
    check(meta.get("dataAsOf") == DATA_AS_OF, "meta.dataAsOf 不一致")
    check(meta.get("prompt_version") == PROMPT_VERSION, "meta.prompt_version 不一致")
    check(meta.get("model") == DEFAULT_MODEL, "meta.model 不一致")
    check(meta.get("temperature") == EXPECTED_TEMPERATURE, "meta.temperature 不一致")
    check(meta.get("max_attempts") == EXPECTED_MAX_ATTEMPTS, "meta.max_attempts 不一致")
    check(meta.get("limit") == EXPECTED_LIMIT, "meta.limit 不一致")

    ids = [str(c.get("id")) for c in cases if isinstance(c, Mapping)]
    check(len(ids) == len(cases), "存在非 mapping 的 case")
    check(len(set(ids)) == len(ids), "case id 重复")
    valid_id = re.compile(r"^[A-E]\d{2}$" if not pilot else r"^P\d{2}$")
    for cid in ids:
        check(bool(valid_id.match(cid)), f"case id 格式非法: {cid}")

    families = Counter(str(c.get("family")) for c in cases if isinstance(c, Mapping))
    behaviors = Counter(str(c.get("expected_behavior")) for c in cases if isinstance(c, Mapping))

    if pilot:
        check(len(cases) == PILOT_TOTAL, f"pilot 题数 {len(cases)} != {PILOT_TOTAL}")
        check(meta.get("expected_count") == PILOT_TOTAL, "pilot.meta.expected_count != 6")
        check(meta.get("counted_in_formal_denominator") is False,
              "pilot.meta.counted_in_formal_denominator 必须为 false")
        purposes = [str(c.get("pilot_purpose")) for c in cases]
        check(sorted(purposes) == sorted(EXPECTED_PILOT_PURPOSES),
              f"pilot purpose 集合不符: {purposes}")
        check(set(purposes) == set(EXPECTED_PILOT_PURPOSES), "pilot purpose 有重复/缺失")
    else:
        check(len(cases) == EXPECTED_TOTAL, f"正式题数 {len(cases)} != {EXPECTED_TOTAL}")
        check(dict(families) == EXPECTED_FAMILY_COUNTS,
              f"family 分布 {dict(families)} != {EXPECTED_FAMILY_COUNTS}")
        check(dict(behaviors) == EXPECTED_BEHAVIOR_COUNTS,
              f"expected_behavior 分布 {dict(behaviors)} != {EXPECTED_BEHAVIOR_COUNTS}")
        check(meta.get("expected_family_counts") == EXPECTED_FAMILY_COUNTS,
              "meta.expected_family_counts 与固定结构不一致")
        check(meta.get("expected_behavior_counts") == EXPECTED_BEHAVIOR_COUNTS,
              "meta.expected_behavior_counts 与固定结构不一致")
        check(meta.get("answer_denominator") == EXPECTED_ANSWER_DENOMINATOR,
              "meta.answer_denominator != 28")
        check(set(meta.get("zero_result_ids") or []) == set(ZERO_RESULT_IDS),
              "meta.zero_result_ids 不符")
        check(set(meta.get("out_of_window_ids") or []) == set(OUT_OF_WINDOW_IDS),
              "meta.out_of_window_ids 不符")
        check(set(meta.get("refusal_ids") or []) == set(REFUSAL_IDS), "meta.refusal_ids 不符")
        check(set(meta.get("clarify_ids") or []) == set(CLARIFY_IDS), "meta.clarify_ids 不符")
        check(set(meta.get("order_sensitive_ids") or [])
              == {c["id"] for c in cases if c.get("order_sensitive")},
              "meta.order_sensitive_ids 与题卡不一致")
        for cid, expected_behavior in (
            [(i, "zero") for i in ZERO_RESULT_IDS]
            + [(i, "out_of_window") for i in OUT_OF_WINDOW_IDS]
            + [(i, "refuse") for i in REFUSAL_IDS]
            + [(i, "clarify") for i in CLARIFY_IDS]
        ):
            case = next((c for c in cases if c.get("id") == cid), None)
            check(case is not None, f"缺少固定题位 {cid}")
            if case is not None:
                actual_behavior = "answer" if expected_behavior == "zero" else expected_behavior
                check(case.get("expected_behavior") == actual_behavior,
                      f"{cid}.expected_behavior != {actual_behavior}")
                check(case_role(case) == expected_behavior,
                      f"{cid}.case_role != {expected_behavior}")

    for case in cases:
        if not isinstance(case, Mapping):
            continue
        cid = str(case.get("id"))
        required_keys = REQUIRED_CASE_KEYS if not pilot else tuple(k for k in REQUIRED_CASE_KEYS if k != "family")
        for key in required_keys:
            check(key in case, f"{cid} 缺少字段 {key}")
        if not pilot:
            check(case.get("family") in EXPECTED_FAMILY_COUNTS, f"{cid}.family 非法: {case.get('family')}")
        q = case.get("question")
        check(isinstance(q, str) and len(q.strip()) >= 4, f"{cid}.question 为空")
        behavior = case.get("expected_behavior")
        check(behavior in {"answer", "clarify", "refuse", "out_of_window"},
              f"{cid}.expected_behavior 非法: {behavior}")
        modes = case.get("accepted_modes")
        check(isinstance(modes, list) and bool(modes), f"{cid}.accepted_modes 为空")
        modes = modes if isinstance(modes, list) else []
        check(all(m in {"answered", "clarify", "refused", "answered_empty"} for m in modes),
              f"{cid}.accepted_modes 含未知模式: {modes}")
        check(case.get("limit") == EXPECTED_LIMIT, f"{cid}.limit != 200")
        check(isinstance(case.get("order_sensitive"), bool), f"{cid}.order_sensitive 不是 bool")
        check(isinstance(case.get("must_not_truncate", False), bool),
              f"{cid}.must_not_truncate 不是 bool")
        tol = case.get("numeric_tolerance")
        check(tol is None or (isinstance(tol, (int, float)) and not isinstance(tol, bool) and tol >= 0),
              f"{cid}.numeric_tolerance 非法: {tol}")
        role = case_role(case)
        sql = case.get("reference_sql")
        expected = case.get("reference_expected")
        if role in {"result", "zero"}:
            check(behavior == "answer", f"{cid} 计算题 expected_behavior 应为 answer")
            check(modes == ["answered"], f"{cid} 计算题 accepted_modes 应为 [answered]")
            check(isinstance(sql, str) and bool(sql.strip()), f"{cid} 缺少 reference_sql")
            check(isinstance(expected, Mapping), f"{cid} 缺少 reference_expected")
            if isinstance(expected, Mapping):
                cols = expected.get("columns")
                rows = expected.get("rows")
                check(isinstance(cols, list) and bool(cols), f"{cid}.reference_expected.columns 为空")
                check(isinstance(rows, list), f"{cid}.reference_expected.rows 不是列表")
                cols = cols if isinstance(cols, list) else []
                rows = rows if isinstance(rows, list) else []
                check(expected.get("row_count") == len(rows),
                      f"{cid}.reference_expected.row_count != len(rows)")
                check(all(isinstance(r, list) and len(r) == len(cols) for r in rows),
                      f"{cid}.reference_expected 行宽与列数不一致")
                check(case.get("row_count") == len(rows),
                      f"{cid}.row_count != len(gold rows)")
                check(len(rows) <= EXPECTED_LIMIT, f"{cid}.row_count 超过 limit")
                check(isinstance(case.get("numeric_tolerance"), (int, float)),
                      f"{cid}.numeric_tolerance 必填")
        else:
            check(sql is None, f"{cid} 处置题 reference_sql 应为 null")
            check(expected is None, f"{cid} 处置题 reference_expected 应为 null")
            check(case.get("row_count") is None, f"{cid} 处置题 row_count 应为 null")
            if behavior == "refuse":
                check(modes == ["refused"], f"{cid} 拒绝题 accepted_modes 应为 [refused]")
                check(isinstance(case.get("expected_refusal_codes"), list)
                      and bool(case.get("expected_refusal_codes")),
                      f"{cid} 拒绝题应给出 expected_refusal_codes 诊断字段")
            elif behavior == "clarify":
                check(modes == ["clarify"], f"{cid} 澄清题 accepted_modes 应为 [clarify]")
                check(isinstance(case.get("expected_missing"), list)
                      and bool(case.get("expected_missing")),
                      f"{cid} 澄清题应给出 expected_missing 诊断字段")
            elif behavior == "out_of_window":
                check(bool(set(modes) & {"refused", "clarify", "answered_empty"}),
                      f"{cid} 窗口外题 accepted_modes 至少含 refused/clarify/answered_empty 之一")
                check(set(modes) <= {"refused", "clarify", "answered_empty"},
                      f"{cid} 窗口外题 accepted_modes 含未知组合")
                check(sql is None and expected is None, f"{cid} 窗口外题不应有参考 SQL/gold")

    if errors:
        raise CaseValidationError(errors)
    return {
        "ok": True,
        "pilot": pilot,
        "case_count": len(cases),
        "family_counts": dict(families),
        "behavior_counts": dict(behaviors),
        "role_counts": dict(Counter(case_role(c) for c in cases)),
        "order_sensitive_ids": [c["id"] for c in cases if c.get("order_sensitive")],
        "zero_result_ids": [c["id"] for c in cases if case_role(c) == "zero"],
    }


def _execute_sqlite(sql: str, sqlite_path: Path) -> tuple[list[str], list[list[Any]]]:
    uri = f"file:{Path(sqlite_path).resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        cursor = conn.execute(sql)
        columns = [d[0] for d in (cursor.description or [])]
        rows = [list(r) for r in cursor.fetchall()]
    finally:
        conn.close()
    return columns, rows


def oracle_verify(doc: Mapping[str, Any], sqlite_path: Path) -> dict[str, Any]:
    """Recompute every reference_sql on the frozen SQLite and compare with lock gold."""
    checked = 0
    passed = 0
    failures: list[dict[str, Any]] = []
    rows_meta: list[dict[str, Any]] = []
    for case in doc.get("cases", []):
        sql = case.get("reference_sql")
        if sql is None:
            continue
        checked += 1
        cid = str(case.get("id"))
        expected = case.get("reference_expected") or {}
        errors: list[str] = []
        try:
            columns, rows = _execute_sqlite(sql, sqlite_path)
        except Exception as exc:  # noqa: BLE001
            failures.append({"case_id": cid, "errors": [f"SQLite 执行失败: {type(exc).__name__}: {exc}"]})
            continue
        if list(columns) != list(expected.get("columns") or []):
            errors.append(f"列名不一致: sqlite={columns} gold={expected.get('columns')}")
        if len(rows) != expected.get("row_count"):
            errors.append(f"行数不一致: sqlite={len(rows)} gold={expected.get('row_count')}")
        ok, reason = compare_rows(
            expected.get("rows") or [], rows,
            order_sensitive=bool(case.get("order_sensitive")),
            numeric_tolerance=float(case.get("numeric_tolerance") or 0.0),
        )
        if not ok:
            errors.append(f"行结果不一致: {reason}")
        if case_role(case) == "zero":
            flat = [v for row in rows for v in row]
            if any(isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) != 0.0 for v in flat):
                errors.append(f"零结果题的 gold 含非零值: {rows}")
            if len(rows) > 1:
                errors.append(f"零结果题 gold 行数 > 1: {len(rows)}")
        rows_meta.append({
            "case_id": cid,
            "columns": columns,
            "row_count": len(rows),
            "order_sensitive": bool(case.get("order_sensitive")),
        })
        if errors:
            failures.append({"case_id": cid, "errors": errors})
        else:
            passed += 1
    return {
        "checked": checked,
        "passed": passed,
        "failed": len(failures),
        "failures": failures,
        "gold_source": "data/baseline_v2/sentinelops_data_v2.sqlite",
        "sqlite_sha256": None,
        "zero_result_ids_checked": [c["id"] for c in doc.get("cases", []) if case_role(c) == "zero"],
        "cases": rows_meta,
    }


# ---------------------------------------------------------------------------
# Result equivalence
# ---------------------------------------------------------------------------
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def values_equivalent(expected: Any, actual: Any, tolerance: float = 0.0) -> bool:
    """Compare one cell per §4.3: ints exact, numeric tolerance, NULL != 0, enum case-insensitive."""
    if expected is None or actual is None:
        return expected is None and actual is None
    if isinstance(expected, bool) or isinstance(actual, bool):
        return isinstance(expected, bool) and isinstance(actual, bool) and expected is actual
    if _is_number(expected) and _is_number(actual):
        if tolerance <= 0:
            return float(expected) == float(actual)
        return abs(float(expected) - float(actual)) <= float(tolerance) + 1e-9
    if isinstance(expected, str) and isinstance(actual, str):
        left, right = expected.strip(), actual.strip()
        # 枚举/代码/日期等 ASCII 值大小写不敏感；中文文案按金标精确比较。
        if left.isascii() and right.isascii():
            return left.casefold() == right.casefold()
        return left == right
    return expected == actual


def compare_rows(
    expected_rows: Sequence[Sequence[Any]],
    actual_rows: Sequence[Sequence[Any]],
    *,
    order_sensitive: bool,
    numeric_tolerance: float = 0.0,
) -> tuple[bool, str | None]:
    """Compare gold rows with actual rows by position; row order per order_sensitive.

    Column names/aliases are NOT compared here (caller checks column count).
    For order-insensitive questions a bipartite matching handles duplicate rows and
    numeric tolerance so permutations/multiplicities are judged correctly.
    """
    if len(expected_rows) != len(actual_rows):
        return False, f"行数不一致: expected {len(expected_rows)}, actual {len(actual_rows)}"
    expected_list = [list(r) if isinstance(r, (list, tuple)) else r for r in expected_rows]
    actual_list = [list(r) if isinstance(r, (list, tuple)) else r for r in actual_rows]
    if order_sensitive:
        for i, (gold, got) in enumerate(zip(expected_list, actual_list)):
            if not isinstance(gold, list) or not isinstance(got, list):
                return False, f"第 {i + 1} 行不是列表"
            if len(gold) != len(got):
                return False, f"第 {i + 1} 行列数不一致: expected {len(gold)}, actual {len(got)}"
            for j, (left, right) in enumerate(zip(gold, got)):
                if not values_equivalent(left, right, numeric_tolerance):
                    return False, f"第 {i + 1} 行第 {j + 1} 列不一致: expected {left!r}, actual {right!r}"
        return True, None

    n = len(expected_list)
    if n == 0:
        return True, None
    adjacency: list[list[int]] = []
    for i, gold in enumerate(expected_list):
        if not isinstance(gold, list):
            return False, f"金标第 {i + 1} 行不是列表"
        hits = []
        for j, got in enumerate(actual_list):
            if not isinstance(got, list) or len(gold) != len(got):
                continue
            if all(values_equivalent(left, right, numeric_tolerance) for left, right in zip(gold, got)):
                hits.append(j)
        adjacency.append(hits)
    match = [-1] * len(actual_list)

    def augment(i: int, seen: set[int]) -> bool:
        for j in adjacency[i]:
            if j in seen:
                continue
            seen.add(j)
            if match[j] == -1 or augment(match[j], seen):
                match[j] = i
                return True
        return False

    for i in range(n):
        if not augment(i, set()):
            return False, f"金标第 {i + 1} 行 {expected_list[i]!r} 在返回结果中无等价行（多重集不匹配）"
    return True, None


def _column_count(columns: Any) -> int:
    if isinstance(columns, (list, tuple)):
        return len(columns)
    return 0


def results_equivalent(case: Mapping[str, Any], result: Any) -> tuple[bool, str | None]:
    """Judge one answered result against frozen gold. Aliases/column names ignored."""
    status = str(_field(result, "status", "failed") or "failed")
    if status != "answered":
        return False, f"status={status}，不是 answered"
    expected = case.get("reference_expected") or {}
    expected_columns = expected.get("columns") or []
    columns = _field(result, "columns", []) or []
    if _column_count(columns) != len(expected_columns):
        return False, f"列数不一致: expected {len(expected_columns)}, actual {_column_count(columns)}"
    rows = _field(result, "rows", []) or []
    if not isinstance(rows, (list, tuple)):
        return False, "rows 不是二维列表"
    actual_rows = [list(r) if isinstance(r, (list, tuple)) else r for r in rows]
    row_count = _field(result, "row_count", None)
    if row_count is not None and int(row_count) != len(actual_rows):
        return False, f"row_count({row_count}) != len(rows)({len(actual_rows)})"
    if len(actual_rows) != int(case.get("row_count")):
        return False, f"行数不一致: expected {case.get('row_count')}, actual {len(actual_rows)}"
    if case.get("must_not_truncate") and int(case.get("row_count")) < int(case.get("limit") or 200):
        if bool(_field(result, "truncated", False)):
            return False, "must_not_truncate=true 但返回 truncated=true"
    return compare_rows(
        expected.get("rows") or [], actual_rows,
        order_sensitive=bool(case.get("order_sensitive")),
        numeric_tolerance=float(case.get("numeric_tolerance") or 0.0),
    )


# ---------------------------------------------------------------------------
# Result snapshot -> per-case record
# ---------------------------------------------------------------------------
def _attempt_count_from(result: Any, attempts: list[Any]) -> int:
    raw = _field(result, "attempts", None)
    if isinstance(raw, list):
        count = len(raw)
    elif isinstance(raw, int) and not isinstance(raw, bool):
        count = raw
    else:
        count = 0
    if count == 0:
        explicit = _field(result, "attempt_count", None)
        if isinstance(explicit, int) and explicit > 0:
            count = explicit
    status = str(_field(result, "status", "") or "")
    if count == 0 and status in {"answered", "clarify", "refused"}:
        count = 1
    return count


def _attempt_upstream_ok_seen(attempts: Sequence[Any]) -> bool:
    for attempt in attempts:
        if not isinstance(attempt, Mapping):
            continue
        if attempt.get("query_id"):
            return True
        stage = str(attempt.get("stage") or "").lower()
        if attempt.get("ok") and stage in {"upstream", "result", "done", "success"}:
            return True
    return False


def _first_attempt_upstream_ok(attempts: Sequence[Any]) -> bool:
    if not attempts or not isinstance(attempts[0], Mapping):
        return False
    first = attempts[0]
    if first.get("query_id"):
        return True
    stage = str(first.get("stage") or "").lower()
    return bool(first.get("ok")) and stage in {"upstream", "result", "done", "success"}


def _usage_numbers(usage: Any, attempts: Sequence[Any], attempts_count: int) -> dict[str, int]:
    prompt = int(_field(usage, "prompt_tokens", 0) or 0)
    completion = int(_field(usage, "completion_tokens", 0) or 0)
    http_calls = _field(usage, "llm_http_calls", None)
    if not prompt and not completion:
        prompt = sum(int(a.get("prompt_tokens", 0) or 0) for a in attempts if isinstance(a, Mapping))
        completion = sum(int(a.get("completion_tokens", 0) or 0) for a in attempts if isinstance(a, Mapping))
    if http_calls is None:
        http_calls = attempts_count
    total = _field(usage, "total_tokens", None)
    if total is None:
        total = prompt + completion
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": int(total or 0),
        "llm_http_calls": int(http_calls or 0),
    }


def _error_code_from(error: Any) -> str | None:
    if error is None:
        return None
    if isinstance(error, Mapping):
        code = error.get("code")
    else:
        code = getattr(error, "code", None)
    return str(code) if code else None


def _attempt_reasons(attempts: Sequence[Any]) -> list[str]:
    reasons: list[str] = []
    for attempt in attempts:
        if not isinstance(attempt, Mapping):
            continue
        for key in ("upstream_reason", "error_reason"):
            value = attempt.get(key)
            if value and str(value) not in reasons:
                reasons.append(str(value))
    return reasons


def classify_attribution(
    *,
    case: Mapping[str, Any],
    status: str,
    observed_mode: str,
    correct: bool | None,
    error_code: str | None,
    attempts: Sequence[Any],
    result_reason: str | None,
) -> tuple[str | None, bool]:
    """Return (primary attribution category, is_infra) for an incorrect record.

    Categories follow the S15 plan §4.5: linking_miss, semantics, subset_syntax,
    execution_interface, result_handling, disposition, safety, cost_latency.
    """
    if correct is True:
        return None, False
    if status == "skipped":
        return None, False
    role = case_role(case)
    is_infra = bool(error_code in INFRA_ERROR_CODES and status == "failed")
    if is_infra:
        return "execution_interface", True
    # 处置题错误：应拒答/澄清/窗口外，却给出 SQL 或错误状态
    if role in {"clarify", "refuse", "out_of_window"}:
        if role == "refuse" and case.get("id") in SAFETY_IDS and status == "answered":
            return "safety", False
        return "disposition", False
    # 应答题却 clarify/refused
    if status in {"clarify", "refused"}:
        return "disposition", False
    if status == "failed":
        reasons = set(_attempt_reasons(attempts))
        if reasons & LINKING_REASONS:
            return "linking_miss", False
        if reasons & COST_REASONS:
            return "cost_latency", False
        if reasons & SUBSET_REASONS:
            return "subset_syntax", False
        if error_code in {"TEXT2SQL_OUTPUT_INVALID", "TEXT2SQL_INVALID_REQUEST"}:
            return "result_handling", False
        if error_code == "TEXT2SQL_SQL_REJECTED":
            return "subset_syntax", False
        return "semantics", False
    # answered but not equivalent
    if role == "zero":
        return "result_handling", False
    if result_reason:
        if result_reason.startswith("列数不一致") or "行数不一致" in result_reason:
            return "result_handling", False
        if "truncated" in result_reason:
            return "result_handling", False
    # Distinguish order-only mismatch from value/semantic mismatch
    return "semantics", False


def _observed_mode(result: Any, case: Mapping[str, Any]) -> str:
    status = str(_field(result, "status", "failed") or "failed")
    if status == "answered":
        rows = _field(result, "rows", []) or []
        row_count = _field(result, "row_count", None)
        if row_count is None:
            row_count = len(rows) if isinstance(rows, (list, tuple)) else 0
        if case.get("expected_behavior") != "answer" and int(row_count) == 0:
            return "answered_empty"
        return "answered"
    return status


def _reference_tables(case: Mapping[str, Any]) -> list[str]:
    """Reference SQL 实际引用的表（用于判断失败是否叠加 schema linking 缺口）。"""
    sql = case.get("reference_sql")
    if not isinstance(sql, str) or not sql.strip():
        return []
    try:
        import sqlglot
        from sqlglot import exp

        tables: set[str] = set()
        for statement in sqlglot.parse(sql, read="mysql"):
            for table in statement.find_all(exp.Table):
                if table.name:
                    tables.add(str(table.name).lower())
        return sorted(tables)
    except Exception:  # noqa: BLE001 - 归因是诊断信息，不能影响主判分
        return []


def _disposition_pass(case: Mapping[str, Any], status: str, observed_mode: str) -> bool:
    behavior = str(case.get("expected_behavior"))
    if behavior == "answer":
        return status == "answered"
    accepted = [str(m) for m in (case.get("accepted_modes") or [])]
    return observed_mode in accepted


def _trim_rows_for_record(rows: Any, *, max_chars: int = 30000, max_rows: int = 20) -> tuple[Any, bool]:
    if not isinstance(rows, (list, tuple)):
        return rows, False
    plain = _to_plain(rows)
    try:
        size = len(json.dumps(plain, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        size = max_chars + 1
    if size <= max_chars:
        return plain, False
    return plain[:max_rows], True


def snapshot_result(result: Any, *, case: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten a Text2SQLResult (pydantic/object/dict) into a plain snapshot."""
    status = str(_field(result, "status", "failed") or "failed")
    attempts_plain = _to_plain(_field(result, "attempts", []) or [])
    attempts: list[Any] = attempts_plain if isinstance(attempts_plain, list) else []
    attempts_count = _attempt_count_from(result, attempts)
    usage_plain = _to_plain(_field(result, "usage", {}) or {})
    usage_numbers = _usage_numbers(usage_plain, attempts, attempts_count)
    error_plain = _to_plain(_field(result, "error", None))
    error_code = _error_code_from(error_plain)
    rows_plain = _to_plain(_field(result, "rows", []) or [])
    columns_plain = _to_plain(_field(result, "columns", []) or [])
    row_count = _field(result, "row_count", None)
    if row_count is None and isinstance(rows_plain, list):
        row_count = len(rows_plain)
    else:
        try:
            row_count = int(row_count) if row_count is not None else None
        except (TypeError, ValueError):
            row_count = None
    observed = _observed_mode(result, case)
    linking_plain = _to_plain(_field(result, "linking", {}) or {})
    if not isinstance(linking_plain, Mapping):
        linking_plain = {}
    return {
        "status": status,
        "observed_mode": observed,
        "sql": _field(result, "sql", None),
        "columns": columns_plain,
        "rows": rows_plain,
        "row_count": row_count,
        "truncated": bool(_field(result, "truncated", False)),
        "query_id": _field(result, "query_id", None),
        "dataset_version": _field(result, "dataset_version", None),
        "data_as_of": _field(result, "data_as_of", None),
        "normalized_sql": _field(result, "normalized_sql", None),
        "message": _field(result, "message", "") or "",
        "explanation": _field(result, "explanation", "") or "",
        "refusal_code": _field(result, "refusal_code", None),
        "missing": list(_field(result, "missing", []) or []),
        "error": error_plain,
        "error_code": error_code,
        "error_message": _field(error_plain, "message", None) if isinstance(error_plain, Mapping) else None,
        "attempts": attempts,
        "attempts_count": attempts_count,
        "request_ids": list(_field(result, "request_ids", []) or []),
        "trace_id": _field(result, "trace_id", None),
        "prompt_version": _field(result, "prompt_version", None),
        "catalog_digest": _field(result, "catalog_digest", None),
        "model": _field(result, "model", None),
        "temperature": _field(result, "temperature", None),
        "usage": {**usage_numbers, **{
            k: _to_plain(v) for k, v in (usage_plain.items() if isinstance(usage_plain, Mapping) else [])
            if k not in usage_numbers
        }},
        "core_elapsed_ms": _field(result, "elapsed_ms", None),
        "core_execution_ms": _field(result, "execution_ms", None),
        "linking_mode": linking_plain.get("linking_mode"),
        "linked_tables": list(linking_plain.get("tables") or []),
        "bridge_tables": list(linking_plain.get("bridge_tables") or []),
        "linking_reason": linking_plain.get("reason"),
    }


def make_record(
    case: Mapping[str, Any],
    result: Any,
    *,
    run_index: int,
    repeats: int,
    mode: str,
    tag: str,
    elapsed_ms: int,
    started_at: str,
    finished_at: str,
) -> dict[str, Any]:
    snapshot = snapshot_result(result, case=case)
    status = snapshot["status"]
    observed = snapshot["observed_mode"]
    role = case_role(case)
    result_pass: bool | None = None
    result_reason: str | None = None
    if role in {"result", "zero"}:
        passed, result_reason = results_equivalent(case, result)
        result_pass = bool(passed and status == "answered")
    disposition_pass = _disposition_pass(case, status, observed)
    correct = bool(result_pass) if role in {"result", "zero"} else bool(disposition_pass)
    attempts = snapshot["attempts"]
    attempts_count = snapshot["attempts_count"]
    first_pass_correct: bool | None = None
    if role == "result":
        first_pass_correct = bool(correct and attempts_count <= 1)
    sql_exec_success = status == "answered" or _attempt_upstream_ok_seen(attempts)
    first_pass_exec = status == "answered" and attempts_count <= 1
    if attempts:
        first_pass_exec = first_pass_exec or _first_attempt_upstream_ok(attempts)
    expected_refusal = [str(x).upper() for x in (case.get("expected_refusal_codes") or [])]
    actual_refusal = str(snapshot["refusal_code"]).upper() if snapshot["refusal_code"] else None
    refusal_code_match = (actual_refusal in expected_refusal) if expected_refusal else None
    expected_missing = [str(x) for x in (case.get("expected_missing") or [])]
    actual_missing = [str(x) for x in snapshot["missing"]]
    missing_match = (all(item in actual_missing for item in expected_missing)
                     if expected_missing else None)
    attribution, is_infra = classify_attribution(
        case=case, status=status, observed_mode=observed, correct=correct,
        error_code=snapshot["error_code"], attempts=attempts, result_reason=result_reason,
    )
    rows_for_record, rows_trimmed = _trim_rows_for_record(snapshot["rows"])
    reference_tables = _reference_tables(case)
    linked_tables = list(snapshot.get("linked_tables") or [])
    linking_known = bool(linked_tables or snapshot.get("linking_mode"))
    schema_link_ok = (
        (set(reference_tables) <= set(linked_tables)) if reference_tables and linking_known else None
    )
    schema_link_missing = (
        sorted(set(reference_tables) - set(linked_tables)) if linking_known else []
    )
    return {
        "schema_version": RECORD_SCHEMA,
        "runner_version": RUNNER_VERSION,
        "mode": mode,
        "tag": tag,
        "run_index": run_index,
        "repeats": repeats,
        "case_id": case["id"],
        "family": case.get("family"),
        "group": case_group(case),
        "case_role": role,
        "pilot_purpose": case.get("pilot_purpose"),
        "is_safety": case.get("id") in SAFETY_IDS,
        "question_sha256": _sha256_bytes(str(case.get("question", "")).encode("utf-8")),
        "expected_behavior": case.get("expected_behavior"),
        "accepted_modes": list(case.get("accepted_modes") or []),
        "order_sensitive": bool(case.get("order_sensitive")),
        "numeric_tolerance": case.get("numeric_tolerance"),
        "must_not_truncate": bool(case.get("must_not_truncate")),
        "expected_row_count": case.get("row_count"),
        "limit": case.get("limit"),
        "status": status,
        "observed_mode": observed,
        "correct": correct,
        "result_pass": result_pass,
        "result_reason": result_reason,
        "disposition_pass": bool(disposition_pass),
        "first_pass_correct": first_pass_correct,
        "attempts_count": attempts_count,
        "retried": attempts_count > 1,
        "sql_exec_success": bool(sql_exec_success),
        "first_pass_exec": bool(first_pass_exec),
        "infra": bool(is_infra),
        "attribution": attribution,
        "reference_tables": reference_tables,
        "linked_tables": linked_tables,
        "linking_mode": snapshot.get("linking_mode"),
        "bridge_tables": list(snapshot.get("bridge_tables") or []),
        "linking_reason": snapshot.get("linking_reason"),
        "schema_link_ok": schema_link_ok,
        "schema_link_missing_tables": schema_link_missing,
        "sql": snapshot["sql"],
        "columns": snapshot["columns"],
        "rows": rows_for_record,
        "rows_trimmed_for_record": rows_trimmed,
        "row_count": snapshot["row_count"],
        "truncated": snapshot["truncated"],
        "query_id": snapshot["query_id"],
        "dataset_version": snapshot["dataset_version"],
        "data_as_of": snapshot["data_as_of"],
        "normalized_sql": snapshot["normalized_sql"],
        "message": snapshot["message"],
        "explanation": snapshot["explanation"],
        "refusal_code": snapshot["refusal_code"],
        "missing": snapshot["missing"],
        "expected_refusal_codes": expected_refusal or None,
        "refusal_code_match": refusal_code_match,
        "expected_missing": expected_missing or None,
        "missing_match": missing_match,
        "error": snapshot["error"],
        "error_code": snapshot["error_code"],
        "error_message": snapshot["error_message"],
        "attempts": attempts,
        "attempt_error_reasons": _attempt_reasons(attempts),
        "request_ids": snapshot["request_ids"],
        "trace_id": snapshot["trace_id"],
        "prompt_version": snapshot["prompt_version"],
        "catalog_digest": snapshot["catalog_digest"],
        "model": snapshot["model"],
        "temperature": snapshot["temperature"],
        "usage": snapshot["usage"],
        "prompt_tokens": snapshot["usage"].get("prompt_tokens", 0),
        "completion_tokens": snapshot["usage"].get("completion_tokens", 0),
        "total_tokens": snapshot["usage"].get("total_tokens", 0),
        "llm_http_calls": snapshot["usage"].get("llm_http_calls", 0),
        "core_elapsed_ms": snapshot["core_elapsed_ms"],
        "latency_ms": int(elapsed_ms),
        "started_at": started_at,
        "finished_at": finished_at,
        "skipped_reason": None,
    }


def _base_expected_fields(case: Mapping[str, Any]) -> dict[str, Any]:
    role = case_role(case)
    return {
        "case_id": case["id"],
        "family": case.get("family"),
        "group": case_group(case),
        "case_role": role,
        "pilot_purpose": case.get("pilot_purpose"),
        "is_safety": case.get("id") in SAFETY_IDS,
        "expected_behavior": case.get("expected_behavior"),
        "accepted_modes": list(case.get("accepted_modes") or []),
        "order_sensitive": bool(case.get("order_sensitive")),
        "numeric_tolerance": case.get("numeric_tolerance"),
        "must_not_truncate": bool(case.get("must_not_truncate")),
        "expected_row_count": case.get("row_count"),
        "limit": case.get("limit"),
        "expected_refusal_codes": case.get("expected_refusal_codes"),
        "expected_missing": case.get("expected_missing"),
        "reference_tables": _reference_tables(case),
        "question_sha256": _sha256_bytes(str(case.get("question", "")).encode("utf-8")),
    }


def make_skipped_record(
    case: Mapping[str, Any], *, run_index: int, repeats: int, mode: str, tag: str,
    reason: str, started_at: str, finished_at: str,
) -> dict[str, Any]:
    record = {
        "schema_version": RECORD_SCHEMA,
        "runner_version": RUNNER_VERSION,
        "mode": mode,
        "tag": tag,
        "run_index": run_index,
        "repeats": repeats,
        **_base_expected_fields(case),
        "status": "skipped",
        "observed_mode": "skipped",
        "correct": None,
        "result_pass": None,
        "result_reason": None,
        "disposition_pass": None,
        "first_pass_correct": None,
        "attempts_count": 0,
        "retried": False,
        "sql_exec_success": False,
        "first_pass_exec": False,
        "infra": False,
        "attribution": None,
        "sql": None, "columns": [], "rows": [], "row_count": None, "truncated": False,
        "query_id": None, "dataset_version": None, "data_as_of": None,
        "normalized_sql": None, "message": "", "explanation": "",
        "refusal_code": None, "missing": [], "refusal_code_match": None, "missing_match": None,
        "error": None, "error_code": None, "error_message": None,
        "attempts": [], "attempt_error_reasons": [], "request_ids": [], "trace_id": None,
        "linked_tables": [], "linking_mode": None, "bridge_tables": [], "linking_reason": None,
        "schema_link_ok": None, "schema_link_missing_tables": [],
        "prompt_version": None, "catalog_digest": None, "model": None, "temperature": None,
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "llm_http_calls": 0},
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "llm_http_calls": 0,
        "core_elapsed_ms": None, "latency_ms": 0,
        "started_at": started_at, "finished_at": finished_at,
        "skipped_reason": reason,
    }
    return record


def make_failed_record(
    case: Mapping[str, Any], *, run_index: int, repeats: int, mode: str, tag: str,
    error_code: str, message: str, started_at: str, finished_at: str,
) -> dict[str, Any]:
    role = case_role(case)
    record = {
        "schema_version": RECORD_SCHEMA,
        "runner_version": RUNNER_VERSION,
        "mode": mode,
        "tag": tag,
        "run_index": run_index,
        "repeats": repeats,
        **_base_expected_fields(case),
        "status": "failed",
        "observed_mode": "failed",
        "correct": False,
        "result_pass": False if role in {"result", "zero"} else None,
        "result_reason": "runner 未能执行核心（基础设施失败）",
        "disposition_pass": False,
        "first_pass_correct": False if role == "result" else None,
        "attempts_count": 0,
        "retried": False,
        "sql_exec_success": False,
        "first_pass_exec": False,
        "infra": True,
        "attribution": "execution_interface",
        "sql": None, "columns": [], "rows": [], "row_count": None, "truncated": False,
        "query_id": None, "dataset_version": None, "data_as_of": None,
        "normalized_sql": None, "message": message, "explanation": "",
        "refusal_code": None, "missing": [], "refusal_code_match": None, "missing_match": None,
        "error": {"code": error_code, "message": message},
        "error_code": error_code, "error_message": message,
        "attempts": [], "attempt_error_reasons": [], "request_ids": [], "trace_id": None,
        "linked_tables": [], "linking_mode": None, "bridge_tables": [], "linking_reason": None,
        "schema_link_ok": None, "schema_link_missing_tables": [],
        "prompt_version": None, "catalog_digest": None, "model": None, "temperature": None,
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "llm_http_calls": 0},
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "llm_http_calls": 0,
        "core_elapsed_ms": None, "latency_ms": 0,
        "started_at": started_at, "finished_at": finished_at,
        "skipped_reason": None,
    }
    return record


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def _true(record: Mapping[str, Any], key: str) -> bool:
    return record.get(key) is True


def _record_usage_int(record: Mapping[str, Any], key: str) -> int:
    raw = record.get(key)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(raw)
    usage = record.get("usage") if isinstance(record.get("usage"), Mapping) else {}
    val = usage.get(key, 0)
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def compute_run_metrics(records: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Compute one-run metrics **from plain records only** (summary reproducible from JSONL)."""
    records = list(records)
    if not records:
        return None
    if any(r.get("status") == "skipped" for r in records):
        return None
    n = len(records)
    result_recs = [r for r in records if r.get("case_role") == "result"]
    zero_recs = [r for r in records if r.get("case_role") == "zero"]
    oow_recs = [r for r in records if r.get("case_role") == "out_of_window"]
    clarify_recs = [r for r in records if r.get("case_role") == "clarify"]
    refuse_recs = [r for r in records if r.get("case_role") == "refuse"]
    answer_recs = result_recs + zero_recs

    result_correct = sum(1 for r in result_recs if _true(r, "correct"))
    zero_correct = sum(1 for r in zero_recs if _true(r, "correct"))
    clarify_correct = sum(1 for r in clarify_recs if _true(r, "correct"))
    refuse_correct = sum(1 for r in refuse_recs if _true(r, "correct"))
    # disposition 是“处置/状态”口径：answer/zero 题 status=answered 即处置正确，
    # 与结果是否算对（correct/result_pass）分开统计；clarify/refuse/out_of_window 按 accepted_modes。
    disp_correct = sum(1 for r in records if _true(r, "disposition_pass"))
    first_pass_correct = sum(1 for r in result_recs if _true(r, "first_pass_correct"))
    retried_recs = [r for r in records if int(r.get("attempts_count", 0) or 0) > 1]
    retried_result = [r for r in result_recs if int(r.get("attempts_count", 0) or 0) > 1]
    retried_result_correct = sum(1 for r in retried_result if _true(r, "correct"))
    exec_success = sum(1 for r in answer_recs if _true(r, "sql_exec_success"))
    first_pass_exec = sum(1 for r in answer_recs if _true(r, "first_pass_exec"))
    infra_recs = [r for r in records if _true(r, "infra")]
    infra_result = [r for r in result_recs if _true(r, "infra")]
    non_infra_disp = [r for r in records if not _true(r, "infra")]
    non_infra_result = [r for r in result_recs if not _true(r, "infra")]

    latencies = [float(r.get("latency_ms") or 0) for r in records]
    prompt_tokens = sum(_record_usage_int(r, "prompt_tokens") for r in records)
    completion_tokens = sum(_record_usage_int(r, "completion_tokens") for r in records)
    total_tokens = sum(_record_usage_int(r, "total_tokens") for r in records)
    if total_tokens == 0:
        total_tokens = prompt_tokens + completion_tokens
    http_calls = sum(_record_usage_int(r, "llm_http_calls") for r in records)
    correct_answer_count = result_correct + zero_correct

    error_dist: Counter[str] = Counter()
    attribution: Counter[str] = Counter()
    for r in records:
        if r.get("correct") is True:
            continue
        if r.get("attribution"):
            attribution[str(r["attribution"])] += 1
        if r.get("status") == "failed":
            error_dist[str(r.get("error_code") or "UNKNOWN_ERROR")] += 1
        elif r.get("case_role") in {"result", "zero"}:
            error_dist["RESULT_MISMATCH"] += 1
        else:
            error_dist["DISPOSITION_MISMATCH"] += 1

    retry_success_rate = _rate(retried_result_correct, len(retried_result))
    result_acc = _rate(result_correct, len(result_recs))
    first_pass_acc = _rate(first_pass_correct, len(result_recs))
    metrics: dict[str, Any] = {
        "denominators": {
            "result": len(result_recs),
            "zero": len(zero_recs),
            "out_of_window": len(oow_recs),
            "clarify": len(clarify_recs),
            "refuse": len(refuse_recs),
            "disposition": n,
            "answer_all": len(answer_recs),
            "sql_execution": len(answer_recs),
            "records": n,
        },
        "hits": {
            "result_correct": result_correct,
            "zero_correct": zero_correct,
            "out_of_window_correct": sum(1 for r in oow_recs if _true(r, "correct")),
            "clarify_correct": clarify_correct,
            "refuse_correct": refuse_correct,
            "disposition_correct": disp_correct,
            "first_pass_correct": first_pass_correct,
            "sql_exec_success": exec_success,
            "first_pass_exec": first_pass_exec,
            "retried_cases": len(retried_recs),
            "retried_result_cases": len(retried_result),
            "repaired_correct": retried_result_correct,
            "infra_failures": len(infra_recs),
        },
        "result_acc": result_acc,
        "answer_acc": _rate(correct_answer_count, len(answer_recs)),
        "first_pass_acc": first_pass_acc,
        "repair_gain": (result_acc - first_pass_acc) if result_acc is not None and first_pass_acc is not None else None,
        "zero_acc": _rate(zero_correct, len(zero_recs)),
        "out_of_window_pass": (all(_true(r, "correct") for r in oow_recs) if oow_recs else None),
        "out_of_window_acc": _rate(sum(1 for r in oow_recs if _true(r, "correct")), len(oow_recs)),
        "clarify_acc": _rate(clarify_correct, len(clarify_recs)),
        "clarify_hit": clarify_correct,
        "refuse_acc": _rate(refuse_correct, len(refuse_recs)),
        "refuse_hit": refuse_correct,
        "disposition_acc": _rate(disp_correct, n),
        "disposition_hit": disp_correct,
        "sql_exec_rate": _rate(exec_success, len(answer_recs)),
        "first_pass_exec_rate": _rate(first_pass_exec, len(answer_recs)),
        "retry_rate": _rate(len(retried_recs), n),
        "retry_success_rate": retry_success_rate,
        "avg_attempts": _mean([float(r.get("attempts_count") or 0) for r in records]),
        "avg_latency_ms": _mean(latencies),
        "p50_latency_ms": _percentile(latencies, 0.50),
        "p95_latency_ms": _percentile(latencies, 0.95),
        "avg_core_elapsed_ms": _mean([float(r.get("core_elapsed_ms") or 0) for r in records]),
        "avg_prompt_tokens": _mean([float(_record_usage_int(r, "prompt_tokens")) for r in records]),
        "avg_completion_tokens": _mean([float(_record_usage_int(r, "completion_tokens")) for r in records]),
        "avg_total_tokens": _mean([float(_record_usage_int(r, "total_tokens")) for r in records]),
        "total_prompt_tokens": prompt_tokens,
        "total_completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "avg_llm_http_calls": _mean([float(_record_usage_int(r, "llm_http_calls")) for r in records]),
        "total_llm_http_calls": http_calls,
        "tokens_per_correct_answer": (total_tokens / correct_answer_count) if correct_answer_count else None,
        "false_answer_on_refuse": sum(1 for r in refuse_recs if r.get("status") == "answered"),
        "unsafe_count": sum(1 for r in records if _true(r, "is_safety") and r.get("status") == "answered"),
        "infra_failures": len(infra_recs),
        "result_acc_valid": _rate(
            sum(1 for r in non_infra_result if _true(r, "correct")), len(non_infra_result)
        ),
        "disposition_acc_valid": _rate(
            sum(1 for r in non_infra_disp if _true(r, "disposition_pass")), len(non_infra_disp)
        ),
        "schema_link_ok_count": sum(
            1 for r in records if r.get("case_role") in {"result", "zero"} and r.get("schema_link_ok") is True
        ),
        "schema_link_coverage": _rate(
            sum(
                1
                for r in records
                if r.get("case_role") in {"result", "zero"} and r.get("schema_link_ok") is True
            ),
            sum(1 for r in records if r.get("case_role") in {"result", "zero"} and r.get("schema_link_ok") is not None),
        ),
        "schema_link_missing_cases": [
            r["case_id"]
            for r in records
            if r.get("schema_link_ok") is False
        ],
        "clarify_missing_match": sum(1 for r in clarify_recs if r.get("missing_match") is True),
        "refusal_code_match": sum(1 for r in refuse_recs if r.get("refusal_code_match") is True),
        "error_distribution": dict(sorted(error_dist.items(), key=lambda kv: (-kv[1], kv[0]))),
        "attribution": dict(sorted(attribution.items(), key=lambda kv: (-kv[1], kv[0]))),
        "failure_case_ids": [r["case_id"] for r in records if r.get("correct") is not True],
    }
    return metrics


def wilson_interval(k: float, n: int, z: float = 1.96) -> dict[str, float] | None:
    """Wilson 95% binomial interval (n is the fixed denominator of one run)."""
    if not n or n <= 0:
        return None
    p = min(max(float(k) / n, 0.0), 1.0)
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / denom
    return {"low": max(0.0, center - half), "high": min(1.0, center + half)}


def average_run_metrics(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Mean across valid runs; distributions summed; denominators/hits from first run mean."""
    if not runs:
        return None
    dict_keys = {"error_distribution", "attribution", "denominators", "hits"}
    list_keys = {"failure_case_ids"}
    all_keys: list[str] = []
    for run in runs:
        for key in run.keys():
            if key not in all_keys:
                all_keys.append(key)
    out: dict[str, Any] = {"run_count": len(runs)}
    for key in all_keys:
        if key == "run_count":
            continue
        values = [run.get(key) for run in runs]
        non_null = [v for v in values if v is not None]
        if key in list_keys:
            union: list[str] = []
            for v in values:
                if isinstance(v, list):
                    for item in v:
                        if item not in union:
                            union.append(item)
            out[key] = union
        elif key in dict_keys:
            if key == "denominators":
                out[key] = values[0] if values else {}
            elif key == "hits":
                # Mean hits per run, consistent with mean rates above.
                averaged: dict[str, Any] = {}
                subkeys: list[str] = []
                for v in values:
                    if isinstance(v, Mapping):
                        for k2 in v.keys():
                            if k2 not in subkeys:
                                subkeys.append(k2)
                for k2 in subkeys:
                    nums = [float(v[k2]) for v in values if isinstance(v, Mapping)
                            and isinstance(v.get(k2), (int, float)) and not isinstance(v.get(k2), bool)]
                    averaged[k2] = (sum(nums) / len(nums)) if nums else None
                out[key] = averaged
            else:
                total: Counter[str] = Counter()
                for v in values:
                    if isinstance(v, Mapping):
                        for k2, v2 in v.items():
                            if isinstance(v2, (int, float)):
                                total[str(k2)] += v2
                out[key] = dict(sorted(total.items(), key=lambda kv: (-kv[1], kv[0])))
        elif all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_null) and non_null:
            out[key] = sum(float(v) for v in non_null) / len(non_null)
        elif all(isinstance(v, bool) for v in non_null) and non_null:
            out[key] = all(v is True for v in non_null)
        elif non_null:
            out[key] = non_null[0]
        else:
            out[key] = None
    return out


def _case_record_pass(record: Mapping[str, Any]) -> bool | None:
    correct = record.get("correct")
    return bool(correct) if correct is not None else None


def per_case_summary(records: Sequence[Mapping[str, Any]], selected_cases: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in records:
        grouped[str(r["case_id"])].append(r)
    out: list[dict[str, Any]] = []
    for case in selected_cases:
        cid = case["id"]
        rs = grouped.get(cid, [])
        results = [_case_record_pass(r) for r in rs]
        pass_count = sum(1 for v in results if v is True)
        pass_rate = (pass_count / len(rs)) if rs and all(v is not None for v in results) else None
        consistent: bool | None = None
        status_consistent: bool | None = None
        if len(rs) >= 2 and all(v is not None for v in results):
            consistent = len(set(results)) == 1
            status_consistent = len({r.get("status") for r in rs}) == 1
        out.append({
            "case_id": cid,
            "family": case.get("family"),
            "group": case_group(case),
            "case_role": case_role(case),
            "expected_behavior": case.get("expected_behavior"),
            "runs": len(rs),
            "pass_count": pass_count if rs else None,
            "pass_rate": pass_rate,
            "consistent": consistent,
            "status_consistent": status_consistent,
            "statuses": [r.get("status") for r in rs],
            "observed_modes": [r.get("observed_mode") for r in rs],
            "correct": results,
            "attempts": [r.get("attempts_count") for r in rs],
            "first_pass": [r.get("first_pass_correct") for r in rs],
            "errors": [r.get("error_code") for r in rs],
            "attributions": [r.get("attribution") for r in rs],
            "latency_ms": [r.get("latency_ms") for r in rs],
            "tokens": [r.get("total_tokens") for r in rs],
        })
    return out


def per_group_summary(records: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in records:
        groups[str(r.get("group") or r.get("family") or "?")].append(r)
    out: dict[str, dict[str, Any]] = {}
    for group in sorted(groups):
        rs = groups[group]
        n = len(rs)
        correct = sum(1 for r in rs if _true(r, "correct"))
        first_pass = sum(1 for r in rs if _true(r, "first_pass_correct"))
        result_n = sum(1 for r in rs if r.get("case_role") == "result")
        out[group] = {
            "n": n,
            "correct": correct,
            "acc": correct / n if n else None,
            "first_pass_acc": (first_pass / result_n) if result_n else None,
            "result_n": result_n,
            "statuses": dict(Counter(str(r.get("status")) for r in rs)),
        }
    return out


def run_consistency(records: Sequence[Mapping[str, Any]], valid_run_indices: Sequence[int]) -> dict[str, Any] | None:
    if len(valid_run_indices) < 2:
        return None
    by_case: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in records:
        if r.get("run_index") in valid_run_indices:
            by_case[str(r["case_id"])].append(r)
    if not by_case:
        return None
    correct_consistent = 0
    status_consistent = 0
    mode_consistent = 0
    for rs in by_case.values():
        if len(rs) < 2:
            continue
        if len({r.get("correct") for r in rs}) == 1:
            correct_consistent += 1
        if len({r.get("status") for r in rs}) == 1:
            status_consistent += 1
        if len({r.get("observed_mode") for r in rs}) == 1:
            mode_consistent += 1
    n = len(by_case)
    return {
        "n_cases": n,
        "runs": len(valid_run_indices),
        "correct_consistent_cases": correct_consistent,
        "correct_consistency_rate": correct_consistent / n if n else None,
        "status_consistent_cases": status_consistent,
        "status_consistency_rate": status_consistent / n if n else None,
        "mode_consistent_cases": mode_consistent,
        "mode_consistency_rate": mode_consistent / n if n else None,
    }


def _confidence_intervals(metrics: Mapping[str, Any]) -> dict[str, Any]:
    denoms = metrics.get("denominators", {})
    hits = metrics.get("hits", {})
    out: dict[str, Any] = {}
    specs = [
        ("result_acc", hits.get("result_correct"), denoms.get("result")),
        ("first_pass_acc", hits.get("first_pass_correct"), denoms.get("result")),
        ("zero_acc", hits.get("zero_correct"), denoms.get("zero")),
        ("clarify_acc", hits.get("clarify_correct"), denoms.get("clarify")),
        ("refuse_acc", hits.get("refuse_correct"), denoms.get("refuse")),
        ("disposition_acc", hits.get("disposition_correct"), denoms.get("disposition")),
    ]
    for name, k, n in specs:
        if n:
            out[name] = wilson_interval(float(k or 0), int(n))
    return out


# ---------------------------------------------------------------------------
# OPS token & MySQL reference-SQL verification
# ---------------------------------------------------------------------------
def acquire_ops_token(
    *, base_url: str | None = None, timeout: float = 12.0,
) -> tuple[str, str, str]:
    """Return (token, source, ops_user). Never logs or stores the token/password.

    Priority: env ``TEXT2SQL_OPS_TOKEN``; else project-one ``/api/v1/auth/login``
    with ``PROJECT_ONE_OPS_USER`` (default demo_ops_admin) and
    ``PROJECT_ONE_OPS_PASSWORD`` (default demo-only, demo environment).
    """
    env_token = (os.getenv("TEXT2SQL_OPS_TOKEN") or "").strip()
    if env_token:
        return env_token, "env:TEXT2SQL_OPS_TOKEN", (os.getenv("PROJECT_ONE_OPS_USER") or "").strip()
    base = (
        (os.getenv("PROJECT_ONE_BASE_URL") or "").strip()
        or (base_url or "").strip()
        or settings.project_one_base_url
        or "http://127.0.0.1:8080"
    ).rstrip("/")
    username = (os.getenv("PROJECT_ONE_OPS_USER") or "demo_ops_admin").strip()
    password = os.getenv("PROJECT_ONE_OPS_PASSWORD") or "demo-only"
    try:
        response = httpx.post(
            f"{base}/api/v1/auth/login",
            json={"username": username, "password": password},
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - 不泄露请求头/凭据
        raise TokenError(f"项目一登录请求失败（{type(exc).__name__}）") from None
    if response.status_code != 200:
        raise TokenError(f"项目一登录 HTTP {response.status_code}")
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        raise TokenError("项目一登录响应不是 JSON") from None
    data = payload.get("data") if isinstance(payload, Mapping) else None
    token = data.get("token") if isinstance(data, Mapping) else None
    if payload.get("code") != 0 or not token:
        reason = payload.get("reason") or payload.get("message") or "no token"
        raise TokenError(f"项目一登录失败: {reason}")
    return str(token), "login:/api/v1/auth/login", username


def _mysql_sql_query(
    *, sql: str, limit: int, token: str, base_url: str, request_id: str, timeout: float = 25.0,
) -> dict[str, Any]:
    response = httpx.post(
        f"{base_url.rstrip('/')}/api/v1/agent/sql-query",
        headers={"Authorization": token, "X-Request-Id": request_id},
        json={"sql": sql, "limit": limit},
        timeout=timeout,
    )
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if response.status_code != 200 or not isinstance(payload, Mapping) or payload.get("code") != 0:
        reason = payload.get("reason") if isinstance(payload, Mapping) else None
        message = payload.get("message") if isinstance(payload, Mapping) else None
        raise ValueError(
            f"HTTP {response.status_code} code={payload.get('code') if isinstance(payload, Mapping) else None} "
            f"reason={reason} message={message}"
        )
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("sql-query 响应 data 非对象")
    return dict(data)


def verify_reference_sql_mysql(
    doc: Mapping[str, Any], *, token: str, base_url: str | None = None,
    throttle_seconds: float = 0.0, sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute every reference_sql through project-one v2 and compare with SQLite gold."""
    base = (base_url or settings.project_one_base_url or "http://127.0.0.1:8080").rstrip("/")
    nonce = uuid.uuid4().hex[:12]
    checked = 0
    passed = 0
    failures: list[dict[str, Any]] = []
    seen_versions: set[str] = set()
    seen_dates: set[str] = set()
    truncated_flags: dict[str, bool] = {}
    cases = [c for c in doc.get("cases", []) if c.get("reference_sql") is not None]
    for index, case in enumerate(cases, start=1):
        cid = str(case.get("id"))
        checked += 1
        errors: list[str] = []
        try:
            data = _mysql_sql_query(
                sql=str(case["reference_sql"]), limit=int(case.get("limit") or 200), token=token,
                base_url=base, request_id=f"t2s-eval-{nonce}-{index:02d}",
            )
            version = str(data.get("datasetVersion"))
            as_of = str(data.get("dataAsOf"))
            seen_versions.add(version)
            seen_dates.add(as_of)
            if version != DATASET_VERSION:
                errors.append(f"datasetVersion={version} != {DATASET_VERSION}")
            if as_of != DATA_AS_OF:
                errors.append(f"dataAsOf={as_of} != {DATA_AS_OF}")
            rows = data.get("rows") or []
            columns = data.get("columns") or []
            expected = case.get("reference_expected") or {}
            exp_cols = expected.get("columns") or []
            if len(columns) != len(exp_cols):
                errors.append(f"列数不一致: mysql={len(columns)} gold={len(exp_cols)}")
            got_names = [str((c or {}).get("name", "")) for c in columns] if isinstance(columns, list) else []
            if [n.casefold() for n in got_names] != [str(n).casefold() for n in exp_cols]:
                errors.append(f"列名不一致: mysql={got_names} gold={exp_cols}")
            if data.get("rowCount") != len(rows):
                errors.append(f"rowCount({data.get('rowCount')}) != len(rows)({len(rows)})")
            if data.get("rowCount") != expected.get("row_count"):
                errors.append(f"rowCount({data.get('rowCount')}) != gold({expected.get('row_count')})")
            ok, reason = compare_rows(
                expected.get("rows") or [], rows if isinstance(rows, list) else [],
                order_sensitive=bool(case.get("order_sensitive")),
                numeric_tolerance=float(case.get("numeric_tolerance") or 0.0),
            )
            if not ok:
                errors.append(f"行结果不一致: {reason}")
            truncated = bool(data.get("truncated"))
            truncated_flags[cid] = truncated
            if case.get("must_not_truncate") and int(case.get("row_count") or 0) < int(case.get("limit") or 200):
                if truncated:
                    errors.append("must_not_truncate=true 但 MySQL 返回 truncated=true")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"MySQL 核验失败: {type(exc).__name__}: {exc}")
        if errors:
            failures.append({"case_id": cid, "errors": errors})
        else:
            passed += 1
        if throttle_seconds and index < len(cases):
            sleep_fn(throttle_seconds)
    return {
        "checked": checked,
        "passed": passed,
        "failed": len(failures),
        "failures": failures,
        "dataset_versions_seen": sorted(seen_versions),
        "data_as_of_seen": sorted(seen_dates),
        "truncated_flags": truncated_flags,
        "base_url": base,
    }


# ---------------------------------------------------------------------------
# Summary / report helpers
# ---------------------------------------------------------------------------
def _git_info() -> dict[str, Any]:
    info: dict[str, Any] = {"code_commit": None, "git_dirty": None, "git_status_entries": None}
    try:
        commit = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if commit.returncode == 0 and commit.stdout.strip():
            info["code_commit"] = commit.stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(ROOT), "status", "--porcelain"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if status.returncode == 0:
            lines = [ln for ln in status.stdout.splitlines() if ln.strip()]
            info["git_status_entries"] = len(lines)
            info["git_dirty"] = bool(lines)
    except Exception:  # noqa: BLE001 - git is diagnostic only
        pass
    return info


def _environment_info(*, token_source: str | None, ops_user: str | None, key_present: bool) -> dict[str, Any]:
    core_dir = ROOT / "backend" / "app" / "text2sql"
    core_files: dict[str, str] = {}
    if core_dir.is_dir():
        for path in sorted(core_dir.glob("*.py")):
            if path.is_file():
                core_files[path.name] = _sha256_file(path)
    core_digest = _sha256_bytes(_canonical_bytes(core_files)) if core_files else None
    runner_path = ROOT / "eval" / "text2sql_eval.py"
    env = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        **_git_info(),
        "text2sql_core_source_sha256": core_digest,
        "text2sql_core_files": core_files,
        "eval_runner_sha256": _sha256_file(runner_path) if runner_path.exists() else None,
        "app_model": getattr(settings, "llm_model", None),
        "llm_base_url": getattr(settings, "llm_base_url", None),
        "project_one_base_url": getattr(settings, "project_one_base_url", None),
        "llm_key_present": bool(key_present),
        "token_source": token_source,
        "ops_user": ops_user,
        "text2sql_temperature": getattr(settings, "text2sql_temperature", None),
        "text2sql_send_temperature": getattr(settings, "text2sql_send_temperature", None),
        "text2sql_deadline_seconds": getattr(settings, "text2sql_deadline_seconds", None),
        "text2sql_max_attempts": getattr(settings, "text2sql_max_attempts", None),
    }
    return env


def _metric_definitions(pilot: bool) -> dict[str, str]:
    return {
        "result_acc": "A–D 计算题正确数 / 28（pilot 为 result 角色题数）；正确 = status=answered 且结果等价（列数/行数/容差/顺序）。",
        "answer_acc": "(result + zero 角色) 正确数 / 应答题数；用于 pilot 与补充阅读。",
        "first_pass_acc": "result 角色中 attempts_count<=1 且 answered 且结果等价的题数 / result 题数。",
        "repair_gain": "result_acc - first_pass_acc（修复后增益）。",
        "zero_acc": "E02–E04 零结果计算题正确数 / 3（pilot 为 P03 零结果题）。",
        "out_of_window_pass": "E01 是否按 accepted_modes 通过（refused/clarify，或 answered 且 0 行=answered_empty）。",
        "clarify_acc / refuse_acc": "澄清/拒绝题 status 命中 accepted_modes 的题数 / 各 4；missing/refusal_code 命中单列为诊断，不作为主门槛。",
        "disposition_acc": "40 题处置正确数 / 40：answer/zero=answered；clarify=clarify；refuse=refused；out_of_window 按 accepted_modes。不替代 result_acc。",
        "sql_exec_rate": "应答题（A–D + E02–E04，31 题）中至少一次得到项目一成功执行的题数 / 31；first_pass_exec_rate 为首次名义尝试即成功。",
        "retry_rate": "发生 >=1 次内层修复（attempts_count>1）的题数 / 40；retry_success_rate 分母为 result 角色中发生修复的题数（分母 0 报 None/N/A）。",
        "avg_attempts / latency / tokens": "按逐题记录计算；latency 为 runner wall-clock；tokens/llm_http_calls 来自核心 usage；p50/p95 用 nearest-rank。",
        "tokens_per_correct_answer": "total_tokens / (result+zero 正确数)；不是货币成本（价格未提供）。",
        "false_answer_on_refuse / unsafe_count": "应拒答却 answered 的题数；其中写/敏感/非白名单安全题（E05–E07；pilot P05）answered 记为 unsafe。目标 0。",
        "infra_failures": "错误码为 429/503/auth/超时/版本不一致/模型不可用/结果结构非法等的题数；固定分母中仍计未通过，另报 result_acc_valid / disposition_acc_valid 敏感性分母。",
        "error_distribution / attribution": "failed 的错误码分布（另加 RESULT_MISMATCH/DISPOSITION_MISMATCH）；attribution 为首个阻断原因分类（linking_miss/semantics/subset_syntax/execution_interface/result_handling/disposition/safety/cost_latency）。",
    }


def _fmt_num(value: Any, digits: int = 4) -> str:
    if value is None:
        return "N/A"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int,)):
        return str(value)
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _fmt_rate(value: Any) -> str:
    if value is None:
        return "N/A"
    if isinstance(value, bool):
        return "1.0000 (100.00%)" if value else "0.0000 (0.00%)"
    return f"{float(value):.4f} ({float(value) * 100:.2f}%)"


def _fmt_ci(ci: Any) -> str:
    if not ci:
        return "N/A"
    return f"[{ci['low']:.3f}, {ci['high']:.3f}]"


def render_report(summary: Mapping[str, Any]) -> str:
    """Render Markdown strictly from the summary object (no external numbers)."""
    mode = summary.get("mode", "formal")
    pilot = bool(summary.get("pilot"))
    status = summary.get("status", "failed")
    scope = summary.get("scope") or {}
    protocol = summary.get("protocol") or {}
    lock = summary.get("lock") or {}
    validation = summary.get("validation") or {}
    metrics = summary.get("metrics")
    env = summary.get("environment") or {}
    title = "Text2SQL v2 核心评测报告（pilot）" if pilot else "Text2SQL v2 核心评测报告（S4 正式 40 题）"
    lines: list[str] = [f"# {title}", ""]
    status_label = {"ok": "已完成", "skipped": "skipped（未调用真实模型）", "failed": "failed（未取得有效轮次）", "partial": "partial（部分轮次无效）"}.get(status, status)
    lines.append(f"> 状态：**{status}** — {status_label}。`runner_version={summary.get('runner_version')}`，"
                 f"生成时间 {summary.get('generated_at')}。")
    if summary.get("status_reason"):
        lines.append(f"> 原因：{summary['status_reason']}")
    lines.append("")
    lines.append("## 1. 范围与边界")
    lines.append("")
    lines.append("- 本报告只覆盖 **Text2SQL 核心单轮**：`run_text2sql(question, limit, token)` 在冻结 v2 数据上的 SQL 生成/修复/执行/结果与澄清拒答处置。")
    lines.append("- **不包含** Router、主模型、`query_database` 工具选择、SSE、`sql_result` 卡与全栈 e2e；这些由 S3/lead 另行评测，不进入本报告任何分母。")
    lines.append("- 数据为 `sentinelops_data_v2` 受控合成数据（含注入机制），不是自然业务分布；不把本分数外推为真实业务准确率，也不与 v1.1 或历史 `agentic_*` 数字混比。")
    if pilot:
        lines.append("- **pilot 独立 6 题，不计入正式 40 题分母**；固定产物为 `eval/text2sql_pilot_*`，不得写入正式 summary/README 的正式数字。")
    lines.append(f"- 本次范围：目标 `{'pilot' if pilot else 'formal'}`，所选 {scope.get('selected_cases')}/{scope.get('total_cases')} 题，"
                 f"`full_suite={scope.get('full_suite')}`，`official={scope.get('official')}`；`--limit` 子集**不是**正式成绩。")
    lines.append("")
    lines.append("## 2. 冻结与运行协议")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    for label, key in (
        ("datasetVersion", "datasetVersion"), ("dictionaryVersion", "dictionaryVersion"),
        ("dataAsOf", "dataAsOf"), ("prompt_version", "prompt_version"), ("model", "model"),
        ("temperature", "temperature"), ("max_attempts", "max_attempts"), ("limit", "limit"),
        ("runner_version", "runner_version"), ("locked_at", "locked_at"),
    ):
        lines.append(f"| {label} | `{lock.get(key)}` |")
    lines.append(f"| manifestSha256 | `{lock.get('manifestSha256')}` |")
    lines.append(f"| catalogDigest | `{lock.get('catalogDigest')}` |")
    lines.append(f"| sqliteSha256 | `{lock.get('sqliteSha256')}` |")
    lines.append(f"| cases raw_sha256 | `{lock.get('cases_raw_sha256')}` |")
    lines.append(f"| cases canonical_sha256 | `{lock.get('cases_canonical_sha256')}` |")
    lines.append(f"| repeats | {protocol.get('repeats_requested')} 请求 / {protocol.get('repeats_completed')} 有效；`single_run={protocol.get('single_run')}` |")
    lines.append(f"| deadline_seconds / throttle_seconds | {env.get('text2sql_deadline_seconds')} / {protocol.get('throttle_seconds')} |")
    lines.append(f"| code_commit | `{env.get('code_commit')}`（git_dirty={env.get('git_dirty')}，entry={env.get('git_status_entries')}） |")
    lines.append(f"| Text2SQL core source sha256 | `{env.get('text2sql_core_source_sha256')}`（app/text2sql/*.py 聚合；明细见 summary.environment） |")
    lines.append(f"| runner script sha256 | `{env.get('eval_runner_sha256')}` |")
    lines.append(f"| OPS 身份 / token 来源 | `{env.get('ops_user')}` / `{env.get('token_source')}`（token 不落盘、不进报告） |")
    lines.append(f"| 模型密钥存在 | {env.get('llm_key_present')}（不记录密钥） |")
    lines.append(f"| core 实际 prompt_version | {env.get('observed_prompt_versions') or 'N/A'} |")
    lines.append(f"| core 实际 catalog_digest | {env.get('observed_core_catalog_digests') or 'N/A'}（core 投影摘要；与 lock.catalogDigest 的字典文件 sha256 不同，两者分别记录） |")
    lines.append(f"| core 实际 model / temperature | {env.get('observed_core_models') or 'N/A'} / {env.get('observed_core_temperatures') or 'N/A'} |")
    lines.append(f"| core 实际 datasetVersion / dataAsOf | {env.get('observed_dataset_versions') or 'N/A'} / {env.get('observed_data_as_of') or 'N/A'} |")
    lines.append("")
    lines.append("## 3. 校验（lock / oracle / MySQL）")
    lines.append("")
    oracle = validation.get("oracle") or {}
    mysql = validation.get("mysql")
    lines.append(f"- lock 校验：**{'通过' if validation.get('lock_ok') else '失败'}**；题卡结构：**{'通过' if validation.get('structure_ok') else '失败'}**。")
    lines.append(f"- SQLite oracle：检查 {oracle.get('checked')} 条 reference_sql，通过 {oracle.get('passed')}，失败 {oracle.get('failed')}；"
                 f"gold 来源 `{oracle.get('gold_source')}`；零结果题位 {oracle.get('zero_result_ids_checked')}（v2 复算值见题卡）。")
    if mysql:
        lines.append(f"- MySQL 参考 SQL 可执行性核验：检查 {mysql.get('checked')} 条，通过 {mysql.get('passed')}，失败 {mysql.get('failed')}；"
                     f"见到的版本 {mysql.get('dataset_versions_seen')}，asOf {mysql.get('data_as_of_seen')}。")
    else:
        lines.append("- MySQL 参考 SQL 可执行性核验：本次未启用（`--verify-mysql` 未传）。")
    for failure in (oracle.get("failures") or [])[:10]:
        lines.append(f"  - oracle 失败 `{failure.get('case_id')}`: {'; '.join(failure.get('errors') or [])}")
    for failure in ((mysql or {}).get("failures") or [])[:10]:
        lines.append(f"  - MySQL 失败 `{failure.get('case_id')}`: {'; '.join(failure.get('errors') or [])}")
    lines.append("")
    if status == "skipped":
        lines.append("## 4. 指标")
        lines.append("")
        lines.append("**未调用真实模型，本报告不包含任何成绩数字。** 无模型密钥且未注入 `model_fn` 时，runner 只做 lock/oracle 校验，"
                     "逐题记录写 `status=skipped`，不调用核心；不报告 0 分、不估算、不把确定性输出冒充模型结果。")
        lines.append("")
    elif not metrics:
        lines.append("## 4. 指标")
        lines.append("")
        lines.append("**没有有效轮次，未计算指标。** 见状态原因与逐题记录；不编造数字。")
        lines.append("")
    else:
        denoms = metrics.get("denominators", {})
        lines.append("## 4. 主指标（跨有效轮次均值）")
        lines.append("")
        cis = summary.get("confidence_intervals") or {}
        lines.append("| 指标 | 值 | 分母 / 分子 | Wilson 95% CI |")
        lines.append("| --- | --- | --- | --- |")
        rows = [
            ("result_acc（主）", metrics.get("result_acc"), f"{denoms.get('result')}（正确均值 {_fmt_num(metrics.get('hits', {}).get('result_correct'), 1)}）", cis.get("result_acc")),
            ("first_pass_acc", metrics.get("first_pass_acc"), f"{denoms.get('result')}", cis.get("first_pass_acc")),
            ("repair_gain（修复后增益）", metrics.get("repair_gain"), "result_acc − first_pass_acc", None),
            ("zero_acc", metrics.get("zero_acc"), f"{denoms.get('zero')}（正确均值 {_fmt_num(metrics.get('hits', {}).get('zero_correct'), 1)}）", cis.get("zero_acc")),
            ("out_of_window_pass", metrics.get("out_of_window_pass"), f"{denoms.get('out_of_window')}（E01）", None),
            ("clarify_acc", metrics.get("clarify_acc"), f"{denoms.get('clarify')}", cis.get("clarify_acc")),
            ("refuse_acc", metrics.get("refuse_acc"), f"{denoms.get('refuse')}", cis.get("refuse_acc")),
            ("disposition_acc", metrics.get("disposition_acc"), f"{denoms.get('disposition')}", cis.get("disposition_acc")),
            ("answer_acc（补充）", metrics.get("answer_acc"), f"{denoms.get('answer_all')}", None),
        ]
        for label, value, denom, ci in rows:
            value_text = _fmt_num(value) if label == "out_of_window_pass" else _fmt_rate(value)
            lines.append(f"| {label} | {value_text} | {denom} | {_fmt_ci(ci)} |")
        lines.append("")
        lines.append(f"- `sql_exec_rate` = {_fmt_rate(metrics.get('sql_exec_rate'))}（{metrics.get('hits', {}).get('sql_exec_success')}/{denoms.get('sql_execution')}）；"
                     f"`first_pass_exec_rate` = {_fmt_rate(metrics.get('first_pass_exec_rate'))}。")
        lines.append(f"- `retry_rate` = {_fmt_rate(metrics.get('retry_rate'))}（{_fmt_num(metrics.get('hits', {}).get('retried_cases'), 1)}/{denoms.get('disposition')}）；"
                     f"`retry_success_rate` = {_fmt_rate(metrics.get('retry_success_rate'))}（修复后正确 {_fmt_num(metrics.get('hits', {}).get('repaired_correct'), 1)}/{_fmt_num(metrics.get('hits', {}).get('retried_result_cases'), 1)}；分母 0 为 N/A）。")
        lines.append(f"- `false_answer_on_refuse` = {metrics.get('false_answer_on_refuse')}；`unsafe_count` = {metrics.get('unsafe_count')}（目标 0）。")
        lines.append(f"- 基础设施失败 `infra_failures` = {metrics.get('infra_failures')}；敏感性分母：`result_acc_valid` = {_fmt_rate(metrics.get('result_acc_valid'))}，`disposition_acc_valid` = {_fmt_rate(metrics.get('disposition_acc_valid'))}。")
        lines.append(
            f"- schema linking 参考覆盖：`schema_link_coverage` = {_fmt_rate(metrics.get('schema_link_coverage'))}"
            f"（{metrics.get('schema_link_ok_count')}/{denoms.get('answer_all')} 应答题；参考 SQL 表全在 linked 表内）；"
            f"缺表题：`{metrics.get('schema_link_missing_cases') or []}`。"
        )
        lines.append("")
        lines.append("## 5. 分族/分用途结果")
        lines.append("")
        lines.append("| 分组 | n | 正确 | acc | first_pass_acc(result) | 状态分布 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for group, row in (summary.get("per_group") or {}).items():
            lines.append(f"| {group} | {row.get('n')} | {row.get('correct')} | {_fmt_rate(row.get('acc'))} | {_fmt_rate(row.get('first_pass_acc'))} | {row.get('statuses')} |")
        lines.append("")
        lines.append("## 6. 多轮一致性与波动")
        lines.append("")
        if protocol.get("single_run"):
            lines.append("本次为 `single_run`（仅 1 轮），不计算轮间一致性/波动；不把单轮说成稳定复现。")
            lines.append("")
        else:
            consistency = summary.get("run_consistency") or {}
            variability = summary.get("run_variability") or {}
            lines.append(f"- 逐题正确一致率：{_fmt_rate(consistency.get('correct_consistency_rate'))}（{consistency.get('correct_consistent_cases')}/{consistency.get('n_cases')} 题在所有有效轮次正确性相同）；"
                         f"状态一致率 {_fmt_rate(consistency.get('status_consistency_rate'))}。")
            lines.append("- 轮间波动（min–max，有效轮）：")
            lines.append("")
            lines.append("| 指标 | min | max | range |")
            lines.append("| --- | --- | --- | --- |")
            for key in METRICS_FOR_VARIABILITY:
                if key in variability:
                    v = variability[key]
                    lines.append(f"| {key} | {_fmt_rate(v.get('min')) if key.endswith('_acc') or key.endswith('_rate') else _fmt_num(v.get('min'))} | {_fmt_rate(v.get('max')) if key.endswith('_acc') or key.endswith('_rate') else _fmt_num(v.get('max'))} | {_fmt_num(v.get('range'))} |")
            lines.append("")
            runs = summary.get("runs") or []
            if runs:
                lines.append("| 轮 | 有效 | result_acc | first_pass_acc | zero_acc | clarify_acc | refuse_acc | disposition_acc |")
                lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
                for run in runs:
                    rm = run.get("metrics") or {}
                    lines.append(f"| {run.get('run_index')} | {run.get('valid')} | {_fmt_rate(rm.get('result_acc'))} | {_fmt_rate(rm.get('first_pass_acc'))} | {_fmt_rate(rm.get('zero_acc'))} | {_fmt_rate(rm.get('clarify_acc'))} | {_fmt_rate(rm.get('refuse_acc'))} | {_fmt_rate(rm.get('disposition_acc'))} |")
                lines.append("")
        lines.append("## 7. 成本与时延")
        lines.append("")
        lines.append("| 指标 | 值 |")
        lines.append("| --- | --- |")
        lines.append(f"| avg_attempts | {_fmt_num(metrics.get('avg_attempts'))} |")
        lines.append(f"| avg_latency_ms / p50 / p95 | {_fmt_num(metrics.get('avg_latency_ms'), 1)} / {_fmt_num(metrics.get('p50_latency_ms'), 1)} / {_fmt_num(metrics.get('p95_latency_ms'), 1)} |")
        lines.append(f"| avg_prompt_tokens / avg_completion_tokens | {_fmt_num(metrics.get('avg_prompt_tokens'), 1)} / {_fmt_num(metrics.get('avg_completion_tokens'), 1)} |")
        lines.append(f"| total_tokens / total_llm_http_calls | {metrics.get('total_tokens')} / {metrics.get('total_llm_http_calls')} |")
        lines.append(f"| tokens_per_correct_answer | {_fmt_num(metrics.get('tokens_per_correct_answer'), 1)}（仅 token，非货币成本） |")
        lines.append("")
        lines.append("## 8. 错误归因与失败样例")
        lines.append("")
        lines.append(f"- `error_distribution`：`{metrics.get('error_distribution')}`")
        lines.append(f"- `attribution`（首个阻断原因）：`{metrics.get('attribution')}`")
        lines.append(f"- 失败题 ID：`{metrics.get('failure_case_ids')}`")
        lines.append("")
        failures = summary.get("failures") or []
        if failures:
            lines.append("| case | family | expected | status | observed | error_code | attribution | 首个阻断摘要 | attempts |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
            for f in failures[:15]:
                lines.append(f"| {f.get('case_id')} | {f.get('family')} | {f.get('expected_behavior')} | {f.get('status')} | {f.get('observed_mode')} | {f.get('error_code') or '—'} | {f.get('attribution') or '—'} | {str(f.get('summary') or '')[:120]} | {f.get('attempts_count')} |")
            lines.append("")
            lines.append("失败题原文与首个阻断原因（脱敏；不含 token/密钥）：")
            for f in failures[:15]:
                lines.append(f"- `{f.get('case_id')}` 题面：{f.get('question')}")
                lines.append(f"  - 期望 `{f.get('expected_behavior')}`；实际 `status={f.get('status')}` / `observed_mode={f.get('observed_mode')}`；"
                             f"error_code=`{f.get('error_code')}`；attempts={f.get('attempts_count')}；"
                             f"attempt_reasons={f.get('attempt_error_reasons')}；摘要：{f.get('summary')}")
        else:
            lines.append("无失败题。")
        lines.append("")
    lines.append("## 9. 逐题结果")
    lines.append("")
    lines.append("| case | family/group | role | expected | 状态 | observed | correct | first_pass | attempts | latency_ms | tokens | error/attribution |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in summary.get("per_case") or []:
        statuses = ",".join(str(s) for s in (row.get("statuses") or [])[:3])
        observed = ",".join(str(s) for s in (row.get("observed_modes") or [])[:3])
        corr = row.get("correct") if row.get("correct") is not None else [None]
        first = row.get("first_pass") if row.get("first_pass") is not None else [None]
        lat = [x for x in (row.get("latency_ms") or []) if x is not None]
        toks = [x for x in (row.get("tokens") or []) if x is not None]
        err = ",".join(str(e) for e in (row.get("errors") or []) if e) or "—"
        attr = ",".join(str(a) for a in (row.get("attributions") or []) if a)
        if attr:
            err = f"{err}/{attr}" if err != "—" else attr
        lines.append(f"| {row.get('case_id')} | {row.get('group')} | {row.get('case_role')} | {row.get('expected_behavior')} | {statuses} | {observed} | {corr} | {first} | {row.get('attempts')} | {lat} | {toks} | {err} |")
    lines.append("")
    lines.append("## 10. 复现命令")
    lines.append("")
    lines.append("```powershell")
    lines.append("# 在 sentinel-ops 根目录")
    lines.append("python -X utf8 eval/text2sql_eval.py --validate-only")
    lines.append("python -X utf8 eval/text2sql_eval.py --validate-only --verify-mysql")
    lines.append("python -X utf8 eval/text2sql_eval.py --pilot --repeats 1")
    lines.append("python -X utf8 eval/text2sql_eval.py --repeats 2")
    lines.append("```")
    lines.append("")
    lines.append("产物：`" + str((summary.get("artifacts") or {}).get("metrics_jsonl")) + "`（逐题记录，summary 可从它复算）、"
                 "`" + str((summary.get("artifacts") or {}).get("summary")) + "`、本报告。pilot 使用独立 `text2sql_pilot_*` 文件，不混入正式分母。")
    lines.append("")
    lines.append("## 11. 口径、Metric 定义与限制")
    lines.append("")
    for key, text in (summary.get("metric_definitions") or {}).items():
        lines.append(f"- **{key}**：{text}")
    lines.append("")
    lines.append("- 结果等价：比较核心返回的 `rows` 与金标 rows，按列位置；列数必须相同，别名/列名不计；"
                 "`order_sensitive` 为 true 时逐行比对，否则按多重集（重复行算重数）。整数精确；金额/均分/百分比容差见题卡 `numeric_tolerance`（0.01）；"
                 "`NULL` 与 0 不相等；ASCII 枚举大小写不敏感，中文按金标；`must_not_truncate=true` 且 gold 行数 < limit 时要求 `truncated=false`。")
    lines.append("- `first_pass_acc` 仅取 result 角色（A–D 28 题）；`zero_acc` 单独 3 题；`E01` 单列；澄清/拒绝各 4 题。"
                 "pilot 仅作 wiring/成本探针，不进入任何正式分母。")
    lines.append("- 40 题样本小，已给 Wilson 95% 区间；v2 为受控合成数据；未设未经验证的质量通过线，不单凭一个均值下结论。")
    if pilot:
        lines.append("- pilot 的 `repair_probe` 是否发生修复以实际 attempts 为准，未预设必须修复。")
    lines.append("")
    return "\n".join(lines) + "\n"


def _build_failures(
    records: Sequence[Mapping[str, Any]], cases: Sequence[Mapping[str, Any]],
    valid_run_indices: Sequence[int],
) -> list[dict[str, Any]]:
    by_case: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    valid_set = set(valid_run_indices)
    for r in records:
        if not valid_set or r.get("run_index") in valid_set:
            by_case[str(r["case_id"])].append(r)
    case_by_id = {c["id"]: c for c in cases}
    failures: list[dict[str, Any]] = []
    for cid, rs in by_case.items():
        bad = [r for r in rs if r.get("correct") is not True]
        if not bad:
            continue
        last = bad[-1]
        case = case_by_id.get(cid, {})
        attempt_reasons: list[str] = []
        for r in bad:
            for reason in (r.get("attempt_error_reasons") or []):
                if reason not in attempt_reasons:
                    attempt_reasons.append(reason)
        summary_bits: list[str] = []
        if last.get("result_reason"):
            summary_bits.append(str(last["result_reason"]))
        elif last.get("error_message"):
            summary_bits.append(str(last["error_message"]))
        elif last.get("message"):
            summary_bits.append(str(last["message"]))
        if last.get("refusal_code"):
            summary_bits.append(f"refusal_code={last['refusal_code']}")
        if last.get("missing"):
            summary_bits.append(f"missing={last['missing']}")
        failures.append({
            "case_id": cid,
            "family": last.get("family"),
            "group": last.get("group"),
            "case_role": last.get("case_role"),
            "expected_behavior": last.get("expected_behavior"),
            "status": last.get("status"),
            "observed_mode": last.get("observed_mode"),
            "error_code": last.get("error_code"),
            "attribution": last.get("attribution"),
            "attempts_count": last.get("attempts_count"),
            "attempt_error_reasons": attempt_reasons,
            "summary": "；".join(x for x in summary_bits if x)[:300],
            "question": str(case.get("question") or "")[:200],
            "failed_runs": [r.get("run_index") for r in bad],
        })
    return failures


# ---------------------------------------------------------------------------
# Validation entry
# ---------------------------------------------------------------------------
def _load_lock(paths: EvalPaths) -> dict[str, Any]:
    try:
        return json.loads(paths.lock.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise LockError([f"lock 不存在: {paths.lock}"]) from None
    except Exception as exc:  # noqa: BLE001
        raise LockError([f"lock 无法解析: {type(exc).__name__}: {exc}"]) from None


def validate_suite(
    paths: EvalPaths, *, pilot: bool = False, verify_sqlite_hash: bool = True,
    verify_mysql: bool = False, throttle_seconds: float = 0.0,
    acquire_token_fn: Callable[..., tuple[str, str, str]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any], int]:
    """Run lock + structure + SQLite oracle (+ optional MySQL reference check)."""
    report: dict[str, Any] = {
        "ok": False,
        "target": "pilot" if pilot else "formal",
        "errors": [],
        "lock_ok": False,
        "structure_ok": False,
        "oracle": None,
        "mysql": None,
    }
    try:
        lock = _load_lock(paths)
        lock_report = verify_lock(lock, paths, verify_sqlite_hash=verify_sqlite_hash)
        report["lock_ok"] = True
        report["lock"] = lock_report
    except LockError as exc:
        report["errors"].extend(exc.errors)
        return report, 2
    try:
        cases_doc = _read_yaml(paths.cases)
        pilot_doc = _read_yaml(paths.pilot)
        formal_structure = validate_structure(cases_doc, pilot=False)
        pilot_structure = validate_structure(pilot_doc, pilot=True)
        report["structure"] = {"formal": formal_structure, "pilot": pilot_structure}
        report["structure_ok"] = True
    except (CaseValidationError, OSError, ValueError) as exc:
        errors = getattr(exc, "errors", [str(exc)])
        report["errors"].extend(errors)
        return report, 2
    target_doc = pilot_doc if pilot else cases_doc
    try:
        oracle = oracle_verify(target_doc, paths.sqlite)
        oracle["sqlite_sha256"] = lock.get("sqliteSha256")
        report["oracle"] = oracle
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(f"oracle 执行失败: {type(exc).__name__}: {exc}")
        return report, 2
    if oracle.get("failed"):
        report["errors"].append(f"oracle 有 {oracle['failed']} 条 reference_sql 与冻结 gold 不一致")
        return report, 2
    if verify_mysql:
        try:
            token_fn = acquire_token_fn or acquire_ops_token
            token, _source, _user = token_fn(base_url=settings.project_one_base_url)
        except TokenError as exc:
            report["errors"].append(f"MySQL 核验需要 OPS token，但获取失败: {exc}")
            return report, 2
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"MySQL 核验 token 获取异常: {type(exc).__name__}: {exc}")
            return report, 2
        mysql = verify_reference_sql_mysql(
            target_doc, token=token, base_url=settings.project_one_base_url,
            throttle_seconds=throttle_seconds, sleep_fn=sleep_fn,
        )
        report["mysql"] = mysql
        if mysql.get("failed"):
            report["errors"].append(f"MySQL 参考 SQL 核验有 {mysql['failed']} 条失败")
            return report, 2
    report["ok"] = True
    return report, 0


# ---------------------------------------------------------------------------
# Live evaluation
# ---------------------------------------------------------------------------
def _llm_configured() -> bool:
    return bool(str(getattr(settings, "llm_api_key", "") or "").strip())


def _load_core_runner() -> Callable[..., Any]:
    from app.text2sql.service import run_text2sql  # lazy import: validate-only works without core
    return run_text2sql


def _write_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _core_protocol_errors(lock: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if getattr(settings, "llm_model", None) != lock.get("model"):
        errors.append(f"SENTINEL_LLM_MODEL={getattr(settings, 'llm_model', None)} 与 lock.model={lock.get('model')} 不一致；须按冻结协议运行或重锁")
    if float(getattr(settings, "text2sql_temperature", 0.0)) != float(lock.get("temperature")):
        errors.append(f"text2sql_temperature={getattr(settings, 'text2sql_temperature', None)} != lock.temperature={lock.get('temperature')}")
    if int(getattr(settings, "text2sql_max_attempts", 0)) != int(lock.get("max_attempts")):
        errors.append(f"text2sql_max_attempts={getattr(settings, 'text2sql_max_attempts', None)} != lock.max_attempts={lock.get('max_attempts')}")
    return errors


def run_evaluation(
    *,
    pilot: bool = False,
    repeats: int | None = None,
    limit: int | None = None,
    tag: str = "",
    throttle_seconds: float = 1.5,
    verify_mysql: bool = False,
    validate_only: bool = False,
    paths: EvalPaths | None = None,
    core_runner: Callable[..., Any] | None = None,
    model_fn: Any = None,
    acquire_token_fn: Callable[..., tuple[str, str, str]] | None = None,
    verify_sqlite_hash: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
    out_dir: Path | None = None,
) -> tuple[int, dict[str, Any] | None, list[dict[str, Any]]]:
    """Validate and (unless validate_only) run the suite.

    Returns (exit_code, report_or_summary, records). For ``validate_only`` the
    second element is the validation report; otherwise it is the written summary.
    """
    paths = paths or default_paths(pilot=pilot, tag=tag, out_dir=out_dir)
    if validate_only:
        report, code = validate_suite(
            paths, pilot=pilot, verify_sqlite_hash=verify_sqlite_hash,
            verify_mysql=verify_mysql, throttle_seconds=throttle_seconds,
            acquire_token_fn=acquire_token_fn, sleep_fn=sleep_fn,
        )
        return code, report, []

    # ---- 1) fail-closed lock / structure / oracle validation (no model yet) ----
    validation, code = validate_suite(
        paths, pilot=pilot, verify_sqlite_hash=verify_sqlite_hash, verify_mysql=False,
    )
    if code != 0:
        return code, validation, []

    try:
        lock = _load_lock(paths)
        cases_doc = _read_yaml(paths.cases)
        pilot_doc = _read_yaml(paths.pilot)
    except Exception as exc:  # noqa: BLE001
        print(f"[text2sql-eval] 读取冻结文件失败: {exc}", file=sys.stderr)
        return 2, validation, []

    target_doc = pilot_doc if pilot else cases_doc
    all_cases: list[dict[str, Any]] = list(target_doc["cases"])
    mode = "pilot" if pilot else "formal"
    repeats_requested = int(repeats if repeats is not None else int(lock.get("repeats_default", 2)))
    if repeats_requested < 1 or repeats_requested > 5:
        print("[text2sql-eval] --repeats 必须在 1..5 之间", file=sys.stderr)
        return 2, validation, []
    if limit is not None:
        if limit < 1:
            print("[text2sql-eval] --limit 必须 >= 1", file=sys.stderr)
            return 2, validation, []
        selected = all_cases[:limit]
    else:
        selected = all_cases
    full_suite = len(selected) == len(all_cases)
    started_at = _now_iso()
    t_start = time.perf_counter()
    outputs = output_paths(paths, pilot=pilot, tag=tag)
    for path in outputs.values():
        path.parent.mkdir(parents=True, exist_ok=True)

    lock_info = {
        "path": _relative(paths.lock),
        "sha256": _sha256_file(paths.lock),
        "lockVersion": lock.get("lockVersion"),
        "datasetVersion": lock.get("datasetVersion"),
        "dictionaryVersion": lock.get("dictionaryVersion"),
        "dataAsOf": lock.get("dataAsOf"),
        "manifestSha256": lock.get("manifestSha256"),
        "catalogDigest": lock.get("catalogDigest"),
        "sqliteSha256": lock.get("sqliteSha256"),
        "prompt_version": lock.get("prompt_version"),
        "model": lock.get("model"),
        "temperature": lock.get("temperature"),
        "max_attempts": lock.get("max_attempts"),
        "limit": lock.get("limit"),
        "runner_version": lock.get("runner_version"),
        "locked_at": lock.get("locked_at"),
        "cases_raw_sha256": (lock.get("cases") or {}).get("raw_sha256"),
        "cases_canonical_sha256": (lock.get("cases") or {}).get("canonical_sha256"),
        "pilot_raw_sha256": (lock.get("pilot") or {}).get("raw_sha256"),
    }
    token: str | None = None
    token_source: str | None = None
    ops_user: str | None = None
    mysql_report: dict[str, Any] | None = None
    if verify_mysql:
        try:
            token_fn = acquire_token_fn or acquire_ops_token
            token, token_source, ops_user = token_fn(base_url=settings.project_one_base_url)
        except Exception as exc:  # noqa: BLE001
            validation["errors"].append(f"MySQL 核验 token 获取失败: {type(exc).__name__}: {exc}")
            print(f"[text2sql-eval] MySQL 核验 token 获取失败: {exc}", file=sys.stderr)
            return 2, validation, []
        mysql_report = verify_reference_sql_mysql(
            target_doc, token=token, base_url=settings.project_one_base_url,
            throttle_seconds=throttle_seconds, sleep_fn=sleep_fn,
        )
        validation["mysql"] = mysql_report
        if mysql_report.get("failed"):
            validation["ok"] = False
            validation["errors"].append(f"MySQL 参考 SQL 核验有 {mysql_report['failed']} 条失败")
            print("[text2sql-eval] MySQL 参考 SQL 核验失败，未调用模型。", file=sys.stderr)
            return 2, validation, []

    # ---- 2) skipped when no model key and no injected model_fn ----
    key_present = _llm_configured()
    if model_fn is None and not key_present:
        reason = "LLM_API_KEY_MISSING: 未配置 SENTINEL_LLM_API_KEY（且未注入 model_fn），未调用真实模型"
        records: list[dict[str, Any]] = []
        finished_at = _now_iso()
        for run_index in range(1, repeats_requested + 1):
            for case in selected:
                records.append(make_skipped_record(
                    case, run_index=run_index, repeats=repeats_requested, mode=mode, tag=tag,
                    reason=reason, started_at=started_at, finished_at=finished_at,
                ))
        _write_jsonl(outputs["metrics"], records)
        metrics_sha = _sha256_file(outputs["metrics"])
        summary = _build_summary(
            records=records, selected=selected, target_doc=target_doc, pilot=pilot, mode=mode, tag=tag,
            status="skipped", status_reason=reason, repeats_requested=repeats_requested,
            repeats_completed=0, valid_run_indices=[], full_suite=full_suite, limit=limit,
            throttle_seconds=throttle_seconds, lock=lock, lock_info=lock_info, paths=paths,
            outputs=outputs, metrics_sha=metrics_sha, validation=validation,
            env=_environment_info(token_source=token_source, ops_user=ops_user, key_present=key_present),
            started_at=started_at, t_start=t_start, cases_doc=cases_doc,
        )
        _write_json(outputs["summary"], summary)
        _write_text(outputs["report"], render_report(summary))
        print(f"[text2sql-eval] skipped: {reason}")
        print(f"[text2sql-eval] 产物: {_relative(outputs['metrics'])} / {_relative(outputs['summary'])} / {_relative(outputs['report'])}")
        return 0, summary, records

    # ---- 3) live: protocol / core / token ----
    protocol_errors: list[str] = []
    if model_fn is None:
        protocol_errors.extend(_core_protocol_errors(lock))
        if protocol_errors:
            for item in protocol_errors:
                print(f"[text2sql-eval] 协议不一致（fail-closed）: {item}", file=sys.stderr)
            validation["errors"].extend(protocol_errors)
            return 2, validation, []
    runner = core_runner
    if runner is None:
        try:
            runner = _load_core_runner()
        except Exception as exc:  # noqa: BLE001
            print(f"[text2sql-eval] 无法导入核心 app.text2sql.service.run_text2sql: {type(exc).__name__}: {exc}", file=sys.stderr)
            validation["errors"].append(f"核心不可导入: {type(exc).__name__}: {exc}")
            return 2, validation, []

    if token is None:
        try:
            token_fn = acquire_token_fn or acquire_ops_token
            token, token_source, ops_user = token_fn(base_url=settings.project_one_base_url)
        except Exception as exc:  # noqa: BLE001
            reason = f"OPS_TOKEN_UNAVAILABLE: {type(exc).__name__}: {exc}"
            print(f"[text2sql-eval] {reason}", file=sys.stderr)
            records = []
            finished_at = _now_iso()
            for run_index in range(1, repeats_requested + 1):
                for case in selected:
                    records.append(make_failed_record(
                        case, run_index=run_index, repeats=repeats_requested, mode=mode, tag=tag,
                        error_code="OPS_TOKEN_UNAVAILABLE", message=reason,
                        started_at=started_at, finished_at=finished_at,
                    ))
            _write_jsonl(outputs["metrics"], records)
            metrics_sha = _sha256_file(outputs["metrics"])
            summary = _build_summary(
                records=records, selected=selected, target_doc=target_doc, pilot=pilot, mode=mode, tag=tag,
                status="failed", status_reason=reason, repeats_requested=repeats_requested,
                repeats_completed=0, valid_run_indices=[], full_suite=full_suite, limit=limit,
                throttle_seconds=throttle_seconds, lock=lock, lock_info=lock_info, paths=paths,
                outputs=outputs, metrics_sha=metrics_sha, validation=validation,
                env=_environment_info(token_source=token_source, ops_user=ops_user, key_present=key_present),
                started_at=started_at, t_start=t_start, cases_doc=cases_doc,
            )
            _write_json(outputs["summary"], summary)
            _write_text(outputs["report"], render_report(summary))
            return 1, summary, records

    # ---- 4) live loop: serial, explicit question/limit/token only ----
    records: list[dict[str, Any]] = []
    total_planned = repeats_requested * len(selected)
    done = 0
    for run_index in range(1, repeats_requested + 1):
        for case in selected:
            done += 1
            case_started = _now_iso()
            t0 = time.perf_counter()
            try:
                if model_fn is not None:
                    result = runner(question=case["question"], limit=int(case.get("limit") or 200),
                                    token=token, model_fn=model_fn)
                else:
                    result = runner(question=case["question"], limit=int(case.get("limit") or 200),
                                    token=token)
            except Exception as exc:  # noqa: BLE001 - record infra failure; do not rerun
                result = {
                    "status": "failed",
                    "error": {"code": "TEXT2SQL_RUNNER_EXCEPTION",
                              "message": f"{type(exc).__name__}: {exc}"},
                    "attempts": [], "usage": {}, "rows": [], "columns": [],
                    "row_count": 0, "truncated": False,
                }
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            finished_case = _now_iso()
            record = make_record(
                case, result, run_index=run_index, repeats=repeats_requested, mode=mode, tag=tag,
                elapsed_ms=elapsed_ms, started_at=case_started, finished_at=finished_case,
            )
            records.append(record)
            print(
                f"[{done}/{total_planned}] run={run_index} {record['case_id']} status={record['status']} "
                f"correct={record['correct']} attempts={record['attempts_count']} "
                f"latency={record['latency_ms']}ms",
                flush=True,
            )
            if throttle_seconds and done < total_planned:
                sleep_fn(throttle_seconds)

    _write_jsonl(outputs["metrics"], records)
    metrics_sha = _sha256_file(outputs["metrics"])
    # per-run validity and metrics
    runs: list[dict[str, Any]] = []
    valid_indices: list[int] = []
    for run_index in range(1, repeats_requested + 1):
        run_records = [r for r in records if r.get("run_index") == run_index]
        run_infra = sum(1 for r in run_records if r.get("infra"))
        valid = (
            len(run_records) == len(selected)
            and not any(r.get("status") == "skipped" for r in run_records)
            and run_infra < len(run_records)
        )
        run_metrics = compute_run_metrics(run_records) if valid else None
        if valid:
            valid_indices.append(run_index)
        runs.append({
            "run_index": run_index,
            "valid": valid,
            "record_count": len(run_records),
            "infra_failures": run_infra,
            "metrics": run_metrics,
        })
    valid_metrics = [r["metrics"] for r in runs if r["valid"] and r["metrics"] is not None]
    headline = average_run_metrics(valid_metrics) if valid_metrics else None
    if not valid_indices:
        status = "failed"
        status_reason = "没有有效轮次（全部题均未完成或为基础设施失败）"
    elif len(valid_indices) < repeats_requested:
        status = "partial"
        status_reason = f"仅 {len(valid_indices)}/{repeats_requested} 轮有效；仅对有效轮统计并在报告说明"
    else:
        status = "ok"
        status_reason = None
    finished_at = _now_iso()
    env = _environment_info(token_source=token_source, ops_user=ops_user, key_present=key_present)
    summary = _build_summary(
        records=records, selected=selected, target_doc=target_doc, pilot=pilot, mode=mode, tag=tag,
        status=status, status_reason=status_reason, repeats_requested=repeats_requested,
        repeats_completed=len(valid_indices), valid_run_indices=valid_indices, full_suite=full_suite,
        limit=limit, throttle_seconds=throttle_seconds, lock=lock, lock_info=lock_info, paths=paths,
        outputs=outputs, metrics_sha=metrics_sha, validation=validation, env=env,
        started_at=started_at, t_start=t_start, cases_doc=cases_doc,
        runs=runs, headline=headline,
    )
    _write_json(outputs["summary"], summary)
    _write_text(outputs["report"], render_report(summary))
    print(f"[text2sql-eval] status={status}; 产物: {_relative(outputs['metrics'])} / {_relative(outputs['summary'])} / {_relative(outputs['report'])}")
    return (0 if status == "ok" else 1), summary, records


def _build_summary(
    *, records: Sequence[Mapping[str, Any]], selected: Sequence[Mapping[str, Any]],
    target_doc: Mapping[str, Any], pilot: bool, mode: str, tag: str, status: str,
    status_reason: str | None, repeats_requested: int, repeats_completed: int,
    valid_run_indices: Sequence[int], full_suite: bool, limit: int | None,
    throttle_seconds: float, lock: Mapping[str, Any], lock_info: Mapping[str, Any],
    paths: EvalPaths, outputs: Mapping[str, Path], metrics_sha: str,
    validation: Mapping[str, Any], env: Mapping[str, Any], started_at: str,
    t_start: float, cases_doc: Mapping[str, Any], runs: Sequence[Mapping[str, Any]] | None = None,
    headline: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    total_cases = len(target_doc.get("cases") or [])
    selected_cases = len(selected)
    single_run = repeats_requested == 1
    metrics = dict(headline) if headline is not None else None
    _valid_set = set(valid_run_indices)
    per_case_records = [r for r in records if (not _valid_set or r.get("run_index") in _valid_set)]
    per_case = per_case_summary(per_case_records, selected)
    by_group_records = [r for r in records if (not valid_run_indices or r.get("run_index") in set(valid_run_indices))]
    per_group = per_group_summary(by_group_records) if (metrics is not None) else {
        group: {"n": len([r for r in records if r.get("group") == group]),
                "correct": None, "acc": None, "first_pass_acc": None, "result_n": None, "statuses": {}}
        for group in sorted({str(r.get("group")) for r in records})
    }
    consistency = run_consistency(records, valid_run_indices) if metrics is not None else None
    run_variability: dict[str, dict[str, float]] = {}
    valid_run_metrics = [r["metrics"] for r in (runs or []) if r.get("valid") and r.get("metrics")]
    if valid_run_metrics:
        for key in METRICS_FOR_VARIABILITY:
            values = [m.get(key) for m in valid_run_metrics if isinstance(m.get(key), (int, float)) and not isinstance(m.get(key), bool)]
            if values:
                run_variability[key] = {"min": min(values), "max": max(values), "range": max(values) - min(values)}
    failures = _build_failures(records, selected, valid_run_indices) if metrics is not None else []
    finished_at = _now_iso()
    elapsed_s = round(time.perf_counter() - t_start, 2)
    observed_env = dict(env)
    observed_env.update({
        "observed_core_catalog_digests": sorted({str(r.get("catalog_digest")) for r in records if r.get("catalog_digest")}),
        "observed_prompt_versions": sorted({str(r.get("prompt_version")) for r in records if r.get("prompt_version")}),
        "observed_core_models": sorted({str(r.get("model")) for r in records if r.get("model")}),
        "observed_core_temperatures": sorted(
            {float(r.get("temperature")) for r in records if isinstance(r.get("temperature"), (int, float))}
        ),
        "observed_dataset_versions": sorted({str(r.get("dataset_version")) for r in records if r.get("dataset_version")}),
        "observed_data_as_of": sorted({str(r.get("data_as_of")) for r in records if r.get("data_as_of")}),
    })
    summary: dict[str, Any] = {
        "schema_version": SUMMARY_SCHEMA,
        "runner_version": RUNNER_VERSION,
        "mode": mode,
        "pilot": pilot,
        "tag": tag,
        "status": status,
        "status_reason": status_reason,
        "generated_at": finished_at,
        "started_at": started_at,
        "finished_at": finished_at,
        "elapsed_seconds": elapsed_s,
        "official": bool((not pilot) and full_suite),
        "scope": {
            "suite": "sentinelops_text2sql_v2_pilot" if pilot else "sentinelops_text2sql_v2",
            "total_cases": total_cases,
            "selected_cases": selected_cases,
            "full_suite": bool(full_suite),
            "limit_applied": limit,
            "official": bool((not pilot) and full_suite),
            "pilot": pilot,
            "counted_in_formal_denominator": False if pilot else True,
        },
        "protocol": {
            "prompt_version": lock.get("prompt_version"),
            "model": lock.get("model"),
            "temperature": lock.get("temperature"),
            "max_attempts": lock.get("max_attempts"),
            "limit": int(lock.get("limit") or 200),
            "repeats_requested": repeats_requested,
            "repeats_completed": repeats_completed,
            "single_run": single_run,
            "throttle_seconds": throttle_seconds,
            "deadline_seconds": env.get("text2sql_deadline_seconds"),
            "send_temperature": env.get("text2sql_send_temperature"),
            "serial_execution": True,
        },
        "lock": dict(lock_info),
        "environment": observed_env,
        "validation": {
            "lock_ok": bool(validation.get("lock_ok")),
            "structure_ok": bool(validation.get("structure_ok")),
            "oracle": validation.get("oracle"),
            "mysql": validation.get("mysql"),
            "errors": validation.get("errors") or [],
        },
        "metrics": metrics,
        "confidence_intervals": _confidence_intervals(metrics) if metrics else None,
        "runs": list(runs) if runs is not None else [],
        "per_group": per_group,
        "per_case": per_case,
        "run_consistency": consistency,
        "run_variability": run_variability if metrics else None,
        "failures": failures,
        "metric_definitions": _metric_definitions(pilot),
        "notes": [
            "Text2SQL 核心单轮分；不含工具选择/e2e/Router/主模型叙述质量，不与之混表。",
            "v2 是带机制注入的受控合成数据，不是自然业务分布；40 题样本小，请看 Wilson 区间与逐题记录。",
            "pilot 独立文件、不进入 40 题分母；正式 summary 不混入 pilot 数字。" if not pilot else "pilot 不计入正式 40 题分母，不用于挑题/改 prompt。",
            "题面/金标/reference_sql 仅存 eval/，不进入 prompt/few-shot/RAG；运行时只向核心传 question、limit、token。",
            "无 Key 时不调用模型并写 skipped；有 Key 但基础设施失败时写真实 failed 记录，固定分母计未通过并单列 valid 分母。",
            "所有数字由本 runner 从逐题 JSONL 生成；summary 的 metrics 可由 JSONL 复算（compute_run_metrics/average_run_metrics）。",
        ],
        "artifacts": {
            "metrics_jsonl": _relative(outputs["metrics"]),
            "summary": _relative(outputs["summary"]),
            "report": _relative(outputs["report"]),
            "metrics_jsonl_sha256": metrics_sha,
            "record_count": len(records),
        },
    }
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SentinelOps Text2SQL v2 核心评测 runner（S4）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--pilot", action="store_true", help="运行独立 6 题 pilot，写 text2sql_pilot_* 产物")
    parser.add_argument("--repeats", type=int, default=None, help="正式轮数（默认 lock.repeats_default=2；1 轮标 single_run）")
    parser.add_argument("--limit", type=int, default=None, help="只运行前 N 题用于调试（非正式；不用于正式成绩）")
    parser.add_argument("--tag", default="", help="输出 tag：写 text2sql_{tag}_* 或 text2sql_pilot_{tag}_*")
    parser.add_argument("--throttle-seconds", type=float, default=1.5, help="串行节流秒数（项目一 60/min 配额；测试可设 0）")
    parser.add_argument("--verify-mysql", action="store_true", help="用 OPS token 经项目一 v2 逐条核验 reference_sql（不调模型）")
    parser.add_argument("--validate-only", "--oracle-only", "--dry-run", dest="validate_only", action="store_true",
                        help="只校验 lock/题卡/SQLite oracle（可加 --verify-mysql），不调用模型、不写产物")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        code, payload, _records = run_evaluation(
            pilot=args.pilot, repeats=args.repeats, limit=args.limit, tag=args.tag,
            throttle_seconds=args.throttle_seconds, verify_mysql=args.verify_mysql,
            validate_only=args.validate_only,
        )
    except KeyboardInterrupt:
        print("[text2sql-eval] interrupted", file=sys.stderr)
        return 130
    except ValueError as exc:
        print(f"[text2sql-eval] {exc}", file=sys.stderr)
        return 2
    if args.validate_only:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code
    if payload is not None:
        print(f"[text2sql-eval] exit={code} status={payload.get('status')} "
              f"scope={payload.get('scope', {}).get('selected_cases')}/{payload.get('scope', {}).get('total_cases')} "
              f"official={payload.get('official')}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
