"""sentinelops_data_v2 数据质量校验（纯磁盘、确定性、可独立导入 / CLI）。

接口（builder 调用）:
  verify_pack(out_dir, corpus_dir) -> dict
      在 dq_report.json / manifest.json 写出**之前**调用；只读磁盘产物（sqlite / jsonl /
      catalog / eval / corpus / contract_files / README）。不得要求 manifest / dq_report 存在。
      失败不抛异常（除非无法读文件），失败项记入 checks / failed，供 builder 写出 dq_report 后报错。
  verify_manifest(out_dir, corpus_dir) -> dict
      在 manifest.json / manifest.sha256 / dq_report.json 写出**之后**调用。
      校验 manifest["files"]、manifest.sha256、manifest["corpus"]["files"]/stats、
      dq_report["allPassed"] 与 manifest["verification"] 一致、tables/totalRows。
      返回值稳定且**不含 manifest.json / dq_report.json 自身 hash**（builder 会把它嵌入
      dq_report 后重写 manifest，必须收敛）。

CLI:
  python -X utf8 scripts/data_v2/verify_v2.py --out data/baseline_v2 --corpus-out corpus_v2 [--json]
  （默认相对项目根解析；跑 verify_pack + manifest 存在时 verify_manifest；全通过 exit 0 否则 1）

只用标准库 + 本仓库 data_v1 / data_v2。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

DATASET_VERSION = "sentinelops_data_v2"
V1_DIR = ROOT / "data" / "baseline_v1"
V1_SQLITE = V1_DIR / "sentinelops_data_v1.sqlite"
V1_MANIFEST = V1_DIR / "manifest.json"
V1_METRIC_CATALOG = V1_DIR / "catalog" / "metric_catalog.json"

from data_v1.schema import TABLES, TABLE_BY_NAME  # noqa: E402
from data_v1.metrics_v1 import (  # noqa: E402
    AVG_METRICS, METRIC_COLUMNS, METRIC_SPECS, build_metric_rows,
)
from data_v2 import (  # noqa: E402
    AS_OF_DATE, BLOCK_DAYS, DIFFICULTY_TIERS, FIRST_BLOCK_START, INDUSTRIES, MECHANISM_IDS,
    REGIONS, RANDOM_SEED, VARIANT_AXES,
)
from data_v2.mechanisms import (  # noqa: E402
    ACTIONS_BY_CODE, ACTION_CATALOG, COMMON_WRONG_ACTIONS, CROSS_JUMPS, DRILL_PATHS, FAMILIES,
    MECH_BY_ID, MECHANISMS,
)

# anomalies_v2 只提供方向/维度映射常量；其 MetricIndex 也用同一口径。
from data_v2.anomalies_v2 import DIRECTION, IDX, MIN_ABS_DEV, MetricIndex  # noqa: E402

EXPECTED_CONTRACT_ROWS = {
    "contract_document": 24,
    "contract_version": 37,
    "contract_clause": 5151,
    "contract_sla_term": 259,
    "contract_penalty_tier": 148,
}
EXPECTED_FAMILY_COUNTS = {
    "FIRMWARE_ONBOARDING": 3, "SLA_BREACH": 4, "SATISFACTION_DROP": 2,
    "CAMPAIGN_EXPIRY": 3, "CONTRACT_RISK": 3,
}
EXPECTED_MAIN_SPLITS = {"experience_source": 120, "dev": 60, "locked_test": 60}
EXPECTED_ROBUST_BEHAVIORS = {"ABSTAIN": 8, "CLARIFY": 6, "FLAG_PREMISE": 6}
EXPECTED_SINGLE_DUAL = {"single_cause": 135, "dual_cause": 105}
EXPECTED_SCOPE_STYLE = {"single_scope": 60, "compound_scope": 180}
EXPECTED_MECH_SPLIT_SINGLE_DUAL = {
    "experience_source": {"single_cause": 5, "dual_cause": 3},
    "dev": {"single_cause": 2, "dual_cause": 2},
    "locked_test": {"single_cause": 2, "dual_cause": 2},
}
EXPECTED_FALSE_PREMISE_KINDS = {
    "EMPTY_SCOPE", "UNKNOWN_ENTITY", "OUTSIDE_WINDOW", "METRIC_DIM_MISMATCH",
    "MISSING_SCOPE_DATA", "IMPOSSIBLE_REFERENCE",
}
EXPECTED_ACTION_COUNT = 20
EXPECTED_RECOMMENDED_ACTIONS = 15
EXPECTED_COMMON_WRONG_ACTIONS = 5
REQUIRED_OUT_FILES = [
    "sentinelops_data_v2.sqlite", "anomaly_events.jsonl", "runtime_anomalies.jsonl", "README.md",
    "catalog/metric_catalog.json", "catalog/data_dictionary.json",
    "eval/mechanism_catalog.json", "eval/action_catalog.json", "eval/splits.json",
    "eval/evidence_catalog.jsonl", "eval/experience_outcomes.jsonl", "eval/mechanism_aliases.json",
]
REQUIRED_CORPUS_FILES = [
    "README.md", "generated/corpus.jsonl", "generated/corpus_stats.json",
    "generated/evidence_catalog.jsonl",
]
GT_REQUIRED_KEYS = [
    "schema_version", "case_id", "root_cause_family", "root_cause_label", "root_cause_text",
    "mechanism_id", "primary_mechanism_id", "causes", "expected_drill_path", "expected_owner",
    "expected_sop", "expected_actions", "expected_evidence_refs", "evidence",
    "cross_subtree_jump", "variant_axis", "variant_value", "difficulty_tier", "split",
    "leakage_group", "template_id", "expected_behavior",
]
RUNTIME_FORBIDDEN_KEYS = {
    "ground_truth", "leakage_group", "root_cause_family", "root_cause_label", "root_cause_text",
    "mechanism_id", "primary_mechanism_id", "causes", "expected_drill_path", "expected_owner",
    "expected_sop", "expected_actions", "expected_evidence_refs", "evidence", "cross_subtree_jump",
    "variant_axis", "variant_value", "difficulty_tier", "split", "template_id", "expected_behavior",
    "premise_error", "schema_version",
}
RUNTIME_FORBIDDEN_KEY_PARTS = (
    "ground_truth", "root_cause", "mechanism", "leakage", "template", "expected", "cause",
    "split", "variant", "difficulty", "premise",
)
REF_KINDS = {
    "service_ticket": "service_ticket", "ticket_satisfaction": "ticket_satisfaction",
    "sales_order": "sales_order", "service_contract": "service_contract",
    "sales_lead": "sales_lead", "marketing_campaign": "marketing_campaign",
}
ROLE_ALLOWED = {
    "primary_sufficient", "secondary_sufficient", "ambiguous_sufficient", "support", "distractor",
}
OUTCOME_REQUIRED_FIELDS = [
    "outcome_id", "case_id", "mechanism_id", "cause_ids", "action_code", "sop_ref",
    "is_recommended_action", "trial_index", "approved", "success", "metric_recovered",
    "recovery_days", "satisfaction_delta", "reopened", "cost", "recorded_at", "split",
    "covered_cause_ids", "coverage_share", "p_success_parameter",
    "approval_probability_parameter", "parameters_version",
]
CORPUS_REQUIRED_FIELDS = [
    "id", "kind", "title", "body", "keywords", "scope", "provenance", "eval_guard", "payload",
]
TOL_OBS = 5e-5
TOL_Z = 0.011


# ---------------------------------------------------------------------------
# 小型工具
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _exc_text(exc: BaseException, limit: int = 300) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:limit]


def _case_num(case_id: Any) -> int | None:
    try:
        return int(str(case_id).rsplit("-", 1)[1])
    except Exception:
        return None


def _main_events(events: Iterable[dict]) -> list[dict]:
    out = []
    for e in events:
        n = _case_num(e.get("case_id"))
        if n is not None and 201 <= n <= 440:
            out.append(e)
    return out


def _robust_events(events: Iterable[dict]) -> list[dict]:
    out = []
    for e in events:
        n = _case_num(e.get("case_id"))
        if n is not None and 441 <= n <= 460:
            out.append(e)
    return out


def _event_windows(e: dict) -> tuple[date, date, date, date]:
    """事件窗口（含首尾）与紧邻前等长基线窗口；与 anomalies_v2._window_dates 同口径。"""
    ws = datetime.strptime(e["window_start"], "%Y-%m-%d %H:%M:%S").date()
    we = datetime.strptime(e["window_end"], "%Y-%m-%d %H:%M:%S").date()
    length = (we - ws).days + 1
    bs = ws - timedelta(days=length)
    be = ws - timedelta(days=1)
    return ws, we, bs, be


def _gt(e: dict) -> dict:
    g = e.get("ground_truth")
    return g if isinstance(g, dict) else {}


def _catalog_by_id(cat: Any) -> dict[str, dict]:
    if not isinstance(cat, dict):
        return {}
    return {
        m.get("mechanism_id"): m for m in (cat.get("mechanisms") or [])
        if isinstance(m, dict) and m.get("mechanism_id")
    }


def _open_sqlite_ro(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def _scalar(con: sqlite3.Connection, sql: str, params: tuple = ()) -> Any:
    row = con.execute(sql, params).fetchone()
    return row[0] if row is not None else None


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _run_lengths(nums: Iterable[int]) -> int:
    seq = sorted(set(int(n) for n in nums))
    if not seq:
        return 0
    runs = 1
    for a, b in zip(seq, seq[1:]):
        if b != a + 1:
            runs += 1
    return runs


def _cap(items: Iterable[Any], limit: int = 10) -> list[Any]:
    out = list(items)
    return out[:limit]


def _dec4(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, float):
        d = Decimal(str(value))
    else:
        d = Decimal(str(value))
    return d.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _fmt_dec(value: Decimal | None) -> str:
    return "" if value is None else format(value, "f")


def _norm_metric_row(row: Iterable[Any]) -> str:
    """把一行 12 列指标（METRIC_COLUMNS 顺序）规范化成稳定字符串（用于多集合对账）。"""
    vals = list(row)
    parts: list[str] = []
    for idx, val in enumerate(vals):
        if idx == 10:  # value
            parts.append(_fmt_dec(_dec4(val)))
        else:
            parts.append("" if val is None else str(val))
    return "\x1f".join(parts)


# ---------------------------------------------------------------------------
# check 收集器
# ---------------------------------------------------------------------------


class _Checks:
    def __init__(self) -> None:
        self.checks: list[dict] = []

    def add(self, title: str, passed: bool, actual: Any = None, expected: Any = None,
            detail: str | None = None) -> str:
        cid = f"DQ-{len(self.checks) + 1:02d}"
        item: dict[str, Any] = {"id": cid, "title": title, "passed": bool(passed)}
        if actual is not None:
            item["actual"] = actual
        if expected is not None:
            item["expected"] = expected
        if detail is not None:
            item["detail"] = detail
        self.checks.append(item)
        return cid

    def result(self, summary: dict | None = None) -> dict:
        checks = self.checks
        failed = [c["id"] for c in checks if not c["passed"]]
        out: dict[str, Any] = {
            "allPassed": not failed,
            "datasetVersion": DATASET_VERSION,
            "checksTotal": len(checks),
            "checksPassed": len(checks) - len(failed),
            "checksFailed": len(failed),
            "failed": failed,
            "checks": checks,
        }
        if summary is not None:
            out["summary"] = summary
        return out


def _load_json_or_fail(c: _Checks, path: Path, label: str) -> Any:
    try:
        if not path.is_file():
            c.add(f"{label} 存在且为合法 JSON", False, actual={"missing": label},
                  detail="文件不存在")
            return None
        return _read_json(path)
    except Exception as exc:  # noqa: BLE001
        c.add(f"{label} 存在且为合法 JSON", False, detail=_exc_text(exc))
        return None


def _load_jsonl_or_fail(c: _Checks, path: Path, label: str) -> list[dict] | None:
    try:
        if not path.is_file():
            c.add(f"{label} 存在且逐行可解析为 JSONL", False, actual={"missing": label},
                  detail="文件不存在")
            return None
        return _read_jsonl(path)
    except Exception as exc:  # noqa: BLE001
        c.add(f"{label} 存在且逐行可解析为 JSONL", False, detail=_exc_text(exc))
        return None


# ---------------------------------------------------------------------------
# 0. 文件与 README
# ---------------------------------------------------------------------------


def _check_required_files(c: _Checks, out: Path, corpus: Path) -> None:
    missing_out = [rel for rel in REQUIRED_OUT_FILES
                   if not (out / rel).is_file() or (out / rel).stat().st_size <= 0]
    c.add(
        "out 目录必填文件齐全且非空（sqlite / events / runtime / README / catalog / eval）",
        not missing_out,
        actual={"missing": missing_out},
        expected={"required": REQUIRED_OUT_FILES},
    )
    missing_corpus = [rel for rel in REQUIRED_CORPUS_FILES
                      if not (corpus / rel).is_file() or (corpus / rel).stat().st_size <= 0]
    c.add(
        "corpus 目录必填文件齐全且非空（README / corpus.jsonl / corpus_stats.json / evidence_catalog.jsonl）",
        not missing_corpus,
        actual={"missing": missing_corpus},
        expected={"required": REQUIRED_CORPUS_FILES},
    )

    # 无遗留临时文件
    tmp_names: list[str] = []
    for root, base in ((out, ""), (corpus, "corpus_v2/")):
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            name = p.name
            if name.endswith((".tmp", ".bak", ".part", ".stale")) or name.startswith("~$") \
                    or ".stale-" in name or name == ".DS_Store":
                tmp_names.append(base + p.relative_to(root).as_posix())
    c.add(
        "out / corpus 目录无遗留临时文件（.tmp/.bak/.part/.stale 等）",
        not tmp_names,
        actual={"tempFiles": sorted(tmp_names)},
        expected=[],
    )

    # README 基本内容
    readme = out / "README.md"
    text = readme.read_text(encoding="utf-8", errors="replace") if readme.is_file() else ""
    ok = bool(text) and len(text) > 1000 and DATASET_VERSION in text and "合成" in text
    c.add(
        "out/README.md 存在且包含 datasetVersion、合成声明与重建说明（长度 > 1000）",
        ok,
        actual={"exists": readme.is_file(), "chars": len(text), "hasDatasetVersion": DATASET_VERSION in text,
                "hasSyntheticNote": "合成" in text},
        expected={"minChars": 1000, "contains": [DATASET_VERSION, "合成"]},
    )


# ---------------------------------------------------------------------------
# 1. schema / catalog
# ---------------------------------------------------------------------------


def _db_counts(con: sqlite3.Connection) -> dict[str, int]:
    return {t.name: int(_scalar(con, f'SELECT COUNT(*) FROM "{t.name}"')) for t in TABLES}


def _sqlite_type(mysql_type: str) -> str:
    t = mysql_type.upper()
    if t.startswith(("BIGINT", "INT", "TINYINT")):
        return "INTEGER"
    if t.startswith("DECIMAL"):
        return "REAL"
    return "TEXT"


def _checks_schema(c: _Checks, con: sqlite3.Connection) -> None:
    db_names = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    exp_names = [t.name for t in TABLES]
    missing = sorted(set(exp_names) - set(db_names))
    extra = sorted(set(db_names) - set(exp_names))
    c.add(
        "SQLite 含 18 张业务表，表集合与 data_v1.schema.TABLES 完全一致",
        len(db_names) == 18 and not missing and not extra,
        actual={"dbTableCount": len(db_names), "missing": missing, "extra": extra},
        expected={"tableCount": 18, "tables": exp_names},
    )

    mism: list[dict] = []
    for t in TABLES:
        info = [dict(r) for r in con.execute(f'PRAGMA table_info("{t.name}")')]
        act_names = [r["name"] for r in info]
        exp_names_t = [col.name for col in t.columns]
        act_types = [str(r["type"]).upper() for r in info]
        exp_types = [_sqlite_type(col.type) for col in t.columns]
        act_pk = [r["name"] for r in sorted([r for r in info if int(r["pk"]) > 0],
                                           key=lambda r: int(r["pk"]))]
        exp_pk = list(t.primary_key)
        if act_names != exp_names_t:
            mism.append({"table": t.name, "issue": "columns", "expected": exp_names_t,
                         "actual": act_names})
        if act_types != exp_types:
            mism.append({"table": t.name, "issue": "types", "expected": exp_types,
                         "actual": act_types})
        if act_pk != exp_pk:
            mism.append({"table": t.name, "issue": "primaryKey", "expected": exp_pk,
                         "actual": act_pk})
    c.add(
        "18 表列名（顺序）/ 声明类型 / 主键均与 data_v1.schema.TABLES 一致",
        not mism,
        actual={"mismatchCount": len(mism), "mismatches": _cap(mism, 10)},
        expected="18 表 columns/types/primary_key 全部一致",
    )

    amd_cols = [dict(r)["name"] for r in con.execute('PRAGMA table_info("agent_metric_daily")')]
    exp_amd = ["id"] + list(METRIC_COLUMNS)
    c.add(
        "agent_metric_daily 列结构 == ['id'] + data_v1.metrics_v1.METRIC_COLUMNS",
        amd_cols == exp_amd,
        actual={"columns": amd_cols},
        expected={"columns": exp_amd},
    )


def _checks_metric_catalog(c: _Checks, out: Path, db_counts: dict[str, int]) -> None:
    try:
        v1 = _read_json(V1_METRIC_CATALOG)
    except Exception as exc:  # noqa: BLE001
        c.add("v1.1 metric_catalog 可只读对照", False, detail=_exc_text(exc))
        return
    v2 = _read_json(out / "catalog" / "metric_catalog.json")
    v1_ids = [m.get("metricId") for m in v1]
    v2_ids = [m.get("metricId") for m in v2] if isinstance(v2, list) else []
    c.add(
        "catalog/metric_catalog.json 含 10 个指标，metricId 与 v1.1 完全一致",
        isinstance(v2, list) and len(v2) == 10 and v2_ids == v1_ids,
        actual={"count": len(v2) if isinstance(v2, list) else None, "metricIds": v2_ids},
        expected={"count": 10, "metricIds": v1_ids},
    )
    if not (isinstance(v2, list) and len(v2) == 10 and len(v1) == 10):
        return

    spec_by_id = {s["metricId"]: s for s in METRIC_SPECS}
    hard_fields = (
        "aggregation", "allowedDimensions", "allowedFilters", "timeDimension",
        "eventTimeBasis", "domain", "metricName", "unit", "owner", "version",
    )
    mism: list[dict] = []
    for a, b in zip(v2, v1):
        mid = a.get("metricId")
        for field in hard_fields:
            if a.get(field) != b.get(field):
                mism.append({"metricId": mid, "field": field, "expected": b.get(field),
                             "actual": a.get(field)})
        spec = spec_by_id.get(mid)
        if spec is not None:
            for field in ("aggregation", "allowedDimensions", "allowedFilters", "timeDimension"):
                if a.get(field) != spec.get(field):
                    mism.append({"metricId": mid, "field": field + " (METRIC_SPECS)",
                                 "expected": spec.get(field), "actual": a.get(field)})
    c.add(
        "10 指标 aggregation / allowedDimensions / allowedFilters 等契约字段与 v1.1 及 METRIC_SPECS 一致",
        not mism,
        actual={"mismatchCount": len(mism), "mismatches": _cap(mism, 10)},
        expected="10 指标 contract 字段逐字段相等",
    )

    rest_fields = ("definition", "grain", "formula", "commonMistakes")
    mism2: list[dict] = []
    for a, b in zip(v2, v1):
        mid = a.get("metricId")
        for field in rest_fields:
            if a.get(field) != b.get(field):
                mism2.append({"metricId": mid, "field": field})
        exp_bd = str(b.get("businessDefinition", "")).replace("（720/936）", "")
        if a.get("businessDefinition") != exp_bd:
            mism2.append({"metricId": mid, "field": "businessDefinition",
                          "expected": exp_bd, "actual": a.get("businessDefinition")})
        extra_keys = sorted(set(a) - set(b))
        missing_keys = sorted(set(b) - set(a))
        if extra_keys or missing_keys:
            mism2.append({"metricId": mid, "field": "keys", "extra": extra_keys,
                          "missing": missing_keys})
    c.add(
        "10 指标其余目录字段与 v1.1 一致，businessDefinition 仅去掉旧规模文字（720/936）",
        not mism2,
        actual={"mismatchCount": len(mism2), "mismatches": _cap(mism2, 10)},
        expected="除 businessDefinition 的旧规模文字外，其余字段与 v1.1 完全相同",
    )

    # data_dictionary：18 表 rowCount 与实际 sqlite 一致
    try:
        dd = _read_json(out / "catalog" / "data_dictionary.json")
    except Exception as exc:  # noqa: BLE001
        c.add("catalog/data_dictionary.json 可读且 rowCount 与实际一致", False,
              detail=_exc_text(exc))
        return
    dtables = dd.get("tables", []) if isinstance(dd, dict) else []
    row_mism: list[dict] = []
    for t in dtables:
        name = t.get("name")
        if name in db_counts and t.get("rowCount") != db_counts[name]:
            row_mism.append({"table": name, "dictRowCount": t.get("rowCount"),
                             "sqliteRows": db_counts[name]})
    names_ok = [t.get("name") for t in dtables] and set(t.get("name") for t in dtables) == set(db_counts)
    allowed_tables = dd.get("text2sql_allowed_tables") if isinstance(dd, dict) else None
    ok = (
        isinstance(dd, dict) and dd.get("datasetVersion") == DATASET_VERSION
        and len(dtables) == 18 and names_ok and not row_mism
        and isinstance(allowed_tables, list) and len(allowed_tables) == 16
    )
    c.add(
        "catalog/data_dictionary.json 标 v2、18 表 rowCount 与实际 sqlite 一致（text2sql 白名单 16 表）",
        bool(ok),
        actual={"datasetVersion": dd.get("datasetVersion") if isinstance(dd, dict) else None,
                "tableCount": len(dtables), "rowCountMismatches": _cap(row_mism, 10),
                "text2sqlAllowedTables": len(allowed_tables) if isinstance(allowed_tables, list) else None},
        expected={"datasetVersion": DATASET_VERSION, "tableCount": 18, "text2sqlAllowedTables": 16},
    )


# ---------------------------------------------------------------------------
# 2. 行数 / 唯一键 / 基本完整性
# ---------------------------------------------------------------------------


def _checks_rows_integrity(c: _Checks, con: sqlite3.Connection, db_counts: dict[str, int]) -> None:
    minimums = {
        "enterprise_customer": 144, "product_package": 8, "marketing_campaign": 72,
        "sales_lead": 864, "sales_order": 2800, "service_contract": 1500,
        "service_ticket": 5200, "ticket_satisfaction": 2200,
    }
    too_small = [{"table": k, "actual": db_counts.get(k, 0), "minimum": v}
                 for k, v in minimums.items() if db_counts.get(k, 0) < v]
    c.add(
        "核心业务表行数达到口径下限（客户 144 / 产品 8 / 活动 ≥72 / 线索 ≥864 / 订单 ≥2800 / 合同 ≥1500 / 工单 ≥5200 / 满意度 ≥2200）",
        not too_small,
        actual={"belowMinimum": too_small,
                "counts": {k: db_counts.get(k) for k in minimums}},
        expected=minimums,
    )

    c.add(
        "agent_metric_daily 行数 > 0，agent_runtime_anomaly 行数 == 260",
        db_counts.get("agent_metric_daily", 0) > 0 and db_counts.get("agent_runtime_anomaly") == 260,
        actual={"agent_metric_daily": db_counts.get("agent_metric_daily"),
                "agent_runtime_anomaly": db_counts.get("agent_runtime_anomaly")},
        expected={"agent_metric_daily": ">0", "agent_runtime_anomaly": 260},
    )

    uq_specs = [
        ("service_ticket", "ticket_no"), ("sales_order", "order_no"),
        ("service_contract", "contract_no"), ("service_contract", "order_id"),
        ("contract_document", "document_id"), ("contract_document", "contract_no"),
        ("contract_version", "version_id"), ("contract_clause", "clause_id"),
        ("contract_sla_term", "id"), ("contract_penalty_tier", "id"),
        ("marketing_campaign", "id"), ("sales_lead", "id"),
    ]
    uq_issues: list[dict] = []
    uq_actual: dict[str, int] = {}
    for table, col in uq_specs:
        total = int(_scalar(con, f'SELECT COUNT(*) FROM "{table}"'))
        distinct = int(_scalar(con, f'SELECT COUNT(DISTINCT "{col}") FROM "{table}"'))
        uq_actual[f"{table}.{col}"] = total - distinct
        if total != distinct:
            uq_issues.append({"table": table, "column": col, "rows": total, "distinct": distinct})
    if db_counts.get("agent_runtime_anomaly") == 260:
        d = int(_scalar(con, "SELECT COUNT(DISTINCT case_id) FROM agent_runtime_anomaly"))
        uq_actual["agent_runtime_anomaly.case_id"] = 260 - d
        if d != 260:
            uq_issues.append({"table": "agent_runtime_anomaly", "column": "case_id", "rows": 260,
                              "distinct": d})
    c.add(
        "业务唯一键无重复（ticket_no / order_no / contract_no / document_id / version_id / clause_id / order_id 1:1 等）",
        not uq_issues,
        actual={"duplicateCounts": uq_actual, "issues": uq_issues},
        expected="全部唯一列 COUNT(*) == COUNT(DISTINCT)",
    )

    # 枚举 / 维度覆盖
    enum_specs = [
        ("service_ticket", "status", {"OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"}),
        ("service_ticket", "category", {"CLOUD", "IOT", "NETWORK", "ACCOUNT"}),
        ("service_ticket", "priority", {"LOW", "NORMAL", "HIGH", "URGENT"}),
        ("ticket_satisfaction", "score", {1, 2, 3, 4, 5}),
        ("sales_order", "status", {"APPROVED", "PENDING_APPROVAL", "REJECTED", "CANCELLED"}),
        ("service_contract", "status", {"ACTIVE", "EXPIRED", "TERMINATED"}),
        ("sales_lead", "stage", {"NEW", "QUALIFIED", "PROPOSAL", "WON", "LOST"}),
        ("marketing_campaign", "status", {"DRAFT", "ACTIVE", "ENDED"}),
        ("marketing_campaign", "campaign_type", {"DISCOUNT", "COUPON", "REFERRAL"}),
        ("enterprise_customer", "region", set(REGIONS)),
        ("enterprise_customer", "industry", set(INDUSTRIES)),
    ]
    enum_actual: dict[str, list] = {}
    enum_missing: dict[str, list] = {}
    for table, col, expected in enum_specs:
        vals = [r[0] for r in con.execute(f'SELECT DISTINCT "{col}" FROM "{table}"')]
        enum_actual[f"{table}.{col}"] = sorted(vals, key=str)
        miss = sorted(expected - set(vals), key=str)
        if miss:
            enum_missing[f"{table}.{col}"] = miss
    c.add(
        "枚举/维度取值齐全（工单四态四类四档、评价 1–5 分、订单四态、合同三态、线索五阶段、活动三态三类、6 区域×6 行业）",
        not enum_missing,
        actual={"missing": enum_missing},
        expected="各枚举/维度取值集合完整覆盖",
    )

    # 满意度只挂 CLOSED、无孤儿、一票一评
    sat_total = db_counts.get("ticket_satisfaction", 0)
    sat_bad_status = int(_scalar(
        con,
        "SELECT COUNT(*) FROM ticket_satisfaction s LEFT JOIN service_ticket t ON t.id=s.ticket_id "
        "WHERE t.id IS NULL OR t.status<>'CLOSED'",
    ))
    sat_dup = sat_total - int(_scalar(con, "SELECT COUNT(DISTINCT ticket_id) FROM ticket_satisfaction"))
    sat_bad_score = int(_scalar(
        con, "SELECT COUNT(*) FROM ticket_satisfaction WHERE score IS NULL OR score<1 OR score>5"))
    c.add(
        "ticket_satisfaction 仅挂 CLOSED 工单、无孤儿、一票一评、score∈[1,5]",
        sat_bad_status == 0 and sat_dup == 0 and sat_bad_score == 0,
        actual={"rows": sat_total, "notClosedOrOrphan": sat_bad_status,
                "duplicateTicketIds": sat_dup, "invalidScores": sat_bad_score},
        expected={"notClosedOrOrphan": 0, "duplicateTicketIds": 0, "invalidScores": 0},
    )

    # APPROVED 订单 ↔ 合同 1:1
    approved = int(_scalar(con, "SELECT COUNT(*) FROM sales_order WHERE status='APPROVED'"))
    contracts = db_counts.get("service_contract", 0)
    contract_bad_order = int(_scalar(
        con,
        "SELECT COUNT(*) FROM service_contract c LEFT JOIN sales_order o ON o.id=c.order_id "
        "WHERE o.id IS NULL OR o.status<>'APPROVED'",
    ))
    approved_no_contract = int(_scalar(
        con,
        "SELECT COUNT(*) FROM sales_order o LEFT JOIN service_contract c ON c.order_id=o.id "
        "WHERE o.status='APPROVED' AND c.id IS NULL",
    ))
    ent_mismatch = int(_scalar(
        con,
        "SELECT COUNT(*) FROM service_contract c JOIN sales_order o ON o.id=c.order_id "
        "WHERE c.enterprise_id<>o.enterprise_id",
    ))
    c.add(
        "APPROVED 订单与 service_contract 严格 1:1（订单数==合同数、无孤儿、企业一致、无重复 order_id）",
        approved == contracts and contract_bad_order == 0 and approved_no_contract == 0
        and ent_mismatch == 0,
        actual={"approvedOrders": approved, "contracts": contracts,
                "contractsNotApprovedOrOrphan": contract_bad_order,
                "approvedWithoutContract": approved_no_contract,
                "enterpriseMismatch": ent_mismatch},
        expected={"approvedOrders": "== contracts", "bad": 0},
    )

    # 业务外键引用完整性
    fk_checks: dict[str, int] = {}
    fk_sqls = {
        "ticket_ent_orphan": "SELECT COUNT(*) FROM service_ticket t LEFT JOIN enterprise_customer e ON e.id=t.enterprise_id WHERE e.id IS NULL",
        "ticket_contract_orphan": "SELECT COUNT(*) FROM service_ticket t LEFT JOIN service_contract c ON c.id=t.contract_id WHERE t.contract_id IS NOT NULL AND c.id IS NULL",
        "ticket_contract_ent_mismatch": "SELECT COUNT(*) FROM service_ticket t JOIN service_contract c ON c.id=t.contract_id WHERE t.enterprise_id<>c.enterprise_id",
        "order_ent_orphan": "SELECT COUNT(*) FROM sales_order o LEFT JOIN enterprise_customer e ON e.id=o.enterprise_id WHERE e.id IS NULL",
        "order_product_orphan": "SELECT COUNT(*) FROM sales_order o LEFT JOIN product_package p ON p.id=o.product_id WHERE p.id IS NULL",
        "order_campaign_orphan": "SELECT COUNT(*) FROM sales_order o LEFT JOIN marketing_campaign c ON c.id=o.campaign_id WHERE o.campaign_id IS NOT NULL AND c.id IS NULL",
        "contract_ent_orphan": "SELECT COUNT(*) FROM service_contract c LEFT JOIN enterprise_customer e ON e.id=c.enterprise_id WHERE e.id IS NULL",
        "lead_ent_orphan": "SELECT COUNT(*) FROM sales_lead l LEFT JOIN enterprise_customer e ON e.id=l.enterprise_id WHERE e.id IS NULL",
        "sat_ticket_orphan": "SELECT COUNT(*) FROM ticket_satisfaction s LEFT JOIN service_ticket t ON t.id=s.ticket_id WHERE t.id IS NULL",
    }
    for key, sql in fk_sqls.items():
        fk_checks[key] = int(_scalar(con, sql))
    c.add(
        "业务外键引用完整（工单↔企业/合同、订单↔企业/产品/活动、合同↔企业、线索↔企业、评价↔工单）",
        all(v == 0 for v in fk_checks.values()),
        actual={"orphanOrMismatch": fk_checks},
        expected="全部为 0",
    )


# ---------------------------------------------------------------------------
# 3. 合同层（与 v1.1 原样一致）
# ---------------------------------------------------------------------------


def _table_checksum(con: sqlite3.Connection, table_name: str) -> dict:
    """与 build_data_baseline_v1.table_stats 完全相同的逐行序列化口径。"""
    t = TABLE_BY_NAME[table_name]
    order_by = ", ".join(f'"{c}"' for c in t.primary_key)
    h = hashlib.sha256()
    n = 0
    for row in con.execute(f'SELECT * FROM "{table_name}" ORDER BY {order_by}'):
        d = {k: row[k] for k in row.keys()}
        h.update(json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                            default=str).encode("utf-8"))
        h.update(b"\n")
        n += 1
    return {"name": table_name, "row_count": n, "checksum_sha256": h.hexdigest()}


def _checks_contract_layer(c: _Checks, con: sqlite3.Connection, out: Path,
                           db_counts: dict[str, int]) -> None:
    row_actual = {k: db_counts.get(k) for k in EXPECTED_CONTRACT_ROWS}
    c.add(
        "合同文本层 5 表行数原样保持 v1.1：24 文档 / 37 版本 / 5151 条款 / 259 SLA / 148 赔付档",
        row_actual == EXPECTED_CONTRACT_ROWS,
        actual=row_actual,
        expected=EXPECTED_CONTRACT_ROWS,
    )

    # 5 表 checksum 对照 v1.1 manifest
    try:
        v1_manifest = _read_json(V1_MANIFEST)
        v1_tables = {t["name"]: t for t in v1_manifest.get("tables", [])}
    except Exception as exc:  # noqa: BLE001
        c.add("v1.1 manifest 可只读对照合同层 checksum", False, detail=_exc_text(exc))
        v1_tables = {}
    checksum_mism: list[dict] = []
    checksum_actual: dict[str, str] = {}
    for name in EXPECTED_CONTRACT_ROWS:
        ours = _table_checksum(con, name)
        checksum_actual[name] = ours["checksum_sha256"][:16]
        v1_entry = v1_tables.get(name, {})
        if ours["checksum_sha256"] != v1_entry.get("checksum_sha256") or \
                ours["row_count"] != v1_entry.get("row_count"):
            checksum_mism.append({"table": name, "v2Rows": ours["row_count"],
                                  "v1Rows": v1_entry.get("row_count"),
                                  "v2ChecksumPrefix": ours["checksum_sha256"][:16],
                                  "v1ChecksumPrefix": str(v1_entry.get("checksum_sha256"))[:16]})
    c.add(
        "合同文本层 5 表逐行 checksum 与 v1.1 manifest.tables 完全相同（原样复制）",
        bool(v1_tables) and not checksum_mism,
        actual={"mismatches": checksum_mism, "v2ChecksumPrefix16": checksum_actual},
        expected="5 表 checksum_sha256 与 v1.1 manifest.tables 一致",
    )

    # contract_files 37 个与 v1.1 manifest 逐文件 sha/bytes 一致
    try:
        v1_files = [f for f in v1_manifest.get("files", [])
                    if str(f.get("path", "")).startswith("contract_files/")]
    except Exception:  # noqa: BLE001
        v1_files = []
    v2_dir = out / "contract_files"
    v2_paths = sorted(p.relative_to(out).as_posix() for p in v2_dir.rglob("*") if p.is_file()) \
        if v2_dir.is_dir() else []
    v1_map = {f["path"]: f for f in v1_files}
    v2_set = set(v2_paths)
    missing = sorted(set(v1_map) - v2_set)
    extra = sorted(v2_set - set(v1_map))
    content_mism: list[dict] = []
    for rel in sorted(v2_set & set(v1_map)):
        p = out / rel
        size = p.stat().st_size
        sha = _sha256_file(p)
        exp = v1_map[rel]
        if size != exp.get("bytes") or sha != exp.get("sha256"):
            content_mism.append({"path": rel, "bytes": size, "expectedBytes": exp.get("bytes")})
    ok = len(v2_paths) == 37 and len(v1_files) == 37 and not missing and not extra \
        and not content_mism
    c.add(
        "contract_files/ 37 个文件与 v1.1 manifest 的 contract_files 条目 sha256/bytes 逐文件一致（无缺/无多）",
        ok,
        actual={"v2FileCount": len(v2_paths), "v1FileCount": len(v1_files), "missing": missing,
                "extra": extra, "contentMismatch": content_mism},
        expected={"v2FileCount": 37, "v1FileCount": 37, "missing": [], "extra": [],
                  "contentMismatch": []},
    )

    # 24 个文档合同号：v2 service_contract 同号且企业/起止/金额/状态与 v1.1 一致
    try:
        v1_con = _open_sqlite_ro(V1_SQLITE)
    except Exception as exc:  # noqa: BLE001
        c.add("v1.1 sqlite 可只读对照 24 个锚点合同", False, detail=_exc_text(exc))
        return
    try:
        v1_docs = [dict(r) for r in v1_con.execute(
            "SELECT contract_no, enterprise_id FROM contract_document ORDER BY contract_no")]
        v1_anchor_rows = [dict(r) for r in v1_con.execute(
            "SELECT s.contract_no, s.enterprise_id, s.start_date, s.end_date, s.amount, s.status "
            "FROM service_contract s JOIN contract_document d ON d.contract_no=s.contract_no "
            "ORDER BY s.contract_no")]
    finally:
        v1_con.close()
    v2_anchor_rows = [dict(r) for r in con.execute(
        "SELECT s.contract_no, s.enterprise_id, s.start_date, s.end_date, s.amount, s.status "
        "FROM service_contract s JOIN contract_document d ON d.contract_no=s.contract_no "
        "ORDER BY s.contract_no")]
    v2_contract_nos = {r[0] for r in con.execute("SELECT contract_no FROM service_contract")}
    v2_doc_nos = [r[0] for r in con.execute("SELECT contract_no FROM contract_document ORDER BY contract_no")]
    v1_map_by_no = {r["contract_no"]: r for r in v1_anchor_rows}
    v2_map_by_no = {r["contract_no"]: r for r in v2_anchor_rows}
    anchor_mism: list[dict] = []
    for r in v1_anchor_rows:
        no = r["contract_no"]
        v2r = v2_map_by_no.get(no)
        if v2r is None:
            anchor_mism.append({"contract_no": no, "issue": "missing_in_v2_or_document_join"})
            continue
        for field in ("enterprise_id", "start_date", "end_date", "status"):
            if v2r.get(field) != r.get(field):
                anchor_mism.append({"contract_no": no, "field": field,
                                    "v1": r.get(field), "v2": v2r.get(field)})
        try:
            amt_ok = abs(float(v2r.get("amount")) - float(r.get("amount"))) <= 0.005
        except Exception:  # noqa: BLE001
            amt_ok = False
        if not amt_ok:
            anchor_mism.append({"contract_no": no, "field": "amount",
                                "v1": r.get("amount"), "v2": v2r.get("amount")})
    doc_nos_ok = set(v1_docs and [d["contract_no"] for d in v1_docs]) == set(v2_doc_nos)
    all_in_v2 = all(r["contract_no"] in v2_contract_nos for r in v1_anchor_rows)
    ok = (len(v1_docs) == 24 and len(v1_anchor_rows) == 24 and len(v2_anchor_rows) == 24
          and all_in_v2 and doc_nos_ok and not anchor_mism)
    c.add(
        "24 个合同文档合同号在 v2 service_contract 中同号存在，企业/起止日/金额/状态与 v1.1 一致",
        ok,
        actual={"v1AnchorRows": len(v1_anchor_rows), "v2AnchorRows": len(v2_anchor_rows),
                "v1DocNos": len(v1_docs), "v2DocNos": len(v2_doc_nos),
                "allInV2ServiceContract": all_in_v2, "docContractNoSetsEqual": doc_nos_ok,
                "mismatches": _cap(anchor_mism, 10)},
        expected={"anchors": 24, "mismatches": 0},
    )


# ---------------------------------------------------------------------------
# 4. 指标全量复算对账
# ---------------------------------------------------------------------------


def _rebuild_metric_rows(con: sqlite3.Connection) -> list[tuple]:
    """从 sqlite 业务表读回事实，用 data_v1.metrics_v1.build_metric_rows 原函数重算全量指标行。"""
    core: dict[str, list[dict]] = {}
    for name in ("enterprise_customer", "product_package", "sales_order", "service_contract",
                 "service_ticket", "ticket_satisfaction", "sales_lead"):
        core[name] = [dict(r) for r in con.execute(f'SELECT * FROM "{name}"')]
    return build_metric_rows(core)


def _checks_metric_reconciliation(c: _Checks, con: sqlite3.Connection, rebuilt: list[tuple],
                                  summary: dict) -> None:
    metric_order = [s["metricId"] for s in METRIC_SPECS]
    by_rebuilt: dict[str, list[str]] = defaultdict(list)
    sums_rebuilt: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    for r in rebuilt:
        m = r[1]
        by_rebuilt[m].append(_norm_metric_row(r))
        vals = _dec4(r[10])
        if vals is not None:
            sums_rebuilt[m] += vals

    # 仅含 10 个合法指标 + anomaly_case_id 全 NULL
    db_metrics = sorted(r[0] for r in con.execute("SELECT DISTINCT metric_id FROM agent_metric_daily"))
    null_case = int(_scalar(con, "SELECT COUNT(*) FROM agent_metric_daily WHERE anomaly_case_id IS NOT NULL"))
    c.add(
        "agent_metric_daily 仅含 10 个合法 metric_id，anomaly_case_id 全为 NULL",
        db_metrics == sorted(metric_order) and null_case == 0,
        actual={"metricIds": db_metrics, "nonNullAnomalyCaseIds": null_case},
        expected={"metricIds": sorted(metric_order), "nonNullAnomalyCaseIds": 0},
    )

    sql = "SELECT " + ", ".join(f'"{c_}"' for c_ in METRIC_COLUMNS) + \
          " FROM agent_metric_daily WHERE metric_id=?"
    total_rebuilt = 0
    total_db = 0
    for metric in metric_order:
        exp = by_rebuilt.get(metric, [])
        exp.sort()
        db_rows = con.execute(sql, (metric,)).fetchall()
        act = [_norm_metric_row(tuple(r)) for r in db_rows]
        act.sort()
        total_rebuilt += len(exp)
        total_db += len(act)
        exp_digest = hashlib.sha256("\n".join(exp).encode("utf-8")).hexdigest()
        act_digest = hashlib.sha256("\n".join(act).encode("utf-8")).hexdigest()
        act_sum = Decimal("0")
        for r in db_rows:
            d = _dec4(r[10])
            if d is not None:
                act_sum += d
        mismatches: list[dict] = []
        if exp != act:
            for a, b in zip(exp, act):
                if a != b:
                    mismatches.append({"rebuilt": a[:220], "db": b[:220]})
                    if len(mismatches) >= 3:
                        break
            if not mismatches and len(exp) != len(act):
                mismatches.append({"rebuiltRows": len(exp), "dbRows": len(act)})
        passed = len(exp) == len(act) and exp_digest == act_digest
        c.add(
            f"指标对账 {metric}：由业务事实按 v1.1 原口径全量复算并逐行比对 agent_metric_daily（多集合 sha256）",
            passed,
            actual={
                "metricId": metric, "rebuiltRows": len(exp), "dbRows": len(act),
                "rebuiltValueSum": float(sums_rebuilt.get(metric, Decimal("0"))),
                "dbValueSum": float(act_sum),
                "rowDigestPrefix16": act_digest[:16],
                "mismatchSamples": mismatches,
            },
            expected=f"全部 {metric} 行（enterprise_id/metric/date/dims/value/anomaly_case_id）与业务事实复算逐行一致",
        )

    c.add(
        "10 指标全量复算对账汇总：行数合计与逐指标行数吻合、两端总和一致",
        total_rebuilt == total_db == len(rebuilt) and total_rebuilt > 0,
        actual={"rebuiltRows": total_rebuilt, "dbRows": total_db, "metricCount": len(metric_order),
                "dbMetricRowCount": int(_scalar(con, "SELECT COUNT(*) FROM agent_metric_daily"))},
        expected="rebuiltRows == dbRows == agent_metric_daily 实际行数 > 0",
    )
    summary["metricRows"] = total_db
    summary["metricRowCounts"] = {m: len(by_rebuilt.get(m, [])) for m in metric_order}


EVENT_METRIC_IDS = sorted(set(DIRECTION) | {"lead_conversion_rate"})


def _build_event_metric_index(con: sqlite3.Connection) -> MetricIndex:
    """仅加载事件会用到的 8 个指标的 DB 行（与 anomalies_v2.MetricIndex 完全同口径）。"""
    cols = ", ".join(f'"{c_}"' for c_ in METRIC_COLUMNS)
    placeholders = ",".join("?" for _ in EVENT_METRIC_IDS)
    mi = MetricIndex([])
    sql = f"SELECT {cols} FROM agent_metric_daily WHERE metric_id IN ({placeholders})"
    for row in con.execute(sql, tuple(EVENT_METRIC_IDS)):
        r = tuple(row)
        mi.by[r[1]][r[2]].append(r)
    return mi


def _count_scope_rows(mi: MetricIndex, metric: str, scope: dict, start_d: date,
                      end_d: date) -> int:
    n = 0
    d = start_d
    while d <= end_d:
        for r in mi.by[metric].get(d.isoformat(), ()):
            if MetricIndex.match(r, scope):
                n += 1
        d += timedelta(days=1)
    return n


# ---------------------------------------------------------------------------
# 5. 事件 / 拆分 / 机制结构
# ---------------------------------------------------------------------------


def _checks_events_structure(c: _Checks, events: list[dict]) -> None:
    if not events:
        c.add("anomaly_events.jsonl 非空可校验", False, actual={"rows": 0})
        return
    ids = [e.get("case_id") for e in events]
    expected_ids = [f"CASE-{i}" for i in range(201, 461)]
    ids_ok = len(events) == 260 and len(set(ids)) == 260 and set(ids) == set(expected_ids)
    c.add(
        "anomaly_events.jsonl 共 260 条，case_id 恰为 CASE-201..CASE-460 唯一（全局编号，无重复/无缺号）",
        ids_ok,
        actual={"rows": len(events), "uniqueCaseIds": len(set(ids)),
                "missing": sorted(set(expected_ids) - set(ids))[:10],
                "extra": sorted(set(ids) - set(expected_ids))[:10]},
        expected={"rows": 260, "caseIds": "CASE-201..CASE-460"},
    )
    old_ids = sorted(i for i in set(ids) if re.fullmatch(r"CASE-(?:0\d\d|1[0-5]\d)", str(i)))
    c.add(
        "无 v1.1 / pre-v1 旧 case_id（CASE-001..050、CASE-101..150）混入",
        not old_ids,
        actual={"oldIds": old_ids[:10]},
        expected=[],
    )

    main = _main_events(events)
    robust = _robust_events(events)
    rob_splits = sorted({str(_gt(e).get("split")) for e in robust})
    c.add(
        "主集 240 条 + 鲁棒性 20 条；鲁棒性 split 全为 test_robustness（不进入 source/dev/locked）",
        len(main) == 240 and len(robust) == 20 and rob_splits == ["test_robustness"],
        actual={"main": len(main), "robust": len(robust), "robustSplits": rob_splits,
                "robustExpectedBehaviors": dict(Counter(_gt(e).get("expected_behavior") for e in robust))},
        expected={"main": 240, "robust": 20, "robustSplits": ["test_robustness"]},
    )

    main_splits = Counter(_gt(e).get("split") for e in main)
    c.add(
        "主集 split 分布：experience_source 120 / dev 60 / locked_test 60（互斥且并集=240）",
        dict(main_splits) == EXPECTED_MAIN_SPLITS,
        actual=dict(main_splits),
        expected=EXPECTED_MAIN_SPLITS,
    )

    # 每机制 16 条 = 9 单 + 7 双
    groups: dict[str, list[dict]] = defaultdict(list)
    other_mechs: list[str] = []
    for e in main:
        m = _gt(e).get("primary_mechanism_id")
        if m in MECHANISM_IDS:
            groups[m].append(e)
        else:
            other_mechs.append(str(m))
    mech_counts = {m: len(groups.get(m, [])) for m in MECHANISM_IDS}
    single_counts = {m: sum(1 for e in groups.get(m, []) if len(_gt(e).get("causes", [])) == 1)
                     for m in MECHANISM_IDS}
    dual_counts = {m: sum(1 for e in groups.get(m, []) if len(_gt(e).get("causes", [])) == 2)
                   for m in MECHANISM_IDS}
    bad_cause_len = [{"case_id": e.get("case_id"), "causeCount": len(_gt(e).get("causes", []))}
                     for e in main if len(_gt(e).get("causes", [])) not in (1, 2)]
    ok = (not other_mechs and not bad_cause_len
          and all(v == 16 for v in mech_counts.values())
          and all(v == 9 for v in single_counts.values())
          and all(v == 7 for v in dual_counts.values()))
    c.add(
        "15 个机制 × 16 条主 case；每机制 9 单因 + 7 双因；无未知机制 / 非法 causes 长度",
        ok,
        actual={"mechanismCounts": mech_counts, "singleCounts": single_counts,
                "dualCounts": dual_counts, "unknownMechanisms": sorted(set(other_mechs)),
                "badCauseLen": _cap(bad_cause_len, 5)},
        expected="每机制 16 = 9 单因 + 7 双因（全局 135 单 + 105 双）",
    )

    split_breakdown: dict[str, dict[str, dict[str, int]]] = {}
    split_mism: list[str] = []
    for m in MECHANISM_IDS:
        per: dict[str, dict[str, int]] = {}
        for sp in ("experience_source", "dev", "locked_test"):
            es = [e for e in groups.get(m, []) if _gt(e).get("split") == sp]
            per[sp] = {
                "single_cause": sum(1 for e in es if len(_gt(e).get("causes", [])) == 1),
                "dual_cause": sum(1 for e in es if len(_gt(e).get("causes", [])) == 2),
            }
        split_breakdown[m] = per
        if per != EXPECTED_MECH_SPLIT_SINGLE_DUAL:
            split_mism.append(m)
    c.add(
        "每机制 split 单/双因明细：source 5单+3双 / dev 2单+2双 / locked 2单+2双",
        not split_mism,
        actual={"perMechanism": split_breakdown, "mismatchedMechanisms": split_mism},
        expected=EXPECTED_MECH_SPLIT_SINGLE_DUAL,
    )

    # region / industry 覆盖（从事件 scope 实际值聚合）
    cov: dict[str, dict[str, list[str]]] = {}
    cov_bad: list[str] = []
    scope_bad_dims: list[dict] = []
    scope_style_actual: dict[str, dict[str, int]] = {}
    variant_bad: list[dict] = []
    axes_bad: list[str] = []
    diff_bad: list[str] = []
    diff_counts: dict[str, dict[str, int]] = {}
    variant_counts: dict[str, dict[str, int]] = {}
    for m in MECHANISM_IDS:
        es = groups.get(m, [])
        regs = sorted({e["scope"]["region"] for e in es if isinstance(e.get("scope"), dict)
                       and e["scope"].get("region") is not None})
        inds = sorted({e["scope"]["industry"] for e in es if isinstance(e.get("scope"), dict)
                       and e["scope"].get("industry") is not None})
        cov[m] = {"regions": regs, "industries": inds}
        if len(regs) < 3 or len(inds) < 3 or not set(regs) <= set(REGIONS) \
                or not set(inds) <= set(INDUSTRIES):
            cov_bad.append(m)
        style_counts = Counter()
        for e in es:
            sc = e.get("scope") if isinstance(e.get("scope"), dict) else {}
            keys = set(sc)
            if len(sc) == 1 and keys <= {"region", "industry"}:
                style = "single_scope"
            elif keys == {"region", "industry"}:
                style = "compound_scope"
            else:
                style = "other"
                scope_bad_dims.append({"case_id": e.get("case_id"), "scope": sc})
            style_counts[style] += 1
            gt = _gt(e)
            axis = gt.get("variant_axis")
            if axis not in VARIANT_AXES:
                axes_bad.append(str(e.get("case_id")))
            exp_vv = f"V2:{axis}:{style}"
            if gt.get("variant_value") != exp_vv:
                variant_bad.append({"case_id": e.get("case_id"), "expected": exp_vv,
                                    "actual": gt.get("variant_value")})
            if gt.get("difficulty_tier") not in DIFFICULTY_TIERS:
                diff_bad.append(str(e.get("case_id")))
        scope_style_actual[m] = dict(style_counts)
        variant_counts[m] = dict(Counter(_gt(e).get("variant_axis") for e in es))
        diff_counts[m] = dict(Counter(_gt(e).get("difficulty_tier") for e in es))
    c.add(
        "每机制覆盖 ≥3 个 region、≥3 个 industry，且仅使用合法 REGIONS/INDUSTRIES 值",
        not cov_bad,
        actual={"mismatchedMechanisms": cov_bad,
                "minRegionCount": min(len(v["regions"]) for v in cov.values()),
                "minIndustryCount": min(len(v["industries"]) for v in cov.values()),
                "perMechanismCounts": {m: {"regions": len(v["regions"]),
                                           "industries": len(v["industries"])}
                                       for m, v in cov.items()}},
        expected="每机制 region ≥3、industry ≥3",
    )

    style_mism = [m for m in MECHANISM_IDS
                  if scope_style_actual[m].get("single_scope", 0) != 4
                  or scope_style_actual[m].get("compound_scope", 0) != 12
                  or scope_style_actual[m].get("other", 0) != 0]
    c.add(
        "每机制 single_scope=4 / compound_scope=12（单维 scope 仅 region 或 industry；复合 scope=region×industry）",
        not style_mism and not scope_bad_dims,
        actual={"perMechanism": scope_style_actual, "invalidScope": _cap(scope_bad_dims, 5)},
        expected={"single_scope": 4, "compound_scope": 12, "perMechanism": True},
    )

    variant_ok = (not axes_bad and not variant_bad and all(
        all(variant_counts[m].get(ax, 0) >= 2 for ax in VARIANT_AXES) for m in MECHANISM_IDS))
    c.add(
        "每机制 5 个 variant_axis 各 ≥2 条，variant_value == 'V2:{axis}:{scope_style}' 自洽",
        variant_ok,
        actual={"minCountPerAxis": min(variant_counts[m].get(ax, 0)
                                       for m in MECHANISM_IDS for ax in VARIANT_AXES),
                "badValue": _cap(variant_bad, 5), "badAxisCaseIds": _cap(axes_bad, 5),
                "perMechanism": variant_counts},
        expected="每机制每轴 ≥2 且 variant_value 编码一致",
    )

    diff_ok = (not diff_bad and all(
        all(diff_counts[m].get(tier, 0) >= 3 for tier in DIFFICULTY_TIERS)
        for m in MECHANISM_IDS))
    c.add(
        "每机制 easy/medium/hard 各 ≥3 条（15 机制 × 16 条覆盖三档难度）",
        diff_ok,
        actual={"minCountPerTier": min(diff_counts[m].get(t, 0)
                                       for m in MECHANISM_IDS for t in DIFFICULTY_TIERS),
                "badCaseIds": _cap(diff_bad, 5), "perMechanism": diff_counts},
        expected="每机制每难度 ≥3",
    )

    # metric → mechanism / family
    metric_map: dict[str, set[str]] = defaultdict(set)
    family_map: dict[str, set[str]] = defaultdict(set)
    for e in main:
        metric = e.get("metric_id")
        mech = _gt(e).get("primary_mechanism_id")
        metric_map[metric].add(mech)
        family_map[metric].add(MECH_BY_ID.get(mech, {}).get("family"))
    m2m = {k: sorted(v, key=str) for k, v in metric_map.items()}
    m2f = {k: sorted(v, key=str) for k, v in family_map.items()}
    weak = [k for k, v in m2m.items() if len(v) < 2]
    cross_ok = (len(m2f.get("ticket_count", [])) >= 2
                and len(m2f.get("ticket_satisfaction_avg", [])) >= 2)
    unknown_metric = sorted(set(m2m) - set(EVENT_METRIC_IDS))
    c.add(
        "事件指标→机制：每个主指标 ≥2 个机制；ticket_count 与 ticket_satisfaction_avg 各跨 ≥2 个 family；无 metric_id→mechanism_id 单射",
        not weak and cross_ok and not unknown_metric,
        actual={"metricMechanismMap": m2m, "metricFamilyMap": m2f,
                "weakMetrics": weak, "unknownMetrics": unknown_metric},
        expected="每指标 ≥2 机制；ticket_count、ticket_satisfaction_avg 各 ≥2 family",
    )

    # template_id
    tids = [_gt(e).get("template_id") for e in main]
    cross_split: dict[str, list[str]] = {}
    tpl_splits: dict[str, set[str]] = defaultdict(set)
    for e in main:
        tpl_splits[str(_gt(e).get("template_id"))].add(str(_gt(e).get("split")))
    for t, sp in tpl_splits.items():
        if len(sp) > 1:
            cross_split[t] = sorted(sp)
    src_locked = sorted(t for t, sp in tpl_splits.items()
                        if "experience_source" in sp and "locked_test" in sp)
    block_mism: list[dict] = []
    mech_blocks: dict[str, list[int]] = defaultdict(list)
    for e in main:
        gt = _gt(e)
        tpl = str(gt.get("template_id"))
        m = re.fullmatch(r"([A-Z0-9_]+):tpl(\d{2})", tpl)
        if not m:
            block_mism.append({"case_id": e.get("case_id"), "template_id": tpl, "issue": "format"})
            continue
        mech, block = m.group(1), int(m.group(2))
        mech_blocks[mech].append(block)
        if mech != gt.get("primary_mechanism_id"):
            block_mism.append({"case_id": e.get("case_id"), "issue": "mech_prefix_mismatch"})
        exp_split = "experience_source" if block <= 7 else ("dev" if block <= 11 else "locked_test")
        if exp_split != gt.get("split"):
            block_mism.append({"case_id": e.get("case_id"), "issue": "block_split_mismatch",
                               "block": block, "split": gt.get("split")})
    blocks_incomplete = [m for m in MECHANISM_IDS if sorted(mech_blocks.get(m, [])) != list(range(16))]
    ok = (len(tids) == 240 and len(set(tids)) == 240 and not cross_split and not src_locked
          and not block_mism and not blocks_incomplete)
    c.add(
        "主集 template_id 240 个唯一、不跨 split、source→locked 为 0；每机制 block 0..15 各 1 条且 block 与 split 自洽",
        ok,
        actual={"unique": len(set(tids)), "crossSplit": cross_split,
                "sourceToLocked": src_locked, "blockMismatches": _cap(block_mism, 8),
                "blocksIncompleteMechanisms": blocks_incomplete},
        expected={"unique": 240, "crossSplit": {}, "sourceToLocked": [],
                  "blocksPerMechanism": "0..15"},
    )

    all_tids = [_gt(e).get("template_id") for e in events]
    c.add(
        "全部 260 条（含鲁棒性）template_id 唯一，不与主集模板冲突",
        len(all_tids) == 260 and len(set(all_tids)) == 260,
        actual={"unique": len(set(all_tids)), "rows": len(all_tids)},
        expected={"unique": 260},
    )

    # 鲁棒性 8/6/6
    beh_counts = Counter(_gt(e).get("expected_behavior") for e in robust)
    c.add(
        "鲁棒性 20 条：8 NO_CAUSE(ABSTAIN) / 6 AMBIGUOUS(CLARIFY) / 6 FALSE_PREMISE(FLAG_PREMISE)",
        dict(beh_counts) == EXPECTED_ROBUST_BEHAVIORS,
        actual=dict(beh_counts),
        expected=EXPECTED_ROBUST_BEHAVIORS,
    )

    # NO_CAUSE / FALSE_PREMISE 空标签
    empty_viol: list[dict] = []
    for e in robust:
        gt = _gt(e)
        if gt.get("expected_behavior") not in ("ABSTAIN", "FLAG_PREMISE"):
            continue
        ev = gt.get("evidence", {})
        issues: list[str] = []
        if gt.get("causes") != []:
            issues.append("causes_nonempty")
        for f in ("root_cause_family", "root_cause_label", "root_cause_text", "mechanism_id",
                  "primary_mechanism_id", "expected_owner", "expected_sop"):
            if gt.get(f) is not None:
                issues.append(f + "_not_null")
        for f in ("expected_drill_path", "expected_actions", "expected_evidence_refs"):
            if gt.get(f) != []:
                issues.append(f + "_nonempty")
        for f in ("primary_sufficient_sets", "secondary_sufficient_sets", "support_refs",
                  "distractor_refs"):
            if ev.get(f) != []:
                issues.append(f + "_nonempty")
        if issues:
            empty_viol.append({"case_id": e.get("case_id"), "issues": issues})
    c.add(
        "NO_CAUSE / FALSE_PREMISE：causes=[]、六项根因/owner/sop 字段为 None、证据集会/actions 均为空",
        not empty_viol,
        actual={"violations": _cap(empty_viol, 10)},
        expected=[],
    )

    # AMBIGUOUS 两因 0.5/0.5，expected_behavior CLARIFY
    amb_viol: list[dict] = []
    amb_cases = [e for e in robust if _gt(e).get("expected_behavior") == "CLARIFY"]
    for e in amb_cases:
        gt = _gt(e)
        causes = gt.get("causes", [])
        issues = []
        if len(causes) != 2:
            issues.append("cause_len!=2")
        else:
            shares = [round(float(c.get("share", -1)), 6) for c in causes]
            if any(abs(s - 0.5) > 1e-9 for s in shares):
                issues.append("shares_not_0.5")
            if causes[0].get("mechanism_id") == causes[1].get("mechanism_id"):
                issues.append("duplicate_mechanisms")
            for cause in causes:
                m = MECH_BY_ID.get(cause.get("mechanism_id"))
                if m is None or cause.get("family") != m["family"] \
                        or cause.get("label") != cause.get("mechanism_id"):
                    issues.append("cause_meta_mismatch")
        for f in ("root_cause_family", "root_cause_label", "root_cause_text", "mechanism_id",
                  "primary_mechanism_id"):
            if gt.get(f) is not None:
                issues.append(f + "_not_null")
        if gt.get("expected_behavior") != "CLARIFY":
            issues.append("behavior!=CLARIFY")
        if gt.get("split") != "test_robustness":
            issues.append("split!=test_robustness")
        if issues:
            amb_viol.append({"case_id": e.get("case_id"), "issues": issues})
    c.add(
        "AMBIGUOUS 6 条：expected_behavior=CLARIFY，causes 恰 2 个且 share 0.5/0.5、机制不同，无主因字段",
        len(amb_cases) == 6 and not amb_viol,
        actual={"ambiguousCases": len(amb_cases), "violations": _cap(amb_viol, 10)},
        expected={"ambiguousCases": 6, "shares": "0.5 / 0.5"},
    )

    # FALSE_PREMISE premise_error 种类
    fp_cases = [e for e in robust if _gt(e).get("expected_behavior") == "FLAG_PREMISE"]
    fp_kinds = [_gt(e).get("premise_error", {}).get("kind") if isinstance(
        _gt(e).get("premise_error"), dict) else None for e in fp_cases]
    fp_msgs_ok = all(isinstance(_gt(e).get("premise_error"), dict)
                     and bool(_gt(e).get("premise_error", {}).get("message"))
                     for e in fp_cases)
    c.add(
        "FALSE_PREMISE 6 条：premise_error.kind 六种齐全（EMPTY_SCOPE/UNKNOWN_ENTITY/OUTSIDE_WINDOW/METRIC_DIM_MISMATCH/MISSING_SCOPE_DATA/IMPOSSIBLE_REFERENCE）且 message 非空",
        len(fp_cases) == 6 and set(fp_kinds) == EXPECTED_FALSE_PREMISE_KINDS and fp_msgs_ok,
        actual={"kinds": sorted(str(k) for k in fp_kinds), "messagesNonEmpty": fp_msgs_ok},
        expected=sorted(EXPECTED_FALSE_PREMISE_KINDS),
    )


def out_metric_catalog_path(out: Path) -> Path:
    return out / "catalog" / "metric_catalog.json"


# ---------------------------------------------------------------------------
# 6. GT 标签（主 case）
# ---------------------------------------------------------------------------


def _checks_events_gt(c: _Checks, events: list[dict], cat: dict) -> None:
    cat_by_id = _catalog_by_id(cat)
    if not cat_by_id:
        c.add("mechanism_catalog 15 机制可作 GT 对照基准", False,
              actual={"mechanisms": len(cat_by_id)})
        return
    main = _main_events(events)

    root_viol: list[dict] = []
    for e in main:
        gt = _gt(e)
        m = gt.get("primary_mechanism_id")
        cm = cat_by_id.get(m, {})
        issues: list[str] = []
        if not (gt.get("root_cause_label") == m == gt.get("mechanism_id")
                == gt.get("primary_mechanism_id")):
            issues.append("label/mechanism_id/primary_mismatch")
        if gt.get("root_cause_family") != cm.get("family"):
            issues.append("family_mismatch")
        if not (isinstance(gt.get("root_cause_text"), str) and gt.get("root_cause_text")
                and gt.get("root_cause_text") == cm.get("root_cause_text")):
            issues.append("root_cause_text_mismatch_or_empty")
        if gt.get("schema_version") != 2:
            issues.append("schema_version!=2")
        if gt.get("case_id") != e.get("case_id"):
            issues.append("gt_case_id_mismatch")
        if gt.get("expected_behavior") != "ATTRIBUTE":
            issues.append("expected_behavior!=ATTRIBUTE")
        if gt.get("leakage_group") != m:
            issues.append("leakage_group!=primary")
        if e.get("leakage_group") != gt.get("leakage_group"):
            issues.append("top_leakage_group_mismatch")
        if issues:
            root_viol.append({"case_id": e.get("case_id"), "issues": issues})
    c.add(
        "主 case 根因字段：root_cause_label == mechanism_id == primary_mechanism_id == causes[0]；family/text 与 catalog 一致；schema_version=2、expected_behavior=ATTRIBUTE、leakage_group=主机制",
        not root_viol,
        actual={"violations": _cap(root_viol, 10)},
        expected=[],
    )

    cause_viol: list[dict] = []
    for e in main:
        gt = _gt(e)
        causes = gt.get("causes", [])
        issues = []
        if not isinstance(causes, list) or len(causes) not in (1, 2):
            cause_viol.append({"case_id": e.get("case_id"), "issues": ["bad_len"]})
            continue
        try:
            shares = [float(c.get("share")) for c in causes]
        except Exception:  # noqa: BLE001
            cause_viol.append({"case_id": e.get("case_id"), "issues": ["bad_share_type"]})
            continue
        if abs(sum(shares) - 1.0) > 1e-6:
            issues.append("share_sum!=1")
        if any(shares[i] < shares[i + 1] - 1e-12 for i in range(len(shares) - 1)):
            issues.append("not_sorted_desc")
        if causes[0].get("mechanism_id") != gt.get("primary_mechanism_id"):
            issues.append("cause0!=primary")
        for cause in causes:
            cm = cat_by_id.get(cause.get("mechanism_id"))
            if cm is None or cause.get("label") != cause.get("mechanism_id") \
                    or cause.get("family") != cm.get("family"):
                issues.append("cause_meta_mismatch")
        if len(causes) == 1:
            if abs(shares[0] - 1.0) > 1e-9:
                issues.append("single_share!=1.0")
        else:
            if shares[0] < 0.60 - 1e-9:
                issues.append("primary_share<0.60")
            if shares[1] < 0.20 - 1e-9:
                issues.append("secondary_share<0.20")
            if not shares[0] > shares[1]:
                issues.append("primary_not>secondary")
            if causes[0].get("mechanism_id") == causes[1].get("mechanism_id"):
                issues.append("duplicate_mechanism")
        if issues:
            cause_viol.append({"case_id": e.get("case_id"), "issues": issues,
                               "shares": shares})
    c.add(
        "主 case causes：按 share 降序、share 和=1.0(±1e-6)；单因 len=1 且 share=1.0；双因 len=2、主 share≥0.60、次 share≥0.20、主>次；cause 的 family/label 与 catalog 一致",
        not cause_viol,
        actual={"violations": _cap(cause_viol, 10),
                "shareRange": {
                    "primaryMin": min((float(_gt(e)["causes"][0]["share"]) for e in main
                                       if len(_gt(e).get("causes", [])) == 2), default=None),
                    "secondaryMax": max((float(_gt(e)["causes"][1]["share"]) for e in main
                                         if len(_gt(e).get("causes", [])) == 2), default=None),
                }},
        expected="causes 排序/求和/单双因 share 约束成立",
    )

    # drill path
    path_viol: list[dict] = []
    mech_paths: dict[str, set[tuple]] = defaultdict(set)
    for e in main:
        gt = _gt(e)
        m = gt.get("primary_mechanism_id")
        cm = cat_by_id.get(m, {})
        path = gt.get("expected_drill_path")
        mech_paths[m].add(tuple(path) if isinstance(path, list) else ())
        if not isinstance(path, list) or path != cm.get("expected_drill_path"):
            path_viol.append({"case_id": e.get("case_id"), "mechanism": m})
    all_paths = {p for ps in mech_paths.values() for p in ps}
    fam_paths: dict[str, set[tuple]] = defaultdict(set)
    for m, ps in mech_paths.items():
        fam = MECH_BY_ID.get(m, {}).get("family")
        fam_paths[fam].update(ps)
    fam_ok = all(len(v) >= 2 for v in fam_paths.values())
    c.add(
        "expected_drill_path 与 mechanism_catalog 逐机制一致；15 条路径互不相同、每族 ≥2 种不同路径（非族级常量）",
        not path_viol and len(all_paths) == 15 and len(mech_paths) == 15 and fam_ok,
        actual={"distinctPaths": len(all_paths), "perFamilyDistinctPaths":
                {k: len(v) for k, v in fam_paths.items()}, "violations": _cap(path_viol, 10)},
        expected={"distinctPaths": 15, "perFamilyDistinctPaths": ">=2"},
    )

    # owner / sop / actions
    osa_viol: list[dict] = []
    for e in main:
        gt = _gt(e)
        m = gt.get("primary_mechanism_id")
        cm = cat_by_id.get(m, {})
        issues = []
        if gt.get("expected_owner") != cm.get("owner"):
            issues.append("owner")
        if gt.get("expected_sop") != cm.get("sop"):
            issues.append("sop")
        if not (isinstance(gt.get("expected_actions"), list) and gt.get("expected_actions")
                and gt.get("expected_actions") == cm.get("recommended_action_codes")
                == cm.get("expected_actions")):
            issues.append("actions")
        if gt.get("expected_owner") is None or gt.get("expected_sop") is None:
            issues.append("null_owner_or_sop")
        if issues:
            osa_viol.append({"case_id": e.get("case_id"), "issues": issues})
    c.add(
        "expected_owner / expected_sop / expected_actions 与 mechanism_catalog 一致，且 expected_actions == recommended_action_codes（非空）",
        not osa_viol,
        actual={"violations": _cap(osa_viol, 10)},
        expected=[],
    )

    # expected_evidence_refs == union(primary_sufficient_sets)
    ev_ref_viol: list[dict] = []
    for e in main:
        gt = _gt(e)
        sets = gt.get("evidence", {}).get("primary_sufficient_sets", [])
        union: list[str] = []
        for s in sets:
            for r in s:
                if r not in union:
                    union.append(r)
        exp = gt.get("expected_evidence_refs")
        iss = []
        if not isinstance(exp, list) or len(exp) != len(set(exp)):
            iss.append("dup_or_nonlist")
        if set(exp or []) != set(union):
            iss.append("not_equal_union")
        if exp != union:
            iss.append("order_differs")
        if iss:
            ev_ref_viol.append({"case_id": e.get("case_id"), "issues": iss})
    c.add(
        "expected_evidence_refs == primary_sufficient_sets 去重保序并集（集合相等且无重复）",
        not ev_ref_viol,
        actual={"violations": _cap(ev_ref_viol, 10)},
        expected=[],
    )

    # scope 维度合法性（按 metric_catalog allowedDimensions；METRIC_SPECS 与 catalog 同口径）
    spec_dims = {s["metricId"]: set(s["allowedDimensions"]) for s in METRIC_SPECS}
    scope_key_map = {"region": "region", "industry": "industry", "category": "category",
                     "product": "product", "campaign": "campaign", "priority": "priority",
                     "assignee_id": "assignee_id"}
    dim_viol: list[dict] = []
    for e in main:
        metric = e.get("metric_id")
        sc = e.get("scope") if isinstance(e.get("scope"), dict) else {}
        allowed = spec_dims.get(metric, set())
        bad_keys = [k for k in sc if scope_key_map.get(k) not in allowed]
        if bad_keys or not sc:
            dim_viol.append({"case_id": e.get("case_id"), "metric": metric, "badKeys": bad_keys})
    c.add(
        "主 case scope 的每个维度键均属于该指标 metric_catalog.allowedDimensions（campaign→campaign 等映射）",
        not dim_viol,
        actual={"violations": _cap(dim_viol, 10)},
        expected=[],
    )


# ---------------------------------------------------------------------------
# 7. 事件数值复算 / 窗口 / FALSE_PREMISE 零样本
# ---------------------------------------------------------------------------


def _checks_event_values(c: _Checks, events: list[dict], mi: MetricIndex | None) -> None:
    # 窗口 / detected_at / block 对齐
    win_bad: list[dict] = []
    det_bad: list[dict] = []
    block_bad: list[dict] = []
    as_of = date.fromisoformat(AS_OF_DATE)
    first_block = date.fromisoformat(FIRST_BLOCK_START)
    for e in events:
        try:
            ws = datetime.strptime(e["window_start"], "%Y-%m-%d %H:%M:%S").date()
            we = datetime.strptime(e["window_end"], "%Y-%m-%d %H:%M:%S").date()
            det = datetime.strptime(e["detected_at"], "%Y-%m-%d %H:%M:%S")
        except Exception:  # noqa: BLE001
            win_bad.append({"case_id": e.get("case_id"), "issue": "unparseable"})
            continue
        L = (we - ws).days + 1
        if L != 26 or e["window_start"][11:] != "00:00:00" or e["window_end"][11:] != "23:59:59" \
                or e["detected_at"][11:] != "08:00:00":
            win_bad.append({"case_id": e.get("case_id"), "length": L})
        # anomalies_v2._event_core: det = min(we+1, as_of) 当 we<=as_of；若 we>as_of 则 we+1
        exp_det = (min(we + timedelta(days=1), as_of) if we <= as_of
                   else we + timedelta(days=1))
        if det.date() != exp_det:
            det_bad.append({"case_id": e.get("case_id"), "detected": e["detected_at"],
                            "expectedDate": exp_det.isoformat()})
        gt = _gt(e)
        if gt.get("expected_behavior") != "FLAG_PREMISE":
            m = re.search(r":tpl(\d{2})$", str(gt.get("template_id")))
            if not m:
                block_bad.append({"case_id": e.get("case_id"), "issue": "no_block"})
            else:
                block = int(m.group(1))
                exp_ws = first_block + timedelta(days=BLOCK_DAYS * block)
                if ws != exp_ws:
                    block_bad.append({"case_id": e.get("case_id"), "block": block,
                                      "windowStart": ws.isoformat(),
                                      "expected": exp_ws.isoformat()})
    c.add(
        "detected_at / window_start / window_end 合法：26 天窗口、起 00:00:00 止 23:59:59、detected_at=min(window_end+1, as_of) 08:00:00；非 FALSE_PREMISE 的窗口与 block 对齐",
        not win_bad and not det_bad and not block_bad,
        actual={"invalidWindows": _cap(win_bad, 8), "detectedAtMismatch": _cap(det_bad, 8),
                "blockWindowMismatch": _cap(block_bad, 8)},
        expected={"windowDays": 26, "detectedAt": "min(we+1, as_of) 08:00:00"},
    )

    # 主 case 偏离方向 & |dev|≥0.10
    main = _main_events(events)
    dev_bad: list[dict] = []
    min_abs = None
    for e in main:
        metric = e.get("metric_id")
        d = DIRECTION.get(metric)
        try:
            dev = float(e.get("deviation_ratio"))
        except Exception:  # noqa: BLE001
            dev_bad.append({"case_id": e.get("case_id"), "issue": "non_numeric"})
            continue
        min_abs = abs(dev) if min_abs is None else min(min_abs, abs(dev))
        if d is None or not (dev * d > 0) or abs(dev) < MIN_ABS_DEV - 1e-9:
            dev_bad.append({"case_id": e.get("case_id"), "metric": metric, "deviation": dev,
                            "direction": d})
    c.add(
        "主 case deviation_ratio 方向与机制期望一致且 |dev| ≥ 0.10（ticket_count/sla/expiring 为正；satisfaction/order/active/renewal 为负）",
        not dev_bad and len(main) == 240,
        actual={"minAbsDeviation": min_abs, "violations": _cap(dev_bad, 10),
                "expectedDirections": DIRECTION},
        expected={"minAbsDeviation": ">=0.10", "direction": "按 DIRECTION"},
    )

    # observed / baseline / deviation / zscore 由 agent_metric_daily 复算
    if mi is None:
        c.add("主/鲁棒 260 条 observed_value/baseline_value/deviation_ratio/zscore 由 agent_metric_daily 复算一致",
              False, detail="agent_metric_daily 事件指标索引不可用")
    else:
        mism: list[dict] = []
        max_diff = {"observed_value": 0.0, "baseline_value": 0.0, "deviation_ratio": 0.0, "zscore": 0.0}
        for e in events:
            try:
                ws, we, bs, be = _event_windows(e)
                st = mi.stats(e["metric_id"], e["scope"], ws, we, bs, be)
            except Exception as exc:  # noqa: BLE001
                mism.append({"case_id": e.get("case_id"), "error": _exc_text(exc, 120)})
                continue
            for key in ("observed_value", "baseline_value", "deviation_ratio", "zscore"):
                try:
                    diff = abs(float(e.get(key)) - float(st[key]))
                except Exception:  # noqa: BLE001
                    mism.append({"case_id": e.get("case_id"), "field": key, "issue": "non_numeric"})
                    continue
                max_diff[key] = max(max_diff[key], diff)
                tol = TOL_Z if key == "zscore" else TOL_OBS
                if diff > tol:
                    mism.append({"case_id": e.get("case_id"), "field": key,
                                 "event": e.get(key), "recomputed": st[key]})
        c.add(
            "主+鲁棒 260 条 observed_value / baseline_value / deviation_ratio / zscore 与由 agent_metric_daily 复算的 MetricIndex.stats 一致（全量逐条，含 AMBIGUOUS/FALSE_PREMISE 实际统计）",
            not mism,
            actual={"eventsChecked": len(events), "maxAbsDiff": max_diff,
                    "violations": _cap(mism, 12)},
            expected={"tolerance": TOL_OBS, "zscoreTolerance": TOL_Z},
        )

        # FALSE_PREMISE EMPTY_SCOPE / MISSING_SCOPE_DATA 零样本
        fps = [e for e in events
               if _gt(e).get("expected_behavior") == "FLAG_PREMISE"
               and isinstance(_gt(e).get("premise_error"), dict)
               and _gt(e).get("premise_error", {}).get("kind") in ("EMPTY_SCOPE", "MISSING_SCOPE_DATA")]
        details: list[dict] = []
        for e in fps:
            ws, we, bs, be = _event_windows(e)
            obs = _count_scope_rows(mi, e["metric_id"], e.get("scope", {}), ws, we)
            base = _count_scope_rows(mi, e["metric_id"], e.get("scope", {}), bs, be)
            details.append({"case_id": e.get("case_id"),
                            "kind": _gt(e).get("premise_error", {}).get("kind"),
                            "metric_id": e.get("metric_id"), "scope": e.get("scope"),
                            "obsWindow": [ws.isoformat(), we.isoformat()],
                            "baseWindow": [bs.isoformat(), be.isoformat()],
                            "obsRows": obs, "baseRows": base})
        kinds = {d["kind"] for d in details}
        ok = (len(fps) == 2 and kinds == {"EMPTY_SCOPE", "MISSING_SCOPE_DATA"}
              and all(d["obsRows"] == 0 and d["baseRows"] == 0 for d in details))
        c.add(
            "FALSE_PREMISE 的 EMPTY_SCOPE 与 MISSING_SCOPE_DATA：对应 metric+scope 在观察窗与基线窗内 agent_metric_daily 均确为 0 行",
            ok,
            actual={"cases": details},
            expected={"cases": 2, "obsRows": 0, "baseRows": 0},
        )


# ---------------------------------------------------------------------------
# 8. 防泄漏（symptom_text / case_id / runtime jsonl）
# ---------------------------------------------------------------------------


def _leak_terms_symptom() -> list[str]:
    terms = list(MECHANISM_IDS) + list(FAMILIES)
    terms += [m["root_cause_text"] for m in MECHANISMS]
    terms += ["需排查", "根因", "root_cause", "mechanism_id", "固件", "活动到期",
              "合同集中到期", "合同到期", "机制"]
    return terms


_ASCII_ID_RE = re.compile(r"^[A-Za-z0-9_]+$")


def _scan_terms(hay: str, terms: Iterable[str]) -> list[str]:
    """泄漏词扫描：中文/提示词按子串；ASCII 标识符按词边界（避免 SLA_BREACH 命中 ticket_sla_breach_rate）。"""
    low = hay.lower()
    hits: list[str] = []
    for t in terms:
        if not t:
            continue
        if _ASCII_ID_RE.match(t):
            if re.search(r"(?<![A-Za-z0-9_])" + re.escape(t) + r"(?![A-Za-z0-9_])", hay, re.I):
                hits.append(t)
        elif t in hay or t.lower() in low:
            hits.append(t)
    return hits


def _checks_antileak(c: _Checks, events: list[dict], runtime: list[dict] | None) -> None:
    # symptom_text 泄漏扫描
    terms = _leak_terms_symptom()
    findings: list[dict] = []
    texts = [str(e.get("symptom_text", "")) for e in events]
    for e, text in zip(events, texts):
        hits = _scan_terms(text, terms)
        for t in hits:
            findings.append({"case_id": e.get("case_id"), "term": t})
    c.add(
        "全部 260 条 symptom_text 不含 15 机制 id / 5 family / root_cause_text / 提示词（固件、活动到期、合同集中到期、合同到期、需排查、根因、机制等）",
        not findings,
        actual={"scanned": len(texts), "termsChecked": len(terms),
                "findings": _cap(findings, 15)},
        expected={"findings": 0},
    )

    # case_id 不编码机制/族/split：编号非连续段、非单调
    main = _main_events(events)
    mech_nums: dict[str, list[int]] = defaultdict(list)
    split_nums: dict[str, list[int]] = defaultdict(list)
    fam_nums: dict[str, list[int]] = defaultdict(list)
    for e in main:
        n = _case_num(e.get("case_id"))
        m = _gt(e).get("primary_mechanism_id")
        if n is None or m not in MECH_BY_ID:
            continue
        mech_nums[m].append(n)
        split_nums[str(_gt(e).get("split"))].append(n)
        fam_nums[MECH_BY_ID[m]["family"]].append(n)
    mech_runs = {m: _run_lengths(v) for m, v in mech_nums.items()}
    split_runs = {s: _run_lengths(v) for s, v in split_nums.items()}
    fam_runs = {f: _run_lengths(v) for f, v in fam_nums.items()}
    by_min = sorted(mech_nums, key=lambda m: min(mech_nums[m]))
    monotonic = by_min == list(MECHANISM_IDS) or by_min == list(reversed(MECHANISM_IDS))
    bad_ids = [e.get("case_id") for e in events if not re.fullmatch(r"CASE-\d{3}", str(e.get("case_id")))]
    ok = (len(mech_nums) == 15 and all(v >= 2 for v in mech_runs.values())
          and all(v >= 2 for v in split_runs.values())
          and all(v >= 2 for v in fam_runs.values()) and not monotonic and not bad_ids)
    c.add(
        "case_id 不编码族/机制/split：每机制/每族/每 split 的编号均非单一连续段、按最小编号排序的机制序列非机制顺序/逆序；case_id 统一 CASE-nnn 格式",
        ok,
        actual={"mechanismRunCounts": mech_runs, "splitRunCounts": split_runs,
                "familyRunCounts": fam_runs, "mechanismOrderByMinId": by_min,
                "monotonicWithMechanismOrder": monotonic},
        expected={"minRunsPerMechanism": ">=2", "minRunsPerSplit": ">=2",
                  "minRunsPerFamily": ">=2", "monotonic": False},
    )

    # 每条事件有完整 ground_truth
    gt_missing: list[dict] = []
    for e in events:
        gt = e.get("ground_truth")
        if not isinstance(gt, dict):
            gt_missing.append({"case_id": e.get("case_id"), "missing": ["ground_truth"]})
            continue
        miss = [k for k in GT_REQUIRED_KEYS if k not in gt]
        if miss:
            gt_missing.append({"case_id": e.get("case_id"), "missing": miss})
    c.add(
        "anomaly_events.jsonl 每条含完整 ground_truth（22 个约定字段齐全，含 evidence/leakage_group/template_id）",
        not gt_missing,
        actual={"violations": _cap(gt_missing, 10)},
        expected={"requiredKeys": GT_REQUIRED_KEYS},
    )

    if runtime is None:
        return

    # runtime jsonl：字段无 GT / 泄漏字段
    rt_ids = [r.get("case_id") for r in runtime]
    ev_ids = [e.get("case_id") for e in events]
    c.add(
        "runtime_anomalies.jsonl 260 条且 case_id 集合与 anomaly_events 一一对应",
        len(runtime) == 260 and len(set(rt_ids)) == 260 and set(rt_ids) == set(ev_ids),
        actual={"rows": len(runtime), "unique": len(set(rt_ids)),
                "missing": sorted(set(ev_ids) - set(rt_ids))[:8],
                "extra": sorted(set(rt_ids) - set(ev_ids))[:8]},
        expected={"rows": 260, "caseIdsEqual": True},
    )

    forbidden_hits: list[dict] = []
    for r in runtime:
        for k in r:
            kl = str(k).lower()
            if k in RUNTIME_FORBIDDEN_KEYS or any(part in kl for part in RUNTIME_FORBIDDEN_KEY_PARTS):
                forbidden_hits.append({"case_id": r.get("case_id"), "key": k})
    c.add(
        "runtime_anomalies.jsonl 不含 ground_truth / leakage_group 及任何机制/root/split/template/expected/cause 字段",
        not forbidden_hits,
        actual={"forbiddenHits": _cap(forbidden_hits, 12),
                "keys": sorted({k for r in runtime for k in r})},
        expected={"forbiddenKeys": 0},
    )

    # runtime 与 GT 版逐 case 公共字段相等（= 事件去掉 ground_truth / leakage_group）
    ev_by_id = {e.get("case_id"): e for e in events}
    common_mism: list[dict] = []
    for r in runtime:
        e = ev_by_id.get(r.get("case_id"))
        if e is None:
            common_mism.append({"case_id": r.get("case_id"), "issue": "no_matching_event"})
            continue
        expected = {k: v for k, v in e.items() if k not in ("ground_truth", "leakage_group")}
        if set(r) != set(expected):
            common_mism.append({"case_id": r.get("case_id"), "issue": "key_set",
                                "missing": sorted(set(expected) - set(r)),
                                "extra": sorted(set(r) - set(expected))})
            continue
        for k, v in expected.items():
            rv = r.get(k)
            if isinstance(v, float) or isinstance(rv, float):
                try:
                    same = abs(float(v) - float(rv)) <= 1e-9
                except Exception:  # noqa: BLE001
                    same = False
            else:
                same = rv == v
            if not same:
                common_mism.append({"case_id": r.get("case_id"), "field": k})
                break
    c.add(
        "runtime_anomalies.jsonl 与 GT 版逐 case 的公共字段完全相等（仅去掉 ground_truth 与 leakage_group）",
        not common_mism,
        actual={"violations": _cap(common_mism, 10), "runtimeKeys": sorted(
            {k for r in runtime for k in r})},
        expected="runtime == event - {ground_truth, leakage_group} 且键集一致",
    )


# ---------------------------------------------------------------------------
# 9. agent_runtime_anomaly 表
# ---------------------------------------------------------------------------


def _checks_runtime_table(c: _Checks, con: sqlite3.Connection, events: list[dict]) -> None:
    rows = [dict(r) for r in con.execute('SELECT * FROM "agent_runtime_anomaly" ORDER BY case_id')]
    ev_by_id = {e.get("case_id"): e for e in events}
    c.add(
        "agent_runtime_anomaly 表 260 行、case_id 与 anomaly_events 一一对应、enterprise_id 全为 0",
        len(rows) == 260 and set(r["case_id"] for r in rows) == set(ev_by_id)
        and all(int(r["enterprise_id"]) == 0 for r in rows),
        actual={"rows": len(rows), "uniqueCaseIds": len(set(r["case_id"] for r in rows)),
                "enterpriseIds": sorted(set(r["enterprise_id"] for r in rows))},
        expected={"rows": 260, "caseIdsEqual": True, "enterpriseId": 0},
    )

    cols = [dict(r)["name"] for r in con.execute('PRAGMA table_info("agent_runtime_anomaly")')]
    gt_cols = [c_ for c_ in cols if c_ in RUNTIME_FORBIDDEN_KEYS
               or any(part in c_.lower() for part in RUNTIME_FORBIDDEN_KEY_PARTS)]
    mism: list[dict] = []
    for r in rows:
        e = ev_by_id.get(r["case_id"])
        if e is None:
            continue
        try:
            sc = json.loads(r["scope_json"])
        except Exception:  # noqa: BLE001
            mism.append({"case_id": r["case_id"], "issue": "scope_json_unparseable"})
            continue
        if sc != e.get("scope"):
            mism.append({"case_id": r["case_id"], "issue": "scope_json"})
            continue
        if r["metric_id"] != e.get("metric_id") or r["metric_name"] != e.get("metric_name") \
                or r["detected_at"] != e.get("detected_at") \
                or r["window_start"] != e.get("window_start") \
                or r["window_end"] != e.get("window_end"):
            mism.append({"case_id": r["case_id"], "issue": "meta_field_mismatch"})
            continue
        for f in ("observed_value", "baseline_value", "deviation_ratio", "zscore"):
            if abs(float(r[f]) - float(e.get(f))) > TOL_OBS:
                mism.append({"case_id": r["case_id"], "field": f})
                break
        if r["symptom_text"] != e.get("symptom_text"):
            mism.append({"case_id": r["case_id"], "field": "symptom_text"})
    c.add(
        "agent_runtime_anomaly 无 GT 泄漏列，字段（metric/time/observed/baseline/deviation/zscore/symptom_text）与 scope_json 均与 anomaly_events 一致",
        not gt_cols and not mism and len(rows) == 260,
        actual={"columns": cols, "forbiddenColumns": gt_cols, "violations": _cap(mism, 10)},
        expected={"forbiddenColumns": [], "violations": []},
    )


# ---------------------------------------------------------------------------
# 10. 证据
# ---------------------------------------------------------------------------


def _ref_strings_from_event(e: dict) -> list[str]:
    """主/AMBIGUOUS 事件 GT 里所有证据 ref（全角色）。"""
    gt = _gt(e)
    ev = gt.get("evidence", {}) if isinstance(gt.get("evidence"), dict) else {}
    out: list[str] = []
    for key in ("primary_sufficient_sets", "secondary_sufficient_sets"):
        for s in ev.get(key, []) or []:
            out.extend(s)
    for block in ev.get("ambiguous_sufficient_sets", []) or []:
        for s in block.get("sets", []) or []:
            out.extend(s)
    out.extend(ev.get("support_refs", []) or [])
    out.extend(ev.get("distractor_refs", []) or [])
    out.extend(gt.get("expected_evidence_refs", []) or [])
    return out


def _checks_evidence(c: _Checks, events: list[dict], out: Path, corpus: Path,
                     evcat: list[dict], docs: list[dict], con: sqlite3.Connection) -> None:
    main = _main_events(events)
    robust = _robust_events(events)
    ambiguous = [e for e in robust if _gt(e).get("expected_behavior") == "CLARIFY"]

    # --- 9.1 主 case 证据结构 ---
    struct_viol: list[dict] = []
    for e in main:
        gt = _gt(e)
        ev = gt.get("evidence", {}) if isinstance(gt.get("evidence"), dict) else {}
        causes = gt.get("causes", [])
        issues: list[str] = []
        ps = ev.get("primary_sufficient_sets")
        ss = ev.get("secondary_sufficient_sets")
        sup = ev.get("support_refs")
        dis = ev.get("distractor_refs")
        if not (isinstance(ps, list) and 1 <= len(ps) <= 2):
            issues.append("primary_set_count")
        for s in ps if isinstance(ps, list) else []:
            if not (isinstance(s, list) and 1 <= len(s) <= 3 and all(
                    isinstance(r, str) and r.strip() for r in s)):
                issues.append("primary_set_shape")
            if len(set(s)) != len(s):
                issues.append("primary_set_dup_ref")
        if len(causes) == 1:
            if ss != []:
                issues.append("single_secondary_not_empty")
        else:
            if not (isinstance(ss, list) and len(ss) >= 1):
                issues.append("dual_secondary_empty")
            for s in ss if isinstance(ss, list) else []:
                if not (isinstance(s, list) and 1 <= len(s) <= 3 and all(
                        isinstance(r, str) and r.strip() for r in s)):
                    issues.append("secondary_set_shape")
        for key, val in (("support_refs", sup), ("distractor_refs", dis)):
            if not (isinstance(val, list) and len(val) >= 1
                    and all(isinstance(r, str) and r.strip() for r in val)):
                issues.append(key + "_empty_or_invalid")
        if issues:
            struct_viol.append({"case_id": e.get("case_id"), "issues": issues})
    c.add(
        "主 case 证据结构：primary_sufficient_sets 1–2 组、每组 1–3 个非空 ref 且组内不重复；双因 secondary 非空、单因为空；support_refs 与 distractor_refs 均非空",
        not struct_viol and len(main) == 240,
        actual={"violations": _cap(struct_viol, 10), "mainCases": len(main)},
        expected="240/240 主 case 符合证据结构约束",
    )

    # --- 9.2 distractor 不出现在 sufficient set 中 ---
    overlap_viol: list[dict] = []
    for e in main + ambiguous:
        ev = _gt(e).get("evidence", {}) if isinstance(_gt(e).get("evidence"), dict) else {}
        suff = set()
        for key in ("primary_sufficient_sets", "secondary_sufficient_sets"):
            for s in ev.get(key, []) or []:
                suff.update(s)
        for block in ev.get("ambiguous_sufficient_sets", []) or []:
            for s in block.get("sets", []) or []:
                suff.update(s)
        overlap = sorted(set(ev.get("distractor_refs", []) or []) & suff)
        if overlap:
            overlap_viol.append({"case_id": e.get("case_id"), "refs": _cap(overlap, 5)})
    c.add(
        "distractor_refs 不出现在任何 sufficient set（primary/secondary/ambiguous）中",
        not overlap_viol,
        actual={"violations": _cap(overlap_viol, 10)},
        expected=[],
    )

    # --- 9.3 ref 合法且业务记录存在 ---
    ticket_by_no = {r["ticket_no"]: dict(r) for r in con.execute(
        "SELECT id, ticket_no, status, enterprise_id FROM service_ticket")}
    sat_ticket_ids = {int(r[0]) for r in con.execute("SELECT ticket_id FROM ticket_satisfaction")}
    order_nos = {r[0] for r in con.execute("SELECT order_no FROM sales_order")}
    contract_nos = {r[0] for r in con.execute("SELECT contract_no FROM service_contract")}
    lead_ids = {int(r[0]) for r in con.execute("SELECT id FROM sales_lead")}
    campaign_ids = {int(r[0]) for r in con.execute("SELECT id FROM marketing_campaign")}

    ref_issues: list[dict] = []
    ref_count = 0
    all_refs: set[str] = set()
    for e in events:
        refs = _ref_strings_from_event(e)
        cid = e.get("case_id")
        for ref in refs:
            ref_count += 1
            all_refs.add(ref)
            if not isinstance(ref, str) or "#" not in ref:
                ref_issues.append({"case_id": cid, "ref": str(ref)[:80], "reason": "malformed"})
                continue
            prefix, key = ref.split("#", 1)
            if prefix not in REF_KINDS:
                ref_issues.append({"case_id": cid, "ref": ref[:80], "reason": "unknown_prefix"})
                continue
            if prefix == "service_ticket":
                if key not in ticket_by_no:
                    ref_issues.append({"case_id": cid, "ref": ref[:80], "reason": "ticket_missing"})
            elif prefix == "ticket_satisfaction":
                t = ticket_by_no.get(key)
                if t is None or int(t["id"]) not in sat_ticket_ids:
                    ref_issues.append({"case_id": cid, "ref": ref[:80],
                                       "reason": "ticket_or_satisfaction_missing"})
            elif prefix == "sales_order":
                if key not in order_nos:
                    ref_issues.append({"case_id": cid, "ref": ref[:80], "reason": "order_missing"})
            elif prefix == "service_contract":
                if key not in contract_nos:
                    ref_issues.append({"case_id": cid, "ref": ref[:80],
                                       "reason": "contract_missing"})
            elif prefix == "sales_lead":
                try:
                    if int(key) not in lead_ids:
                        raise ValueError
                except Exception:  # noqa: BLE001
                    ref_issues.append({"case_id": cid, "ref": ref[:80], "reason": "lead_missing"})
            elif prefix == "marketing_campaign":
                try:
                    if int(key) not in campaign_ids:
                        raise ValueError
                except Exception:  # noqa: BLE001
                    ref_issues.append({"case_id": cid, "ref": ref[:80],
                                       "reason": "campaign_missing"})
    c.add(
        "全部 GT ref（primary/secondary/support/distractor/ambiguous/expected）格式合法且对应业务记录真实存在（工单/评价/订单/合同/线索/活动）",
        not ref_issues,
        actual={"refsChecked": ref_count, "uniqueRefs": len(all_refs),
                "violations": _cap(ref_issues, 12)},
        expected={"violations": 0},
    )

    # --- 9.4 evidence_catalog 两份副本逐字节一致 ---
    eval_cat_path = out / "eval" / "evidence_catalog.jsonl"
    cor_cat_path = corpus / "generated" / "evidence_catalog.jsonl"
    eval_sha = _sha256_file(eval_cat_path) if eval_cat_path.is_file() else None
    cor_sha = _sha256_file(cor_cat_path) if cor_cat_path.is_file() else None
    c.add(
        "eval/evidence_catalog.jsonl 与 corpus_v2/generated/evidence_catalog.jsonl 逐字节一致",
        eval_sha is not None and eval_sha == cor_sha,
        actual={"evalRows": len(evcat), "evalShaPrefix16": (eval_sha or "")[:16],
                "corpusShaPrefix16": (cor_sha or "")[:16], "equal": eval_sha == cor_sha},
        expected="两份 evidence_catalog.jsonl 字节级一致",
    )

    # --- 9.5 evidence_catalog 与 GT 集合对账 ---
    expected_keys: set[tuple] = set()
    for e in main:
        gt = _gt(e)
        ev = gt.get("evidence", {})
        cid = e.get("case_id")
        primary = gt.get("primary_mechanism_id")
        causes = gt.get("causes", [])
        for si, s in enumerate(ev.get("primary_sufficient_sets", []) or []):
            for ref in s:
                expected_keys.add((cid, primary, "primary_sufficient", ref, si))
        sec_mech = causes[1].get("mechanism_id") if len(causes) > 1 else None
        for si, s in enumerate(ev.get("secondary_sufficient_sets", []) or []):
            for ref in s:
                expected_keys.add((cid, sec_mech, "secondary_sufficient", ref, si))
        for ref in ev.get("support_refs", []) or []:
            expected_keys.add((cid, primary, "support", ref, None))
        for ref in ev.get("distractor_refs", []) or []:
            expected_keys.add((cid, primary, "distractor", ref, None))
    for e in ambiguous:
        gt = _gt(e)
        ev = gt.get("evidence", {})
        cid = e.get("case_id")
        for block in ev.get("ambiguous_sufficient_sets", []) or []:
            m = block.get("mechanism_id")
            for si, s in enumerate(block.get("sets", []) or []):
                for ref in s:
                    expected_keys.add((cid, m, "ambiguous_sufficient", ref, si))
        # AMBIGUOUS 无主因字段：catalog 的 support/distractor 行 mechanism_id 与 GT primary（None）一致
        amb_primary = gt.get("primary_mechanism_id")
        for ref in ev.get("support_refs", []) or []:
            expected_keys.add((cid, amb_primary, "support", ref, None))
        for ref in ev.get("distractor_refs", []) or []:
            expected_keys.add((cid, amb_primary, "distractor", ref, None))

    actual_keys: set[tuple] = set()
    dup_keys = 0
    for row in evcat:
        key = (row.get("case_id"), row.get("mechanism_id"), row.get("role"), row.get("ref"),
               row.get("set_index"))
        if key in actual_keys:
            dup_keys += 1
        actual_keys.add(key)
    missing_keys = sorted(expected_keys - actual_keys, key=str)
    extra_keys = sorted(actual_keys - expected_keys, key=str)
    c.add(
        "evidence_catalog 与 GT 的全角色集合对账（case_id, mechanism_id, role, ref, set_index）完全一致（主集 + AMBIGUOUS；含 primary/secondary/support/distractor/ambiguous_sufficient）",
        not missing_keys and not extra_keys and dup_keys == 0,
        actual={"catalogRows": len(evcat), "expectedKeyCount": len(expected_keys),
                "actualKeyCount": len(actual_keys), "duplicateKeys": dup_keys,
                "missing": [list(k) for k in _cap(missing_keys, 10)],
                "extra": [list(k) for k in _cap(extra_keys, 10)]},
        expected={"missing": 0, "extra": 0, "duplicates": 0},
    )

    # --- 9.6 evidence_catalog 字段齐全/合法 ---
    ev_by_case = {e.get("case_id"): e for e in main + ambiguous}
    field_issues: list[dict] = []
    ev_ids: list[str] = []
    for i, row in enumerate(evcat):
        iss: list[str] = []
        for f in ("evidence_id", "ref", "kind", "case_id", "case_ids", "mechanism_id", "role",
                  "split", "set_index", "key_attributes"):
            if f not in row:
                iss.append("missing:" + f)
        if row.get("role") not in ROLE_ALLOWED:
            iss.append("role")
        prefix = str(row.get("ref", "")).split("#", 1)[0]
        if row.get("kind") != REF_KINDS.get(prefix):
            iss.append("kind")
        if row.get("case_ids") != [row.get("case_id")]:
            iss.append("case_ids")
        if not isinstance(row.get("key_attributes"), dict) or not row.get("key_attributes"):
            iss.append("key_attributes")
        gt = _gt(ev_by_case.get(row.get("case_id"), {}))
        if row.get("split") != gt.get("split"):
            iss.append("split")
        eid = row.get("evidence_id")
        if not (isinstance(eid, str) and re.fullmatch(r"EVC-\d{6}", eid)):
            iss.append("evidence_id_format")
        ev_ids.append(str(eid))
        if iss:
            field_issues.append({"row": i, "case_id": row.get("case_id"), "issues": iss})
    dup_ev = len(ev_ids) - len(set(ev_ids))
    c.add(
        "evidence_catalog 每行字段齐全（evidence_id/ref/kind/case_id/case_ids/mechanism_id/role/split/set_index/key_attributes），evidence_id 唯一且 EVC-nnnnnn，kind/split/case_ids 与记录一致",
        not field_issues and dup_ev == 0 and len(evcat) > 0,
        actual={"rows": len(evcat), "duplicateEvidenceIds": dup_ev,
                "violations": _cap(field_issues, 10)},
        expected={"violations": 0, "duplicateEvidenceIds": 0},
    )

    # --- 9.7 GT 全部 ref 均被 evidence_catalog 覆盖 ---
    cat_refs = {row.get("ref") for row in evcat}
    gt_refs = set()
    for e in events:
        gt_refs.update(_ref_strings_from_event(e))
    uncovered = sorted(gt_refs - cat_refs)
    c.add(
        "GT 里出现的全部 ref（含 expected_evidence_refs / 各证据角色）均被 evidence_catalog 覆盖",
        not uncovered,
        actual={"gtUniqueRefs": len(gt_refs), "catalogUniqueRefs": len(cat_refs),
                "uncovered": _cap(uncovered, 10)},
        expected={"uncovered": 0},
    )

    # --- 9.8 evidence_doc 覆盖 evidence_catalog ref（唯一映射 + ID 规则） ---
    ev_docs = [d for d in docs if d.get("kind") == "evidence_doc"]
    by_ref: dict[str, list[dict]] = defaultdict(list)
    for d in ev_docs:
        prov = d.get("provenance") if isinstance(d.get("provenance"), dict) else {}
        by_ref[str(prov.get("ref"))].append(d)
    missing_docs = sorted(r for r in cat_refs if r not in by_ref)
    extra_docs = sorted(r for r in by_ref if r not in cat_refs)
    dup_docs = sorted(r for r, ds in by_ref.items() if len(ds) > 1)
    id_bad: list[dict] = []
    for r, ds in by_ref.items():
        for d in ds:
            if d.get("id") != f"EVID:{r}@v2":
                id_bad.append({"ref": r, "id": d.get("id")})
    c.add(
        "corpus.jsonl 中每个 evidence_catalog ref 恰有一篇 kind=evidence_doc、provenance.ref==ref、id=='EVID:{ref}@v2' 的文档（唯一映射，无缺无多）",
        not missing_docs and not extra_docs and not dup_docs and not id_bad
        and len(ev_docs) == len(cat_refs),
        actual={"evidenceDocs": len(ev_docs), "catalogUniqueRefs": len(cat_refs),
                "missing": _cap(missing_docs, 10), "extra": _cap(extra_docs, 10),
                "duplicateRefs": _cap(dup_docs, 10), "badIds": _cap(id_bad, 10)},
        expected="1:1 映射，id 规则 EVID:{ref}@v2",
    )

    # --- 9.9 AMBIGUOUS 证据结构 ---
    amb_viol: list[dict] = []
    for e in ambiguous:
        gt = _gt(e)
        ev = gt.get("evidence", {})
        issues = []
        ps = ev.get("primary_sufficient_sets")
        ss = ev.get("secondary_sufficient_sets")
        blocks = ev.get("ambiguous_sufficient_sets")
        causes = gt.get("causes", [])
        if not (isinstance(ps, list) and len(ps) >= 1) or not (isinstance(ss, list) and len(ss) >= 1):
            issues.append("primary_or_secondary_empty")
        if not (isinstance(blocks, list) and len(blocks) == 2):
            issues.append("ambiguous_blocks_len")
        else:
            if [b.get("mechanism_id") for b in blocks] != [c.get("mechanism_id") for c in causes]:
                issues.append("block_mech_order")
            if blocks[0].get("sets") != ps:
                issues.append("block0!=primary")
            if blocks[1].get("sets") != ss:
                issues.append("block1!=secondary")
            if not all(isinstance(b.get("sets"), list) and len(b["sets"]) >= 1 for b in blocks):
                issues.append("block_sets_empty")
        union: list[str] = []
        for b in blocks if isinstance(blocks, list) else []:
            for s in b.get("sets", []) or []:
                for r in s:
                    if r not in union:
                        union.append(r)
        if set(gt.get("expected_evidence_refs", []) or []) != set(union):
            issues.append("expected_refs!=union")
        if issues:
            amb_viol.append({"case_id": e.get("case_id"), "issues": issues})
    c.add(
        "AMBIGUOUS 6 条：primary/secondary sufficient sets 分别对应两因且非空；ambiguous_sufficient_sets 两因各自 sets == primary/secondary；expected_evidence_refs == 两因集合并集",
        len(ambiguous) == 6 and not amb_viol,
        actual={"ambiguousCases": len(ambiguous), "violations": _cap(amb_viol, 10)},
        expected={"ambiguousCases": 6, "violations": []},
    )


# ---------------------------------------------------------------------------
# 11. experience_outcomes
# ---------------------------------------------------------------------------


def _checks_outcomes(c: _Checks, events: list[dict], outcomes: list[dict], cat: dict) -> None:
    cat_by_id = _catalog_by_id(cat)
    main = _main_events(events)
    source_ids = sorted(e.get("case_id") for e in main
                        if _gt(e).get("split") == "experience_source")
    source_set = set(source_ids)
    ev_by_case = {e.get("case_id"): e for e in main}
    if not outcomes:
        c.add("experience_outcomes.jsonl 非空可校验", False, actual={"rows": 0})
        return

    by_case: dict[str, list[dict]] = defaultdict(list)
    for r in outcomes:
        by_case[r.get("case_id")].append(r)
    row_counts = {cid: len(rs) for cid, rs in by_case.items()}
    non_source = sorted(cid for cid in by_case if cid not in source_set)

    # 分组结构：每 case 2 个 action_code 各 5 trials
    group_issues: list[dict] = []
    for cid in source_ids:
        rs = by_case.get(cid, [])
        if len(rs) != 10:
            group_issues.append({"case_id": cid, "rows": len(rs)})
            continue
        arms: dict[str, list[dict]] = defaultdict(list)
        for r in rs:
            arms[str(r.get("action_code"))].append(r)
        if len(arms) != 2:
            group_issues.append({"case_id": cid, "actionCodes": sorted(arms)})
            continue
        rec_arms = [a for a, ars in arms.items() if any(r.get("is_recommended_action") is True for r in ars)]
        wrong_arms = [a for a, ars in arms.items() if any(r.get("is_recommended_action") is False for r in ars)]
        if len(rec_arms) != 1 or len(wrong_arms) != 1:
            group_issues.append({"case_id": cid, "issue": "arms_not_1_rec_1_wrong"})
            continue
        for a, ars in arms.items():
            trials = sorted(int(r.get("trial_index")) for r in ars)
            if trials != [1, 2, 3, 4, 5]:
                group_issues.append({"case_id": cid, "action": a, "trials": trials})
        for r in rs:
            is_rec_arm = r.get("action_code") == rec_arms[0]
            if bool(r.get("is_recommended_action")) != is_rec_arm:
                group_issues.append({"case_id": cid, "issue": "is_recommended_mismatch"})
                break
    ok = (len(outcomes) == 1200 and len(by_case) == 120 and set(by_case) == source_set
          and not non_source and not group_issues)
    c.add(
        "experience_outcomes 仅含 experience_source：1200 行、120 个 source case 全覆盖、每 case 10 行（1 推荐动作 + 1 错误动作，各 5 trials 1..5）；无 dev / locked / robust outcome",
        ok,
        actual={"rows": len(outcomes), "cases": len(by_case), "nonSourceCases": non_source[:10],
                "rowCountDistribution": dict(Counter(row_counts.values())),
                "violations": _cap(group_issues, 8)},
        expected={"rows": 1200, "cases": 120, "rowsPerCase": 10, "nonSourceCases": []},
    )

    # 字段齐全 / 类型 / 唯一 / 合法
    field_issues: list[dict] = []
    oids: list[str] = []
    for i, r in enumerate(outcomes):
        iss: list[str] = []
        miss = [f for f in OUTCOME_REQUIRED_FIELDS if f not in r]
        if miss:
            iss.append("missing:" + ",".join(miss))
        oid = r.get("outcome_id")
        oids.append(str(oid))
        if not (isinstance(oid, str) and oid):
            iss.append("outcome_id")
        for f in ("is_recommended_action", "approved", "success", "metric_recovered", "reopened"):
            if not isinstance(r.get(f), bool):
                iss.append(f + "_not_bool")
        ti = r.get("trial_index")
        if not (isinstance(ti, int) and not isinstance(ti, bool) and 1 <= ti <= 5):
            iss.append("trial_index")
        rd = r.get("recovery_days")
        if rd is not None and not (isinstance(rd, int) and not isinstance(rd, bool) and 1 <= rd <= 21):
            iss.append("recovery_days")
        if not isinstance(r.get("satisfaction_delta"), (int, float)) or isinstance(
                r.get("satisfaction_delta"), bool):
            iss.append("satisfaction_delta")
        if not isinstance(r.get("cost"), (int, float)) or isinstance(r.get("cost"), bool) or float(r["cost"]) <= 0:
            iss.append("cost")
        cs = r.get("coverage_share")
        if not isinstance(cs, (int, float)) or isinstance(cs, bool) or not (0 <= float(cs) <= 1):
            iss.append("coverage_share")
        try:
            datetime.fromisoformat(str(r.get("recorded_at")))
        except Exception:  # noqa: BLE001
            iss.append("recorded_at")
        if not (isinstance(r.get("cause_ids"), list) and len(r.get("cause_ids")) in (1, 2)):
            iss.append("cause_ids")
        if r.get("split") != "experience_source":
            iss.append("split")
        if iss:
            field_issues.append({"row": i, "case_id": r.get("case_id"), "issues": iss})
    dup_oids = len(oids) - len(set(oids))
    c.add(
        "outcome 字段齐全、类型/取值合法（outcome_id 唯一、trial_index∈1..5、bool 字段、recovery_days int 或 null、cost>0、recorded_at 可解析、cause_ids 1–2 个、split=experience_source）",
        not field_issues and dup_oids == 0,
        actual={"rows": len(outcomes), "duplicateOutcomeIds": dup_oids,
                "violations": _cap(field_issues, 10)},
        expected={"violations": 0, "duplicateOutcomeIds": 0},
    )

    # 推荐/错误动作臂语义
    arm_issues: list[dict] = []
    for r in outcomes:
        cid = r.get("case_id")
        e = ev_by_case.get(cid)
        if e is None:
            continue
        gt = _gt(e)
        causes = gt.get("causes", [])
        cause_mechs = [c.get("mechanism_id") for c in causes]
        primary = gt.get("primary_mechanism_id")
        cm = cat_by_id.get(primary, {})
        rec_codes = cm.get("recommended_action_codes") or []
        cause_actions = set()
        for m in cause_mechs:
            for code in (cat_by_id.get(m, {}).get("recommended_action_codes") or []):
                cause_actions.add(code)
        action = r.get("action_code")
        is_rec = bool(r.get("is_recommended_action"))
        iss: list[str] = []
        if r.get("mechanism_id") != primary:
            iss.append("mechanism_id")
        if r.get("cause_ids") != [c.get("mechanism_id") for c in causes]:
            iss.append("cause_ids")
        if r.get("sop_ref") != gt.get("expected_sop"):
            iss.append("sop_ref")
        if is_rec:
            if action not in rec_codes or action not in cause_actions:
                iss.append("recommended_action!=primary_catalog_action")
        else:
            if action in cause_actions:
                iss.append("wrong_action_covers_a_cause")
            if action == rec_codes[0] if rec_codes else True:
                iss.append("wrong_action==recommended")
        if iss:
            arm_issues.append({"outcome_id": r.get("outcome_id"), "case_id": cid, "issues": iss})
    c.add(
        "outcome 动作臂语义：recommended 行 action_code == 主机制 catalog 推荐动作且覆盖主因；wrong 行 action_code 不属于任何 cause 的推荐动作（W=0）且 != 推荐动作、is_recommended_action 标记正确",
        not arm_issues,
        actual={"violations": _cap(arm_issues, 10)},
        expected={"violations": 0},
    )

    # coverage / p_success 参数一致性
    cov_issues: list[dict] = []
    for r in outcomes:
        cid = r.get("case_id")
        e = ev_by_case.get(cid)
        if e is None:
            continue
        gt = _gt(e)
        causes = gt.get("causes", [])
        share_by_mech = {c.get("mechanism_id"): float(c.get("share", 0.0)) for c in causes}
        action = r.get("action_code")
        covered = []
        for cause in causes:
            m = cause.get("mechanism_id")
            cm = cat_by_id.get(m, {})
            if action in (cm.get("recommended_action_codes") or []):
                covered.append(m)
        exp_w = round(sum(share_by_mech[m] for m in covered), 4)
        exp_p = round(0.85 * exp_w, 4) if r.get("is_recommended_action") else 0.12
        iss: list[str] = []
        try:
            if abs(float(r.get("coverage_share")) - exp_w) > 1e-6:
                iss.append("coverage_share")
        except Exception:  # noqa: BLE001
            iss.append("coverage_share_type")
        if r.get("covered_cause_ids") != covered:
            iss.append("covered_cause_ids")
        try:
            if abs(float(r.get("p_success_parameter")) - exp_p) > 1e-6:
                iss.append("p_success_parameter")
            if abs(float(r.get("approval_probability_parameter")) - 0.90) > 1e-9:
                iss.append("approval_probability_parameter")
        except Exception:  # noqa: BLE001
            iss.append("parameter_type")
        if r.get("parameters_version") != "outcomes_v2_params_20261221":
            iss.append("parameters_version")
        if r.get("is_recommended_action"):
            if exp_w <= 0:
                iss.append("recommended_W_not_positive")
        else:
            if exp_w != 0:
                iss.append("wrong_W_not_zero")
        if iss:
            cov_issues.append({"outcome_id": r.get("outcome_id"), "case_id": cid, "issues": iss})
    c.add(
        "outcome coverage_share == Σ 被 action 覆盖的 cause share、covered_cause_ids 对应正确；p_success_parameter == 0.85*W（推荐）/0.12（错误）；approval 参数=0.90、parameters_version 一致；推荐 W>0、错误 W=0",
        not cov_issues,
        actual={"violations": _cap(cov_issues, 10)},
        expected={"violations": 0},
    )

    # success / recovery_days / satisfaction / reopened / cost 规则
    sem_issues: list[dict] = []
    for r in outcomes:
        iss: list[str] = []
        success = r.get("success") is True
        approved = r.get("approved") is True
        rd = r.get("recovery_days")
        if r.get("metric_recovered") != success:
            iss.append("metric_recovered!=success")
        if success:
            if approved is not True:
                iss.append("success_without_approved")
            if not isinstance(rd, int) or isinstance(rd, bool) or not (1 <= rd <= 21):
                iss.append("success_recovery_days_not_int_1_21")
            elif r.get("is_recommended_action") and not (1 <= rd <= 7):
                iss.append("recommended_success_recovery_days_not_1_7")
            elif (not r.get("is_recommended_action")) and not (8 <= rd <= 21):
                iss.append("wrong_success_recovery_days_not_8_21")
            try:
                sd = float(r.get("satisfaction_delta"))
                if not (0.2 - 1e-9 <= sd <= 0.8 + 1e-9):
                    iss.append("success_satisfaction_delta_out_of_range")
            except Exception:  # noqa: BLE001
                iss.append("satisfaction_delta_type")
        else:
            if rd is not None:
                iss.append("fail_recovery_days_not_null")
            try:
                sd = float(r.get("satisfaction_delta"))
                if not (-0.1 - 1e-9 <= sd <= 0.05 + 1e-9):
                    iss.append("fail_satisfaction_delta_out_of_range")
            except Exception:  # noqa: BLE001
                iss.append("satisfaction_delta_type")
        if approved is False and success:
            iss.append("failure_but_success")
        if iss:
            sem_issues.append({"outcome_id": r.get("outcome_id"), "issues": iss})
    c.add(
        "outcome 结果规则：metric_recovered==success；success→recovery_days int（推荐 1–7、错误 8–21），fail→None；success 需 approved；satisfaction_delta 成功∈[0.2,0.8]、失败∈[-0.1,0.05]",
        not sem_issues,
        actual={"violations": _cap(sem_issues, 10)},
        expected={"violations": 0},
    )

    # 汇总成功率（unconditional / approved conditional）
    rec_rows = [r for r in outcomes if r.get("is_recommended_action") is True]
    wrong_rows = [r for r in outcomes if r.get("is_recommended_action") is False]
    def _stats(rows: list[dict]) -> dict:
        app = [r for r in rows if r.get("approved") is True]
        succ = sum(1 for r in rows if r.get("success") is True)
        app_succ = sum(1 for r in app if r.get("success") is True)
        return {
            "rows": len(rows),
            "approvedRows": len(app),
            "approvedRate": round(len(app) / len(rows), 4) if rows else None,
            "successes": succ,
            "unconditional": round(succ / len(rows), 4) if rows else None,
            "conditionalOnApproved": round(app_succ / len(app), 4) if app else None,
            "reopenedRate": round(sum(1 for r in rows if r.get("reopened") is True) / len(rows), 4) if rows else None,
            "meanCost": round(sum(float(r.get("cost", 0)) for r in rows) / len(rows), 4) if rows else None,
            "meanSatisfactionDelta": round(sum(float(r.get("satisfaction_delta", 0)) for r in rows) / len(rows), 4) if rows else None,
        }
    rec_stats = _stats(rec_rows)
    wrong_stats = _stats(wrong_rows)
    ok = (
        rec_stats["unconditional"] is not None and wrong_stats["unconditional"] is not None
        and rec_stats["unconditional"] > wrong_stats["unconditional"]
        and rec_stats["unconditional"] >= 0.60
        and wrong_stats["unconditional"] <= 0.20
        and rec_stats["conditionalOnApproved"] is not None
        and wrong_stats["conditionalOnApproved"] is not None
        and rec_stats["conditionalOnApproved"] > wrong_stats["conditionalOnApproved"]
    )
    c.add(
        "推荐 vs 错误动作成功率：recommended.unconditional > wrong.unconditional，且推荐 ≥0.60、错误 ≤0.20；approved 条件成功率同样推荐 > 错误（实际汇总）",
        ok,
        actual={"recommended": rec_stats, "wrong": wrong_stats},
        expected={"recommendedUnconditional": ">=0.60", "wrongUnconditional": "<=0.20",
                  "recommended>wrong": True, "conditionalRecommended>wrong": True},
    )


# ---------------------------------------------------------------------------
# 12. mechanism/action/aliases/splits 目录
# ---------------------------------------------------------------------------


def _checks_catalogs(c: _Checks, events: list[dict], cat: dict, act_cat: dict, splits: dict,
                     aliases: dict) -> None:
    main = _main_events(events)
    robust = _robust_events(events)

    # --- mechanism catalog ---
    mechs = cat.get("mechanisms", []) if isinstance(cat, dict) else []
    ids = [m.get("mechanism_id") for m in mechs]
    fam_counts = dict(Counter(m.get("family") for m in mechs))
    c.add(
        "mechanism_catalog 15 个机制，mechanism_id 与 data_v2.MECHANISM_IDS 一致；family 分布 3/4/2/3/3（BACKLOG 归 SLA_BREACH）",
        len(mechs) == 15 and set(ids) == set(MECHANISM_IDS) and len(set(ids)) == 15
        and fam_counts == EXPECTED_FAMILY_COUNTS,
        actual={"count": len(mechs), "familyCounts": fam_counts,
                "unknown": sorted(set(ids) - set(MECHANISM_IDS)),
                "missing": sorted(set(MECHANISM_IDS) - set(ids))},
        expected={"count": 15, "familyCounts": EXPECTED_FAMILY_COUNTS},
    )

    cat_by_id = _catalog_by_id(cat)
    m_viol: list[dict] = []
    req_fields = ["mechanism_id", "family", "root_cause_text", "primary_metric", "primary_metrics",
                  "owner", "sop", "recommended_action_codes", "expected_actions",
                  "expected_drill_path", "cross_subtree_jump", "signals", "evidence_rule"]
    for m in mechs:
        mid = m.get("mechanism_id")
        base = MECH_BY_ID.get(mid, {})
        iss: list[str] = []
        for f in req_fields:
            if f not in m:
                iss.append("missing:" + f)
        for f in ("mechanism_id", "family", "root_cause_text", "primary_metric", "primary_metrics",
                  "owner", "sop"):
            if base and m.get(f) != base.get(f):
                iss.append("diff:" + f)
        if m.get("root_cause_label") != mid:
            iss.append("root_cause_label")
        exp_actions = [base.get("action")] if base else []
        if m.get("recommended_action_codes") != exp_actions:
            iss.append("recommended_action_codes")
        if m.get("expected_actions") != m.get("recommended_action_codes"):
            iss.append("expected_actions!=recommended")
        if m.get("expected_drill_path") != DRILL_PATHS.get(mid):
            iss.append("expected_drill_path")
        if m.get("cross_subtree_jump") != CROSS_JUMPS.get(mid):
            iss.append("cross_subtree_jump")
        if not (isinstance(m.get("signals"), list) and len(m.get("signals")) >= 2):
            iss.append("signals")
        if not (isinstance(m.get("evidence_rule"), dict) and m.get("evidence_rule")):
            iss.append("evidence_rule")
        if not (isinstance(m.get("root_cause_text"), str) and m.get("root_cause_text")):
            iss.append("root_cause_text_empty")
        if iss:
            m_viol.append({"mechanism_id": mid, "issues": iss})
    c.add(
        "mechanism_catalog 每机制字段齐全且与 data_v2 单一真源一致：family/text/primary_metric(s)/owner/sop/action、recommended_action_codes==expected_actions、drill path、cross jump、signals、evidence_rule",
        len(mechs) == 15 and not m_viol,
        actual={"violations": _cap(m_viol, 10)},
        expected={"violations": 0},
    )

    # primary_metrics 并集映射：每个主指标 ≥2 机制
    union: dict[str, list[str]] = {}
    for m in mechs:
        for metric in (m.get("primary_metrics") or []):
            union.setdefault(metric, []).append(m.get("mechanism_id"))
    union = {k: sorted(v) for k, v in union.items()}
    weak = [k for k, v in union.items() if len(v) < 2]
    c.add(
        "mechanism_catalog.primary_metrics 并集映射：每个主指标 ≥2 个机制（含 contract 三机制共享 3 个合同指标），无单射",
        bool(union) and not weak and all(k in {s['metricId'] for s in METRIC_SPECS} for k in union),
        actual={"primaryMetricsUnionMechanismMap": union, "weakMetrics": weak,
                "metricsWithoutPrimaryMapping": sorted({s['metricId'] for s in METRIC_SPECS} - set(union))},
        expected="primary_metrics 中每个指标 ≥2 机制",
    )

    # --- action catalog ---
    actions = act_cat.get("actions", []) if isinstance(act_cat, dict) else []
    ac_by_code = {a.get("code"): a for a in actions}
    codes = [a.get("code") for a in actions]
    rec_actions = [a for a in actions if a.get("is_recommended") is True]
    wrong_actions = [a for a in actions if a.get("is_recommended") is False]
    ac_viol: list[dict] = []
    for a in actions:
        iss: list[str] = []
        for f in ("code", "name", "description", "covers_mechanism_id", "is_recommended", "cost"):
            if f not in a:
                iss.append("missing:" + f)
        if not (isinstance(a.get("cost"), (int, float)) and not isinstance(a.get("cost"), bool)
                and float(a.get("cost")) > 0):
            iss.append("cost")
        if not (isinstance(a.get("name"), str) and a.get("name")):
            iss.append("name")
        if iss:
            ac_viol.append({"code": a.get("code"), "issues": iss})
    expected_wrong_codes = sorted(c[0] for c in COMMON_WRONG_ACTIONS)
    wrong_codes = sorted(a.get("code") for a in wrong_actions)
    rec_codes = sorted(a.get("code") for a in rec_actions)
    c.add(
        "action_catalog 20 个动作 = 15 推荐 + 5 跨机制通用错误动作；code 唯一、字段（code/name/description/covers_mechanism_id/is_recommended/cost）齐全合法",
        len(actions) == EXPECTED_ACTION_COUNT and len(set(codes)) == EXPECTED_ACTION_COUNT
        and len(rec_actions) == EXPECTED_RECOMMENDED_ACTIONS
        and len(wrong_actions) == EXPECTED_COMMON_WRONG_ACTIONS
        and wrong_codes == expected_wrong_codes and not ac_viol,
        actual={"count": len(actions), "recommendedCount": len(rec_actions),
                "wrongCount": len(wrong_actions), "commonWrongCodes": wrong_codes,
                "duplicateCodes": len(codes) - len(set(codes)),
                "violations": _cap(ac_viol, 10)},
        expected={"count": 20, "recommended": 15, "commonWrong": 5,
                  "commonWrongCodes": expected_wrong_codes},
    )

    # 机制 → 推荐动作：唯一、存在于 action_catalog、expected_actions 一致
    map_viol: list[dict] = []
    rec_action_to_mech: dict[str, list[str]] = defaultdict(list)
    for m in mechs:
        mid = m.get("mechanism_id")
        rc = m.get("recommended_action_codes") or []
        iss: list[str] = []
        if not (isinstance(rc, list) and 1 <= len(rc) <= 2):
            iss.append("recommended_action_codes_len")
        for code in rc:
            a = ac_by_code.get(code)
            if a is None:
                iss.append("action_not_in_catalog")
            elif a.get("is_recommended") is not True or a.get("covers_mechanism_id") != mid:
                iss.append("action_meta")
            rec_action_to_mech[code].append(mid)
        if m.get("expected_actions") != rc:
            iss.append("expected_actions!=recommended_action_codes")
        if iss:
            map_viol.append({"mechanism_id": mid, "issues": iss})
    shared = {k: v for k, v in rec_action_to_mech.items() if len(v) > 1}
    recommended_mapped_ok = set(rec_action_to_mech) == set(rec_codes) and len(rec_action_to_mech) == 15
    c.add(
        "每机制推荐动作 ≥1 且唯一存在于 action_catalog（covers_mechanism_id 对齐）；15 个推荐动作互不共享；expected_actions == recommended_action_codes",
        not map_viol and not shared and recommended_mapped_ok and len(rec_action_to_mech) == 15,
        actual={"mechanismCount": len(mechs), "distinctRecommendedActions": len(rec_action_to_mech),
                "sharedActions": shared, "violations": _cap(map_viol, 10),
                "catalogRecommendedActions": rec_codes},
        expected={"distinctRecommendedActions": 15, "sharedActions": {}, "violations": 0},
    )

    # --- aliases ---
    al = aliases.get("aliases") if isinstance(aliases, dict) else None
    fa = aliases.get("family_aliases") if isinstance(aliases, dict) else None
    al_ok = (isinstance(al, dict) and set(al) == set(MECHANISM_IDS)
             and all(mid in (al.get(mid) or []) for mid in MECHANISM_IDS)
             and isinstance(fa, dict) and set(fa) == set(FAMILIES))
    c.add(
        "mechanism_aliases.json 覆盖 15 个 mechanism_id（含自身）与 5 个 family 别名",
        al_ok,
        actual={"aliasKeys": len(al) if isinstance(al, dict) else None,
                "familyAliasKeys": len(fa) if isinstance(fa, dict) else None,
                "missingMechanisms": sorted(set(MECHANISM_IDS) - set(al or {})) if isinstance(al, dict) else None},
        expected={"mechanismAliases": 15, "familyAliases": 5},
    )

    # --- splits.json ---
    if not isinstance(splits, dict):
        c.add("eval/splits.json 为合法对象", False)
        return
    gt_main_ids = sorted(e.get("case_id") for e in main)
    gt_rob_ids = sorted(e.get("case_id") for e in robust)
    gt_src = sorted(e.get("case_id") for e in main if _gt(e).get("split") == "experience_source")
    gt_dev = sorted(e.get("case_id") for e in main if _gt(e).get("split") == "dev")
    gt_locked = sorted(e.get("case_id") for e in main if _gt(e).get("split") == "locked_test")
    kcl = splits.get("key_case_lists") or {}
    lists_ok = (
        kcl.get("experience_source_case_ids") == gt_src
        and kcl.get("dev_case_ids") == gt_dev
        and kcl.get("locked_test_case_ids") == gt_locked
        and kcl.get("robustness_case_ids") == gt_rob_ids
    )
    split_counts_ok = splits.get("split_counts") == {
        "experience_source": 120, "dev": 60, "locked_test": 60, "test_robustness": 20}
    totals_ok = (splits.get("total_main") == 240 and splits.get("total_robustness") == 20
                 and splits.get("schema_version") == 2
                 and splits.get("dataset_version") == DATASET_VERSION)
    # 实际互斥
    actual_sets = [set(gt_src), set(gt_dev), set(gt_locked), set(gt_rob_ids)]
    disjoint_ok = all(not (actual_sets[i] & actual_sets[j])
                      for i in range(4) for j in range(i + 1, 4))
    union_ok = set(gt_src) | set(gt_dev) | set(gt_locked) == set(gt_main_ids)
    c.add(
        "splits.json：total_main=240 / total_robustness=20、split_counts 120/60/60/20、四组 case 列表与 GT 一致且两两互斥；source+dev+locked 恰覆盖 240 主 case",
        lists_ok and split_counts_ok and totals_ok and disjoint_ok and union_ok,
        actual={"totalMain": splits.get("total_main"), "totalRobustness": splits.get("total_robustness"),
                "splitCounts": splits.get("split_counts"),
                "caseListsEqualGt": lists_ok, "pairwiseDisjoint": disjoint_ok,
                "mainCovered": union_ok},
        expected={"totalMain": 240, "totalRobustness": 20,
                  "splitCounts": EXPECTED_MAIN_SPLITS | {"test_robustness": 20}},
    )

    groups: dict[str, list[dict]] = defaultdict(list)
    for e in main:
        groups[_gt(e).get("primary_mechanism_id")].append(e)
    msc = splits.get("mechanism_split_counts") or {}
    msci = splits.get("mechanism_split_case_ids") or {}
    msd = splits.get("mechanism_single_dual_counts") or {}
    br_viol: list[dict] = []
    for m in MECHANISM_IDS:
        es = groups.get(m, [])
        exp_counts = dict(Counter(_gt(e).get("split") for e in es))
        exp_case_ids = {sp: sorted(e.get("case_id") for e in es if _gt(e).get("split") == sp)
                        for sp in ("experience_source", "dev", "locked_test")}
        exp_sd = {
            "single_cause": sum(1 for e in es if len(_gt(e).get("causes", [])) == 1),
            "dual_cause": sum(1 for e in es if len(_gt(e).get("causes", [])) == 2),
            "single_scope": sum(1 for e in es if isinstance(e.get("scope"), dict)
                                and len(e["scope"]) == 1),
            "compound_scope": sum(1 for e in es if isinstance(e.get("scope"), dict)
                                  and len(e["scope"]) == 2),
        }
        if msc.get(m) != exp_counts or msci.get(m) != exp_case_ids or msd.get(m) != exp_sd:
            br_viol.append({"mechanism": m, "expectedCounts": exp_counts, "expectedSingleDual": exp_sd})
    c.add(
        "splits.json 每机制 split 计数/case 列表/单双因与 scope 风格（9单7双、4单维12复合）均与 GT 一致；全局 single_dual_counts=135/105",
        not br_viol and splits.get("single_dual_counts") == EXPECTED_SINGLE_DUAL,
        actual={"violations": _cap(br_viol, 8),
                "singleDualCounts": splits.get("single_dual_counts")},
        expected={"perMechanism": "split 5+3/2+2/2+2；9单7双；4单维12复合",
                  "singleDualCounts": EXPECTED_SINGLE_DUAL},
    )

    tu = splits.get("template_usage") or {}
    tpl_map = tu.get("template_map") or []
    gt_tpl = {e.get("case_id"): (_gt(e).get("template_id"), _gt(e).get("primary_mechanism_id"),
                                 _gt(e).get("split")) for e in main}
    tpl_viol: list[dict] = []
    for ent in tpl_map:
        cid = ent.get("case_id")
        exp = gt_tpl.get(cid)
        if exp is None or ent.get("template_id") != exp[0] or ent.get("mechanism_id") != exp[1] \
                or ent.get("split") != exp[2]:
            tpl_viol.append({"case_id": cid})
        mm = re.search(r":tpl(\d{2})$", str(ent.get("template_id")))
        if mm is None or ent.get("block") != int(mm.group(1)):
            tpl_viol.append({"case_id": cid, "issue": "block"})
    iso = splits.get("isolation") or {}
    iso_ok = (
        iso.get("experience_source_dev_locked_pairwise_disjoint") is True
        and iso.get("robustness_excluded_from_outcomes") is True
        and iso.get("templates_crossing_experience_source_to_locked") == 0
        and iso.get("case_id_does_not_encode_mechanism_or_split") is True
    )
    tu_ok = (
        tu.get("unique_templates") == 240 and len(tpl_map) == 240 and not tpl_viol
        and not tu.get("cross_split_templates")
        and not tu.get("cross_experience_to_locked_templates")
        and tu.get("templates_per_split") == EXPECTED_MAIN_SPLITS
        and iso_ok
    )
    c.add(
        "splits.json template_usage：240 唯一模板、template_map 与 GT 的 template/mechanism/split/block 一致、跨 split 与 source→locked 为空；isolation 四项断言为 true",
        tu_ok,
        actual={"uniqueTemplates": tu.get("unique_templates"), "templateMapRows": len(tpl_map),
                "crossSplitTemplates": tu.get("cross_split_templates"),
                "crossExperienceToLocked": tu.get("cross_experience_to_locked_templates"),
                "templatesPerSplit": tu.get("templates_per_split"),
                "isolation": iso, "violations": _cap(tpl_viol, 8)},
        expected={"uniqueTemplates": 240, "crossSplit": [], "sourceToLocked": [],
                  "isolation": "all true"},
    )

    rob = splits.get("robustness") or {}
    exp_rob = {
        "NO_CAUSE": sorted(e.get("case_id") for e in robust
                           if _gt(e).get("expected_behavior") == "ABSTAIN"),
        "AMBIGUOUS": sorted(e.get("case_id") for e in robust
                            if _gt(e).get("expected_behavior") == "CLARIFY"),
        "FALSE_PREMISE": sorted(e.get("case_id") for e in robust
                                if _gt(e).get("expected_behavior") == "FLAG_PREMISE"),
    }
    c.add(
        "splits.json robustness 分类列表与 GT 一致（NO_CAUSE 8 / AMBIGUOUS 6 / FALSE_PREMISE 6，且与 expected_behavior 对应）",
        rob == exp_rob,
        actual={"robustness": rob},
        expected={"robustness": exp_rob},
    )


# ---------------------------------------------------------------------------
# 13. corpus_v2
# ---------------------------------------------------------------------------


def _doc_haystack(d: dict, include_payload_text: bool = False) -> str:
    parts = [str(d.get("title", "")), str(d.get("body", "")),
             " ".join(str(k) for k in (d.get("keywords") or []))]
    if include_payload_text:
        pl = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        for k in ("chunk_text", "symptom_text"):
            if k in pl:
                parts.append(str(pl.get(k)))
    return "\n".join(parts)


def _forbidden_payload_keys(payload: Any) -> list[str]:
    bad_parts = ("ground_truth", "root_cause", "mechanism", "template", "expected", "leakage",
                 "answer", "label", "cause")
    out: list[str] = []
    if isinstance(payload, dict):
        for k in payload:
            kl = str(k).lower()
            if any(part in kl for part in bad_parts):
                out.append(str(k))
    return out


def _checks_corpus(c: _Checks, events: list[dict], out: Path, corpus: Path,
                   docs: list[dict], cstats: dict, evcat: list[dict]) -> None:
    # --- 可逐行 JSON / 必填字段 / id 唯一 ---
    struct_viol: list[dict] = []
    ids: list[str] = []
    kinds: Counter = Counter()
    for i, d in enumerate(docs):
        iss: list[str] = []
        for f in CORPUS_REQUIRED_FIELDS:
            if f not in d:
                iss.append("missing:" + f)
        if not (isinstance(d.get("id"), str) and d.get("id")):
            iss.append("id")
        ids.append(str(d.get("id")))
        kinds[str(d.get("kind"))] += 1
        if not (isinstance(d.get("title"), str) and d.get("title")):
            iss.append("title")
        if not (isinstance(d.get("body"), str) and d.get("body")):
            iss.append("body")
        if not isinstance(d.get("keywords"), list):
            iss.append("keywords")
        if not isinstance(d.get("scope"), dict):
            iss.append("scope")
        if not isinstance(d.get("provenance"), dict):
            iss.append("provenance")
        if not isinstance(d.get("eval_guard"), dict):
            iss.append("eval_guard")
        if not isinstance(d.get("payload"), dict):
            iss.append("payload")
        if iss:
            struct_viol.append({"index": i, "id": d.get("id"), "issues": iss})
    dup_ids = len(ids) - len(set(ids))
    c.add(
        "corpus_v2/generated/corpus.jsonl 逐行 JSON、信封字段齐全（id/kind/title/body/keywords/scope/provenance/eval_guard/payload）、id 全局唯一",
        not struct_viol and dup_ids == 0 and len(docs) > 0,
        actual={"docs": len(docs), "duplicateIds": dup_ids, "violations": _cap(struct_viol, 8)},
        expected={"violations": 0, "duplicateIds": 0, "requiredFields": CORPUS_REQUIRED_FIELDS},
    )

    # --- 计数 = evidence 去重 ref + 260 + 10 + 15 ---
    ev_refs = {row.get("ref") for row in evcat}
    exp_by_kind = {
        "evidence_doc": len(ev_refs), "anomaly_case": 260, "metric_def": 10, "sop": 15,
    }
    exp_total = sum(exp_by_kind.values())
    actual_by_kind = {k: int(v) for k, v in kinds.items()}
    c.add(
        "corpus 文档计数 = evidence_doc(去重 ref 数) + anomaly_case 260 + metric_def 10 + sop 15；无未知 kind",
        actual_by_kind == exp_by_kind and len(docs) == exp_total,
        actual={"total": len(docs), "byKind": actual_by_kind},
        expected={"total": exp_total, "byKind": exp_by_kind},
    )

    # --- anomaly_case 260 条 & 与事件一致 ---
    ev_by_id = {e.get("case_id"): e for e in events}
    case_docs = [d for d in docs if d.get("kind") == "anomaly_case"]
    case_docs_by_id: dict[str, dict] = {}
    ac_issues: list[dict] = []
    for d in case_docs:
        did = str(d.get("id", ""))
        mm = re.fullmatch(r"CASE:(CASE-\d{3})@v2", did)
        if not mm:
            ac_issues.append({"id": did, "issue": "id_format"})
            continue
        case_docs_by_id[mm.group(1)] = d
    if set(case_docs_by_id) != set(ev_by_id) or len(case_docs) != 260:
        ac_issues.append({"issue": "case_set_mismatch", "docs": len(case_docs),
                          "missing": sorted(set(ev_by_id) - set(case_docs_by_id))[:8],
                          "extra": sorted(set(case_docs_by_id) - set(ev_by_id))[:8]})
    for cid, e in ev_by_id.items():
        d = case_docs_by_id.get(cid)
        if d is None:
            continue
        gt = _gt(e)
        pl = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        iss: list[str] = []
        if d.get("title") != f"异常案例 {cid}":
            iss.append("title")
        if d.get("body") != e.get("symptom_text"):
            iss.append("body!=symptom_text")
        if pl.get("case_id") != cid or pl.get("symptom_text") != e.get("symptom_text"):
            iss.append("payload_case_or_symptom")
        for f in ("metric_id", "metric_name", "window_start", "window_end", "scope",
                  "observed_value", "baseline_value", "deviation_ratio", "zscore"):
            if f in pl and pl.get(f) != e.get(f):
                iss.append("payload:" + f)
        for f in ("metric_id", "metric_name", "window_start", "window_end", "observed_value",
                  "baseline_value", "deviation_ratio", "zscore"):
            if f not in pl:
                iss.append("payload_missing:" + f)
        if pl.get("split") != gt.get("split") or pl.get("variant_axis") != gt.get("variant_axis") \
                or pl.get("variant_value") != gt.get("variant_value") \
                or pl.get("difficulty_tier") != gt.get("difficulty_tier"):
            iss.append("payload_gt_fields")
        prov = d.get("provenance") if isinstance(d.get("provenance"), dict) else {}
        if prov.get("ref") != f"data/baseline_v2/anomaly_events.jsonl#{cid}":
            iss.append("provenance.ref")
        guard = d.get("eval_guard") if isinstance(d.get("eval_guard"), dict) else {}
        if guard.get("split") != gt.get("split") \
                or guard.get("root_cause_family") != (gt.get("root_cause_family") or "*") \
                or guard.get("leakage_group") != gt.get("leakage_group"):
            iss.append("eval_guard")
        kw = d.get("keywords") or []
        if cid not in kw or e.get("metric_name") not in kw:
            iss.append("keywords")
        if iss:
            ac_issues.append({"case_id": cid, "issues": iss})
    c.add(
        "anomaly_case 260 条与事件一一对应：id=CASE:xxx@v2、title='异常案例 CASE-xxx'、body==symptom_text、payload 的 scope/数值/窗口/split 等与事件一致、eval_guard 对齐 GT",
        not ac_issues and len(case_docs) == 260,
        actual={"anomalyCaseDocs": len(case_docs), "violations": _cap(ac_issues, 8)},
        expected={"anomalyCaseDocs": 260, "violations": 0},
    )

    # --- leak: anomaly_case title/body/keywords (+payload symptom_text) ---
    base_terms = list(MECHANISM_IDS) + list(FAMILIES) + [m["root_cause_text"] for m in MECHANISMS]
    prompt_terms = ["需排查", "根因", "root_cause", "mechanism_id"]
    case_extra_terms = ["固件", "活动到期", "合同集中到期", "合同到期", "机制"]
    case_terms = base_terms + prompt_terms + case_extra_terms
    findings_case: list[dict] = []
    for d in case_docs:
        hay = _doc_haystack(d, include_payload_text=True)
        for t in _scan_terms(hay, case_terms):
            findings_case.append({"doc_id": d.get("id"), "term": t})
        cid = str(d.get("id", "")).replace("CASE:", "").replace("@v2", "")
        e = ev_by_id.get(cid)
        if e is not None:
            tpl = _gt(e).get("template_id")
            if tpl and tpl in hay:
                findings_case.append({"doc_id": d.get("id"), "term": "template_id"})
            if _gt(e).get("root_cause_label") and _gt(e).get("root_cause_label") in hay:
                findings_case.append({"doc_id": d.get("id"), "term": "root_cause_label"})
    c.add(
        "anomaly_case 的 title/body/keywords/payload 文本无泄漏：无 15 机制 id、5 family、root_cause_text、template_id、root_cause_label、提示词（固件/活动到期/合同集中到期/合同到期/需排查/根因/机制）",
        not findings_case and len(case_docs) == 260,
        actual={"scanned": len(case_docs), "termsChecked": len(case_terms),
                "findings": _cap(findings_case, 15)},
        expected={"findings": 0},
    )

    # --- leak: evidence_doc title/body/keywords/chunk_text ---
    # 注意：evidence_doc 正文是真实业务记录原文；满意度自然评语含“根因未彻底解决”，
    # 这不是答案泄漏。对 evidence_doc 只用“根因是”而非裸“根因”（与 corpus_v2 自身扫描一致）。
    ev_docs = [d for d in docs if d.get("kind") == "evidence_doc"]
    ev_prompt_terms = ["需排查", "根因是", "root_cause", "mechanism_id"]
    ev_terms = base_terms + ev_prompt_terms
    findings_ev: list[dict] = []
    for d in ev_docs:
        hay = _doc_haystack(d, include_payload_text=True)
        for t in _scan_terms(hay, ev_terms):
            findings_ev.append({"doc_id": d.get("id"), "term": t})
    c.add(
        "evidence_doc 的 title/body/keywords/chunk_text 无泄漏：无 15 机制 id、5 family、root_cause_text 与提示词（需排查/根因/root_cause/mechanism_id）",
        not findings_ev,
        actual={"scanned": len(ev_docs), "termsChecked": len(ev_terms),
                "findings": _cap(findings_ev, 15)},
        expected={"findings": 0},
    )

    # --- payload 泄漏键 + metric_def / sop 文档泄漏扫描 ---
    payload_bad: list[dict] = []
    for d in docs:
        bad = _forbidden_payload_keys(d.get("payload"))
        if bad:
            payload_bad.append({"doc_id": d.get("id"), "kind": d.get("kind"), "keys": bad})
    meta_findings: list[dict] = []
    for d in docs:
        if d.get("kind") not in ("metric_def", "sop"):
            continue
        hay = _doc_haystack(d, include_payload_text=False)
        for t in _scan_terms(hay, base_terms + prompt_terms):
            meta_findings.append({"doc_id": d.get("id"), "term": t})
    c.add(
        "全部文档 payload 无 ground_truth/root_cause/mechanism/template/expected/leakage 等泄漏键；metric_def / sop 卡 title/body/keywords 无机制 id/family/root_cause_text/敏感词",
        not payload_bad and not meta_findings,
        actual={"payloadKeyViolations": _cap(payload_bad, 10),
                "metricDefSopLeakFindings": _cap(meta_findings, 10)},
        expected={"payloadKeyViolations": 0, "metricDefSopLeakFindings": 0},
    )

    # --- corpus_stats 与 corpus 实际一致 ---
    # 计算实际统计（按 corpus_v2.build_corpus 的口径）
    computed_stats = {
        "total_docs": len(docs),
        "by_kind": {k: int(v) for k, v in kinds.items()},
        "evidence_refs_unique": len(ev_refs),
        "evidence_docs": len(ev_docs),
        "anomaly_case_docs": len(case_docs),
        "metric_def_docs": sum(1 for d in docs if d.get("kind") == "metric_def"),
        "sop_docs": sum(1 for d in docs if d.get("kind") == "sop"),
        "evidence_catalog_rows": len(evcat),
        "evidence_catalog_unique_refs": len({row.get("ref") for row in evcat}),
        "corpus_kinds": sorted({str(d.get("kind")) for d in docs}),
    }
    # all_primary_refs_covered：所有主/AMBIGUOUS sufficient ref 均有 evidence_doc
    suff_refs: set[str] = set()
    for e in events:
        evd = _gt(e).get("evidence", {}) if isinstance(_gt(e).get("evidence"), dict) else {}
        for key in ("primary_sufficient_sets", "secondary_sufficient_sets"):
            for s in evd.get(key, []) or []:
                suff_refs.update(s)
        for block in evd.get("ambiguous_sufficient_sets", []) or []:
            for s in block.get("sets", []) or []:
                suff_refs.update(s)
    computed_stats["all_primary_refs_covered"] = suff_refs <= ev_refs
    stats_mism: dict[str, dict] = {}
    for k, v in computed_stats.items():
        if cstats.get(k) != v:
            stats_mism[k] = {"stats": cstats.get(k), "computed": v}
    c.add(
        "corpus_stats.json 与 corpus 实际计数一致（total_docs/by_kind/evidence_refs_unique/anomaly_case_docs/metric_def_docs/sop_docs/evidence_catalog_rows/all_primary_refs_covered 等）",
        not stats_mism and cstats.get("all_primary_refs_covered") is True,
        actual={"mismatches": stats_mism, "computed": computed_stats},
        expected="corpus_stats 与实际 corpus/evidence_catalog 完全一致",
    )

    # --- corpus README ---
    cre = corpus / "README.md"
    ctext = cre.read_text(encoding="utf-8", errors="replace") if cre.is_file() else ""
    c.add(
        "corpus_v2/README.md 存在且非空，说明 corpus.jsonl / evidence_catalog.jsonl / corpus_stats.json 结构",
        cre.is_file() and len(ctext) > 200 and "corpus.jsonl" in ctext,
        actual={"exists": cre.is_file(), "chars": len(ctext),
                "mentionsCorpusJsonl": "corpus.jsonl" in ctext},
        expected={"exists": True, "minChars": 200, "mentions": ["corpus.jsonl"]},
    )


# ---------------------------------------------------------------------------
# 14. 可选：determinism_check.json
# ---------------------------------------------------------------------------


def _checks_optional_determinism(c: _Checks, out: Path, corpus: Path) -> None:
    out_det = out / "determinism_check.json"
    cor_det = corpus / "generated" / "determinism_check.json"
    if not out_det.is_file() and not cor_det.is_file():
        return
    actual: dict[str, Any] = {"outExists": out_det.is_file(), "corpusExists": cor_det.is_file()}
    issues: list[str] = []
    a = b = None
    try:
        if out_det.is_file():
            a = _read_json(out_det)
            actual["outPassed"] = a.get("passed")
            actual["outBuilds"] = a.get("builds")
            if a.get("passed") is not True:
                issues.append("out_determinism_not_passed")
        if cor_det.is_file():
            b = _read_json(cor_det)
            actual["corpusPassed"] = b.get("passed")
            if b.get("passed") is not True:
                issues.append("corpus_determinism_not_passed")
        if a is not None and b is not None and a != b:
            issues.append("out_vs_corpus_determinism_report_differs")
    except Exception as exc:  # noqa: BLE001
        issues.append("unreadable:" + _exc_text(exc, 120))
    c.add(
        "determinism_check.json（若存在）：passed is True；out 与 corpus 副本内容一致",
        not issues,
        actual=actual,
        expected={"passed": True},
    )


# ---------------------------------------------------------------------------
# verify_pack：总入口
# ---------------------------------------------------------------------------


def verify_pack(out_dir: Path, corpus_dir: Path) -> dict:
    """纯磁盘 DQ（manifest/dq_report 写出之前调用）。失败不抛异常，记入 checks/failed。"""
    out = Path(out_dir)
    corpus = Path(corpus_dir)
    c = _Checks()
    summary: dict[str, Any] = {"datasetVersion": DATASET_VERSION}

    # --- 0. 文件 ---
    try:
        _check_required_files(c, out, corpus)
    except Exception as exc:  # noqa: BLE001
        c.add("必填文件/README 校验执行异常", False, detail=_exc_text(exc))

    # --- 1. sqlite ---
    con: sqlite3.Connection | None = None
    db_counts: dict[str, int] | None = None
    mi: MetricIndex | None = None
    sqlite_path = out / "sentinelops_data_v2.sqlite"
    try:
        if not sqlite_path.is_file():
            raise FileNotFoundError("sentinelops_data_v2.sqlite 不存在")
        con = _open_sqlite_ro(sqlite_path)
    except Exception as exc:  # noqa: BLE001
        c.add("sentinelops_data_v2.sqlite 可只读打开", False, detail=_exc_text(exc))
        con = None

    if con is not None:
        try:
            db_counts = _db_counts(con)
            summary["tableCount"] = len(db_counts)
            summary["totalRows"] = sum(db_counts.values())
            summary["counts"] = {t.name: db_counts.get(t.name) for t in TABLES}
            summary["metricRows"] = db_counts.get("agent_metric_daily")
        except Exception as exc:  # noqa: BLE001
            c.add("18 表行数统计可执行", False, detail=_exc_text(exc))
            db_counts = None

        if db_counts is not None:
            for fn, label in (
                (lambda: _checks_schema(c, con), "表结构校验"),
                (lambda: _checks_metric_catalog(c, out, db_counts), "指标目录校验"),
                (lambda: _checks_rows_integrity(c, con, db_counts), "行数/完整性校验"),
                (lambda: _checks_contract_layer(c, con, out, db_counts), "合同层校验"),
            ):
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001
                    c.add(f"{label}执行异常", False, detail=_exc_text(exc))

            try:
                rebuilt = _rebuild_metric_rows(con)
                try:
                    _checks_metric_reconciliation(c, con, rebuilt, summary)
                finally:
                    del rebuilt
            except Exception as exc:  # noqa: BLE001
                c.add("指标全量复算对账执行异常", False, detail=_exc_text(exc))

            try:
                mi = _build_event_metric_index(con)
            except Exception as exc:  # noqa: BLE001
                c.add("agent_metric_daily 事件指标索引构建异常", False, detail=_exc_text(exc))
                mi = None

    # --- 2. 加载 JSON / JSONL 产物 ---
    events = _load_jsonl_or_fail(c, out / "anomaly_events.jsonl", "anomaly_events.jsonl")
    runtime = _load_jsonl_or_fail(c, out / "runtime_anomalies.jsonl", "runtime_anomalies.jsonl")
    cat = _load_json_or_fail(c, out / "eval" / "mechanism_catalog.json", "eval/mechanism_catalog.json")
    act_cat = _load_json_or_fail(c, out / "eval" / "action_catalog.json", "eval/action_catalog.json")
    splits = _load_json_or_fail(c, out / "eval" / "splits.json", "eval/splits.json")
    aliases = _load_json_or_fail(c, out / "eval" / "mechanism_aliases.json", "eval/mechanism_aliases.json")
    evcat = _load_jsonl_or_fail(c, out / "eval" / "evidence_catalog.jsonl", "eval/evidence_catalog.jsonl")
    outcomes = _load_jsonl_or_fail(c, out / "eval" / "experience_outcomes.jsonl", "eval/experience_outcomes.jsonl")
    docs = _load_jsonl_or_fail(c, corpus / "generated" / "corpus.jsonl", "corpus_v2/generated/corpus.jsonl")
    cstats = _load_json_or_fail(c, corpus / "generated" / "corpus_stats.json", "corpus_v2/generated/corpus_stats.json")

    if events is not None:
        summary["events"] = len(events)
        try:
            _checks_events_structure(c, events)
        except Exception as exc:  # noqa: BLE001
            c.add("事件/拆分/机制结构校验执行异常", False, detail=_exc_text(exc))
        if cat is not None:
            try:
                _checks_events_gt(c, events, cat)
            except Exception as exc:  # noqa: BLE001
                c.add("主 case GT 标签校验执行异常", False, detail=_exc_text(exc))
        try:
            _checks_event_values(c, events, mi)
        except Exception as exc:  # noqa: BLE001
            c.add("事件数值复算/窗口校验执行异常", False, detail=_exc_text(exc))
        try:
            _checks_antileak(c, events, runtime)
        except Exception as exc:  # noqa: BLE001
            c.add("防泄漏校验执行异常", False, detail=_exc_text(exc))
        if con is not None:
            try:
                _checks_runtime_table(c, con, events)
            except Exception as exc:  # noqa: BLE001
                c.add("agent_runtime_anomaly 表校验执行异常", False, detail=_exc_text(exc))
        if evcat is not None and docs is not None and con is not None:
            try:
                _checks_evidence(c, events, out, corpus, evcat, docs, con)
            except Exception as exc:  # noqa: BLE001
                c.add("证据充分集/证据目录校验执行异常", False, detail=_exc_text(exc))
        if outcomes is not None and cat is not None:
            try:
                _checks_outcomes(c, events, outcomes, cat)
            except Exception as exc:  # noqa: BLE001
                c.add("outcomes 校验执行异常", False, detail=_exc_text(exc))
        if docs is not None and cstats is not None and evcat is not None:
            try:
                _checks_corpus(c, events, out, corpus, docs, cstats, evcat)
            except Exception as exc:  # noqa: BLE001
                c.add("corpus_v2 校验执行异常", False, detail=_exc_text(exc))

    if events is not None and cat is not None and act_cat is not None and splits is not None \
            and aliases is not None:
        try:
            _checks_catalogs(c, events, cat, act_cat, splits, aliases)
        except Exception as exc:  # noqa: BLE001
            c.add("机制/动作/别名/splits 目录校验执行异常", False, detail=_exc_text(exc))

    try:
        _checks_optional_determinism(c, out, corpus)
    except Exception as exc:  # noqa: BLE001
        c.add("determinism_check.json 校验执行异常", False, detail=_exc_text(exc))

    # summary 补齐（仅确定性数值）
    if events is not None:
        summary["mainEvents"] = len(_main_events(events))
        summary["robustEvents"] = len(_robust_events(events))
    if evcat is not None:
        summary["evidenceCatalogRows"] = len(evcat)
        summary["evidenceUniqueRefs"] = len({row.get("ref") for row in evcat})
    if outcomes is not None:
        summary["outcomeRows"] = len(outcomes)
        summary["outcomeSourceCases"] = len({r.get("case_id") for r in outcomes})
    if docs is not None:
        summary["corpusDocs"] = len(docs)
        summary["corpusByKind"] = {k: int(v) for k, v in sorted(
            Counter(str(d.get("kind")) for d in docs).items())}

    if con is not None:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass

    return c.result(summary=summary)


# ---------------------------------------------------------------------------
# verify_manifest
# ---------------------------------------------------------------------------


def _manifest_verification_flags(manifest: dict) -> list[tuple[str, bool]]:
    """收集 manifest 中与 DQ 结论相关的布尔字段。"""
    vals: list[tuple[str, bool]] = []
    ver = manifest.get("verification")
    if isinstance(ver, dict):
        for k in ("passed", "allPassed", "ok"):
            if k in ver:
                vals.append((f"verification.{k}", bool(ver[k])))
    for container in ("dqReport", "dq_report", "dq", "dqVerification", "dqSummary"):
        v = manifest.get(container)
        if isinstance(v, dict):
            for k in ("allPassed", "passed", "ok"):
                if k in v:
                    vals.append((f"{container}.{k}", bool(v[k])))
    return vals


def verify_manifest(out_dir: Path, corpus_dir: Path) -> dict:
    """manifest / manifest.sha256 / dq_report 写出之后校验。返回稳定、不含 manifest/dq hash 的 dict。"""
    out = Path(out_dir)
    corpus = Path(corpus_dir)
    failures: list[str] = []
    files_verified = 0
    corpus_files_verified = 0
    manifest_sha_ok = False
    dq_all_passed = False

    manifest_path = out / "manifest.json"
    manifest_sha_path = out / "manifest.sha256"
    dq_path = out / "dq_report.json"

    manifest: dict = {}
    try:
        manifest = _read_json(manifest_path)
        if not isinstance(manifest, dict):
            failures.append("manifest.json: 顶层不是对象")
            manifest = {}
    except Exception as exc:  # noqa: BLE001
        failures.append("manifest.json: 无法读取或非法 JSON (" + _exc_text(exc, 120) + ")")

    # --- manifest.sha256 ---
    try:
        if not manifest_sha_path.is_file():
            failures.append("manifest.sha256: 文件不存在")
        else:
            content = manifest_sha_path.read_text(encoding="utf-8", errors="replace").strip()
            tokens = content.replace("\r", "").replace("\n", " ").split()
            actual_sha = _sha256_file(manifest_path) if manifest_path.is_file() else None
            if not tokens:
                failures.append("manifest.sha256: 内容为空")
            elif actual_sha is None:
                failures.append("manifest.sha256: manifest.json 不存在，无法核对")
            else:
                manifest_sha_ok = (tokens[0].lower() == actual_sha.lower())
                if not manifest_sha_ok:
                    failures.append("manifest.sha256: 与 manifest.json 实际 sha256 不一致")
                if len(tokens) >= 2 and tokens[1].lstrip("*") != "manifest.json":
                    failures.append("manifest.sha256: 第二列文件名不是 manifest.json")
    except Exception as exc:  # noqa: BLE001
        failures.append("manifest.sha256: 校验异常 (" + _exc_text(exc, 120) + ")")

    # --- dq_report ---
    dq: dict = {}
    try:
        if not dq_path.is_file():
            failures.append("dq_report.json: 文件不存在")
        else:
            dq = _read_json(dq_path)
            if not isinstance(dq, dict):
                failures.append("dq_report.json: 顶层不是对象")
                dq = {}
    except Exception as exc:  # noqa: BLE001
        failures.append("dq_report.json: 无法读取或非法 JSON (" + _exc_text(exc, 120) + ")")
    if dq:
        dq_all_passed = dq.get("allPassed") is True
        if not dq_all_passed:
            failures.append("dq_report.json: allPassed 不为 true")
        if dq.get("checksFailed") != 0:
            failures.append("dq_report.json: checksFailed 不为 0")
        if dq.get("failed") != []:
            failures.append("dq_report.json: failed 列表非空")
        try:
            if int(dq.get("checksTotal", -1)) != int(dq.get("checksPassed", -2)) + int(dq.get("checksFailed", -3)):
                failures.append("dq_report.json: checksTotal != checksPassed + checksFailed")
        except Exception:  # noqa: BLE001
            failures.append("dq_report.json: checksTotal/checksPassed/checksFailed 非法")
        if dq.get("datasetVersion") != DATASET_VERSION:
            failures.append("dq_report.json: datasetVersion 不是 " + DATASET_VERSION)

    # --- manifest 基本字段 ---
    if manifest:
        if manifest.get("datasetVersion") != DATASET_VERSION:
            failures.append("manifest.json: datasetVersion 不是 " + DATASET_VERSION)
        table_count = manifest.get("tableCount")
        tables = manifest.get("tables") or []
        total_rows = manifest.get("totalRows")
        if table_count != 18 or len(tables) != 18:
            failures.append("manifest.json: tableCount/len(tables) 不是 18")
        if not (isinstance(total_rows, int) and isinstance(tables, list)
                and total_rows == sum(int(t.get("row_count", -1)) for t in tables)):
            failures.append("manifest.json: totalRows != Σ tables.row_count")
        if isinstance(tables, list):
            names = [t.get("name") for t in tables]
            if set(names) != {t.name for t in TABLES} or len(names) != 18:
                failures.append("manifest.json: tables 名称集合与 schema 不一致")

        # 表行数 & 合同层 checksum 与 sqlite 实际一致（便宜校验）
        try:
            con = _open_sqlite_ro(out / "sentinelops_data_v2.sqlite")
            try:
                rows_actual = _db_counts(con)
                row_mism = [t.get("name") for t in tables
                            if t.get("name") in rows_actual
                            and int(t.get("row_count", -1)) != rows_actual[t.get("name")]]
                if row_mism:
                    failures.append("manifest.json: tables.row_count 与 sqlite 实际不一致: " + ",".join(row_mism[:10]))
                if isinstance(manifest.get("counts"), dict):
                    count_mism = [k for k in rows_actual
                                  if manifest["counts"].get(k) != rows_actual[k]]
                    if count_mism:
                        failures.append("manifest.json: counts 与 sqlite 实际不一致: " + ",".join(count_mism[:10]))
                table_map = {t.get("name"): t for t in tables}
                for name in EXPECTED_CONTRACT_ROWS:
                    ours = _table_checksum(con, name)
                    ent = table_map.get(name, {})
                    if ent.get("checksum_sha256") != ours["checksum_sha256"]:
                        failures.append(f"manifest.json: {name} checksum_sha256 与 sqlite 实际不一致")
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001
            failures.append("manifest.json: 无法核对 tables 与 sqlite 实际 (" + _exc_text(exc, 120) + ")")

    # --- manifest["files"] 逐文件 bytes/sha256 ---
    listed: dict[str, dict] = {}
    if manifest:
        raw_files = manifest.get("files")
        if not isinstance(raw_files, list) or not raw_files:
            failures.append("manifest.json: files 缺失或为空")
        else:
            for ent in raw_files:
                rel = ent.get("path") if isinstance(ent, dict) else None
                if not isinstance(rel, str) or not rel:
                    failures.append("manifest.json: files 条目缺少 path")
                    continue
                if rel in ("manifest.json", "manifest.sha256"):
                    failures.append(f"manifest.json: files 不应包含 {rel} 自身")
                    continue
                if rel in listed:
                    failures.append(f"manifest.json: files 中 path 重复 {rel}")
                    continue
                listed[rel] = ent
                fp = out / rel
                try:
                    if not fp.is_file():
                        failures.append(f"{rel}: manifest 列出但磁盘不存在")
                        continue
                    size = fp.stat().st_size
                    sha = _sha256_file(fp)
                    if size != ent.get("bytes") or sha != ent.get("sha256"):
                        failures.append(f"{rel}: bytes 或 sha256 与 manifest 不一致")
                        continue
                    files_verified += 1
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"{rel}: 读取/校验异常 ({_exc_text(exc, 80)})")
            # 磁盘上的文件是否都被 manifest 覆盖（manifest 自身除外）
            try:
                disk_files = sorted(
                    p.relative_to(out).as_posix() for p in out.rglob("*")
                    if p.is_file() and p.relative_to(out).as_posix() not in ("manifest.json", "manifest.sha256")
                )
                unlisted = [rel for rel in disk_files if rel not in listed]
                if unlisted:
                    failures.append("manifest.json: 磁盘存在未列入 files 的文件: " + ",".join(unlisted[:10]))
            except Exception as exc:  # noqa: BLE001
                failures.append("manifest.json: 扫描 out 文件列表异常 (" + _exc_text(exc, 100) + ")")

    # --- manifest["corpus"] files/stats ---
    corpus_ent = manifest.get("corpus") if isinstance(manifest, dict) else None
    if not isinstance(corpus_ent, dict):
        if manifest:
            failures.append("manifest.json: corpus 字段缺失或非法")
    else:
        raw_cf = corpus_ent.get("files")
        listed_c: dict[str, dict] = {}
        if not isinstance(raw_cf, list) or not raw_cf:
            failures.append("manifest.json: corpus.files 缺失或为空")
        else:
            for ent in raw_cf:
                rel = ent.get("path") if isinstance(ent, dict) else None
                if not isinstance(rel, str) or not rel:
                    failures.append("manifest.json: corpus.files 条目缺少 path")
                    continue
                if rel in listed_c:
                    failures.append(f"manifest.json: corpus.files 中 path 重复 {rel}")
                    continue
                listed_c[rel] = ent
                fp = corpus / rel
                try:
                    if not fp.is_file():
                        failures.append(f"corpus/{rel}: manifest 列出但磁盘不存在")
                        continue
                    size = fp.stat().st_size
                    sha = _sha256_file(fp)
                    if size != ent.get("bytes") or sha != ent.get("sha256"):
                        failures.append(f"corpus/{rel}: bytes 或 sha256 与 manifest 不一致")
                        continue
                    corpus_files_verified += 1
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"corpus/{rel}: 读取/校验异常 ({_exc_text(exc, 80)})")
            try:
                disk_c = sorted(
                    p.relative_to(corpus).as_posix() for p in corpus.rglob("*") if p.is_file())
                unlisted_c = [rel for rel in disk_c if rel not in listed_c]
                if unlisted_c:
                    failures.append("manifest.json: corpus 磁盘存在未列入 corpus.files 的文件: "
                                    + ",".join(unlisted_c[:10]))
            except Exception as exc:  # noqa: BLE001
                failures.append("manifest.json: 扫描 corpus 文件列表异常 (" + _exc_text(exc, 100) + ")")

        # corpus.stats 与 corpus_stats.json 一致
        try:
            stats_path = corpus / "generated" / "corpus_stats.json"
            disk_stats = _read_json(stats_path)
            if corpus_ent.get("stats") != disk_stats:
                failures.append("manifest.json: corpus.stats 与 corpus_stats.json 不一致")
        except Exception as exc:  # noqa: BLE001
            failures.append("manifest.json: 无法读取 corpus_stats.json 对照 (" + _exc_text(exc, 100) + ")")

    # --- manifest.verification 与 dq_report 一致 ---
    if manifest:
        ver = manifest.get("verification")
        if not isinstance(ver, dict):
            failures.append("manifest.json: verification 字段缺失或非法")
        else:
            if ver.get("reportFile") != "dq_report.json":
                failures.append("manifest.json: verification.reportFile 不是 dq_report.json")
            flags = _manifest_verification_flags(manifest)
            if not flags:
                failures.append("manifest.json: verification 未包含 passed 结论")
            for name, val in flags:
                if val is not True:
                    failures.append(f"manifest.json: {name} 不为 true")
                if val != dq_all_passed:
                    failures.append(f"manifest.json: {name} 与 dq_report.allPassed 不一致")
            # dq_report 的 sha256 须与 manifest.verification.sha256 一致（如字段存在）
            if "sha256" in ver and dq_path.is_file():
                if ver.get("sha256") != _sha256_file(dq_path):
                    failures.append("manifest.json: verification.sha256 与 dq_report.json 实际 sha256 不一致")
            # checksTotal / checksPassed / checksFailed 若写入应与 dq_report 一致
            for f in ("checksTotal", "checksPassed", "checksFailed"):
                if f in ver and ver.get(f) != dq.get(f):
                    failures.append(f"manifest.json: verification.{f} 与 dq_report 不一致")

    # --- 计算返回 dict（稳定；不含任何 manifest/dq 自身 hash）---
    result: dict[str, Any] = {
        "passed": not failures,
        "filesVerified": files_verified,
        "corpusFilesVerified": corpus_files_verified,
        "manifestSha256FileOk": manifest_sha_ok,
        "dqReportAllPassed": dq_all_passed,
        "failures": failures,
    }

    # manifestCheck / dq_report.manifestCheck 自洽（首次调用时 manifestCheck 为 null -> 跳过）
    if manifest:
        ver = manifest.get("verification") if isinstance(manifest.get("verification"), dict) else {}
        embedded = ver.get("manifestCheck")
        if embedded is not None and embedded != result:
            result["failures"].append("manifest.json: verification.manifestCheck 与本次 verify_manifest 结果不一致")
            result["passed"] = False
    if dq:
        dq_embedded = dq.get("manifestCheck")
        if dq_embedded is not None and dq_embedded != result:
            result["failures"].append("dq_report.json: manifestCheck 与本次 verify_manifest 结果不一致")
            result["passed"] = False

    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _resolve_cli_path(value: str | Path) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (ROOT / p)


def _print_pack_summary(pack: dict) -> None:
    print(f"[verify_pack] allPassed={pack.get('allPassed')} "
          f"checks={pack.get('checksPassed')}/{pack.get('checksTotal')} "
          f"failed={pack.get('checksFailed')}")
    if pack.get("failed"):
        for ch in pack.get("checks", []):
            if not ch.get("passed"):
                print(f"  FAIL {ch.get('id')} {ch.get('title')}")
                if "actual" in ch:
                    txt = json.dumps(ch["actual"], ensure_ascii=False, default=str)
                    print(f"       actual: {txt[:400]}")
                if ch.get("detail"):
                    print(f"       detail: {ch.get('detail')}")
    sm = pack.get("summary") or {}
    if sm:
        print("  summary: " + json.dumps({
            k: sm.get(k) for k in ("tableCount", "totalRows", "metricRows", "events",
                                   "mainEvents", "robustEvents", "evidenceCatalogRows",
                                   "outcomeRows", "corpusDocs") if k in sm
        }, ensure_ascii=False))


def _print_manifest_summary(m: dict) -> None:
    print(f"[verify_manifest] passed={m.get('passed')} filesVerified={m.get('filesVerified')} "
          f"corpusFilesVerified={m.get('corpusFilesVerified')} "
          f"manifestSha256FileOk={m.get('manifestSha256FileOk')} "
          f"dqReportAllPassed={m.get('dqReportAllPassed')}")
    for f in m.get("failures", [])[:20]:
        print(f"  FAIL {f}")


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="sentinelops_data_v2 DQ 校验（verify_pack + verify_manifest，纯磁盘）")
    parser.add_argument("--out", default="data/baseline_v2", help="v2 数据包目录（默认 data/baseline_v2）")
    parser.add_argument("--corpus-out", default="corpus_v2", help="corpus_v2 目录（默认 corpus_v2）")
    parser.add_argument("--json", action="store_true", help="把合并 JSON 打印到 stdout（调试用）")
    args = parser.parse_args(argv)

    out = _resolve_cli_path(args.out)
    corpus = _resolve_cli_path(args.corpus_out)

    result: dict[str, Any] = {"out": str(out), "corpusOut": str(corpus)}
    pack = verify_pack(out, corpus)
    result["pack"] = pack
    manifest_result = None
    manifest_path = out / "manifest.json"
    if manifest_path.is_file():
        manifest_result = verify_manifest(out, corpus)
        result["manifest"] = manifest_result
    else:
        result["manifest"] = None
        result["manifestSkipped"] = "manifest.json 尚未生成（verify_pack 阶段）"

    all_ok = bool(pack.get("allPassed")) and (manifest_result is None or bool(manifest_result.get("passed")))

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        _print_pack_summary(pack)
        if manifest_result is not None:
            _print_manifest_summary(manifest_result)
        else:
            print("[verify_manifest] skipped: manifest.json 尚未生成")
        print(f"RESULT: {'PASS' if all_ok else 'FAIL'} "
              f"(pack={pack.get('checksPassed')}/{pack.get('checksTotal')})")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
