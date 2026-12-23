"""v2 冻结数据字典（``data/baseline_v2/catalog/data_dictionary.json``）的只读目录。

设计（规划 §3.1 / S1）：

- **唯一数据源**：默认从 ``app.common.data_paths.DATA_DICTIONARY_PATH`` 读取；不读
  v1 字典、不读任何 SQLite、不访问网络。只有 v2 字典可通过版本/计数校验。
- **白名单投影**：只投影 ``text2sqlAllowed`` 的表与其 ``text2sqlAllowed`` 列
  （v2：16 表 / 142 列）；排除表/排除列（``password_hash`` / ``contact_phone`` /
  ``source_path`` / ``tables_json``）不进入任何投影对象，更不会进 prompt/trace。
- **双写字段 fail-closed**：表/列的 ``text2sqlAllowed`` 与 ``text2sql_allowed``
  必须同时存在且一致；``text2sqlWhitelist``、``text2sql_allowed_tables``、
  ``text2sql_allowed_functions`` 必须与表/列/函数标志一致；否则抛 ``CatalogError``。
- **v2 契约锁定**：``datasetVersion=sentinelops_data_v2``、
  ``dictionaryVersion=sentinelops_data_v2.catalog.1.0.0``、``asOfDate=2026-09-30``、
  window ``2025-07-01..2026-09-30``；16 表 / 142 列 / 25 关系 / 10 指标 /
  22 个枚举列 / 12 条 pitfalls / 5 聚合 + 10 标量 / 2 排除表 / 4 排除列。
  任一不符或计数变化都 fail-closed（字典冻结后变化必须显式更新代码与测试）。
- **缓存**：按 ``(resolve 后的路径, 文件大小, mtime_ns)`` 缓存 ``Catalog``；文件变化
  自动重新加载。测试可调 ``clear_catalog_cache()``。
- **catalog_digest**：对**规范化后的可投影目录**（canonical JSON：sort_keys、
  UTF-8、紧凑分隔符）取 SHA-256，格式 ``sha256:<64hex>``。payload 包含版本、
  asOf/window、conventions、投影后的表列、25 条关系、10 个精简指标、12 pitfalls、
  函数白名单与白名单/排除集合（用于让白名单变化也改变 digest）。不含
  ``rowCount`` / ``sampleValues`` / ``example`` / ``sensitivity`` 等原始非投影字段。
  另提供 ``file_sha256``（原始字典文件字节的 SHA-256，hex）便于与 manifest 对账。
  digest 记录在 prompt 版本、每次 ``Text2SQLResult``、linking trace 与评测 lock 中。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.common import data_paths

# ---------------------------------------------------------------------------
# v2 冻结契约（与 data/baseline_v2/catalog/data_dictionary.json 2026-12-21 对齐）
# ---------------------------------------------------------------------------
EXPECTED_DATASET_VERSION = "sentinelops_data_v2"
EXPECTED_DICTIONARY_VERSION = "sentinelops_data_v2.catalog.1.0.0"
EXPECTED_AS_OF_DATE = "2026-09-30"
EXPECTED_WINDOW_START = "2025-07-01"
EXPECTED_WINDOW_END = "2026-09-30"

EXPECTED_ALLOWED_TABLES: tuple[str, ...] = (
    "enterprise_customer",
    "product_package",
    "marketing_campaign",
    "user_account",
    "user_role",
    "customer_manager_assignment",
    "sales_lead",
    "sales_order",
    "service_contract",
    "service_ticket",
    "ticket_satisfaction",
    "contract_document",
    "contract_version",
    "contract_clause",
    "contract_sla_term",
    "contract_penalty_tier",
)
EXPECTED_EXCLUDED_TABLES: tuple[str, ...] = ("agent_metric_daily", "agent_runtime_anomaly")
EXPECTED_EXCLUDED_COLUMNS: tuple[str, ...] = (
    "user_account.password_hash",
    "sales_lead.contact_phone",
    "contract_version.source_path",
    "contract_version.tables_json",
)
EXPECTED_AGGREGATES: tuple[str, ...] = ("COUNT", "SUM", "AVG", "MIN", "MAX")
EXPECTED_SCALARS: tuple[str, ...] = (
    "ROUND",
    "ABS",
    "COALESCE",
    "NULLIF",
    "DATE",
    "DATE_FORMAT",
    "YEAR",
    "MONTH",
    "QUARTER",
    "DAY",
)
EXPECTED_COUNTS: dict[str, int] = {
    "tables_total": 18,
    "allowed_tables": 16,
    "allowed_columns": 142,
    "relationships": 25,
    "metrics": 10,
    "enum_columns": 22,
    "pitfalls": 12,
    "aggregates": 5,
    "scalars": 10,
    "excluded_tables": 2,
    "excluded_columns": 4,
}


class CatalogError(RuntimeError):
    """v2 字典缺失、版本不符、双写不一致或白名单契约变化（fail-closed）。"""


# ---------------------------------------------------------------------------
# 投影数据类（只含可进 prompt/trace 的字段；绝不含 sampleValues/example/rowCount）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CatalogColumn:
    name: str
    type: str
    nullable: bool
    description: str
    enum_values: tuple[str, ...] | None = None
    unit: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "nullable": self.nullable,
            "description": self.description,
            "enumValues": list(self.enum_values) if self.enum_values else None,
            "unit": self.unit,
        }


@dataclass(frozen=True)
class CatalogTable:
    name: str
    business_name: str
    description: str
    grain: str | None
    primary_key: tuple[str, ...]
    time_column: str | None
    note: str | None
    columns: tuple[CatalogColumn, ...]

    @property
    def column_names(self) -> frozenset[str]:
        return frozenset(c.name for c in self.columns)

    def column(self, name: str) -> CatalogColumn | None:
        for col in self.columns:
            if col.name == name:
                return col
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "businessName": self.business_name,
            "description": self.description,
            "grain": self.grain,
            "primaryKey": list(self.primary_key),
            "timeColumn": self.time_column,
            "note": self.note,
            "columns": [c.to_dict() for c in self.columns],
        }


@dataclass(frozen=True)
class Relationship:
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    cardinality: str
    description: str
    join_sql: str

    @property
    def endpoints(self) -> tuple[str, str]:
        return (self.from_table, self.to_table)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fromTable": self.from_table,
            "fromColumn": self.from_column,
            "toTable": self.to_table,
            "toColumn": self.to_column,
            "cardinality": self.cardinality,
            "description": self.description,
            "joinSql": self.join_sql,
        }


@dataclass(frozen=True)
class Metric:
    metric_id: str
    metric_name: str
    definition: str
    allowed_dimensions: tuple[str, ...]
    event_time_basis: str
    unit: str
    formula: str
    common_mistakes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "metricId": self.metric_id,
            "metricName": self.metric_name,
            "definition": self.definition,
            "allowedDimensions": list(self.allowed_dimensions),
            "eventTimeBasis": self.event_time_basis,
            "unit": self.unit,
            "formula": self.formula,
            "commonMistakes": list(self.common_mistakes),
        }


class Catalog:
    """校验后的 v2 只读目录。构造后不可变（列表以 tuple 保存）。"""

    def __init__(
        self,
        *,
        path: Path,
        file_sha256: str,
        digest: str,
        dataset_version: str,
        dictionary_version: str,
        as_of_date: str,
        window_start: str,
        window_end: str,
        conventions: dict[str, Any],
        tables: tuple[CatalogTable, ...],
        relationships: tuple[Relationship, ...],
        metrics: tuple[Metric, ...],
        pitfalls: tuple[str, ...],
        aggregates: tuple[str, ...],
        scalars: tuple[str, ...],
        excluded_tables: tuple[str, ...],
        excluded_columns: tuple[str, ...],
        canonical_payload: dict[str, Any],
    ) -> None:
        self.path = path
        self.file_sha256 = file_sha256
        self.digest = digest
        self.dataset_version = dataset_version
        self.dictionary_version = dictionary_version
        self.as_of_date = as_of_date
        self.window_start = window_start
        self.window_end = window_end
        self.conventions = conventions
        self.tables = tables
        self.relationships = relationships
        self.metrics = metrics
        self.pitfalls = pitfalls
        self.aggregates = aggregates
        self.scalars = scalars
        self.excluded_tables = excluded_tables
        self.excluded_columns = excluded_columns
        self.canonical_payload = canonical_payload

        self._table_map: dict[str, CatalogTable] = {t.name: t for t in tables}
        self._metric_map: dict[str, Metric] = {m.metric_id: m for m in metrics}
        self.allowed_tables: tuple[str, ...] = tuple(t.name for t in tables)
        self.allowed_columns: tuple[str, ...] = tuple(
            f"{t.name}.{c.name}" for t in tables for c in t.columns
        )
        self.enum_columns: tuple[tuple[str, str], ...] = tuple(
            (t.name, c.name) for t in tables for c in t.columns if c.enum_values
        )
        self.function_names: frozenset[str] = frozenset(aggregates) | frozenset(scalars)
        self.prompt_pitfall_ids: tuple[str, ...] = tuple(
            f"P{i + 1:02d}" for i in range(len(pitfalls))
        )

    # ----- 查询辅助（linker / precheck / prompts 用） -----
    def table(self, name: str) -> CatalogTable | None:
        return self._table_map.get(name)

    def metric(self, metric_id: str) -> Metric | None:
        return self._metric_map.get(metric_id)

    def is_table_allowed(self, name: str) -> bool:
        return name in self._table_map

    def is_column_allowed(self, table: str, column: str) -> bool:
        t = self._table_map.get(table)
        return t is not None and column in t.column_names

    def columns_for(self, table: str) -> frozenset[str]:
        t = self._table_map.get(table)
        return t.column_names if t is not None else frozenset()

    def enum_values_for(self, table: str, column: str) -> tuple[str, ...]:
        t = self._table_map.get(table)
        if t is None:
            return ()
        c = t.column(column)
        return c.enum_values if c is not None and c.enum_values else ()

    def enum_columns_for(self, table: str) -> list[CatalogColumn]:
        t = self._table_map.get(table)
        if t is None:
            return []
        return [c for c in t.columns if c.enum_values]

    def column(self, table: str, column: str) -> CatalogColumn | None:
        t = self._table_map.get(table)
        return t.column(column) if t is not None else None

    def relation_between(self, a: str, b: str) -> list[Relationship]:
        return [r for r in self.relationships if {r.from_table, r.to_table} == {a, b}]

    def relations_for_tables(self, tables: list[str] | tuple[str, ...]) -> list[Relationship]:
        selected = set(tables)
        return [
            r
            for r in self.relationships
            if r.from_table in selected and r.to_table in selected
        ]


# ---------------------------------------------------------------------------
# 路径解析与缓存
# ---------------------------------------------------------------------------
def resolve_dictionary_path() -> Path:
    """只从 ``data_paths.DATA_DICTIONARY_PATH`` 解析；拒绝任何 v1 路径回退。"""

    raw = getattr(data_paths, "DATA_DICTIONARY_PATH", None)
    if raw is None:
        raise CatalogError(
            "data_paths.DATA_DICTIONARY_PATH 未配置；拒绝回退到 v1 字典或其它路径"
        )
    path = Path(raw)
    if "baseline_v1" in {p.lower() for p in path.parts} or "sentinelops_data_v1" in path.name:
        raise CatalogError("拒绝读取 v1 字典；Text2SQL 只允许 data/baseline_v2 的 v2 字典")
    return path


def clear_catalog_cache() -> None:
    """清空 catalog 缓存（测试/字典切换时使用）。"""

    _load_cached.cache_clear()


def _read_dictionary(path: Path) -> tuple[bytes, dict[str, Any]]:
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError as exc:
        raise CatalogError(f"v2 数据字典不存在：{path}") from exc
    except OSError as exc:
        raise CatalogError(f"v2 数据字典不可读：{path}（{type(exc).__name__}）") from exc
    try:
        raw = json.loads(raw_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogError(f"v2 数据字典不是合法 UTF-8 JSON：{path}") from exc
    if not isinstance(raw, dict):
        raise CatalogError("v2 数据字典顶层必须是 JSON 对象")
    return raw_bytes, raw


@lru_cache(maxsize=4)
def _load_cached(path_str: str, size: int, mtime_ns: int) -> Catalog:
    del size, mtime_ns  # 仅作为缓存键；读取时仍以文件内容为准
    return _build_catalog(Path(path_str))


def load_catalog(path: str | Path | None = None, *, force_reload: bool = False) -> Catalog:
    """加载并校验 v2 字典（缓存）。

    ``path`` 仅用于测试（临时损坏/篡改字典副本）；生产默认必须走
    ``data_paths.DATA_DICTIONARY_PATH``。无法校验时抛 ``CatalogError``（fail-closed）。
    """

    resolved = Path(path) if path is not None else resolve_dictionary_path()
    if path is not None and (
        "baseline_v1" in {p.lower() for p in resolved.parts}
        or "sentinelops_data_v1" in resolved.name
    ):
        raise CatalogError("拒绝读取 v1 字典；Text2SQL 只允许 data/baseline_v2 的 v2 字典")
    try:
        stat = resolved.stat()
    except OSError as exc:
        raise CatalogError(f"v2 数据字典不存在或不可读：{resolved}") from exc
    if force_reload:
        clear_catalog_cache()
    return _load_cached(str(resolved.resolve()), stat.st_size, stat.st_mtime_ns)


def canonical_digest(payload: dict[str, Any]) -> str:
    """规范化 JSON 的 SHA-256，返回 ``sha256:<64hex>``。"""

    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# 校验与构建
# ---------------------------------------------------------------------------
def _require(condition: bool, errors: list[str], message: str) -> bool:
    if not condition:
        errors.append(message)
    return bool(condition)


def _is_str(x: Any) -> bool:
    return isinstance(x, str) and bool(x.strip())


def _is_bool(x: Any) -> bool:
    return isinstance(x, bool)


def _dual_flag(obj: dict[str, Any], errors: list[str], label: str) -> bool | None:
    """校验 ``text2sqlAllowed`` 与 ``text2sql_allowed`` 双写一致；返回允许标志。"""

    has_camel = "text2sqlAllowed" in obj
    has_snake = "text2sql_allowed" in obj
    if not (has_camel and has_snake):
        errors.append(f"{label}: 缺少双写字段 text2sqlAllowed/text2sql_allowed")
        return None
    camel = obj.get("text2sqlAllowed")
    snake = obj.get("text2sql_allowed")
    if not (_is_bool(camel) and _is_bool(snake)):
        errors.append(f"{label}: text2sqlAllowed/text2sql_allowed 必须为布尔")
        return None
    if camel != snake:
        errors.append(
            f"{label}: 双写字段不一致 text2sqlAllowed={camel} text2sql_allowed={snake}"
        )
        return None
    return camel


def _build_catalog(path: Path) -> Catalog:
    raw_bytes, raw = _read_dictionary(path)
    errors: list[str] = []
    try:
        catalog = _validate_and_project(raw, path, raw_bytes, errors)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        errors.append(f"字典结构异常：{type(exc).__name__}: {exc}")
        catalog = None
    if errors or catalog is None:
        detail = "；".join(errors[:20])
        raise CatalogError(f"v2 数据字典校验失败（fail-closed，{len(errors)} 项）：{detail}")
    return catalog


def _validate_and_project(
    raw: dict[str, Any], path: Path, raw_bytes: bytes, errors: list[str]
) -> Catalog | None:
    # ---- 顶层版本/时间 ----
    dataset_version = raw.get("datasetVersion")
    dictionary_version = raw.get("dictionaryVersion")
    as_of_date = raw.get("asOfDate")
    _require(
        dataset_version == EXPECTED_DATASET_VERSION,
        errors,
        f"datasetVersion 必须为 {EXPECTED_DATASET_VERSION}（实际 {dataset_version!r}）",
    )
    _require(
        dictionary_version == EXPECTED_DICTIONARY_VERSION,
        errors,
        f"dictionaryVersion 必须为 {EXPECTED_DICTIONARY_VERSION}（实际 {dictionary_version!r}）",
    )
    _require(
        as_of_date == EXPECTED_AS_OF_DATE,
        errors,
        f"asOfDate 必须为 {EXPECTED_AS_OF_DATE}（实际 {as_of_date!r}）",
    )
    window = raw.get("window")
    window_start = window.get("start") if isinstance(window, dict) else None
    window_end = window.get("end") if isinstance(window, dict) else None
    _require(
        window_start == EXPECTED_WINDOW_START and window_end == EXPECTED_WINDOW_END,
        errors,
        f"window 必须为 {EXPECTED_WINDOW_START}..{EXPECTED_WINDOW_END}",
    )
    conventions = raw.get("conventions")
    if not isinstance(conventions, dict) or not conventions:
        errors.append("conventions 必须是非空对象")
        conventions = {}
    else:
        for key in ("time", "money", "ratio", "contractVersion", "derivedMetrics"):
            _require(
                _is_str(conventions.get(key)), errors, f"conventions.{key} 缺失或非字符串"
            )

    # ---- 表/列双写 + 投影 ----
    raw_tables = raw.get("tables")
    if not isinstance(raw_tables, list):
        errors.append("tables 必须是列表")
        raw_tables = []
    _require(
        len(raw_tables) == EXPECTED_COUNTS["tables_total"],
        errors,
        f"tables 总数必须为 {EXPECTED_COUNTS['tables_total']}（实际 {len(raw_tables)}）",
    )

    tables: list[CatalogTable] = []
    table_names_seen: set[str] = set()
    raw_allowed_table_names: list[str] = []
    raw_excluded_table_names: list[str] = []
    disallowed_columns: list[tuple[str, str]] = []
    enum_columns: list[tuple[str, str]] = []
    allowed_column_count = 0

    for ti, rt in enumerate(raw_tables):
        if not isinstance(rt, dict):
            errors.append(f"tables[{ti}] 必须是对象")
            continue
        name = rt.get("name")
        label = f"table[{name or ti}]"
        if not _is_str(name):
            errors.append(f"{label}: name 缺失或非字符串")
            continue
        if name in table_names_seen:
            errors.append(f"{label}: 表名重复")
            continue
        table_names_seen.add(name)
        table_allowed = _dual_flag(rt, errors, label)
        raw_columns = rt.get("columns")
        if not isinstance(raw_columns, list) or not raw_columns:
            errors.append(f"{label}: columns 必须是非空列表")
            raw_columns = []
        columns: list[CatalogColumn] = []
        col_names_seen: set[str] = set()
        for ci, rc in enumerate(raw_columns):
            if not isinstance(rc, dict):
                errors.append(f"{label}.columns[{ci}] 必须是对象")
                continue
            cname = rc.get("name")
            clabel = f"{name}.{cname or ci}"
            if not _is_str(cname):
                errors.append(f"{clabel}: 列名缺失或非字符串")
                continue
            if cname in col_names_seen:
                errors.append(f"{clabel}: 列名重复")
                continue
            col_names_seen.add(cname)
            col_allowed = _dual_flag(rc, errors, clabel)
            if table_allowed and col_allowed is False:
                disallowed_columns.append((name, cname))
            if col_allowed is True and table_allowed is not True:
                errors.append(f"{clabel}: 排除表不允许存在 text2sqlAllowed 列")
            if table_allowed is True and col_allowed is True:
                allowed_column_count += 1
                ctype = rc.get("type")
                if not _is_str(ctype):
                    errors.append(f"{clabel}: type 缺失或非字符串")
                    ctype = "UNKNOWN"
                cdesc = rc.get("description")
                if not isinstance(cdesc, str):
                    errors.append(f"{clabel}: description 必须为字符串")
                    cdesc = ""
                nullable = rc.get("nullable")
                if not isinstance(nullable, bool):
                    errors.append(f"{clabel}: nullable 必须为布尔")
                    nullable = True
                enum_raw = rc.get("enumValues")
                enum_values: tuple[str, ...] | None = None
                if enum_raw is not None:
                    if not isinstance(enum_raw, list) or not enum_raw or not all(
                        isinstance(v, str) and v.strip() for v in enum_raw
                    ):
                        errors.append(f"{clabel}: enumValues 必须是非空字符串列表或 null")
                    else:
                        enum_values = tuple(enum_raw)
                        enum_columns.append((name, cname))
                unit = rc.get("unit")
                if unit is not None and not isinstance(unit, str):
                    errors.append(f"{clabel}: unit 必须为字符串或 null")
                    unit = None
                columns.append(
                    CatalogColumn(
                        name=cname,
                        type=ctype,
                        nullable=nullable,
                        description=cdesc,
                        enum_values=enum_values,
                        unit=unit,
                    )
                )
        if table_allowed is True:
            raw_allowed_table_names.append(name)
            if not columns:
                errors.append(f"{label}: 白名单表没有可投影列")
            colset = {c.name for c in columns}
            pk = rt.get("primaryKey")
            if not isinstance(pk, list) or not pk or not all(isinstance(p, str) for p in pk):
                errors.append(f"{label}: primaryKey 必须是非空字符串列表")
                pk_tuple: tuple[str, ...] = ()
            else:
                pk_tuple = tuple(pk)
                for p in pk:
                    _require(p in colset, errors, f"{label}: primaryKey {p} 不在白名单列")
            time_column = rt.get("timeColumn")
            if time_column is not None:
                _require(
                    isinstance(time_column, str) and time_column in colset,
                    errors,
                    f"{label}: timeColumn {time_column!r} 不在白名单列",
                )
            if not _is_str(rt.get("businessName")):
                errors.append(f"{label}: businessName 缺失或非字符串")
            if not isinstance(rt.get("description"), str):
                errors.append(f"{label}: description 必须为字符串")
            grain = rt.get("grain")
            note = rt.get("note")
            if grain is not None and not isinstance(grain, str):
                errors.append(f"{label}: grain 必须为字符串或 null")
            if note is not None and not isinstance(note, str):
                errors.append(f"{label}: note 必须为字符串或 null")
            tables.append(
                CatalogTable(
                    name=name,
                    business_name=rt.get("businessName") if _is_str(rt.get("businessName")) else "",
                    description=rt.get("description") if isinstance(rt.get("description"), str) else "",
                    grain=grain if isinstance(grain, str) else None,
                    primary_key=pk_tuple,
                    time_column=time_column if isinstance(time_column, str) else None,
                    note=note if isinstance(note, str) else None,
                    columns=tuple(columns),
                )
            )
        elif table_allowed is False:
            raw_excluded_table_names.append(name)
            # 排除表的列也不能有白名单列（上面已逐列检查）
        # table_allowed None（双写字段缺失/不一致）已记录错误，跳过投影

    # ---- 白名单/排除集合与字典内部一致性 ----
    whitelist = raw.get("text2sqlWhitelist")
    if not isinstance(whitelist, dict):
        errors.append("text2sqlWhitelist 必须是对象")
        whitelist = {}
    wl_tables = whitelist.get("tables")
    raw_allowed_tables_field = raw.get("text2sql_allowed_tables")
    _require(
        isinstance(wl_tables, list) and wl_tables == raw_allowed_table_names,
        errors,
        "text2sqlWhitelist.tables 与 text2sqlAllowed 表集合不一致",
    )
    _require(
        isinstance(raw_allowed_tables_field, list)
        and raw_allowed_tables_field == raw_allowed_table_names,
        errors,
        "text2sql_allowed_tables 与 text2sqlAllowed 表集合不一致",
    )
    _require(
        set(raw_allowed_table_names) == set(EXPECTED_ALLOWED_TABLES),
        errors,
        "白名单表集合与 v2 冻结 16 表不一致",
    )
    _require(
        len(raw_allowed_table_names) == EXPECTED_COUNTS["allowed_tables"],
        errors,
        f"白名单表数量必须为 {EXPECTED_COUNTS['allowed_tables']}",
    )
    wl_excluded_tables = whitelist.get("excludedTables")
    _require(
        isinstance(wl_excluded_tables, list)
        and set(wl_excluded_tables) == set(EXPECTED_EXCLUDED_TABLES),
        errors,
        "excludedTables 与 v2 冻结排除表不一致",
    )
    _require(
        set(raw_excluded_table_names) == set(EXPECTED_EXCLUDED_TABLES),
        errors,
        f"text2sqlAllowed=false 的表必须恰为 {len(EXPECTED_EXCLUDED_TABLES)} 张排除表",
    )
    _require(
        len(raw_excluded_table_names) == EXPECTED_COUNTS["excluded_tables"],
        errors,
        f"排除表数量必须为 {EXPECTED_COUNTS['excluded_tables']}",
    )
    _require(
        allowed_column_count == EXPECTED_COUNTS["allowed_columns"],
        errors,
        f"白名单列数量必须为 {EXPECTED_COUNTS['allowed_columns']}（实际 {allowed_column_count}）",
    )
    _require(
        len(enum_columns) == EXPECTED_COUNTS["enum_columns"],
        errors,
        f"枚举列数量必须为 {EXPECTED_COUNTS['enum_columns']}（实际 {len(enum_columns)}）",
    )
    _require(
        len(tables) == EXPECTED_COUNTS["allowed_tables"],
        errors,
        f"可投影表白名单数量必须为 {EXPECTED_COUNTS['allowed_tables']}（实际 {len(tables)}）",
    )

    wl_excluded_cols = whitelist.get("excludedColumns")
    wl_excluded_pairs: list[tuple[str, str]] = []
    if not isinstance(wl_excluded_cols, list):
        errors.append("text2sqlWhitelist.excludedColumns 必须是列表")
    else:
        for entry in wl_excluded_cols:
            if not isinstance(entry, dict) or not _is_str(entry.get("table")) or not _is_str(entry.get("column")):
                errors.append("excludedColumns 条目必须含 table/column")
                continue
            wl_excluded_pairs.append((entry["table"], entry["column"]))
    expected_excluded_pairs = [
        tuple(pair.split(".")) for pair in EXPECTED_EXCLUDED_COLUMNS
    ]
    _require(
        set(wl_excluded_pairs) == set(expected_excluded_pairs),
        errors,
        "excludedColumns 与 v2 冻结 4 个排除列不一致",
    )
    _require(
        set(disallowed_columns) == set(expected_excluded_pairs),
        errors,
        f"白名单表中 text2sqlAllowed=false 的列必须恰为 4 个排除列（实际 {sorted(disallowed_columns)}）",
    )
    _require(
        len(disallowed_columns) == EXPECTED_COUNTS["excluded_columns"],
        errors,
        f"排除列数量必须为 {EXPECTED_COUNTS['excluded_columns']}",
    )
    sensitive = whitelist.get("sensitiveNotExposed")
    _require(
        isinstance(sensitive, list)
        and set(sensitive) == set(EXPECTED_EXCLUDED_COLUMNS),
        errors,
        "sensitiveNotExposed 与 v2 冻结 4 个排除列不一致",
    )

    # ---- 函数白名单（双写一致） ----
    funcs_a = whitelist.get("functions")
    funcs_b = raw.get("text2sql_allowed_functions")
    aggregates: list[str] = []
    scalars: list[str] = []
    for label, fn_obj in (
        ("text2sqlWhitelist.functions", funcs_a),
        ("text2sql_allowed_functions", funcs_b),
    ):
        if not isinstance(fn_obj, dict):
            errors.append(f"{label} 必须是对象")
            continue
        agg = fn_obj.get("aggregates")
        sca = fn_obj.get("scalar")
        if not isinstance(agg, list) or not all(isinstance(x, str) for x in agg):
            errors.append(f"{label}.aggregates 必须是字符串列表")
            agg = []
        if not isinstance(sca, list) or not all(isinstance(x, str) for x in sca):
            errors.append(f"{label}.scalar 必须是字符串列表")
            sca = []
        if label == "text2sqlWhitelist.functions":
            aggregates, scalars = list(agg), list(sca)
        else:
            _require(agg == aggregates, errors, "aggregates 双写不一致")
            _require(sca == scalars, errors, "scalar 双写不一致")
    _require(
        aggregates == list(EXPECTED_AGGREGATES),
        errors,
        f"聚合函数必须为 {EXPECTED_AGGREGATES}（实际 {aggregates}）",
    )
    _require(
        scalars == list(EXPECTED_SCALARS),
        errors,
        f"标量函数必须为 {EXPECTED_SCALARS}（实际 {scalars}）",
    )
    _require(
        len(aggregates) == EXPECTED_COUNTS["aggregates"],
        errors,
        f"聚合函数数量必须为 {EXPECTED_COUNTS['aggregates']}",
    )
    _require(
        len(scalars) == EXPECTED_COUNTS["scalars"],
        errors,
        f"标量函数数量必须为 {EXPECTED_COUNTS['scalars']}",
    )

    # ---- 关系（只取 usableInSqlV1 且两端在白名单；必须恰为 25 条） ----
    raw_relationships = raw.get("relationships")
    if not isinstance(raw_relationships, list):
        errors.append("relationships 必须是列表")
        raw_relationships = []
    table_cols = {t.name: t.column_names for t in tables}
    relationships: list[Relationship] = []
    rel_keys: set[tuple[str, str, str, str]] = set()
    usable_count = 0
    for ri, rr in enumerate(raw_relationships):
        if not isinstance(rr, dict):
            errors.append(f"relationships[{ri}] 必须是对象")
            continue
        usable = rr.get("usableInSqlV1")
        if usable is not True:
            errors.append(f"relationships[{ri}] usableInSqlV1 必须为 true（v2 25 条全部可用）")
            continue
        usable_count += 1
        ft, fc = rr.get("fromTable"), rr.get("fromColumn")
        tt, tc = rr.get("toTable"), rr.get("toColumn")
        if not all(_is_str(x) for x in (ft, fc, tt, tc)):
            errors.append(f"relationships[{ri}]: 端点字段缺失")
            continue
        if ft not in table_cols or tt not in table_cols:
            errors.append(f"relationships[{ri}]: 端点表不在白名单")
            continue
        if fc not in table_cols[ft] or tc not in table_cols[tt]:
            errors.append(f"relationships[{ri}]: 端点列不在白名单")
            continue
        join_sql = rr.get("joinSql")
        cardinality = rr.get("cardinality")
        description = rr.get("description")
        if not _is_str(join_sql) or not _is_str(cardinality) or not isinstance(description, str):
            errors.append(f"relationships[{ri}]: joinSql/cardinality/description 不合法")
            continue
        # joinSql 必须显式包含两端 表.列（防止关系指向被裁列/拼错）
        if f"{ft}.{fc}" not in join_sql or f"{tt}.{tc}" not in join_sql:
            errors.append(f"relationships[{ri}]: joinSql 与端点表列不一致")
        key = (ft, fc, tt, tc)
        if key in rel_keys:
            errors.append(f"relationships[{ri}]: 关系重复 {ft}.{fc}->{tt}.{tc}")
        rel_keys.add(key)
        relationships.append(
            Relationship(
                from_table=ft,
                from_column=fc,
                to_table=tt,
                to_column=tc,
                cardinality=cardinality,
                description=description,
                join_sql=join_sql,
            )
        )
    _require(
        len(raw_relationships) == EXPECTED_COUNTS["relationships"],
        errors,
        f"关系数量必须为 {EXPECTED_COUNTS['relationships']}（实际 {len(raw_relationships)}）",
    )
    _require(
        usable_count == EXPECTED_COUNTS["relationships"] and len(relationships) == EXPECTED_COUNTS["relationships"],
        errors,
        f"可用关系数量必须为 {EXPECTED_COUNTS['relationships']}（实际 {len(relationships)}）",
    )

    # ---- 指标（10 条精简字段） ----
    raw_metrics = raw.get("metricCatalog")
    if not isinstance(raw_metrics, list):
        errors.append("metricCatalog 必须是列表")
        raw_metrics = []
    _require(
        len(raw_metrics) == EXPECTED_COUNTS["metrics"],
        errors,
        f"指标数量必须为 {EXPECTED_COUNTS['metrics']}（实际 {len(raw_metrics)}）",
    )
    metrics: list[Metric] = []
    metric_ids: set[str] = set()
    for mi, rm in enumerate(raw_metrics):
        if not isinstance(rm, dict):
            errors.append(f"metricCatalog[{mi}] 必须是对象")
            continue
        mid = rm.get("metricId")
        if not _is_str(mid):
            errors.append(f"metricCatalog[{mi}]: metricId 缺失")
            continue
        if mid in metric_ids:
            errors.append(f"metricCatalog: metricId 重复 {mid}")
            continue
        metric_ids.add(mid)
        name = rm.get("metricName")
        definition = rm.get("definition")
        unit = rm.get("unit")
        formula = rm.get("formula")
        time_basis = rm.get("eventTimeBasis")
        dims = rm.get("allowedDimensions")
        mistakes = rm.get("commonMistakes", [])
        ok_fields = (
            _is_str(name)
            and _is_str(definition)
            and _is_str(unit)
            and _is_str(formula)
            and _is_str(time_basis)
            and isinstance(dims, list)
            and all(isinstance(d, str) for d in dims)
            and isinstance(mistakes, list)
            and all(isinstance(m, str) for m in mistakes)
        )
        if not ok_fields:
            errors.append(f"metricCatalog[{mid}]: 精简字段不完整")
            continue
        metrics.append(
            Metric(
                metric_id=mid,
                metric_name=name,
                definition=definition,
                allowed_dimensions=tuple(dims),
                event_time_basis=time_basis,
                unit=unit,
                formula=formula,
                common_mistakes=tuple(mistakes),
            )
        )

    # ---- pitfalls（12 条字符串） ----
    raw_pitfalls = raw.get("commonPitfalls")
    if not isinstance(raw_pitfalls, list) or not all(_is_str(p) for p in raw_pitfalls):
        errors.append("commonPitfalls 必须是字符串列表")
        raw_pitfalls = []
    _require(
        len(raw_pitfalls) == EXPECTED_COUNTS["pitfalls"],
        errors,
        f"commonPitfalls 数量必须为 {EXPECTED_COUNTS['pitfalls']}（实际 {len(raw_pitfalls)}）",
    )

    if errors:
        # 仍有结构错误时仍尽量完成投影；最终由调用方 fail-closed
        pass

    # ---- 规范化可投影目录 + digest ----
    canonical_payload: dict[str, Any] = {
        "datasetVersion": dataset_version,
        "dictionaryVersion": dictionary_version,
        "asOfDate": as_of_date,
        "window": {"start": window_start, "end": window_end},
        "conventions": conventions,
        "tables": [t.to_dict() for t in tables],
        "relationships": [r.to_dict() for r in relationships],
        "metricCatalog": [m.to_dict() for m in metrics],
        "commonPitfalls": list(raw_pitfalls),
        "functions": {"aggregates": list(aggregates), "scalar": list(scalars)},
        "whitelist": {
            "allowedTables": list(raw_allowed_table_names),
            "excludedTables": sorted(raw_excluded_table_names),
            "excludedColumns": sorted(f"{t}.{c}" for t, c in disallowed_columns),
        },
    }
    digest = canonical_digest(canonical_payload)
    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    return Catalog(
        path=path,
        file_sha256=file_sha256,
        digest=digest,
        dataset_version=dataset_version if isinstance(dataset_version, str) else "",
        dictionary_version=dictionary_version if isinstance(dictionary_version, str) else "",
        as_of_date=as_of_date if isinstance(as_of_date, str) else "",
        window_start=window_start if isinstance(window_start, str) else "",
        window_end=window_end if isinstance(window_end, str) else "",
        conventions=conventions,
        tables=tuple(tables),
        relationships=tuple(relationships),
        metrics=tuple(metrics),
        pitfalls=tuple(raw_pitfalls),
        aggregates=tuple(aggregates),
        scalars=tuple(scalars),
        excluded_tables=tuple(sorted(raw_excluded_table_names)),
        excluded_columns=tuple(sorted(f"{t}.{c}" for t, c in disallowed_columns)),
        canonical_payload=canonical_payload,
    )


def catalog_digest(path: str | Path | None = None) -> str:
    """便捷函数：返回当前 v2 字典的 canonical ``catalog_digest``。"""

    return load_catalog(path).digest
