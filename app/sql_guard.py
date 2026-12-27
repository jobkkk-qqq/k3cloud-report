"""SQL 安全校验。

支持两种脚本形态：
1. 单条只读 SELECT 查询；
2. 仅操作会话级临时表（#tmp_ 开头，建在 tempdb）的多步批次脚本：
   CREATE TABLE #tmp_xxx (...) / CREATE INDEX ON #tmp_xxx / INSERT INTO #tmp_xxx SELECT ... /
   SELECT ... INTO #tmp_xxx，最后一条必须是 SELECT 查询。
正式表始终只读，任何对正式表的写入或结构变更都会被拒绝。

临时表规矩（防止中间表与正式表混淆）：
- 只允许单 # 开头的局部临时表，名称必须匹配 #tmp_[A-Za-z0-9_]+；
- 禁止 ## 全局临时表、禁止带库名/schema、禁止引号/方括号写法、禁止目标别名；
- 必须在首次引用之前用 CREATE TABLE / SELECT INTO 声明，且同一批次内名字唯一；
- CREATE TABLE 只允许简单列定义（类型 + NULL/NOT NULL/PRIMARY KEY/UNIQUE/IDENTITY），
  禁止默认值、CHECK、计算列、外键引用、文件组等任何附加属性；
- 所有临时表引用都必须在已声明集合中，避免引用到不存在的“正常表”。
"""

import re

import sqlglot
from sqlglot import exp

MAX_SQL_LENGTH = 20000
MAX_SCRIPT_LENGTH = 60000
MAX_STATEMENTS = 50
SYSTEM_SCHEMAS = {"sys", "information_schema"}
_TEMP_TABLE_RE = re.compile(r"^#tmp_[A-Za-z0-9_]+$")
_MAX_TEMP_NAME_LEN = 68

_FORBIDDEN_NODE_NAMES = [
    "Insert",
    "Update",
    "Delete",
    "Merge",
    "Create",
    "Drop",
    "Alter",
    "TruncateTable",
    "Command",
    "Into",
    "Transaction",
    "Commit",
    "Rollback",
    "Use",
    "Grant",
    "Revoke",
    "Set",
    "Execute",
    "LoadData",
]

_FORBIDDEN_NODE_TYPES = tuple(
    node for name in _FORBIDDEN_NODE_NAMES if (node := getattr(exp, name, None)) is not None
)

_FORBIDDEN_FUNCS = {
    "OPENROWSET",
    "OPENQUERY",
    "OPENDATASOURCE",
    "OPENXML",
    "XP_CMDSHELL",
    "XP_DIRTREE",
    "SP_EXECUTESQL",
    "SP_OACREATE",
    "SP_OAMETHOD",
    "BULK",
    "WAITFOR",
    "SHUTDOWN",
    "DBCC",
}

_SELECT_ROOTS = (
    exp.Select,
    getattr(exp, "SetOperation", exp.Select),
    getattr(exp, "Subquery", exp.Select),
)

_ALLOWED_COLUMN_CONSTRAINTS = tuple(
    cls
    for name in (
        "NotNullColumnConstraint",
        "PrimaryKeyColumnConstraint",
        "UniqueColumnConstraint",
        "GeneratedAsIdentityColumnConstraint",
    )
    if (cls := getattr(exp, name, None)) is not None
)


class SqlGuardError(ValueError):
    pass


def _func_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name or "").upper()
    try:
        return str(node.sql_name() or "").upper()
    except Exception:
        return ""


def _is_temp_table(table) -> bool:
    """是否为会话级局部临时表 #name（sqlglot 会去掉 #，用 temporary 标记识别；## 全局临时表带 global_ 标记）。"""
    if not isinstance(table, exp.Table):
        return False
    ident = table.this
    if not isinstance(ident, exp.Identifier):
        return False
    return bool(ident.args.get("temporary")) and not ident.args.get("global_")


def _table_node(target):
    if isinstance(target, exp.Schema):
        return target.this if isinstance(target.this, exp.Table) else None
    if isinstance(target, exp.Table):
        return target
    return None


def _temp_table_base(table, action: str, *, allow_alias: bool = False) -> str:
    """校验临时表目标/引用，返回规范化的 #tmp_xxx 名称（小写）。"""
    if not isinstance(table, exp.Table):
        raise SqlGuardError(f"{action} 只允许针对 #tmp_ 开头的会话临时表（禁止正式表）")
    if not _is_temp_table(table):
        raise SqlGuardError(
            f"{action} 只允许针对 #tmp_ 开头的局部临时表（如 #tmp_sale），"
            "禁止 ## 全局临时表和正式表"
        )
    if (table.db or "").strip() or (table.catalog or "").strip():
        raise SqlGuardError(f"{action} 的临时表不允许带库名/schema 限定")
    if not allow_alias and table.args.get("alias") is not None:
        raise SqlGuardError(f"{action} 的目标临时表不允许使用别名")
    ident = table.this
    if not isinstance(ident, exp.Identifier) or ident.args.get("quoted"):
        raise SqlGuardError(f"{action} 的临时表名必须直接写 #tmp_xxx，不要加引号或方括号")
    rendered = ident.sql(dialect="tsql").strip()
    if len(rendered) > _MAX_TEMP_NAME_LEN or not _TEMP_TABLE_RE.match(rendered):
        raise SqlGuardError(
            f"{action} 的临时表名不合法: {rendered}；必须以 #tmp_ 开头，仅含字母、数字、下划线（如 #tmp_sale）"
        )
    return rendered.lower()


def _validate_temp_table_target(table, action: str) -> str:
    return _temp_table_base(table, action, allow_alias=False)


def _collect_temp_refs(stmt, action: str, *, exclude=None) -> set:
    """收集语句中引用的所有临时表名，并逐个校验命名规则。"""
    names = set()
    for table in stmt.find_all(exp.Table):
        if exclude is not None and table is exclude:
            continue
        if _is_temp_table(table):
            names.add(_temp_table_base(table, action, allow_alias=True))
    return names


def _ensure_temp_declared(names, declared: set, idx: int) -> None:
    missing = sorted(n for n in names if n not in declared)
    if missing:
        raise SqlGuardError(
            f"第 {idx} 条语句：引用了尚未在本脚本前面创建（或声明顺序之后才创建）的临时表: "
            + "、".join(missing)
        )


def _validate_symbols(stmt, label: str = "") -> None:
    """检查函数、系统表、表提示、序列调用等通用危险成分。"""
    prefix = f"{label}：" if label else ""
    next_value_cls = getattr(exp, "NextValueFor", None)
    if next_value_cls is not None and list(stmt.find_all(next_value_cls)):
        raise SqlGuardError(f"{prefix}禁止调用 NEXT VALUE FOR")
    _validate_hints_with_prefix(stmt, prefix)
    for node in stmt.find_all(exp.Func):
        name = _func_name(node)
        if name in _FORBIDDEN_FUNCS:
            raise SqlGuardError(f"{prefix}检测到禁止调用的函数: {name}")
    for table in stmt.find_all(exp.Table):
        db = (table.db or "").strip().lower()
        catalog = (table.catalog or "").strip().lower()
        if db in SYSTEM_SCHEMAS or catalog in SYSTEM_SCHEMAS:
            raise SqlGuardError(f"{prefix}禁止访问系统视图或系统库")
        name = (table.name or "").strip().lower()
        if name.startswith("xp_") or name.startswith("sp_"):
            raise SqlGuardError(f"{prefix}禁止访问系统存储过程: {name}")


def _validate_hints_with_prefix(stmt, prefix: str) -> None:
    hint_cls = getattr(exp, "WithTableHint", None)
    if hint_cls is None:
        return
    for hint in stmt.find_all(hint_cls):
        for var in hint.find_all(exp.Var):
            name = (var.name or "").upper()
            if name != "NOLOCK":
                raise SqlGuardError(f"{prefix}表提示只允许 WITH (NOLOCK)，禁止: {name}")


def _validate_readonly_select(stmt, *, allow_temp_into: bool = False) -> None:
    if not isinstance(stmt, _SELECT_ROOTS):
        raise SqlGuardError("只允许执行 SELECT 查询")

    for node in stmt.find_all(_FORBIDDEN_NODE_TYPES + (exp.Command,)):
        if isinstance(node, exp.Into):
            target = node.this
            temp_ok = (
                isinstance(target, exp.Table)
                and _is_temp_table(target)
                and bool(node.args.get("temporary"))
            )
            if not (allow_temp_into and temp_ok):
                raise SqlGuardError("只允许 SELECT ... INTO #tmp_ 临时表（写入正式表被禁止）")
            _temp_table_base(target, "SELECT INTO", allow_alias=False)
            continue
        raise SqlGuardError(f"检测到禁止的语句成分: {type(node).__name__}")

    _validate_symbols(stmt)


def validate_sql(sql: str) -> str:
    """校验单条只读 SELECT 是否安全可执行，通过时返回去掉末尾分号的 SQL 文本。"""
    text = (sql or "").strip()
    if not text:
        raise SqlGuardError("SQL 不能为空")
    if len(text) > MAX_SQL_LENGTH:
        raise SqlGuardError(f"SQL 长度超过限制（{MAX_SQL_LENGTH} 字符）")

    try:
        statements = [s for s in sqlglot.parse(text, read="tsql") if s is not None]
    except Exception as exc:
        raise SqlGuardError(f"SQL 语法解析失败: {exc}") from exc

    if not statements:
        raise SqlGuardError("SQL 不能为空")
    if len(statements) != 1:
        raise SqlGuardError("只允许执行单条查询语句")

    _validate_readonly_select(statements[0], allow_temp_into=False)
    return text.rstrip(";").strip()


def _validate_create(stmt: exp.Create, idx: int) -> str | None:
    """校验 CREATE 语句，返回新建临时表名（CREATE INDEX 返回 None）。"""
    prefix = f"第 {idx} 条语句"
    kind = str(stmt.args.get("kind") or "").upper()
    if kind == "TABLE":
        if stmt.args.get("exists"):
            raise SqlGuardError(f"{prefix}：临时表 CREATE TABLE 不支持 IF NOT EXISTS")
        if not isinstance(stmt.this, exp.Schema):
            raise SqlGuardError(f"{prefix}：CREATE TABLE 语法不受支持")
        table = _table_node(stmt.this)
        name = _validate_temp_table_target(table, f"{prefix} CREATE TABLE")
        reference_cls = getattr(exp, "Reference", None)
        foreign_key_cls = getattr(exp, "ForeignKey", None)
        if (reference_cls and list(stmt.find_all(reference_cls))) or (
            foreign_key_cls and list(stmt.find_all(foreign_key_cls))
        ):
            raise SqlGuardError(f"{prefix}：临时表定义中禁止外键/引用其他表")
        props = stmt.args.get("properties")
        for prop in list(props.expressions) if props is not None else []:
            if not isinstance(prop, exp.TemporaryProperty):
                raise SqlGuardError(
                    f"{prefix}：临时表定义不允许附加属性 {type(prop).__name__}（如文件组、ON 子句）"
                )
        tables = list(stmt.find_all(exp.Table))
        if len(tables) != 1:
            raise SqlGuardError(f"{prefix}：临时表定义不允许引用其他表")
        if list(stmt.find_all(exp.Select)) or list(stmt.find_all(exp.Command)):
            raise SqlGuardError(f"{prefix}：临时表定义不允许包含查询或命令")
        if not stmt.this.expressions:
            raise SqlGuardError(f"{prefix}：临时表定义必须至少包含一个列")
        for item in stmt.this.expressions:
            if isinstance(item, exp.ColumnDef):
                if not isinstance(item.args.get("kind"), exp.DataType):
                    raise SqlGuardError(f"{prefix}：临时表列定义只能是简单数据类型: {item.sql(dialect='tsql')}")
                for constraint in item.args.get("constraints") or []:
                    constraint_kind = constraint.args.get("kind") if isinstance(constraint, exp.ColumnConstraint) else constraint
                    if not isinstance(constraint_kind, _ALLOWED_COLUMN_CONSTRAINTS):
                        raise SqlGuardError(
                            f"{prefix}：临时表列定义只允许 NULL/NOT NULL/PRIMARY KEY/UNIQUE/IDENTITY，"
                            f"禁止 {constraint.sql(dialect='tsql')}"
                        )
            elif isinstance(item, exp.PrimaryKey):
                continue
            else:
                raise SqlGuardError(
                    f"{prefix}：临时表定义只允许简单列定义和主键，禁止 {type(item).__name__}"
                )
        _validate_symbols(stmt, prefix)
        return name
    if "INDEX" in kind:
        if stmt.args.get("properties") is not None:
            raise SqlGuardError(f"{prefix}：CREATE INDEX 不允许附加存储属性/文件组")
        if stmt.args.get("where") is not None:
            raise SqlGuardError(f"{prefix}：CREATE INDEX 不允许带筛选条件（WHERE）")
        index_node = stmt.this
        params = index_node.args.get("params") if isinstance(index_node, exp.Index) else None
        if params is not None:
            if params.args.get("where") is not None:
                raise SqlGuardError(f"{prefix}：CREATE INDEX 不允许带筛选条件（WHERE）")
            if params.args.get("on") is not None:
                raise SqlGuardError(f"{prefix}：CREATE INDEX 不允许指定文件组/ON 子句")
            for key in ("with", "storage", "partition_by"):
                if params.args.get(key):
                    raise SqlGuardError(f"{prefix}：CREATE INDEX 不允许附加存储属性（{key}）")
        tables = list(stmt.find_all(exp.Table))
        if not tables:
            raise SqlGuardError(f"{prefix}：CREATE INDEX 缺少目标表")
        for table in tables:
            _validate_temp_table_target(table, f"{prefix} CREATE INDEX")
        if list(stmt.find_all(exp.Select)) or list(stmt.find_all(exp.Command)):
            raise SqlGuardError(f"{prefix}：索引定义不允许包含查询或命令")
        _validate_symbols(stmt, prefix)
        return None
    raise SqlGuardError(
        f"{prefix}不允许执行 CREATE {kind or ''}（只允许创建 #tmp_ 临时表及其索引）"
    )


def _validate_insert(stmt: exp.Insert, idx: int) -> str:
    prefix = f"第 {idx} 条语句"
    if stmt.args.get("returning") is not None:
        raise SqlGuardError(f"{prefix}：禁止使用 OUTPUT 子句")
    returning_cls = getattr(exp, "Returning", None)
    if returning_cls is not None and list(stmt.find_all(returning_cls)):
        raise SqlGuardError(f"{prefix}：禁止使用 OUTPUT 子句")
    for key in ("conflict", "overwrite", "ignore", "alternative"):
        if stmt.args.get(key):
            raise SqlGuardError(f"{prefix}：INSERT 语法不受支持")
    target = _table_node(stmt.this)
    if target is None:
        raise SqlGuardError(f"{prefix}：INSERT 目标不受支持")
    target_name = _validate_temp_table_target(target, f"{prefix} INSERT")

    expr = stmt.expression
    if expr is None:
        raise SqlGuardError(f"{prefix}：INSERT 缺少数据来源")
    if isinstance(expr, _SELECT_ROOTS):
        _validate_readonly_select(expr, allow_temp_into=False)
    elif isinstance(expr, exp.Values):
        pass
    else:
        raise SqlGuardError(f"{prefix}：INSERT 的来源只允许 SELECT 或 VALUES")

    with_clause = stmt.args.get("with_")
    if with_clause is not None:
        for cte in with_clause.expressions:
            inner = getattr(cte, "this", None)
            if isinstance(inner, _SELECT_ROOTS):
                _validate_readonly_select(inner, allow_temp_into=False)

    for node in stmt.find_all(exp.Command):
        raise SqlGuardError(f"{prefix}：检测到禁止的语句成分: {type(node).__name__}")
    _validate_symbols(stmt, prefix)
    return target_name


def validate_script(sql: str) -> str:
    """校验报表脚本：单条只读 SELECT，或仅操作 #tmp_ 会话临时表的多步批次（最后一条必须是 SELECT）。"""
    text = (sql or "").strip()
    if not text:
        raise SqlGuardError("SQL 不能为空")
    if len(text) > MAX_SCRIPT_LENGTH:
        raise SqlGuardError(f"SQL 长度超过限制（{MAX_SCRIPT_LENGTH} 字符）")

    try:
        statements = [s for s in sqlglot.parse(text, read="tsql") if s is not None]
    except Exception as exc:
        raise SqlGuardError(f"SQL 语法解析失败: {exc}") from exc

    if not statements:
        raise SqlGuardError("SQL 不能为空")
    if len(statements) > MAX_STATEMENTS:
        raise SqlGuardError(f"脚本语句数超过限制（最多 {MAX_STATEMENTS} 条）")

    total = len(statements)
    declared_temps = set()
    for idx, stmt in enumerate(statements, 1):
        is_last = idx == total
        prefix = f"第 {idx} 条语句"
        if isinstance(stmt, _SELECT_ROOTS):
            into_nodes = list(stmt.find_all(exp.Into))
            if into_nodes:
                if is_last:
                    raise SqlGuardError(f"{prefix}：最后一条 SELECT 不能是 SELECT ... INTO，必须直接返回查询结果")
                if len(into_nodes) != 1:
                    raise SqlGuardError(f"{prefix}：中间 SELECT 只允许一个 INTO #tmp_ 目标")
                node = into_nodes[0]
                target = node.this
                temp_ok = (
                    isinstance(target, exp.Table)
                    and _is_temp_table(target)
                    and bool(node.args.get("temporary"))
                )
                if not temp_ok:
                    raise SqlGuardError(f"{prefix}：SELECT INTO 只允许写入 #tmp_ 临时表（禁止写入正式表）")
                target_name = _validate_temp_table_target(target, f"{prefix} SELECT INTO")
                refs = _collect_temp_refs(stmt, f"{prefix} 查询", exclude=target)
                _ensure_temp_declared(refs, declared_temps, idx)
                _validate_readonly_select(stmt, allow_temp_into=True)
                if target_name in declared_temps:
                    raise SqlGuardError(
                        f"{prefix}：临时表 {target_name} 重复创建（同一批次内临时表名必须唯一）"
                    )
                declared_temps.add(target_name)
            else:
                if not is_last:
                    raise SqlGuardError(
                        f"{prefix}：批次中只有最后一条语句可以是 SELECT"
                        "（中间步骤可用 SELECT ... INTO #tmp_ 临时表物化数据）"
                    )
                refs = _collect_temp_refs(stmt, f"{prefix} 查询")
                _ensure_temp_declared(refs, declared_temps, idx)
                _validate_readonly_select(stmt, allow_temp_into=False)
        elif isinstance(stmt, exp.Create):
            target_name = _validate_create(stmt, idx)
            if target_name is not None:
                if target_name in declared_temps:
                    raise SqlGuardError(
                        f"{prefix}：临时表 {target_name} 重复创建（同一批次内临时表名必须唯一）"
                    )
                declared_temps.add(target_name)
            else:
                refs = _collect_temp_refs(stmt, f"{prefix} CREATE INDEX")
                _ensure_temp_declared(refs, declared_temps, idx)
        elif isinstance(stmt, exp.Insert):
            target_name = _validate_insert(stmt, idx)
            if target_name not in declared_temps:
                raise SqlGuardError(
                    f"{prefix}：INSERT 的目标临时表 {target_name} 尚未在本脚本前面创建"
                )
            target_table = _table_node(stmt.this)
            refs = _collect_temp_refs(stmt, f"{prefix} INSERT", exclude=target_table)
            _ensure_temp_declared(refs, declared_temps, idx)
        else:
            raise SqlGuardError(
                f"{prefix}不允许执行（{type(stmt).__name__}）：只允许 SELECT，"
                "以及针对 #tmp_ 临时表的 CREATE TABLE / CREATE INDEX / INSERT INTO"
            )

    if not isinstance(statements[-1], _SELECT_ROOTS):
        raise SqlGuardError("脚本最后一条语句必须是 SELECT 查询")
    if len(statements) > 1 and not declared_temps:
        raise SqlGuardError("多语句批次必须至少创建一个 #tmp_ 临时表")
    return text.rstrip(";").strip()
