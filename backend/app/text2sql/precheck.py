"""sqlglot 预检（P2）：早失败与窄化，不是安全边界（项目一 ``sql-query`` 才是权威）。

与项目一 ``SqlQueryValidator``（``SqlQueryValidatorTest`` 的 10 组 @Test + 54 条
参数化拒绝向量 + 接入说明示例）对齐的 MySQL 方言检查：

- 文本级预扫：拒绝 ``--`` / ``/* */`` / ``#`` 注释、多语句（末尾单个 ``;`` 允许）、
  未闭合引号；长度上限 8000（trim 后）。
- 单条 ``SELECT``（``PlainSelect``）；拒绝 CTE / UNION / 派生表 / 子查询 / 窗口 /
  ``FOR UPDATE`` / ``OFFSET`` / ``LIMIT a,b`` / ``RIGHT|FULL|CROSS|NATURAL|USING``
  等；拒绝 DML/DDL/SHOW/EXPLAIN。
- 白名单表/列（只读 ``Catalog`` 元数据，不 import sqlite3、不读任何 SQLite）、
  5 聚合 + 10 标量函数、``COUNT(*)``/``COUNT(DISTINCT col)`` 允许；``SELECT *`` /
  ``table.*`` / ``SUM(*)`` 拒绝；危险函数（NOW/CURDATE/SLEEP/RAND/LOAD_FILE…）拒绝。
- 列作用域与项目一一致：显式别名优先（无 alias 时用表名）；有别名后只能用别名；
  WHERE/ON 不允许引用 SELECT 列别名，GROUP BY/HAVING/ORDER BY 允许；无限定列在
  多表中歧义 → ``SQL_COLUMN_NOT_ALLOWED``；重复输出列名 → ``SQL_DUPLICATE_COLUMN``。
- LIMIT：只接受非负整数字面量（0 合法，>200 合法——项目一会钳位，不误拒）；
  负数/表达式/小数/字符串/OFFSET → 对应 ``SQL_LIMIT_INVALID`` / ``SQL_FEATURE_NOT_ALLOWED``。
- **通过后原样提交模型候选 SQL（仅 trim），不拿 sqlglot 重序列化的 SQL 去执行。**
- 对拿不准的复杂写法宁可放行给项目一判（预检不做权威）；不安全能力（写/注释/
  多语句/子查询/`SELECT *`/排除列/危险函数）必须提前拒绝。
- 返回 ``PrecheckResult``（``{ok, reason, sql, message, tables, output_columns}``）；
  拒绝原因使用项目一 ``SQL_*`` 词表。``safe_feedback(reason)`` 提供可安全喂回模型
  的中文可操作提示（不含数据库细节/堆栈）。

不 import sqlite3、不读取任何 SQLite 文件。
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel

from app.text2sql.catalog import Catalog
from app.text2sql.models import PrecheckResult

MAX_SQL_LENGTH = 8000
MAX_SQL_LIMIT = 2_147_483_647

# 可改写（可喂回模型重写）的项目一 SQL_* 原因集合（由 service 使用；以项目一 reason 为准）。
# 注意：按 lead 2026-12-21 指示，SQL_TIMEOUT / SQL_COST_REJECTED 不在内层自动重试
# （规划 §3.6 曾允许在有 deadline 余量时重写；本实现取更保守口径，避免耗时/成本放大）。
REWRITABLE_SQL_REASONS: frozenset[str] = frozenset(
    {
        "SQL_PARSE_ERROR",
        "SQL_EMPTY",
        "SQL_TOO_LONG",
        "SQL_NOT_SINGLE_SELECT",
        "SQL_FEATURE_NOT_ALLOWED",
        "SQL_TABLE_NOT_ALLOWED",
        "SQL_COLUMN_NOT_ALLOWED",
        "SQL_FUNCTION_NOT_ALLOWED",
        "SQL_SELECT_STAR_NOT_ALLOWED",
        "SQL_LIMIT_INVALID",
        "SQL_DUPLICATE_COLUMN",
    }
)

# 对外安全提示（也用于喂回模型的修复反馈）；不含表/列清单、堆栈、上游原文。
SAFE_MESSAGES: dict[str, str] = {
    "SQL_EMPTY": "SQL 为空；请生成一条完整的只读 SELECT。",
    "SQL_TOO_LONG": "SQL 过长（上限 8000 字符）；请精简查询后再试。",
    "SQL_PARSE_ERROR": "SQL 语法无法解析；请严格使用给定的 MySQL SELECT 子集，并检查括号、引号与关键字拼写。",
    "SQL_NOT_SINGLE_SELECT": "只允许一条只读 SELECT 语句；禁止多语句、写操作或管理语句。",
    "SQL_FEATURE_NOT_ALLOWED": (
        "使用了不允许的 SQL 特性（注释、CTE、UNION、子查询、窗口函数、CAST/EXTRACT/INTERVAL、"
        "OFFSET、LIMIT a,b、FOR UPDATE 或非 INNER/LEFT JOIN 等）；请改用允许的单条 SELECT 子集。"
    ),
    "SQL_TABLE_NOT_ALLOWED": (
        "查询了不在白名单的表（或带了库名/别名冲突）；只能使用给定 schema 中列出的表，"
        "并给每张表显式起唯一别名。"
    ),
    "SQL_COLUMN_NOT_ALLOWED": (
        "引用了不存在或不在允许列表的列、未知/冲突的表别名，或未限定列名在多表中歧义；"
        "只能使用给定 schema 中该表的列，多表时所有列都用表别名限定。"
    ),
    "SQL_FUNCTION_NOT_ALLOWED": (
        "使用了不允许的函数；只允许聚合 COUNT、SUM、AVG、MIN、MAX 与标量 ROUND、ABS、"
        "COALESCE、NULLIF、DATE、DATE_FORMAT、YEAR、MONTH、QUARTER、DAY；"
        "不要用 NOW/CURDATE/SLEEP 等。"
    ),
    "SQL_SELECT_STAR_NOT_ALLOWED": (
        "禁止 SELECT * / table.* / SUM(*)；请显式列出允许的列（仅 COUNT(*) 例外）。"
    ),
    "SQL_LIMIT_INVALID": "LIMIT 必须是不带偏移的非负整数字面量；不要写 LIMIT 0。",
    "SQL_DUPLICATE_COLUMN": "输出列名重复；请为每个输出表达式/聚合写唯一的 AS 别名。",
    "SQL_TIMEOUT": "查询执行超时；请缩小时间窗、增加过滤条件、减少 JOIN/聚合/复杂度后重写。",
    "SQL_COST_REJECTED": "查询被成本闸门拒绝；请缩小时间窗、增加过滤条件、减少 JOIN/聚合/复杂度后重写。",
    "SQL_EXECUTION_ERROR": "查询执行失败；请检查列、条件或类型，或简化 SQL。",
    "SQL_UNAVAILABLE": "当前查询服务不可用，请稍后重试。",
    "SQL_RATE_LIMITED": "查询过于频繁，请稍后重试。",
    "SQL_UNAUTHENTICATED": "项目一登录已失效，请退出后重新登录。",
    "SQL_FORBIDDEN_ROLE": "仅平台运营角色可用。",
}

GENERIC_SAFE_MESSAGE = "查询未能完成，请稍后重试；若持续失败请调整问题范围。"


def safe_feedback(reason: str | None) -> str:
    """返回安全、可操作的中文反馈（用于 attempt 的 message_safe 与修复反馈）。"""

    if reason and reason in SAFE_MESSAGES:
        return SAFE_MESSAGES[reason]
    return GENERIC_SAFE_MESSAGE


class _Reject(Exception):
    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.message = message or safe_feedback(reason)


# ---------------------------------------------------------------------------
# 表达式节点分类（与项目一 validator 的拒绝面保持一致；未知节点 → FEATURE）
# ---------------------------------------------------------------------------
def _types(*names: str) -> tuple[type, ...]:
    out: list[type] = []
    for name in names:
        t = getattr(exp, name, None)
        if isinstance(t, type):
            out.append(t)
    return tuple(out)


# 特征/语法级禁止节点（优先于函数白名单判断，原因用 SQL_FEATURE_NOT_ALLOWED）
_FEATURE_TYPES: tuple[type, ...] = _types(
    "Cast",
    "TryCast",
    "SafeCast",
    "Extract",
    "Interval",
    "Window",
    "Subquery",
    "Select",
    "Union",
    "Intersect",
    "Except",
    "CTE",
    "With",
    "Exists",
    "Any",
    "All",
    "Xor",
    "BitwiseXor",
    "BitwiseAnd",
    "BitwiseOr",
    "BitwiseLeftShift",
    "BitwiseRightShift",
    "JSONExtract",
    "JSONExtractScalar",
    "JSONBExtract",
    "JSONBExtractScalar",
    "JSONPath",
    "JSONPathRoot",
    "JSONPathKey",
    "JSONPathSubscript",
    "JSONPathWildcard",
    "RegexpLike",
    "RegexpILike",
    "RegexpReplace",
    "SimilarTo",
    "Overlaps",
    "Prior",
    "Connect",
    "Placeholder",
    "Parameter",
    "SessionParameter",
    "UserVariable",
    "Tuple",
    "Array",
    "Struct",
    "Map",
    "Dot",
    "Lambda",
    "Collate",
    "JSONObject",
    "JSONArray",
    "DateStrToDate",
    "StrToDate",
    "TimeStrToDate",
    "TimeStrToTime",
    "TsOrDsAdd",
    "TsOrDsDiff",
    "DateAdd",
    "DateSub",
    "DateDiff",
    "Pivot",
    "Unpivot",
    "Introducer",
    "National",
    "RawString",
    "HexString",
    "BitString",
    "ByteString",
    "UnicodeString",
    "Command",
    "Kwarg",
    "WithinGroup",
    "Filter",
    "IgnoreNulls",
    "RespectNulls",
    "Keep",
    "HavingMax",
)

# 允许的表达式节点（结构/运算符/字面量；不含函数，函数单独按白名单判断）
_ALLOWED_EXPR_TYPES: tuple[type, ...] = _types(
    "Alias",
    "Ordered",
    "Paren",
    "Neg",
    "Add",
    "Sub",
    "Mul",
    "Div",
    "IntDiv",
    "Mod",
    "EQ",
    "NEQ",
    "GT",
    "GTE",
    "LT",
    "LTE",
    "And",
    "Or",
    "Not",
    "In",
    "Between",
    "Is",
    "Like",
    "ILike",
    "Escape",
    "Case",
    "If",
    "Distinct",
    "Identifier",
    "Literal",
    "Boolean",
    "Null",
    "NullSafeEQ",
    "Star",  # 仅在 COUNT(*) 上下文允许，见 _ExpressionChecker
)

# 允许的函数节点（v2：5 聚合 + 10 标量；sqlglot 对 DATE/DATE_FORMAT 有专门的节点类）
_ALLOWED_FUNC_TYPES: tuple[type, ...] = _types(
    "Count",
    "Sum",
    "Avg",
    "Min",
    "Max",
    "Round",
    "Abs",
    "Coalesce",
    "Nullif",
    "TsOrDsToDate",  # DATE(x)
    "TimeToStr",  # DATE_FORMAT(x, fmt)
    "TsOrDsToTimestamp",  # sqlglot 对 DATE/DATE_FORMAT 参数内部包装
    "Year",
    "Month",
    "Quarter",
    "Day",
)

_ALLOWED_AGGREGATES: tuple[type, ...] = _types("Count", "Sum", "Avg", "Min", "Max")

# 顶层 Select 上出现即拒绝（项目一 rejectTopLevelClauses 对应面）
_FORBIDDEN_TOP_ARGS: tuple[str, ...] = (
    "with_",
    "offset",
    "fetch",
    "limit_by",
    "locks",
    "into",
    "qualify",
    "windows",
    "laterals",
    "prewhere",
    "sample",
    "settings",
    "format",
    "options",
    "top",
    "skip",
    "first",
    "exclude",
    "distribute",
    "sort",
    "cluster",
    "hint",
    "match",
)
_ALLOWED_JOIN_KINDS = {"", "INNER"}
_ALLOWED_LEFT_JOIN_KINDS = {"", "OUTER"}

_FORBIDDEN_MESSAGE = safe_feedback("SQL_FEATURE_NOT_ALLOWED")


class _ExpressionChecker:
    """单条 SELECT 的表达式作用域/函数/星号校验。"""

    def __init__(
        self,
        catalog: Catalog,
        qualifier_to_table: dict[str, str],
        tables_used: list[str],
        *,
        allow_aliases: bool,
        select_aliases: set[str],
    ) -> None:
        self.catalog = catalog
        self.qualifier_to_table = qualifier_to_table
        self.tables_used = tables_used
        self.allow_aliases = allow_aliases
        self.select_aliases = select_aliases

    def validate(self, node: exp.Expression | None) -> None:
        if node is None:
            raise _Reject("SQL_PARSE_ERROR", "表达式为空；请检查 SQL 语法。")
        self._walk(node)

    # -- 单列检查（与项目一 ExpressionValidator.visit(Column) 对齐） --
    def _check_column(self, col: exp.Column) -> None:
        if col.args.get("db") or col.args.get("catalog"):
            raise _Reject("SQL_COLUMN_NOT_ALLOWED")
        name = (col.name or "").strip().lower()
        if not name:
            raise _Reject("SQL_COLUMN_NOT_ALLOWED")
        qualifier = (col.table or "").strip().lower()
        if qualifier:
            table = self.qualifier_to_table.get(qualifier)
            if table is None:
                raise _Reject("SQL_COLUMN_NOT_ALLOWED")
            if not self.catalog.is_column_allowed(table, name):
                raise _Reject("SQL_COLUMN_NOT_ALLOWED")
            return
        if self.allow_aliases and name in self.select_aliases:
            return
        hits = [t for t in self.tables_used if self.catalog.is_column_allowed(t, name)]
        if not hits:
            raise _Reject("SQL_COLUMN_NOT_ALLOWED")
        if len(hits) > 1:
            # 未限定列在多表中歧义 → 与项目一一致归入 SQL_COLUMN_NOT_ALLOWED
            raise _Reject("SQL_COLUMN_NOT_ALLOWED")

    def _walk(self, node: exp.Expression) -> None:
        # 1) Star / table.*（项目一：COUNT(*) 允许；SUM(*) / table.* 拒绝）
        if isinstance(node, exp.Star):
            if isinstance(node.parent, exp.Count):
                return
            raise _Reject("SQL_SELECT_STAR_NOT_ALLOWED")
        if isinstance(node, exp.Column):
            if isinstance(node.this, exp.Star):
                raise _Reject("SQL_SELECT_STAR_NOT_ALLOWED")
            self._check_column(node)
            return

        # 2) 语法级禁止节点（CAST/窗口/子查询/EXISTS/XOR/JSON…）
        if _FEATURE_TYPES and isinstance(node, _FEATURE_TYPES):
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")

        # 3) IS TRUE / IS FALSE（项目一 IsBooleanExpression → FEATURE）
        if isinstance(node, exp.Is) and isinstance(node.expression, exp.Boolean):
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")

        # 4) IF()：仅允许作为 CASE 的内部节点（sqlglot 把 CASE WHEN 解析为 Case+If）
        if isinstance(node, exp.If) and not isinstance(node.parent, exp.Case):
            raise _Reject("SQL_FUNCTION_NOT_ALLOWED")

        # 5) DISTINCT：仅允许聚合函数内部（COUNT(DISTINCT col) 等）
        if isinstance(node, exp.Distinct) and not isinstance(node.parent, _ALLOWED_AGGREGATES):
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")

        # 6) 白名单：先认允许的结构/运算符节点（sqlglot 中 And/Or/Case/If 等也是
        #    exp.Func 子类，必须先放行，不能误判为“非白名单函数”），再认函数白名单。
        if type(node) in _ALLOWED_EXPR_TYPES:
            pass
        elif isinstance(node, exp.Func):
            # 非白名单函数统一 SQL_FUNCTION_NOT_ALLOWED（含 NOW/CURDATE/SLEEP…）
            if type(node) not in _ALLOWED_FUNC_TYPES:
                raise _Reject("SQL_FUNCTION_NOT_ALLOWED")
        else:
            # 未识别的表达式节点：保守拒绝（不安全/不在子集）
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")

        for child in node.iter_expressions():
            self._walk(child)


# ---------------------------------------------------------------------------
# 文本级预扫
# ---------------------------------------------------------------------------
def _scan_and_strip(sql: str) -> str:
    """拒绝注释/多语句/未闭合引号；返回去掉末尾单个分号后的 SQL。"""

    length = len(sql)
    quote = ""
    semicolon = -1
    i = 0
    while i < length:
        ch = sql[i]
        if quote:
            if ch == "\\" and quote != "`":
                i += 2
                continue
            if ch == quote:
                if i + 1 < length and sql[i + 1] == quote:
                    i += 2
                    continue
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "#":
            raise _Reject("SQL_FEATURE_NOT_ALLOWED", "SQL 注释（#）不被允许；请移除注释后只保留一条 SELECT。")
        if ch == "-" and i + 1 < length and sql[i + 1] == "-":
            raise _Reject("SQL_FEATURE_NOT_ALLOWED", "SQL 注释（--）不被允许；请移除注释后只保留一条 SELECT。")
        if ch == "/" and i + 1 < length and sql[i + 1] == "*":
            raise _Reject("SQL_FEATURE_NOT_ALLOWED", "SQL 注释（/* */）不被允许；请移除注释后只保留一条 SELECT。")
        # 项目一：&& → DoubleAnd、|| → Concat（JSqlParser）均属 SQL_FEATURE_NOT_ALLOWED。
        # 用 AND / OR 代替；sqlglot 会把 && 归一化成 AND，因此在文本层提前拒绝。
        if ch == "&" and i + 1 < length and sql[i + 1] == "&":
            raise _Reject(
                "SQL_FEATURE_NOT_ALLOWED",
                "运算符 && 不被允许；请改用 AND / OR，并只使用允许的 SQL 子集。",
            )
        if ch == "|" and i + 1 < length and sql[i + 1] == "|":
            raise _Reject(
                "SQL_FEATURE_NOT_ALLOWED",
                "运算符 || 不被允许；请改用 AND / OR，并只使用允许的 SQL 子集。",
            )
        if ch == ";":
            if semicolon >= 0:
                raise _Reject("SQL_NOT_SINGLE_SELECT")
            semicolon = i
        i += 1
    if quote:
        raise _Reject("SQL_PARSE_ERROR", "引号或反引号未闭合，无法解析 SQL。")
    if semicolon >= 0:
        if sql[semicolon + 1 :].strip():
            raise _Reject("SQL_NOT_SINGLE_SELECT")
        sql = sql[:semicolon].strip()
        if not sql:
            raise _Reject("SQL_EMPTY")
    return sql


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def precheck_sql(sql: str | None, catalog: Catalog) -> PrecheckResult:
    """预检模型候选 SQL；返回 ``PrecheckResult``（ok=False 时 reason 为项目一 SQL_*）。"""

    raw = sql.strip() if isinstance(sql, str) else ""
    try:
        return _precheck(raw, catalog)
    except _Reject as exc:
        return PrecheckResult(
            ok=False, reason=exc.reason, sql=raw, message=exc.message
        )


def _reject(reason: str, raw: str, message: str | None = None) -> PrecheckResult:
    return PrecheckResult(
        ok=False, reason=reason, sql=raw, message=message or safe_feedback(reason)
    )


def _precheck(raw: str, catalog: Catalog) -> PrecheckResult:
    # 与项目一一致：先 trim，空 → SQL_EMPTY，长度按 trim 后计
    if not raw:
        return _reject("SQL_EMPTY", raw)
    if len(raw) > MAX_SQL_LENGTH:
        return _reject("SQL_TOO_LONG", raw)

    cleaned = _scan_and_strip(raw)

    try:
        parsed = sqlglot.parse(cleaned, read="mysql", error_level=ErrorLevel.RAISE)
    except Exception:  # noqa: BLE001 - sqlglot 的 ParseError/TokenError 等统一归为解析失败
        return _reject("SQL_PARSE_ERROR", raw)
    statements = [s for s in parsed if s is not None]
    if not statements:
        return _reject("SQL_PARSE_ERROR", raw)
    if len(statements) > 1:
        return _reject("SQL_NOT_SINGLE_SELECT", raw)
    stmt = statements[0]

    # 根节点：UNION/INTERSECT/EXCEPT（集合操作）→ FEATURE；其它非 SELECT → NOT_SINGLE_SELECT
    if isinstance(stmt, _types("Union", "Intersect", "Except")):
        return _reject("SQL_FEATURE_NOT_ALLOWED", raw)
    if isinstance(stmt, _types("Subquery", "Select")) and not isinstance(stmt, exp.Select):
        return _reject("SQL_FEATURE_NOT_ALLOWED", raw)
    if not isinstance(stmt, exp.Select):
        return _reject("SQL_NOT_SINGLE_SELECT", raw)

    try:
        tables_used, output_columns = _validate_select(stmt, catalog)
    except _Reject as exc:
        return PrecheckResult(
            ok=False,
            reason=exc.reason,
            sql=raw,
            message=exc.message,
        )
    return PrecheckResult(
        ok=True,
        reason=None,
        sql=raw,
        message="",
        tables=tables_used,
        output_columns=output_columns,
    )


def _validate_select(stmt: exp.Select, catalog: Catalog) -> tuple[list[str], list[str]]:
    # ---- CTE（WITH）----
    if stmt.args.get("with_"):
        raise _Reject("SQL_FEATURE_NOT_ALLOWED")

    # ---- 顶层不允许的子句 ----
    for arg in _FORBIDDEN_TOP_ARGS:
        if stmt.args.get(arg):
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")
    if stmt.args.get("operation_modifiers"):
        raise _Reject("SQL_FEATURE_NOT_ALLOWED")

    # DISTINCT ON（MySQL 不支持）→ FEATURE
    distinct = stmt.args.get("distinct")
    if isinstance(distinct, exp.Distinct) and distinct.args.get("on"):
        raise _Reject("SQL_FEATURE_NOT_ALLOWED")

    # ORDER BY ... WITH ROLLUP / GROUPING SETS / CUBE → FEATURE
    group = stmt.args.get("group")
    if isinstance(group, exp.Group):
        if group.args.get("rollup") or group.args.get("cube") or group.args.get("grouping_sets"):
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        if group.args.get("all"):
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")

    order = stmt.args.get("order")
    if isinstance(order, exp.Order) and order.args.get("siblings"):
        raise _Reject("SQL_FEATURE_NOT_ALLOWED")

    # ---- FROM 基表 ----
    from_clause = stmt.args.get("from_")
    if from_clause is None or from_clause.this is None:
        # 项目一：没有 FROM 或 FROM 不是白名单表 → SQL_TABLE_NOT_ALLOWED（如 SELECT 1）
        raise _Reject("SQL_TABLE_NOT_ALLOWED")
    if from_clause.args.get("expressions"):
        raise _Reject("SQL_FEATURE_NOT_ALLOWED")

    qualifier_to_table: dict[str, str] = {}
    tables_used: list[str] = []
    from_item = from_clause.this
    if not isinstance(from_item, exp.Table):
        raise _Reject("SQL_FEATURE_NOT_ALLOWED")
    _register_table(from_item, catalog, qualifier_to_table, tables_used)

    joins = stmt.args.get("joins") or []
    join_on_exprs: list[exp.Expression] = []
    for join in joins:
        if not isinstance(join, exp.Join):
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        kind = (join.args.get("kind") or "").strip().upper()
        side = (join.args.get("side") or "").strip().upper()
        method = (join.args.get("method") or "").strip().upper()
        using = join.args.get("using")
        if using:
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        if method:  # NATURAL / ASOF 等
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        if side == "LEFT":
            if kind not in _ALLOWED_LEFT_JOIN_KINDS:
                raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        elif side == "":
            if kind not in _ALLOWED_JOIN_KINDS:
                # CROSS / STRAIGHT_JOIN / SEMI / ANTI / RIGHT / FULL 等
                raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        else:  # RIGHT / FULL / 其它
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        if join.args.get("pivots"):
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        on_expr = join.args.get("on")
        if on_expr is None:
            # 逗号连接 / 缺 ON 的 JOIN → 与项目一一致 FEATURE
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        join_on_exprs.append(on_expr)
        join_item = join.this
        if not isinstance(join_item, exp.Table):
            raise _Reject("SQL_FEATURE_NOT_ALLOWED")
        _register_table(join_item, catalog, qualifier_to_table, tables_used)

    # ---- SELECT 列表 ----
    select_items = stmt.expressions or []
    if not select_items:
        raise _Reject("SQL_FEATURE_NOT_ALLOWED")

    output_names: set[str] = set()
    output_columns: list[str] = []
    select_aliases: set[str] = set()

    for item in select_items:
        if isinstance(item, (exp.Star,)) or (
            isinstance(item, exp.Column) and isinstance(item.this, exp.Star)
        ):
            raise _Reject("SQL_SELECT_STAR_NOT_ALLOWED")
        checker = _ExpressionChecker(
            catalog,
            qualifier_to_table,
            tables_used,
            allow_aliases=False,
            select_aliases=set(),
        )
        checker.validate(item)

        alias = ""
        if isinstance(item, exp.Alias):
            alias = (item.alias or "").strip()
            if not alias:
                raise _Reject("SQL_PARSE_ERROR")
            name = alias
        elif isinstance(item, exp.Column):
            name = (item.name or "").strip()
        else:
            name = item.sql(dialect="mysql")
        if not name or len(name) > 128:
            raise _Reject("SQL_PARSE_ERROR")
        lowered = name.lower()
        if lowered in output_names:
            raise _Reject("SQL_DUPLICATE_COLUMN")
        output_names.add(lowered)
        output_columns.append(name)
        select_aliases.add(lowered)

    def check_expr(expr: exp.Expression | None, *, allow_aliases: bool) -> None:
        _ExpressionChecker(
            catalog,
            qualifier_to_table,
            tables_used,
            allow_aliases=allow_aliases,
            select_aliases=select_aliases,
        ).validate(expr)

    # ---- WHERE（不允许 SELECT 别名）----
    where = stmt.args.get("where")
    if where is not None:
        check_expr(where.this, allow_aliases=False)

    # ---- JOIN ON（不允许 SELECT 别名）----
    for on_expr in join_on_exprs:
        check_expr(on_expr, allow_aliases=False)

    # ---- GROUP BY（允许 SELECT 别名）----
    if isinstance(group, exp.Group):
        for gexpr in group.expressions or []:
            check_expr(gexpr, allow_aliases=True)

    # ---- HAVING ----
    having = stmt.args.get("having")
    if having is not None:
        check_expr(having.this, allow_aliases=True)

    # ---- ORDER BY ----
    if isinstance(order, exp.Order):
        for ordered in order.expressions or []:
            target = ordered.this if isinstance(ordered, exp.Ordered) else ordered
            check_expr(target, allow_aliases=True)

    # ---- LIMIT ----
    limit = stmt.args.get("limit")
    if limit is not None:
        if not isinstance(limit, exp.Limit):
            raise _Reject("SQL_LIMIT_INVALID")
        if limit.args.get("offset") is not None or limit.args.get("limit_options"):
            raise _Reject("SQL_LIMIT_INVALID")
        expr = limit.args.get("expression")
        if not isinstance(expr, exp.Literal) or expr.is_string:
            raise _Reject("SQL_LIMIT_INVALID")
        text = str(expr.this).strip()
        if not re.fullmatch(r"\d+", text):
            raise _Reject("SQL_LIMIT_INVALID")
        value = int(text)
        if value > MAX_SQL_LIMIT:
            raise _Reject("SQL_LIMIT_INVALID")

    return tables_used, output_columns


def _register_table(
    table: exp.Table,
    catalog: Catalog,
    qualifier_to_table: dict[str, str],
    tables_used: list[str],
) -> None:
    """白名单/库名/别名注册；与项目一 registerTable 对齐。"""

    if table.args.get("db") or table.args.get("catalog"):
        raise _Reject("SQL_TABLE_NOT_ALLOWED")
    if table.args.get("pivots") or table.args.get("sample"):
        raise _Reject("SQL_FEATURE_NOT_ALLOWED")
    name = (table.name or "").strip().lower()
    if not name or not catalog.is_table_allowed(name):
        raise _Reject("SQL_TABLE_NOT_ALLOWED")
    alias = (table.alias or "").strip().lower()
    qualifier = alias or name
    if qualifier in qualifier_to_table:
        raise _Reject("SQL_FEATURE_NOT_ALLOWED")
    qualifier_to_table[qualifier] = name
    tables_used.append(name)


__all__ = [
    "MAX_SQL_LENGTH",
    "REWRITABLE_SQL_REASONS",
    "SAFE_MESSAGES",
    "precheck_sql",
    "safe_feedback",
]
