"""v2 MySQL 镜像验收：核对项目一 MySQL 与冻结 sentinelops_data_v2 包一致。

只读检查，不写数据库，不修改冻结包；输出 JSON 报告。

用法（sentinel-ops 根目录，项目一 v4 单 MySQL 容器已启动并完成 v2 初始化）：
  python -X utf8 scripts/verify_data_v2_mysql.py \
      --mysql-container enterprise-ops-platform-mysql-1 \
      --report data/baseline_v2_mysql_dq.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PACK = ROOT / "data" / "baseline_v2"
DEFAULT_REPORT = ROOT / "data" / "baseline_v2_mysql_dq.json"
DEFAULT_CONTAINER = "enterprise-ops-platform-mysql-1"
DEFAULT_ROOT_PASSWORD = "change-me-root"

CONTRACT_TABLES = [
    "contract_document", "contract_version", "contract_clause",
    "contract_sla_term", "contract_penalty_tier",
]
OVERLAY_ADD = {
    "user_account": 4,
    "user_role": 4,
    "customer_manager_assignment": 12,
}
EXPECTED_DEMO = [
    ["demo_ops_admin", "OPS_ADMIN"],
    ["demo_manager", "CUSTOMER_MANAGER"],
    ["demo_enterprise_admin", "ENTERPRISE_ADMIN"],
    ["demo_service_agent", "SERVICE_AGENT"],
]


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, cid: str, title: str, passed: bool, actual: Any = None, expected: Any = None,
            detail: Any = None) -> None:
        item: dict[str, Any] = {"id": cid, "title": title, "passed": bool(passed)}
        if actual is not None:
            item["actual"] = _plain(actual)
        if expected is not None:
            item["expected"] = _plain(expected)
        if detail is not None:
            item["detail"] = _plain(detail)
        self.items.append(item)

    @property
    def all_passed(self) -> bool:
        return all(i["passed"] for i in self.items)


def _plain(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_mysql_container(preferred: str | None) -> str:
    if preferred:
        return preferred
    proc = subprocess.run(
        ["docker", "ps", "--format", "{{.Names}}"],
        capture_output=True, text=True, encoding="utf-8",
    )
    names = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    for name in names:
        if name == DEFAULT_CONTAINER:
            return name
    for name in names:
        if "mysql" in name.lower() and "enterprise-ops-platform" in name:
            return name
    return DEFAULT_CONTAINER


class MySql:
    def __init__(self, container: str, password: str) -> None:
        self.container = container
        self.password = password

    def query_json(self, sql: str, database: str = "business_db") -> list[list[Any]]:
        cmd = [
            "docker", "exec", "-i", "-e", f"MYSQL_PWD={self.password}",
            self.container, "mysql", "-uroot", "-N", "-B", "--raw",
            "--default-character-set=utf8mb4", database,
        ]
        proc = subprocess.run(
            cmd, input=sql.encode("utf-8"), capture_output=True,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace")
            raise RuntimeError(f"mysql query failed ({database}): {err[-1500:]}\nSQL: {sql[:500]}")
        text = proc.stdout.decode("utf-8", "replace")
        rows: list[list[Any]] = []
        for line in text.splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def scalar(self, sql: str, database: str = "business_db") -> Any:
        rows = self.query_json(sql, database)
        return rows[0][0] if rows and rows[0] else None

    def count(self, table: str) -> int:
        return int(self.scalar(f"SELECT JSON_ARRAY(COUNT(*)) FROM `{table}`;"))


def sqlite_columns(conn: sqlite3.Connection, table: str) -> tuple[list[str], list[str]]:
    info = list(conn.execute(f'PRAGMA table_info("{table}")'))
    cols = [r[1] for r in info]
    pks = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5] > 0]
    return cols, pks


_TS_FRAC = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.0+$")


def canon(value: Any) -> Any:
    """把 SQLite 与 MySQL 的等价表示归一到同一规范形式后比较（仅用于内容校验）。"""
    if isinstance(value, str):
        if _TS_FRAC.match(value):
            return _TS_FRAC.match(value).group(1)  # type: ignore[union-attr]
        stripped = value.strip()
        if stripped[:1] in ("[", "{") and len(stripped) < 500_000:
            try:
                return canon(json.loads(stripped))
            except (ValueError, TypeError):
                return value
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        try:
            d = Decimal(str(value))
            if d == 0:
                d = Decimal(0)
            return "#num:" + str(d.normalize())
        except (InvalidOperation, ValueError):
            return str(value)
    if isinstance(value, list):
        return [canon(v) for v in value]
    if isinstance(value, dict):
        return {str(k): canon(v) for k, v in sorted(value.items())}
    return value


def row_digest(rows: list[list[Any]]) -> str:
    h = hashlib.sha256()
    for row in rows:
        h.update(json.dumps(canon(row), ensure_ascii=False, separators=(",", ":"),
                            sort_keys=True).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def sqlite_rows(conn: sqlite3.Connection, table: str, cols: list[str], pks: list[str]) -> list[list[Any]]:
    col_sql = ",".join(f'"{c}"' for c in cols)
    order_sql = ",".join(f'"{c}"' for c in pks) if pks else "rowid"
    return [list(r) for r in conn.execute(f'SELECT {col_sql} FROM "{table}" ORDER BY {order_sql}')]


def mysql_rows(mysql: MySql, table: str, cols: list[str], pks: list[str]) -> list[list[Any]]:
    col_sql = ",".join(f"`{c}`" for c in cols)
    order_sql = ",".join(f"`{c}`" for c in pks) if pks else "1"
    sql = f"SELECT JSON_ARRAY({col_sql}) FROM `{table}` ORDER BY {order_sql};"
    return mysql.query_json(sql)


def verify(pack: Path, mysql: MySql) -> dict[str, Any]:
    c = Checks()
    manifest_path = pack / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    counts = manifest["counts"]
    tables = list(counts)
    db_path = pack / "sentinelops_data_v2.sqlite"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    report: dict[str, Any] = {
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mysqlContainer": mysql.container,
        "datasetVersion": manifest.get("datasetVersion"),
        "manifestSha256": sha256_file(manifest_path),
    }
    try:
        # 0. frozen pack integrity
        manifest_sha_ok = True
        if (pack / "manifest.sha256").exists():
            expected_sha = (pack / "manifest.sha256").read_text(encoding="utf-8").split()[0]
            actual_sha = report["manifestSha256"]
            manifest_sha_ok = expected_sha == actual_sha
            c.add("PACK:manifest-sha256", "manifest.sha256 与 manifest.json 实际 sha256 一致",
                  manifest_sha_ok, actual_sha, expected_sha)
        else:
            c.add("PACK:manifest-sha256", "manifest.sha256 存在", False)
        dq = json.loads((pack / "dq_report.json").read_text(encoding="utf-8"))
        det = json.loads((pack / "determinism_check.json").read_text(encoding="utf-8"))
        c.add("PACK:dq-passed", "冻结包 DQ allPassed=true", bool(dq.get("allPassed")),
              {"passed": dq.get("checksPassed"), "total": dq.get("checksTotal")})
        c.add("PACK:determinism-passed", "冻结包双跑确定性 passed=true", bool(det.get("passed")),
              det.get("passed"))
        c.add("PACK:dataset-version", "冻结包 datasetVersion=sentinelops_data_v2",
              manifest.get("datasetVersion") == "sentinelops_data_v2", manifest.get("datasetVersion"))
        report["packVerification"] = {
            "manifestSha256": report["manifestSha256"],
            "dq": {"allPassed": dq.get("allPassed"), "checksPassed": dq.get("checksPassed"),
                   "checksTotal": dq.get("checksTotal")},
            "determinism": det.get("passed"),
        }

        # 1. table existence / row counts (manifest baseline + overlay)
        actual_counts = {t: mysql.count(t) for t in tables}
        expected_counts = {t: int(counts[t]) + OVERLAY_ADD.get(t, 0) for t in tables}
        c.add("MYSQL:row-counts", "MySQL 18 表行数 = manifest 基线 + 四角色 overlay",
              actual_counts == expected_counts, actual_counts, expected_counts)
        overlay_actual = {
            "user_account": int(mysql.scalar(
                "SELECT JSON_ARRAY(COUNT(*)) FROM user_account WHERE id BETWEEN 101 AND 104;")),
            "user_role": int(mysql.scalar(
                "SELECT JSON_ARRAY(COUNT(*)) FROM user_role WHERE user_id BETWEEN 101 AND 104;")),
            "customer_manager_assignment": int(mysql.scalar(
                "SELECT JSON_ARRAY(COUNT(*)) FROM customer_manager_assignment WHERE manager_id=102;")),
        }
        baseline_actual = dict(actual_counts)
        for table, n in overlay_actual.items():
            baseline_actual[table] -= n
        c.add("MYSQL:overlay-counts", "四角色 overlay：4 账号 / 4 角色 / 12 管理分配",
              overlay_actual == {"user_account": 4, "user_role": 4, "customer_manager_assignment": 12},
              overlay_actual, {"user_account": 4, "user_role": 4, "customer_manager_assignment": 12})
        c.add("MYSQL:baseline-counts", "剥离 overlay 后 18 表行数 = manifest 基线",
              baseline_actual == {t: int(counts[t]) for t in tables},
              baseline_actual, {t: int(counts[t]) for t in tables})
        demo = mysql.query_json(
            "SELECT JSON_ARRAY(u.username, r.role_code) FROM user_account u JOIN user_role r "
            "ON r.user_id=u.id WHERE u.id BETWEEN 101 AND 104 ORDER BY u.id;"
        )
        c.add("MYSQL:overlay-accounts", "四角色演示账号与角色匹配", demo == EXPECTED_DEMO,
              demo, EXPECTED_DEMO)
        report["rowCounts"] = {"actual": actual_counts, "expected": expected_counts,
                               "overlay": overlay_actual, "baseline": baseline_actual}

        # 2. table/column contract
        dictionary = json.loads((pack / "catalog" / "data_dictionary.json").read_text(encoding="utf-8"))
        dict_cols = {t["name"]: [col["name"] for col in t["columns"]] for t in dictionary["tables"]}
        info = mysql.query_json(
            "SELECT JSON_ARRAY(TABLE_NAME, COLUMN_NAME) FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA='business_db' ORDER BY TABLE_NAME, ORDINAL_POSITION;"
        )
        db_cols: dict[str, list[str]] = {}
        for table_name, col_name in info:
            db_cols.setdefault(table_name, []).append(col_name)
        missing_cols = {t: sorted(set(dict_cols.get(t, [])) - set(db_cols.get(t, []))) for t in dict_cols}
        extra_cols = {t: sorted(set(db_cols.get(t, [])) - set(dict_cols.get(t, []))) for t in dict_cols}
        missing_cols = {k: v for k, v in missing_cols.items() if v}
        extra_cols = {k: v for k, v in extra_cols.items() if v}
        c.add("MYSQL:columns-match-dictionary", "MySQL 18 表列集合 = v2 数据字典列集合",
              not missing_cols and not extra_cols, {"missing": missing_cols, "extra": extra_cols},
              "missing=[] extra=[]")
        allowed_tables = dictionary.get("text2sql_allowed_tables", [])
        allowed_cols = sum(
            1 for t in dictionary["tables"] for col in t["columns"]
            if col.get("text2sql_allowed", col.get("text2sqlAllowed", False))
        )
        c.add("MYSQL:dictionary-whitelist", "v2 字典允许 16 表 / 142 列",
              (len(dictionary["tables"]), len(allowed_tables), allowed_cols) == (18, 16, 142),
              {"tables": len(dictionary["tables"]), "text2sqlAllowedTables": len(allowed_tables),
               "text2sqlAllowedColumns": allowed_cols}, {"tables": 18, "text2sqlAllowedTables": 16,
                                                        "text2sqlAllowedColumns": 142})
        structure = mysql.query_json(
            "SELECT JSON_ARRAY(TABLE_NAME, INDEX_NAME, NON_UNIQUE) FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA='business_db' AND INDEX_NAME='uk_contract_order';"
        )
        c.add("MYSQL:uk-contract-order", "service_contract.order_id 唯一索引 uk_contract_order 存在",
              any(r[0] == "service_contract" and r[1] == "uk_contract_order" and int(r[2]) == 0
                  for r in structure), structure)
        col_checks = {
            "marketing_campaign.region": "region" in db_cols.get("marketing_campaign", []),
            "sales_order.version": "version" in db_cols.get("sales_order", []),
            "service_ticket.version": "version" in db_cols.get("service_ticket", []),
        }
        c.add("MYSQL:required-columns", "v2 schema 关键列存在（campaign.region / 两表 version）",
              all(col_checks.values()), col_checks)

        # 3. contract 5 tables content hashes (SQLite vs MySQL)
        contract_report: dict[str, Any] = {}
        for table in CONTRACT_TABLES:
            cols, pks = sqlite_columns(conn, table)
            s_rows = sqlite_rows(conn, table, cols, pks)
            m_rows = mysql_rows(mysql, table, cols, pks)
            s_digest, m_digest = row_digest(s_rows), row_digest(m_rows)
            ok = len(s_rows) == len(m_rows) and s_digest == m_digest
            contract_report[table] = {
                "sqliteRows": len(s_rows), "mysqlRows": len(m_rows),
                "sqliteDigest": s_digest, "mysqlDigest": m_digest, "equal": ok,
            }
            c.add(f"MYSQL:CONTRACT-HASH:{table}", f"合同表 {table} 内容哈希与冻结 SQLite 一致",
                  ok, {"sqlite": s_digest, "mysql": m_digest, "rows": [len(s_rows), len(m_rows)]})
        report["contractHashes"] = contract_report

        # 4. metric aggregate reconciliation
        sqlite_metrics = {
            r[0]: (int(r[1]), Decimal(str(r[2])))
            for r in conn.execute(
                "SELECT metric_id, COUNT(*), SUM(value) FROM agent_metric_daily GROUP BY metric_id")
        }
        mysql_metrics = {
            r[0]: (int(r[1]), Decimal(str(r[2])))
            for r in mysql.query_json(
                "SELECT JSON_ARRAY(metric_id, COUNT(*), SUM(value)) "
                "FROM agent_metric_daily GROUP BY metric_id;")
        }
        metric_checks: dict[str, Any] = {}
        for mid in sorted(set(sqlite_metrics) | set(mysql_metrics)):
            s = sqlite_metrics.get(mid)
            m = mysql_metrics.get(mid)
            ok = bool(s and m and s[0] == m[0] and abs(s[1] - m[1]) <= Decimal("0.01"))
            metric_checks[mid] = {
                "sqlite": {"rows": s[0], "sum": str(s[1])} if s else None,
                "mysql": {"rows": m[0], "sum": str(m[1])} if m else None,
                "equal": ok,
            }
        c.add("MYSQL:metric-reconciliation", "10 个指标 COUNT/SUM(value) 与 SQLite 一致",
              len(sqlite_metrics) == 10 and len(mysql_metrics) == 10 and all(
                  v["equal"] for v in metric_checks.values()),
              {k: v["equal"] for k, v in metric_checks.items()})
        c.add("MYSQL:metric-row-count", "agent_metric_daily 行数 = manifest",
              actual_counts["agent_metric_daily"] == int(counts["agent_metric_daily"]),
              actual_counts["agent_metric_daily"], counts["agent_metric_daily"])
        report["metricReconciliation"] = metric_checks

        # 5. runtime anomalies
        anom_count = actual_counts["agent_runtime_anomaly"]
        anom_distinct = int(mysql.scalar(
            "SELECT JSON_ARRAY(COUNT(DISTINCT case_id)) FROM agent_runtime_anomaly;"))
        sqlite_cases = {r[0] for r in conn.execute("SELECT case_id FROM agent_runtime_anomaly")}
        mysql_cases = {
            r[0] for r in mysql.query_json(
                "SELECT JSON_ARRAY(case_id) FROM agent_runtime_anomaly;")
        }
        c.add("MYSQL:anomaly-count-unique", "agent_runtime_anomaly 260 行且 case_id 唯一",
              (anom_count, anom_distinct) == (260, 260), [anom_count, anom_distinct], [260, 260])
        c.add("MYSQL:anomaly-case-set", "agent_runtime_anomaly case_id 集合与冻结 SQLite 一致",
              sqlite_cases == mysql_cases and len(mysql_cases) == 260,
              {"sqlite": len(sqlite_cases), "mysql": len(mysql_cases),
               "onlySqlite": sorted(sqlite_cases - mysql_cases)[:10],
               "onlyMysql": sorted(mysql_cases - sqlite_cases)[:10]})
        report["anomalyCheck"] = {"count": anom_count, "distinct": anom_distinct,
                                  "caseSetEqual": sqlite_cases == mysql_cases}

        # 6. gateway metric definitions (v2 definitions, including refreshed satisfaction prose)
        catalog = json.loads((pack / "catalog" / "metric_catalog.json").read_text(encoding="utf-8"))
        expected_defs = {m["metricId"]: m["businessDefinition"] for m in catalog}
        rows = mysql.query_json(
            "SELECT JSON_ARRAY(metric_name, business_definition, version, status) "
            "FROM metric_definition ORDER BY metric_name;", database="gateway_db")
        actual_defs = {r[0]: {"businessDefinition": r[1], "version": int(r[2]), "status": r[3]} for r in rows}
        defs_ok = (
            len(rows) == 10
            and set(actual_defs) == set(expected_defs)
            and all(actual_defs[k]["businessDefinition"] == expected_defs[k]
                    and actual_defs[k]["status"] == "ENABLED" for k in expected_defs)
        )
        c.add("GATEWAY:v2-metric-definitions", "gateway_db.metric_definition 为 10 条 v2 定义（ENABLED）",
              defs_ok, {"count": len(rows), "names": sorted(actual_defs),
                        "satisfactionDefinition": actual_defs.get("ticket_satisfaction_avg", {}).get(
                            "businessDefinition")})
        report["gatewayMetricDefinitions"] = {"count": len(rows), "names": sorted(actual_defs),
                                              "allMatchV2Catalog": defs_ok}
    finally:
        conn.close()

    failed = [i for i in c.items if not i["passed"]]
    report.update({
        "allPassed": c.all_passed,
        "checksTotal": len(c.items),
        "checksPassed": len(c.items) - len(failed),
        "checksFailed": len(failed),
        "checks": c.items,
        "failed": failed,
    })
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验证项目一 MySQL 中的 sentinelops_data_v2 镜像")
    parser.add_argument("--pack", type=Path, default=DEFAULT_PACK)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--mysql-container", default=None,
                        help=f"MySQL 容器名（默认自动选择，优先 {DEFAULT_CONTAINER}）")
    parser.add_argument("--root-password", default=DEFAULT_ROOT_PASSWORD)
    args = parser.parse_args(argv)
    container = find_mysql_container(args.mysql_container)
    mysql = MySql(container, args.root_password)
    try:
        report = verify(args.pack.resolve(), mysql)
    except Exception as exc:  # noqa: BLE001 - CLI 上给出明确非零与错误
        print(f"verify failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print({k: report[k] for k in ("allPassed", "checksTotal", "checksPassed", "checksFailed")})
    for f in report["failed"]:
        print("FAIL", f["id"], "-", f["title"], "| actual:", repr(f.get("actual"))[:900],
              "| expected:", repr(f.get("expected"))[:300])
    print("written:", args.report)
    return 0 if report["allPassed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
