"""K3Cloud 数据字典：从 SQL Server 系统视图采集表/字段/主键/外键，并支持检索与 AI 上下文构造。"""

import hashlib
import re
import threading
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict

import sqlglot
from sqlglot import exp

from . import odbc, store

_WRITE_LOCK = threading.Lock()

_CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")

TABLES_SQL = """
SELECT t.name AS table_name,
       CAST(ep.value AS NVARCHAR(4000)) AS description,
       ISNULL(ps.row_count, 0) AS row_count
FROM sys.tables t
LEFT JOIN sys.extended_properties ep
       ON ep.major_id = t.object_id AND ep.minor_id = 0 AND ep.class = 1 AND ep.name = 'MS_Description'
LEFT JOIN (
    SELECT p.object_id, SUM(p.rows) AS row_count
    FROM sys.partitions p
    WHERE p.index_id IN (0, 1)
    GROUP BY p.object_id
) ps ON ps.object_id = t.object_id
WHERE t.is_ms_shipped = 0
ORDER BY t.name
"""

COLUMNS_SQL = """
SELECT t.name AS table_name,
       c.name AS column_name,
       c.column_id AS ordinal,
       ty.name AS data_type,
       c.max_length,
       c.precision,
       c.scale,
       c.is_nullable AS nullable,
       CAST(ep.value AS NVARCHAR(4000)) AS description,
       CASE WHEN pk.column_id IS NULL THEN 0 ELSE 1 END AS is_pk
FROM sys.columns c
JOIN sys.tables t ON t.object_id = c.object_id
JOIN sys.types ty ON ty.user_type_id = c.user_type_id
LEFT JOIN sys.extended_properties ep
       ON ep.major_id = c.object_id AND ep.minor_id = c.column_id AND ep.class = 1 AND ep.name = 'MS_Description'
LEFT JOIN (
    SELECT ic.object_id, ic.column_id
    FROM sys.indexes i
    JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
    WHERE i.is_primary_key = 1
) pk ON pk.object_id = c.object_id AND pk.column_id = c.column_id
WHERE t.is_ms_shipped = 0
ORDER BY t.name, c.column_id
"""

FKS_SQL = """
SELECT tp.name AS table_name,
       cp.name AS column_name,
       tr.name AS ref_table,
       cr.name AS ref_column
FROM sys.foreign_keys fk
JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id
JOIN sys.tables tp ON tp.object_id = fkc.parent_object_id
JOIN sys.columns cp ON cp.object_id = fkc.parent_object_id AND cp.column_id = fkc.parent_column_id
JOIN sys.tables tr ON tr.object_id = fkc.referenced_object_id
JOIN sys.columns cr ON cr.object_id = fkc.referenced_object_id AND cr.column_id = fkc.referenced_column_id
"""


def source_key(cfg: dict) -> str:
    """账套字典存储键：服务器实例 + 数据库名（规范化为小写），避免不同实例同名库冲突。"""
    server = str((cfg or {}).get("server") or "").strip().lower()
    database = str((cfg or {}).get("database") or "").strip().lower()
    if not database:
        return ""
    return f"{server}|{database}" if server else database


def display_database(key: str) -> str:
    raw = str(key or "")
    return raw.split("|", 1)[1] if "|" in raw else raw


def migrate_legacy_source(server: str, database: str) -> int:
    """将旧版仅按数据库名存储的字典迁移到 server|database 复合键。

    仅在目标复合键尚无字典数据时迁移；返回迁移的表数量（0 表示无需迁移）。
    """
    database = str(database or "").strip()
    key = source_key({"server": server, "database": database})
    if not database or not key or key == database:
        return 0
    with _WRITE_LOCK:
        conn = store._connect()
        try:
            target = conn.execute("SELECT COUNT(*) AS c FROM meta_tables WHERE db = ?", (key,)).fetchone()["c"]
            if target:
                return 0
            legacy_rows = conn.execute(
                "SELECT db FROM meta_tables WHERE db NOT LIKE '%|%' AND db = ? COLLATE NOCASE GROUP BY db",
                (database,),
            ).fetchall()
            if not legacy_rows:
                return 0
            legacy = legacy_rows[0]["db"]
            conn.execute("UPDATE meta_tables SET db = ? WHERE db = ?", (key, legacy))
            conn.execute("UPDATE meta_columns SET db = ? WHERE db = ?", (key, legacy))
            conn.execute("UPDATE meta_fks SET db = ? WHERE db = ?", (key, legacy))
            conn.commit()
            return conn.execute("SELECT COUNT(*) AS c FROM meta_tables WHERE db = ?", (key,)).fetchone()["c"]
        finally:
            conn.close()


def list_sources() -> list[dict]:
    """列出本地已采集字典的所有账套（按最后采集时间倒序）。"""
    conn = store._connect()
    try:
        tables = {
            r["db"]: r
            for r in conn.execute(
                "SELECT db, COUNT(*) AS c, MAX(captured_at) AS u FROM meta_tables GROUP BY db"
            ).fetchall()
        }
        columns = {
            r["db"]: r["c"]
            for r in conn.execute("SELECT db, COUNT(*) AS c FROM meta_columns GROUP BY db").fetchall()
        }
    finally:
        conn.close()
    result: list[dict] = []
    for key, row in tables.items():
        raw = str(key or "")
        if "|" in raw:
            server, database = raw.split("|", 1)
        else:
            server, database = "", raw
        result.append(
            {
                "key": raw,
                "server": server,
                "database": database,
                "table_count": row["c"],
                "column_count": columns.get(key, 0),
                "updated_at": row["u"],
            }
        )
    result.sort(key=lambda item: (item["updated_at"] or "", item["key"]), reverse=True)
    return result


def delete_source(key: str) -> int:
    """清理指定账套的本地数据字典，返回删除的表数量。"""
    if not key:
        return 0
    with _WRITE_LOCK:
        conn = store._connect()
        try:
            count = conn.execute("SELECT COUNT(*) AS c FROM meta_tables WHERE db = ?", (key,)).fetchone()["c"]
            if not count:
                return 0
            conn.execute("DELETE FROM meta_tables WHERE db = ?", (key,))
            conn.execute("DELETE FROM meta_columns WHERE db = ?", (key,))
            conn.execute("DELETE FROM meta_fks WHERE db = ?", (key,))
            conn.commit()
            return count
        finally:
            conn.close()


def format_type(data_type: str, max_length: int, precision: int, scale: int) -> str:
    dt = (data_type or "").lower()
    if dt in ("nvarchar", "nchar"):
        return f"{dt}({max_length // 2 if max_length and max_length > 0 else 'max'})"
    if dt in ("varchar", "char", "varbinary", "binary"):
        return f"{dt}({max_length if max_length and max_length > 0 else 'max'})"
    if dt in ("decimal", "numeric"):
        return f"{dt}({precision},{scale})"
    return dt


# K3Cloud 自带元数据：业务对象与物理表的引用关系、对象中文名、表单字段中文标题
OBJECT_REFS_SQL = "SELECT DISTINCT FOBJECTTYPEID, FTABLENAME FROM T_META_OBJECTTYPEREF"
TABLE_NAMES_SQL = (
    "SELECT R.FTABLENAME, R.FOBJECTTYPEID, L.FNAMEEX AS FNAME "
    "FROM T_META_OBJECTTYPEREF R "
    "JOIN T_META_OBJECTTYPENAMEEX_L L ON L.FENTRYID = R.FOBJECTTYPEID AND L.FLOCALEID = 2052 "
    "UNION "
    "SELECT R.FTABLENAME, R.FOBJECTTYPEID, L.FNAME "
    "FROM T_META_OBJECTTYPEREF R "
    "JOIN T_META_OBJECTTYPE_L L ON L.FID = R.FOBJECTTYPEID AND L.FLOCALEID = 2052 "
    "WHERE L.FNAME IS NOT NULL AND L.FNAME <> ''"
)
OBJECT_XML_SQL = (
    "SELECT FID, CAST(FKERNELXML AS NVARCHAR(MAX)) FROM T_META_OBJECTTYPE "
    "WHERE CAST(FKERNELXML AS NVARCHAR(MAX)) LIKE N'%<FieldName>%'"
)
OBJECT_XML_LANG_SQL = (
    "SELECT FID, CAST(FKERNELXMLLANG AS NVARCHAR(MAX)) FROM T_META_OBJECTTYPE_L "
    "WHERE FLOCALEID = 2052 AND DATALENGTH(FKERNELXMLLANG) > 100"
)

# 通用系统字段的中文说明（优先于表单里可能出现的误标注）
_SYSTEM_FIELD_CAPTIONS = {
    "FID": "内码",
    "FENTRYID": "分录内码",
    "FSEQ": "序号",
    "FMASTERID": "主数据内码",
    "FISDELETE": "是否删除",
}

_TABLE_NAME_PENALTY_WORDS = ("禁止发布", "同步", "过滤", "查询", "查看", "列表", "报表", "打印")


def _has_chinese(text: str) -> bool:
    return bool(text and _CHINESE_RE.search(text))


def _parse_field_captions(xml_text: str) -> dict[str, str]:
    """从 K3Cloud 表单元数据 XML 中提取 字段名 → 中文标题。"""
    if not xml_text or "<FieldName>" not in xml_text:
        return {}
    try:
        root = ET.fromstring(xml_text)
    except (ET.ParseError, ValueError):
        return {}
    result: dict[str, str] = {}
    for node in root.iter():
        field_node = node.find("FieldName")
        if field_node is None or not field_node.text:
            continue
        field = field_node.text.strip().upper()
        if not field or len(field) > 100 or field in result:
            continue
        for name_node in node.findall("Name") + node.findall("Caption"):
            caption = (name_node.text or "").strip()
            if caption and len(caption) <= 50 and _has_chinese(caption):
                result[field] = caption
                break
    return result


def _table_name_score(object_id: str, name: str) -> tuple[int, int]:
    penalty = 0
    if (object_id or "").upper().startswith("CP_"):
        penalty += 4
    if "(" in name or "（" in name:
        penalty += 2
    for word in _TABLE_NAME_PENALTY_WORDS:
        if word in name:
            penalty += 1
    return penalty, len(name)


def enrich_from_k3_meta(cfg: dict) -> dict:
    """从 K3Cloud 自带的元数据表补全表/字段的中文说明（只补空白说明，不覆盖人工标注）。"""
    db = source_key(cfg)
    if not db:
        return {"table_descriptions": 0, "column_descriptions": 0}

    conn = odbc.connect(cfg, timeout=15, readonly=True)
    try:
        conn.timeout = 300
        cur = conn.cursor()

        # K3Cloud 元数据里的表名大小写与 sys.tables 不一致，统一按大写比对
        obj_tables: dict[str, set[str]] = defaultdict(set)
        cur.execute(OBJECT_REFS_SQL)
        for object_id, table_name in cur.fetchall():
            if object_id and table_name:
                obj_tables[object_id].add(table_name.upper())

        table_name_candidates: dict[str, set[tuple[str, str]]] = defaultdict(set)
        cur.execute(TABLE_NAMES_SQL)
        for table_name, object_id, name_ex in cur.fetchall():
            if table_name and name_ex and _has_chinese(name_ex):
                table_name_candidates[table_name.upper()].add((object_id or "", name_ex.strip()))

        per_object: dict[str, dict[str, str]] = {}
        global_counts: dict[str, Counter] = defaultdict(Counter)
        cur.execute(OBJECT_XML_SQL)
        for object_id, xml_text in cur:
            pairs = _parse_field_captions(xml_text or "")
            if not pairs:
                continue
            if object_id in obj_tables:
                per_object[object_id] = pairs
            for field, caption in pairs.items():
                global_counts[field][caption] += 1

        # 简体中文的本地化 XML 优先级更高，覆盖同一对象的基础标题
        cur.execute(OBJECT_XML_LANG_SQL)
        for object_id, xml_text in cur.fetchall():
            pairs = _parse_field_captions(xml_text or "")
            if not pairs:
                continue
            if object_id in obj_tables:
                per_object.setdefault(object_id, {}).update(pairs)
            for field, caption in pairs.items():
                global_counts[field][caption] += 1
    finally:
        conn.close()

    updates: list[tuple[str, str, str, str]] = []
    table_updates: list[tuple[str, str, str]] = []

    with _WRITE_LOCK:
        lconn = store._connect()
        try:
            # 表名统一用大写作为键，值为 (真实表名, {大写字段名: 真实字段名})
            empty_columns: dict[str, tuple[str, dict[str, str]]] = {}
            for r in lconn.execute(
                "SELECT table_name, column_name FROM meta_columns "
                "WHERE db = ? AND (description IS NULL OR description = '')",
                (db,),
            ):
                real_table, columns = empty_columns.setdefault(r["table_name"].upper(), (r["table_name"], {}))
                columns[r["column_name"].upper()] = r["column_name"]

            empty_tables = {
                r["name"].upper(): r["name"]
                for r in lconn.execute(
                    "SELECT name FROM meta_tables WHERE db = ? AND (description IS NULL OR description = '')",
                    (db,),
                )
            }

            def assign(table_upper: str, field_upper: str, caption: str) -> None:
                entry = empty_columns.get(table_upper)
                if not entry:
                    return
                columns = entry[1]
                original = columns.pop(field_upper, None)
                if original is not None:
                    updates.append((caption, db, entry[0], original))

            # 1) 系统字段固定说明
            for table_upper in list(empty_columns):
                for field, caption in _SYSTEM_FIELD_CAPTIONS.items():
                    assign(table_upper, field, caption)

            # 2) 按业务对象精确匹配（基础对象优先，CP_ 定制对象靠后）
            for object_id in sorted(per_object, key=lambda oid: (1 if oid.upper().startswith("CP_") else 0, len(oid))):
                for table_upper in obj_tables.get(object_id, ()):
                    if table_upper not in empty_columns:
                        continue
                    for field, caption in per_object[object_id].items():
                        assign(table_upper, field, caption)

            # 3) 全局高频标题兜底（同名通用字段，如 FBillNo、FQty）
            global_best: dict[str, str] = {}
            for field, counter in global_counts.items():
                if counter:
                    global_best[field] = counter.most_common(1)[0][0]
            for table_upper, (_, columns) in list(empty_columns.items()):
                for field_upper in list(columns):
                    caption = global_best.get(field_upper)
                    if caption:
                        assign(table_upper, field_upper, caption)

            # 4) 表中文名
            for table_upper, candidates in table_name_candidates.items():
                real_table = empty_tables.get(table_upper)
                if not real_table:
                    continue
                _, best_name = min(candidates, key=lambda item: _table_name_score(item[0], item[1]))
                table_updates.append((best_name, db, real_table))

            if updates:
                lconn.executemany(
                    "UPDATE meta_columns SET description = ? "
                    "WHERE db = ? AND table_name = ? AND column_name = ?",
                    updates,
                )
            if table_updates:
                lconn.executemany(
                    "UPDATE meta_tables SET description = ? WHERE db = ? AND name = ?",
                    table_updates,
                )
            lconn.commit()
        finally:
            lconn.close()

    return {"table_descriptions": len(table_updates), "column_descriptions": len(updates)}


def capture_metadata(cfg: dict) -> dict:
    """从目标 K3Cloud 库采集数据字典并写入本地 SQLite。"""
    database = (cfg.get("database") or "").strip()
    db = source_key(cfg)
    if not database or not db:
        raise ValueError("尚未配置数据库实体（DATABASE）")

    conn = odbc.connect(cfg, timeout=10, readonly=True)
    try:
        conn.timeout = 120
        cur = conn.cursor()
        cur.execute(TABLES_SQL)
        tables = [(r[0], r[1], int(r[2] or 0)) for r in cur.fetchall()]
        cur.execute(COLUMNS_SQL)
        columns = cur.fetchall()
        cur.execute(FKS_SQL)
        fks = cur.fetchall()
    finally:
        conn.close()

    captured_at = store.now_text()
    with _WRITE_LOCK:
        conn = store._connect()
        try:
            old_table_notes = {
                r["name"]: r["note"]
                for r in conn.execute("SELECT name, note FROM meta_tables WHERE db = ?", (db,)).fetchall()
                if r["note"]
            }
            old_column_notes = {
                (r["table_name"], r["column_name"]): r["note"]
                for r in conn.execute(
                    "SELECT table_name, column_name, note FROM meta_columns WHERE db = ?", (db,)
                ).fetchall()
                if r["note"]
            }
            conn.execute("DELETE FROM meta_tables WHERE db = ?", (db,))
            conn.execute("DELETE FROM meta_columns WHERE db = ?", (db,))
            conn.execute("DELETE FROM meta_fks WHERE db = ?", (db,))
            conn.executemany(
                "INSERT INTO meta_tables (db, name, description, note, row_count, captured_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(db, name, desc, old_table_notes.get(name), row_count, captured_at) for name, desc, row_count in tables],
            )
            conn.executemany(
                "INSERT INTO meta_columns (db, table_name, column_name, ordinal, data_type, max_length, "
                "precision, scale, nullable, is_pk, description, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        db,
                        r[0],
                        r[1],
                        int(r[2] or 0),
                        r[3],
                        int(r[4]) if r[4] is not None else None,
                        int(r[5]) if r[5] is not None else None,
                        int(r[6]) if r[6] is not None else None,
                        1 if r[7] else 0,
                        int(r[9] or 0),
                        r[8],
                        old_column_notes.get((r[0], r[1])),
                    )
                    for r in columns
                ],
            )
            conn.executemany(
                "INSERT INTO meta_fks (db, table_name, column_name, ref_table, ref_column) VALUES (?, ?, ?, ?, ?)",
                [(db, r[0], r[1], r[2], r[3]) for r in fks],
            )
            conn.commit()
        finally:
            conn.close()

    result = {
        "database": database,
        "source_key": db,
        "table_count": len(tables),
        "column_count": len(columns),
        "captured_at": captured_at,
    }
    try:
        result.update(enrich_from_k3_meta(cfg))
    except Exception as exc:  # 中文说明补全失败不影响基础字典采集
        result["enrich_error"] = str(exc)
    return result


def status(db: str, display_db: str | None = None) -> dict:
    if not db:
        return {"database": "", "table_count": 0, "column_count": 0, "updated_at": None}
    conn = store._connect()
    try:
        t = conn.execute(
            "SELECT COUNT(*) AS c, MAX(captured_at) AS u FROM meta_tables WHERE db = ?", (db,)
        ).fetchone()
        c = conn.execute("SELECT COUNT(*) AS c FROM meta_columns WHERE db = ?", (db,)).fetchone()
    finally:
        conn.close()
    return {
        "database": display_db or display_database(db),
        "table_count": t["c"],
        "column_count": c["c"],
        "updated_at": t["u"],
    }


def all_table_names(db: str) -> list[str]:
    conn = store._connect()
    try:
        rows = conn.execute("SELECT name FROM meta_tables WHERE db = ? ORDER BY name", (db,)).fetchall()
    finally:
        conn.close()
    return [r["name"] for r in rows]


def dictionary_version(db: str) -> str:
    """数据字典版本指纹：字典内容（表/字段/说明/人工标注）变化后指纹随之变化。"""
    conn = store._connect()
    try:
        t = conn.execute(
            "SELECT COUNT(*) AS c, "
            "COALESCE(SUM(LENGTH(COALESCE(note, '')) + LENGTH(COALESCE(description, ''))), 0) AS d, "
            "COALESCE(MAX(captured_at), '') AS m FROM meta_tables WHERE db = ?",
            (db,),
        ).fetchone()
        c = conn.execute(
            "SELECT COUNT(*) AS c, "
            "COALESCE(SUM(LENGTH(COALESCE(note, '')) + LENGTH(COALESCE(description, ''))), 0) AS d "
            "FROM meta_columns WHERE db = ?",
            (db,),
        ).fetchone()
    finally:
        conn.close()
    raw = f"{t['c']}|{t['d']}|{t['m']}|{c['c']}|{c['d']}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def verify_selected_tables(db: str, table_names: list[str]) -> tuple[list[str], list[str]]:
    """核对选出的表是否存在于数据字典且包含字段结构。返回 (可用表, 被剔除的表)。"""
    names = [str(n).strip() for n in (table_names or []) if str(n).strip()]
    if not names:
        return [], []
    placeholders = ",".join("?" for _ in names)
    conn = store._connect()
    try:
        rows = conn.execute(
            f"SELECT t.name, COUNT(c.column_name) AS col_count FROM meta_tables t "
            f"LEFT JOIN meta_columns c ON c.db = t.db AND c.table_name = t.name "
            f"WHERE t.db = ? AND t.name IN ({placeholders}) GROUP BY t.name",
            [db, *names],
        ).fetchall()
    finally:
        conn.close()
    existing = {r["name"].upper(): r["name"] for r in rows if r["col_count"]}
    verified: list[str] = []
    dropped: list[str] = []
    seen: set[str] = set()
    for name in names:
        key = name.upper()
        if key in seen:
            continue
        seen.add(key)
        real = existing.get(key)
        if real:
            verified.append(real)
        else:
            dropped.append(name)
    return verified, dropped


def _is_temp_table_node(table) -> bool:
    """判断表节点是否为 # 会话临时表（sqlglot 会去掉 #，用 temporary 标记识别，## 带 global_ 标记）。"""
    ident = getattr(table, "this", None)
    if not isinstance(ident, exp.Identifier):
        return False
    return bool(ident.args.get("temporary")) and not ident.args.get("global_")


def _collect_script_names(statements: list) -> tuple[set[str], set[str], set[str], bool]:
    cte_names: set[str] = set()
    select_aliases: set[str] = set()
    subquery_aliases: set[str] = set()
    has_temp = False
    for stmt in statements:
        for cte in stmt.find_all(exp.CTE):
            if cte.alias_or_name:
                cte_names.add(cte.alias_or_name.upper())
        for alias in stmt.find_all(exp.Alias):
            if alias.alias:
                select_aliases.add(alias.alias.upper())
        for sub in stmt.find_all(exp.Subquery):
            if sub.alias:
                subquery_aliases.add(sub.alias.upper())
        for table in stmt.find_all(exp.Table):
            if _is_temp_table_node(table):
                has_temp = True
    return cte_names, select_aliases, subquery_aliases, has_temp


def _nearest_select(node):
    parent = getattr(node, "parent", None)
    while parent is not None and not isinstance(parent, exp.Select):
        parent = getattr(parent, "parent", None)
    return parent


def _select_projection_names(expr) -> tuple[set[str], bool]:
    """提取 SELECT / UNION 的输出列名；返回 (列名集合, 是否含无法确定的列如 *)。"""
    if isinstance(expr, exp.Subquery):
        return _select_projection_names(expr.this)
    if isinstance(expr, exp.Union):
        left_cols, left_wild = _select_projection_names(expr.left)
        right_cols, right_wild = _select_projection_names(expr.right)
        return left_cols | right_cols, left_wild or right_wild
    if isinstance(expr, exp.Select):
        names: set[str] = set()
        wildcard = False
        for proj in expr.expressions:
            if isinstance(proj, exp.Star) or (isinstance(proj, exp.Column) and proj.name == "*"):
                wildcard = True
                continue
            name = (proj.alias_or_name or "").strip()
            if name and name != "*":
                names.add(name.upper())
            else:
                wildcard = True
        return names, wildcard
    return set(), True


def _collect_cte_and_temp_schemas(statements: list) -> tuple[dict[str, set[str] | None], dict[str, set[str] | None]]:
    """收集 CTE 输出列与 # 临时表的定义列，用于严格核对字段引用。"""
    cte_schemas: dict[str, set[str] | None] = {}
    temp_schemas: dict[str, set[str] | None] = {}
    for stmt in statements:
        for cte in stmt.find_all(exp.CTE):
            name = (cte.alias_or_name or "").strip().upper()
            if not name:
                continue
            cols, wildcard = _select_projection_names(cte.this)
            cte_schemas[name] = None if wildcard else cols
        if isinstance(stmt, exp.Create):
            schema = stmt.this
            if isinstance(schema, exp.Schema) and isinstance(schema.this, exp.Table) and _is_temp_table_node(schema.this):
                key = (schema.this.name or "").strip().upper()
                cols: set[str] = set()
                for item in schema.expressions:
                    if isinstance(item, exp.ColumnDef) and item.name:
                        cols.add(item.name.upper())
                    elif isinstance(item, exp.Identifier) and item.name:
                        cols.add(item.name.upper())
                temp_schemas[key] = cols
        for sel in stmt.find_all(exp.Select):
            into = sel.args.get("into")
            if not into:
                continue
            into_this = into.this if isinstance(into, exp.Into) else into
            if isinstance(into_this, exp.Table) and _is_temp_table_node(into_this):
                key = (into_this.name or "").strip().upper()
                cols, wildcard = _select_projection_names(sel)
                if key not in temp_schemas:
                    temp_schemas[key] = None if wildcard else cols
                elif temp_schemas[key] is not None and not wildcard:
                    temp_schemas[key] = (temp_schemas[key] or set()) | cols
    return cte_schemas, temp_schemas


def _build_select_scope(sel, cte_schemas, temp_schemas) -> dict[str, tuple[str, str]]:
    """构建一个 SELECT 作用域内的别名 → 来源映射：alias -> (kind, key)。
    kind: real / temp / cte / derived / unknown
    """
    scope: dict[str, tuple[str, str]] = {}
    direct_tables: list[exp.Table] = []
    for table in sel.find_all(exp.Table):
        if _nearest_select(table) is not sel:
            continue
        # SELECT ... INTO #tmp 的目标不是来源表
        into = sel.args.get("into")
        if into:
            into_this = into.this if isinstance(into, exp.Into) else into
            if isinstance(into_this, exp.Table) and table is into_this:
                continue
        direct_tables.append(table)
    for table in direct_tables:
        raw_name = (table.name or "").strip()
        if not raw_name:
            continue
        up_name = raw_name.upper()
        alias = (table.alias or raw_name).strip().upper()
        if _is_temp_table_node(table):
            scope[alias] = ("temp", up_name)
        elif up_name in cte_schemas:
            scope[alias] = ("cte", up_name)
        else:
            scope[alias] = ("real", up_name)
    for sub in sel.find_all(exp.Subquery):
        if _nearest_select(sub) is not sel:
            continue
        alias = (sub.alias or "").strip().upper()
        if not alias:
            continue
        cols, wildcard = _select_projection_names(sub.this)
        scope[alias] = ("derived", "" if wildcard else ",".join(sorted(cols)))
    return scope


def _scope_columns(source: tuple[str, str], cols_by_table: dict[str, set[str]],
                   cte_schemas: dict[str, set[str] | None],
                   temp_schemas: dict[str, set[str] | None]) -> set[str] | None:
    kind, key = source
    if kind == "real":
        return cols_by_table.get(key)
    if kind == "cte":
        return cte_schemas.get(key)
    if kind == "temp":
        return temp_schemas.get(key)
    if kind == "derived":
        if not key:
            return None
        return set(key.split(",")) if key else set()
    return None


def verify_sql_schema(db: str, sql_text: str) -> tuple[list[str], list[str]]:
    """严格核对 SQL/脚本的表、字段引用是否与数据字典及脚本内 # 临时表定义一致。

    按 SELECT 作用域检查字段归属：不能因为另一张被引用的表恰好有同名字段，就放过本表不存在的字段；
    CTE 输出列、SELECT ... INTO 临时表列和 CREATE TABLE #tmp_... 定义列也必须严格存在。
    """
    try:
        statements = [s for s in sqlglot.parse(sql_text, read="tsql") if s is not None]
    except Exception as exc:
        return [f"SQL 语法解析失败: {exc}"], []
    if not statements:
        return ["SQL 为空，无法核对表结构"], []

    cte_schemas, temp_schemas = _collect_cte_and_temp_schemas(statements)

    conn = store._connect()
    try:
        name_map = {
            r["name"].upper(): r["name"]
            for r in conn.execute("SELECT name FROM meta_tables WHERE db = ?", (db,))
        }
        referenced: list[str] = []
        unknown_tables: list[str] = []
        for stmt in statements:
            for table in stmt.find_all(exp.Table):
                raw_name = (table.name or "").strip()
                if not raw_name or _is_temp_table_node(table):
                    continue
                up_name = raw_name.upper()
                if up_name in cte_schemas:
                    continue
                real = name_map.get(up_name)
                if real is None:
                    if raw_name not in unknown_tables:
                        unknown_tables.append(raw_name)
                    continue
                if real not in referenced:
                    referenced.append(real)

        cols_by_table: dict[str, set[str]] = {}
        if referenced:
            placeholders = ",".join("?" for _ in referenced)
            for r in conn.execute(
                f"SELECT table_name, column_name FROM meta_columns "
                f"WHERE db = ? AND table_name IN ({placeholders})",
                [db, *referenced],
            ):
                cols_by_table.setdefault(r["table_name"].upper(), set()).add(r["column_name"].upper())
    finally:
        conn.close()

    issues: list[str] = [f'表 "{t}" 不在数据字典中' for t in unknown_tables]
    unknown_columns: list[str] = []

    def add_issue(label: str) -> None:
        if label not in unknown_columns:
            unknown_columns.append(label)

    # 校验 INSERT INTO #tmp_x (列清单) 的目标列必须是临时表已声明列
    for stmt in statements:
        if not isinstance(stmt, exp.Insert):
            continue
        target = stmt.this
        if isinstance(target, exp.Schema):
            table = target.this
            if isinstance(table, exp.Table) and _is_temp_table_node(table):
                key = (table.name or "").strip().upper()
                schema_cols = temp_schemas.get(key)
                if schema_cols is not None:
                    for col in target.expressions:
                        name = col.name if hasattr(col, "name") else str(col)
                        if name and name.upper() not in schema_cols:
                            add_issue(f"临时表 #{table.name} 没有字段 {name}")

    # 为每个 SELECT 建立作用域链（支持相关子查询引用外层表）
    select_scopes: dict[int, tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]] = {}
    select_children: dict[int, list[exp.Select]] = {}

    for stmt in statements:
        for sel in stmt.find_all(exp.Select):
            scope = _build_select_scope(sel, cte_schemas, temp_schemas)
            select_scopes[id(sel)] = (scope, scope)
            parent_sel = _nearest_select(sel)
            # CTE 内部的 SELECT 不应引用外层主查询；其他子查询保留外层作用域
            is_cte_select = False
            p = getattr(sel, "parent", None)
            while p is not None and not isinstance(p, exp.Select):
                if isinstance(p, exp.CTE):
                    is_cte_select = True
                    break
                p = getattr(p, "parent", None)
            if parent_sel is not None and not is_cte_select:
                select_children.setdefault(id(parent_sel), []).append(sel)

    def parent_select(sel):
        """返回外层 SELECT；CTE 内部查询不允许关联到外层主查询。"""
        parent = getattr(sel, "parent", None)
        while parent is not None and not isinstance(parent, exp.Select):
            if isinstance(parent, exp.CTE):
                return None
            parent = getattr(parent, "parent", None)
        return parent

    def scope_chain(sel) -> list[dict[str, tuple[str, str]]]:
        chain = [select_scopes[id(sel)][0]]
        seen = {id(sel)}
        current = parent_select(sel)
        while current is not None and id(current) in select_scopes and id(current) not in seen:
            seen.add(id(current))
            chain.append(select_scopes[id(current)][0])
            current = parent_select(current)
        return chain

    def resolve_column(col, sel) -> None:
        scope = select_scopes[id(sel)][0]
        col_name = (col.name or "").strip()
        if not col_name or col_name == "*":
            return
        up = col_name.upper()
        qualifier = (col.table or "").strip().upper()

        if qualifier:
            for sc in scope_chain(sel):
                source = sc.get(qualifier)
                if source is None:
                    continue
                cols = _scope_columns(source, cols_by_table, cte_schemas, temp_schemas)
                if cols is not None and up not in cols:
                    kind, key = source
                    if kind == "real":
                        label = f'字段 "{name_map.get(key, key)}.{col_name}" 不在该表的数据字典字段中'
                    elif kind == "temp":
                        label = f'字段 "#{key.lower()}.{col_name}" 不在临时表 #{key.lower()} 的声明字段中'
                    elif kind == "cte":
                        label = f'字段 "{key}.{col_name}" 不在 CTE 的输出列中'
                    else:
                        label = f'字段 "{qualifier}.{col_name}" 不在子查询输出列中'
                    add_issue(label)
                return
            add_issue(f'列 "{qualifier}.{col_name}" 引用了未定义的表别名 "{qualifier}"')
            return

        # 非限定列：使用当前 SELECT 来源表的字段并集；如果存在无法确定字段的来源（* 等）则跳过，避免误报
        current_select_aliases = {
            (proj.alias_or_name or "").strip().upper()
            for proj in sel.expressions
            if isinstance(proj, exp.Alias) and proj.alias
        }
        if up in current_select_aliases:
            return
        for sc in scope_chain(sel):
            if not sc:
                continue
            candidate_cols: set[str] = set()
            has_unknown_source = False
            for source in sc.values():
                cols = _scope_columns(source, cols_by_table, cte_schemas, temp_schemas)
                if cols is None:
                    has_unknown_source = True
                else:
                    candidate_cols |= cols
            if has_unknown_source:
                return
            if candidate_cols:
                if up not in candidate_cols:
                    add_issue(f'字段 "{col_name}" 不在当前查询引用的表/中间表字段中')
                return

    for stmt in statements:
        for sel in stmt.find_all(exp.Select):
            for col in sel.find_all(exp.Column):
                if _nearest_select(col) is not sel:
                    continue
                resolve_column(col, sel)

    issues += unknown_columns
    return issues, referenced


def verify_business_rules(db: str, sql_text: str) -> list[str]:
    """业务规则硬约束校验：多语言表必须过滤 FLOCALEID=2052；分录表必须同时关联对应单据头表。"""
    try:
        statements = [s for s in sqlglot.parse(sql_text, read="tsql") if s is not None]
    except Exception:
        return []
    if not statements:
        return []
    conn = store._connect()
    try:
        rows = conn.execute(
            "SELECT t.name, CASE WHEN EXISTS ("
            "  SELECT 1 FROM meta_columns c WHERE c.db = t.db AND c.table_name = t.name "
            "  AND UPPER(c.column_name) = 'FLOCALEID'"
            ") THEN 1 ELSE 0 END AS has_locale FROM meta_tables t WHERE t.db = ?",
            (db,),
        ).fetchall()
    finally:
        conn.close()
    existing = {r["name"].upper(): r["name"] for r in rows}
    locale_tables = {r["name"].upper() for r in rows if r["has_locale"]}

    refs: list[str] = []
    for stmt in statements:
        for table in stmt.find_all(exp.Table):
            if _is_temp_table_node(table):
                continue
            real = existing.get((table.name or "").strip().upper())
            if real and real not in refs:
                refs.append(real)
    if not refs:
        return []

    issues: list[str] = []
    normalized = re.sub(r"\s+", " ", sql_text).upper()
    has_locale_filter = bool(
        re.search(r"FLOCALEID\s*=\s*2052", normalized)
        or re.search(r"FLOCALEID\s+IN\s*\(\s*2052\b", normalized)
    )
    for ref in refs:
        up = ref.upper()
        if up.endswith("_L") and up in locale_tables and not has_locale_filter:
            issues.append(f'多语言表 "{ref}" 必须过滤 FLOCALEID = 2052（简体中文）')

    ref_upper = {r.upper() for r in refs}
    for ref in refs:
        up = ref.upper()
        for suffix in ("ENTRY2", "ENTRY3", "ENTRY"):
            if up.endswith(suffix) and len(up) > len(suffix):
                header = existing.get(up[: -len(suffix)])
                if header and header.upper() not in ref_upper:
                    issues.append(
                        f'使用分录表 "{ref}" 时必须同时关联单据头表 "{header}"（ON 分录.FID = 头表.FID）'
                    )
                break

    seen: set[str] = set()
    result: list[str] = []
    for item in issues:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


_INTERNAL_ID_RE = re.compile(r"^F[A-Z0-9_]*ID$")


def _is_internal_id_column(name: str) -> bool:
    up = (name or "").strip().strip("[]").upper()
    return bool(up and _INTERNAL_ID_RE.match(up))


def _is_star_expr(node) -> bool:
    if isinstance(node, exp.Star):
        return True
    return isinstance(node, exp.Column) and isinstance(node.this, exp.Star)


def _output_selects(node) -> list:
    """只取最终输出层的 SELECT（UNION 各分支），不进入 CTE/子查询内部。"""
    if isinstance(node, exp.Union):
        return _output_selects(node.this) + _output_selects(node.expression)
    if isinstance(node, exp.Subquery):
        return _output_selects(node.this)
    if isinstance(node, exp.Paren):
        return _output_selects(node.this)
    if isinstance(node, exp.Select):
        return [node]
    return []


def _collect_rendered_columns(node) -> list:
    """收集某个输出列表达式真正用于展示值的字段，忽略窗口分区、聚合计数、子查询条件和 CASE 条件。"""
    if node is None:
        return []
    if isinstance(node, (exp.Window, exp.Select, exp.Subquery)):
        return []
    if isinstance(node, exp.Column):
        return [node]
    if isinstance(node, exp.Count):
        return []
    if isinstance(node, exp.Case):
        cols = []
        for if_node in node.args.get("ifs") or []:
            if if_node is not None:
                cols += _collect_rendered_columns(if_node.args.get("true"))
        cols += _collect_rendered_columns(node.args.get("default"))
        return cols
    if type(node).__name__ == "If":
        return _collect_rendered_columns(node.args.get("true")) + _collect_rendered_columns(node.args.get("false"))
    if isinstance(node, exp.Alias):
        return _collect_rendered_columns(node.this)
    cols = []
    for child in node.iter_expressions():
        cols += _collect_rendered_columns(child)
    return cols


def verify_report_readability(sql_text: str) -> list[str]:
    """检查最终报表输出是否直接展示了内码字段（FID/FENTRYID/FMATERIALID 等）或 SELECT *。"""
    try:
        statements = [s for s in sqlglot.parse(sql_text, read="tsql") if s is not None]
    except Exception:
        return []
    if not statements:
        return []
    selects = _output_selects(statements[-1])
    issues: list[str] = []
    for select in selects:
        for proj in select.expressions:
            inner = proj.this if isinstance(proj, exp.Alias) else proj
            alias = proj.alias_or_name if isinstance(proj, exp.Alias) else ""
            if _is_star_expr(inner):
                issues.append("最终报表输出禁止使用 SELECT *，请逐列输出可阅读字段（编号/名称/数量/金额/日期等）")
                continue
            if alias and _is_internal_id_column(alias):
                issues.append(f'报表输出列别名 "{alias}" 使用了内码命名，请改为中文可阅读列名')
            for col in _collect_rendered_columns(inner):
                if not _is_internal_id_column(col.name):
                    continue
                col_name = f"{col.table}.{col.name}" if col.table else col.name
                target = f' "{alias}"' if alias else f" {col_name}"
                issues.append(
                    f"报表输出列{target} 使用了内码字段 {col_name}；报表中禁止输出内码，"
                    "请改为可阅读的编号或名称（物料/客户/供应商等编码取对应基础资料表的 FNUMBER，"
                    "名称取多语言表的 FNAME；内码只能用于 JOIN 或 WHERE 条件）"
                )
    seen: set[str] = set()
    result: list[str] = []
    for item in issues:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _split_field_tokens(text: str) -> list[str]:
    tokens = [t.strip() for t in re.split(r"[,，、;；\n\r\t]+", text or "") if t.strip()]
    return tokens[:40]


def find_tables_by_fields(db: str, fields_text: str, limit: int = 30) -> dict:
    """按字段清单确定性匹配：找出同时包含所有字段的表（不调用大模型）。

    字段可用英文字段名（不分大小写）或中文说明；支持 "表名.字段名" 形式限定表。
    """
    tokens = _split_field_tokens(fields_text)
    if not tokens:
        raise ValueError("请输入要查找的字段，多个字段用逗号或顿号分隔")

    conn = store._connect()
    try:
        tables = {
            r["name"]: {"name": r["name"], "label": r["label"] or "", "row_count": r["row_count"] or 0}
            for r in conn.execute(
                "SELECT name, COALESCE(NULLIF(note, ''), description, '') AS label, row_count "
                "FROM meta_tables WHERE db = ?",
                (db,),
            ).fetchall()
        }
        token_matches: list[dict[str, list[dict]]] = []
        token_notes: list[dict] = []
        for token in tokens:
            table_hint = None
            name_part = token
            if "." in token:
                maybe_table, maybe_col = token.split(".", 1)
                if maybe_table.strip() and maybe_col.strip():
                    table_hint = maybe_table.strip().upper()
                    name_part = maybe_col.strip()
            col_upper = name_part.upper()
            rows = conn.execute(
                "SELECT table_name, column_name, COALESCE(NULLIF(note, ''), description, '') AS label "
                "FROM meta_columns WHERE db = ? AND ("
                "UPPER(column_name) = ? OR COALESCE(NULLIF(note, ''), description, '') = ?)",
                (db, col_upper, name_part),
            ).fetchall()
            fuzzy = False
            if not rows and (_has_chinese(name_part) or len(name_part) >= 4):
                rows = conn.execute(
                    "SELECT table_name, column_name, COALESCE(NULLIF(note, ''), description, '') AS label "
                    "FROM meta_columns WHERE db = ? AND ("
                    "COALESCE(NULLIF(note, ''), description, '') LIKE ? OR UPPER(column_name) LIKE ?)",
                    (db, f"%{name_part}%", f"%{col_upper}%"),
                ).fetchall()
                fuzzy = bool(rows)
            matched: dict[str, list[dict]] = {}
            for r in rows:
                tname = r["table_name"]
                if table_hint and tname.upper() != table_hint:
                    continue
                if tname not in tables:
                    continue
                matched.setdefault(tname, []).append(
                    {"column_name": r["column_name"], "label": r["label"] or ""}
                )
            token_matches.append(matched)
            token_notes.append({"token": token, "matched_tables": len(matched), "fuzzy": fuzzy})

        all_tables = set(tables)
        for matched in token_matches:
            all_tables &= set(matched)
        ordered = sorted(
            all_tables,
            key=lambda t: (
                -sum(len(m.get(t, [])) for m in token_matches),
                -int(tables[t]["row_count"] or 0),
                t,
            ),
        )
        results = []
        for tname in ordered[:limit]:
            info = tables[tname]
            results.append(
                {
                    "name": tname,
                    "label": info["label"],
                    "row_count": info["row_count"],
                    "matched": [
                        {"token": tokens[i], "columns": token_matches[i][tname]}
                        for i in range(len(tokens))
                    ],
                }
            )
        partial = []
        if not results:
            counts = []
            for tname in tables:
                hit = [tokens[i] for i in range(len(tokens)) if tname in token_matches[i]]
                if hit:
                    counts.append((len(hit), tname, hit))
            counts.sort(key=lambda x: (-x[0], -int(tables[x[1]]["row_count"] or 0), x[1]))
            for cnt, tname, hit in counts[:10]:
                info = tables[tname]
                partial.append(
                    {
                        "name": tname,
                        "label": info["label"],
                        "matched_count": cnt,
                        "total": len(tokens),
                        "matched_tokens": hit,
                        "missing_tokens": [t for t in tokens if t not in hit],
                    }
                )
    finally:
        conn.close()

    return {
        "tokens": tokens,
        "token_notes": token_notes,
        "tables": results,
        "partial": partial,
        "total_tokens": len(tokens),
    }


def list_tables(db: str, q: str = "", limit: int = 300) -> list[dict]:
    sql = (
        "SELECT t.name, COALESCE(NULLIF(t.note, ''), t.description, '') AS label, t.row_count, t.captured_at "
        "FROM meta_tables t WHERE t.db = ?"
    )
    params: list = [db]
    keyword = (q or "").strip()
    if keyword:
        like = f"%{keyword}%"
        sql += (
            " AND (t.name LIKE ? OR IFNULL(t.note, '') LIKE ? OR IFNULL(t.description, '') LIKE ? "
            "OR EXISTS (SELECT 1 FROM meta_columns c WHERE c.db = t.db AND c.table_name = t.name "
            "AND (c.column_name LIKE ? OR IFNULL(c.note, '') LIKE ? OR IFNULL(c.description, '') LIKE ?)))"
        )
        params += [like, like, like, like, like, like]
        sql += (
            " ORDER BY CASE WHEN t.name LIKE ? THEN 0 "
            "WHEN IFNULL(t.note, '') LIKE ? OR IFNULL(t.description, '') LIKE ? THEN 1 ELSE 2 END, "
            "t.row_count DESC, t.name LIMIT ?"
        )
        params += [like, like, like]
    else:
        sql += " ORDER BY t.name LIMIT ?"
    params.append(limit)
    conn = store._connect()
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def table_detail(db: str, table_name: str) -> dict | None:
    conn = store._connect()
    try:
        table = conn.execute(
            "SELECT name, description, note, COALESCE(NULLIF(note, ''), description, '') AS label, "
            "row_count, captured_at FROM meta_tables WHERE db = ? AND name = ?",
            (db, table_name),
        ).fetchone()
        if not table:
            return None
        cols = conn.execute(
            "SELECT column_name, ordinal, data_type, max_length, precision, scale, nullable, is_pk, "
            "description, note, COALESCE(NULLIF(note, ''), description, '') AS label "
            "FROM meta_columns WHERE db = ? AND table_name = ? ORDER BY ordinal",
            (db, table_name),
        ).fetchall()
        fks = conn.execute(
            "SELECT table_name, column_name, ref_table, ref_column FROM meta_fks "
            "WHERE db = ? AND (table_name = ? OR ref_table = ?)",
            (db, table_name, table_name),
        ).fetchall()
    finally:
        conn.close()
    return {
        "name": table["name"],
        "description": table["description"] or "",
        "note": table["note"] or "",
        "label": table["label"],
        "row_count": table["row_count"],
        "captured_at": table["captured_at"],
        "columns": [
            {
                "name": c["column_name"],
                "ordinal": c["ordinal"],
                "type": format_type(c["data_type"], c["max_length"], c["precision"], c["scale"]),
                "nullable": bool(c["nullable"]),
                "is_pk": bool(c["is_pk"]),
                "description": c["description"] or "",
                "note": c["note"] or "",
                "label": c["label"],
            }
            for c in cols
        ],
        "foreign_keys": [dict(f) for f in fks],
    }


def update_table_note(db: str, table_name: str, note: str) -> None:
    conn = store._connect()
    try:
        cur = conn.execute(
            "UPDATE meta_tables SET note = ? WHERE db = ? AND name = ?",
            ((note or "").strip() or None, db, table_name),
        )
        conn.commit()
    finally:
        conn.close()
    if cur.rowcount == 0:
        raise ValueError("表不存在")


def update_column_note(db: str, table_name: str, column_name: str, note: str) -> None:
    conn = store._connect()
    try:
        cur = conn.execute(
            "UPDATE meta_columns SET note = ? WHERE db = ? AND table_name = ? AND column_name = ?",
            ((note or "").strip() or None, db, table_name, column_name),
        )
        conn.commit()
    finally:
        conn.close()
    if cur.rowcount == 0:
        raise ValueError("字段不存在")


def column_label_map(db: str, column_names: list[str]) -> dict[str, str]:
    """按字段名查数据字典中的中文说明，用于结果列的中文标题。"""
    names = [n for n in {str(c).strip() for c in column_names} if n]
    if not names or not db:
        return {}
    placeholders = ",".join("?" for _ in names)
    conn = store._connect()
    try:
        rows = conn.execute(
            f"SELECT column_name, COALESCE(NULLIF(note, ''), description, '') AS label "
            f"FROM meta_columns WHERE db = ? AND column_name IN ({placeholders}) AND "
            f"COALESCE(NULLIF(note, ''), description, '') <> ''",
            [db, *names],
        ).fetchall()
    finally:
        conn.close()
    mapping: dict[str, str] = {}
    for r in rows:
        mapping.setdefault(r["column_name"], r["label"])
    return mapping


# ---------------------------------------------------------------------------
# 给大模型使用的上下文构造
# ---------------------------------------------------------------------------

_CHINESE_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def _tokens(text: str) -> set[str]:
    text = text or ""
    result: set[str] = set()
    for word in re.findall(r"[A-Za-z0-9_]{2,}", text):
        result.add(word.lower())
    for run in _CHINESE_RUN_RE.findall(text):
        if len(run) == 1:
            continue
        for i in range(len(run) - 1):
            result.add(run[i : i + 2])
    return result


def _table_corpus(db: str) -> dict[str, str]:
    """把每张表的名称、说明、字段名、字段说明拼成检索语料。"""
    conn = store._connect()
    try:
        tables = conn.execute(
            "SELECT name, COALESCE(note, '') AS note, COALESCE(description, '') AS description "
            "FROM meta_tables WHERE db = ?",
            (db,),
        ).fetchall()
        corpus: dict[str, list[str]] = defaultdict(list)
        for t in tables:
            corpus[t["name"]].append(f"{t['name']} {t['note']} {t['description']}")
        cols = conn.execute(
            "SELECT table_name, column_name, COALESCE(note, '') AS note, COALESCE(description, '') AS description "
            "FROM meta_columns WHERE db = ? AND (COALESCE(note, '') <> '' OR COALESCE(description, '') <> '')",
            (db,),
        ).fetchall()
        for c in cols:
            corpus.setdefault(c["table_name"], []).append(
                f"{c['column_name']} {c['note']} {c['description']}"
            )
    finally:
        conn.close()
    return {name: " ".join(parts) for name, parts in corpus.items()}


def candidate_tables(db: str, requirement: str, hints: list[str] | None = None, limit: int = 80) -> list[dict]:
    """根据需求关键词打分，返回候选表清单。"""
    conn = store._connect()
    try:
        rows = conn.execute(
            "SELECT name, COALESCE(NULLIF(note, ''), description, '') AS label, row_count "
            "FROM meta_tables WHERE db = ? ORDER BY name",
            (db,),
        ).fetchall()
    finally:
        conn.close()
    all_tables = {r["name"]: dict(r) for r in rows}
    valid_hints = [h for h in (hints or []) if h in all_tables]
    if valid_hints:
        picked = [all_tables[h] for h in valid_hints[:30]]
        for t in picked:
            t["score"] = 0
        return picked

    query_tokens = _tokens(requirement or "")
    corpus = _table_corpus(db)
    scored: list[tuple[int, int, dict]] = []
    for name, info in all_tables.items():
        text = corpus.get(name, name)
        lower_text = text.lower()
        score = 0
        for token in query_tokens:
            if token in lower_text or token in name.lower():
                score += 1
        if score > 0:
            scored.append((score, int(info.get("row_count") or 0), info))
    # 同分时按行数、表名排序，保证每次候选表清单顺序稳定
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]["name"]))
    result = []
    for score, _, info in scored[:limit]:
        info = dict(info)
        info["score"] = score
        result.append(info)
    if not result:
        # 需求词完全没有命中时，给出按名称排序的表清单，让模型自行判断
        result = [dict(t) for t in list(all_tables.values())[:limit]]
        for t in result:
            t["score"] = 0
    return result


def catalog_text(candidates: list[dict], total_tables: int) -> str:
    lines = [f"当前数据库共有 {total_tables} 张表，以下是与需求相关的候选表（表名 | 中文说明 | 行数≈）："]
    for t in candidates:
        label = t.get("label") or "无说明"
        lines.append(f"{t['name']} | {label} | 行数≈{t.get('row_count') or 0}")
    return "\n".join(lines)


def _expand_entry_tables(db: str, names: list[str]) -> list[str]:
    """展开单据头/分录表：头表补齐同族分录表；分录表补齐对应单据头表（硬约束）。"""
    conn = store._connect()
    try:
        existing = {r["name"] for r in conn.execute("SELECT name FROM meta_tables WHERE db = ?", (db,)).fetchall()}
    finally:
        conn.close()
    by_upper = {name.upper(): name for name in existing}
    ordered: list[str] = []
    for name in names:
        if name in existing and name not in ordered:
            ordered.append(name)
    for name in list(ordered):
        for suffix in ("ENTRY", "ENTRY2", "ENTRY3"):
            candidate = f"{name}{suffix}"
            if candidate in existing and candidate not in ordered:
                ordered.append(candidate)
    # 选了分录表时必须带上对应单据头表，并放在分录表前面
    for name in list(ordered):
        up = name.upper()
        for suffix in ("ENTRY2", "ENTRY3", "ENTRY"):
            if up.endswith(suffix) and len(up) > len(suffix):
                header = by_upper.get(up[: -len(suffix)])
                if header and header not in ordered:
                    ordered.insert(ordered.index(name), header)
                break
    return ordered


def date_columns(db: str, tables: list[str]) -> list[dict]:
    """列出所选表中实际存在的日期/时间字段，供需求澄清时让用户选择。"""
    names = [str(t).strip() for t in (tables or []) if str(t).strip()]
    if not names:
        return []
    placeholders = ",".join("?" for _ in names)
    conn = store._connect()
    try:
        rows = conn.execute(
            f"SELECT table_name, column_name, "
            f"COALESCE(NULLIF(note, ''), description, '') AS label "
            f"FROM meta_columns WHERE db = ? AND table_name IN ({placeholders}) "
            f"AND LOWER(data_type) IN ('date','datetime','datetime2','smalldatetime','datetimeoffset') "
            f"ORDER BY table_name, ordinal",
            [db, *names],
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def schema_context(db: str, tables: list[str], max_tables: int = 18) -> tuple[str, list[str]]:
    """把选中表的完整字段结构拼成给大模型看的文本。"""
    expanded = _expand_entry_tables(db, tables)[:max_tables]
    if not expanded:
        return "", []
    conn = store._connect()
    try:
        blocks: list[str] = []
        for table in expanded:
            row = conn.execute(
                "SELECT name, COALESCE(NULLIF(note, ''), description, '') AS label, row_count "
                "FROM meta_tables WHERE db = ? AND name = ?",
                (db, table),
            ).fetchone()
            if not row:
                continue
            cols = conn.execute(
                "SELECT column_name, data_type, max_length, precision, scale, nullable, is_pk, "
                "COALESCE(NULLIF(note, ''), description, '') AS label "
                "FROM meta_columns WHERE db = ? AND table_name = ? ORDER BY ordinal",
                (db, table),
            ).fetchall()
            header = f"### {table}" + (f" — {row['label']}" if row["label"] else "") + f"（行数≈{row['row_count'] or 0}）"
            lines = [header]
            for c in cols:
                col_type = format_type(c["data_type"], c["max_length"], c["precision"], c["scale"])
                flags = []
                if c["is_pk"]:
                    flags.append("PK")
                if not c["nullable"]:
                    flags.append("NOT NULL")
                note = c["label"] or ""
                line = f"- {c['column_name']} {col_type}"
                if flags:
                    line += " " + " ".join(flags)
                if note:
                    line += f" — {note}"
                lines.append(line)
            blocks.append("\n".join(lines))
        placeholders = ",".join("?" for _ in expanded)
        fks = conn.execute(
            f"SELECT table_name, column_name, ref_table, ref_column FROM meta_fks "
            f"WHERE db = ? AND table_name IN ({placeholders})",
            [db, *expanded],
        ).fetchall()
    finally:
        conn.close()
    if fks:
        rel_lines = ["### 外键关系"] + [
            f"- {f['table_name']}.{f['column_name']} -> {f['ref_table']}.{f['ref_column']}" for f in fks
        ]
        blocks.append("\n".join(rel_lines))
    return "\n\n".join(blocks), expanded
