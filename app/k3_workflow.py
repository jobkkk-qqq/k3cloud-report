"""K3Cloud 报表业务逻辑工作流。

从数据字典的表间关系（单据头/分录、多语言表、基础资料引用、外键）推导业务口径，
让 AI 自动完成非日期类业务逻辑判断；只有日期字段口径需要向用户确认。
"""

from . import store

WORKFLOW_RULES = """
## K3Cloud 报表业务逻辑工作流（必须自动执行）
你已内置金蝶云星空报表业务逻辑工作流：根据数据表结构、表间关系和字段命名规律自动推导业务口径，禁止向用户询问除“日期字段”以外的任何问题，也不得把业务口径留空等待用户决定。自动确定的口径必须写入 logic_decisions，供用户在口径确认时查看。

按以下顺序执行：
1. 识别业务主题与标准单据：根据需求中的业务对象（销售订单/销售出库/销售发票/采购订单/采购入库/采购发票/收款/付款/生产/库存等）确定主单据表，优先使用需求直接指向的单据；需求只写“销售金额/销售业绩”且未指定单据时，优先使用已审核、未作废的销售发票或销售出库等业务确认数据，并按所选表字段决定。
2. 识别主表与分录表：单据头表 T_XXX 与分录表 T_XXXENTRY/ENTRY2 必须成对关联（ON 分录.FID = 头表.FID），明细从分录表取数、单据级信息从单据头表取数。
3. 从表间关系推导基础资料关联（内码只用于 JOIN/WHERE）：
   - 物料：FMATERIALID → T_BD_MATERIAL.FMATERIALID（编码取 FNUMBER）+ T_BD_MATERIAL_L.FMATERIALID（FLOCALEID=2052，名称取 FNAME）；
   - 客户：FCUSTID → T_BD_CUSTOMER + T_BD_CUSTOMER_L；供应商：FSUPPLIERID → T_BD_SUPPLIER + T_BD_SUPPLIER_L；
   - 计量单位、仓库、部门、组织、币别、职员等：优先根据表结构中的 F...ID 字段关联对应 T_BD_/T_ORG_ 基础资料表，并同时关联其 _L 多语言表取中文名称。
4. 默认业务口径（需求未特别说明时直接采用，不需要向用户提问）：
   - 单据状态：默认只统计有效单据，即已审核（FDocumentStatus='C'）且未作废（FCancelStatus<>'B'），字段存在时才加；需求明确要求未审核、全部状态时按需求。
   - 作废/关闭/终止：默认排除已作废、已关闭、已终止等无效记录（如 FCancelStatus='B'、FMRPCLOSESTATUS='B'、FMRPTERMINATESTATUS='B' 等，字段存在时才加）。
   - 金额：需求只写“金额/销售额/采购额”时，默认取不含税金额；若表内同时存在本位币与外币字段，默认取本位币；需求明确含税/价税合计/税额/原币时按需求。
   - 数量：默认取基本单位数量（如 FBASEUNITQTY 或对应基本数量字段）；需求明确业务单位/销售单位时按需求。
   - 名称：默认简体中文，多语言表固定过滤 FLOCALEID = 2052。
   - 组织/币别/客户/供应商/物料等范围：需求未指定时不做额外过滤；需求指定时才过滤。
   - 汇总与排序：按需求要求汇总；需求未指定排序时按单据编号、行号 FSEQ 等自然顺序；明细报表保留行号和单据编号。
   - 报表输出：只输出可阅读的编号、名称、数量、金额、日期、状态等；禁止输出任何内码字段，禁止 SELECT *。
5. 唯一需要向用户确认的字段是“日期字段”：
   - 当需求包含年份、月份、日期范围、按时间统计（如“今年”“2018年1月”“本月”“最近30天”“按月份”等），但没有明确写出使用哪个日期字段（如单据日期 FDATE、审核日期 FAUDITDATE、需求日期 FDEMANDDATE 等）时，必须提出一个日期字段选择题，让用户从提供的实际日期字段中选择。
   - 选项必须来自数据字典中实际存在的日期字段，优先列出与业务最相关的单据日期、审核日期、创建日期、需求日期等。
   - 如果需求已经明确写出日期字段，或需求本身不涉及时间条件/日期维度，则不要提出任何问题。
   - 用户已确认日期字段后，禁止重复询问。
6. 所有自动采用的业务口径都要在 plan.logic_decisions 中用简短中文逐条写明（例如“状态口径：已审核且未作废”“金额口径：不含税本位币”）；不要把这些内容变成 questions。
7. MRP/计划/多批次快照表防重复与语义校验（强制）：
   - T_MRP_DEMANDDATA、T_MRP_MATERIALDATA、T_MRP_SUPPLYDATA、T_MRP_EXCEPTIONDATA、T_MRP_COMPUTEDATA、T_MRP_NETADJUSTDATA、T_PLN_PLANORDER、T_PLN_PLBOMENTRY 等表会按计算标识 FCOMPUTEID 保存每次 MRP/计划运算的历史快照，同一业务数据在不同 FCOMPUTEID 下会有多条副本。
   - 禁止把多个 FCOMPUTEID 的同一业务数据同时用于报表。T_MRP_COMPUTEBILL 是运算批次主表，它的批次标识字段是 FID（主键），表里没有 FCOMPUTEID 列；其他 MRP 结果表（T_MRP_DEMANDDATA、T_MRP_MATERIALDATA、T_MRP_SUPPLYDATA 等）通过 FCOMPUTEID = T_MRP_COMPUTEBILL.FID 关联。优先通过 T_MRP_COMPUTEBILL（已完成通常 FSTATUS='3'，按 FCOMPUTEDATE DESC、FID DESC 取最新有效运算批次）确定当前批次；如果报表按历史单据取需求，则在 T_MRP_DEMANDDATA 中针对同一来源单据及分录/同一需求键选择最新一次运算的 FCOMPUTEID（可用 ROW_NUMBER() OVER(PARTITION BY 来源单据+分录+业务键 ORDER BY 运算日期 DESC、FCOMPUTEID DESC)=1），不能让同一需求或同一物料匹配多个批次。
   - 同一 MRP 批次内的 T_MRP_DEMANDDATA、T_MRP_MATERIALDATA、T_MRP_SUPPLYDATA、T_PLN_PLANORDER、T_PLN_PLBOMENTRY 等表相互关联时必须同时带上 FCOMPUTEID（同一批次），不能只按 FMATERIALID/FORGID 关联。
   - 明确区分顶层需求与原材料/子项需求：用 FRELATIONINTERID/FRELATIONENTRYID 或 FSRCINTERID/FSRCENTRYID 直接关联销售订单得到的是该销售订单成品自身的顶层需求，不是原材料需求。禁止把顶层需求的 dd.FMATERIALID 直接命名为“原材料物料编码”或当作原材料。
   - 真正的原材料需求必须来自 BOM 展开/计划订单 BOM 子项（T_PLN_PLANORDER 关联 T_PLN_PLBOMENTRY，且同一 FCOMPUTEID/同一计划订单）或 MRP 子级需求（FPARENTINTERID/FPARENTENTRYID/FPARENTROWID 非空，并能追溯到父需求）。如果成品没有 BOM 或没有计划订单 BOM 子项，原材料需求结果应为 0 行（或按需求保留订单行但原材料字段留空），不得拿成品自身充数。
   - K3Cloud 的字符串空值经常保存为空格 ' ' 而不是 NULL；判断 FPARENTINTERID、FPARENTENTRYID、FPARENTROWID、FRELATIONINTERID 等字段“非空”时，必须写成 NULLIF(LTRIM(RTRIM(字段)), '') IS NOT NULL（或至少 LTRIM(RTRIM(字段)) <> ''），禁止只写 IS NOT NULL 或仅写 <> '' 而漏掉纯空格记录。
   - 语义检查：报表中的“原材料物料编码”原则上不能等于“成品/销售物料编码”（需求明确说明除外）；每条原材料需求都要能追溯到 BOM 子项或子级 MRP 需求。
8. 多行从表必须先聚合再关联（强制）：
   - 一对多表只有在明确需要其明细粒度时才可 JOIN；如果只取汇总值，必须先按父键聚合。例如 T_SAL_ORDERENTRYDELIPLAN 必须按 FENTRYID 汇总 SUM(FBASEDELIREMAINQTY) 得到剩余未出数量后再关联订单分录，禁止直接把多条交货计划 JOIN 到订单行造成行数放大。
   - 多语言表 _L 必须固定过滤 FLOCALEID = 2052；基础资料表按主键/业务内码唯一匹配，保证每个父行最多匹配 1 行。
   - 禁止无意义地 LEFT JOIN 会返回多行的表；正确关联后同一业务主键的行数不应因关联表而增加。
9. 输出 SQL 前自检（强制执行并把关键检查写入 analysis）：
   - 逐个检查 JOIN 的右表按什么键保证唯一匹配；可能返回多条记录的表是否已经用 GROUP BY、子查询聚合或 ROW_NUMBER 去重。
   - 检查是否有多个 FCOMPUTEID/历史快照同时参与 JOIN。
   - 检查结果是否可能出现重复行：如果去掉某几个非关键字段后两行完全相同，说明关联被放大，必须修正后再输出。
   - 检查原材料需求是否来自 BOM/子级需求，而不是销售订单顶层成品需求。
"""


# 常见内码字段 → (基础资料表, 主键列, 中文业务含义)
_BASE_REF_RULES: dict[str, tuple[str, str, str]] = {
    "FMATERIALID": ("T_BD_MATERIAL", "FMATERIALID", "物料"),
    "FCUSTID": ("T_BD_CUSTOMER", "FCUSTID", "客户"),
    "FCUSTOMERID": ("T_BD_CUSTOMER", "FCUSTID", "客户"),
    "FSUPPLIERID": ("T_BD_SUPPLIER", "FSUPPLIERID", "供应商"),
    "FUNITID": ("T_BD_UNIT", "FUNITID", "计量单位"),
    "FBASEUNITID": ("T_BD_UNIT", "FUNITID", "基本计量单位"),
    "FSALEUNITID": ("T_BD_UNIT", "FUNITID", "销售计量单位"),
    "FSTOREUNITID": ("T_BD_UNIT", "FUNITID", "库存计量单位"),
    "FPRICEUNITID": ("T_BD_UNIT", "FUNITID", "计价单位"),
    "FREQUNITID": ("T_BD_UNIT", "FUNITID", "需求单位"),
    "FCONVERTUNITID": ("T_BD_UNIT", "FUNITID", "换算单位"),
    "FSTOCKID": ("T_BD_STOCK", "FSTOCKID", "仓库"),
    "FSTOCKLOCID": ("T_BD_STOCK", "FSTOCKID", "仓库"),
    "FDEPTID": ("T_BD_DEPARTMENT", "FDEPTID", "部门"),
    "FCURRENCYID": ("T_BD_CURRENCY", "FCURRENCYID", "币别"),
    "FORGID": ("T_ORG_ORGANIZATIONS", "FORGID", "组织"),
    "FUSEORGID": ("T_ORG_ORGANIZATIONS", "FORGID", "使用组织"),
    "FSTOCKORGID": ("T_ORG_ORGANIZATIONS", "FORGID", "库存组织"),
    "FSALEORGID": ("T_ORG_ORGANIZATIONS", "FORGID", "销售组织"),
    "FPURCHASEORGID": ("T_ORG_ORGANIZATIONS", "FORGID", "采购组织"),
    "FPRODUCEORGID": ("T_ORG_ORGANIZATIONS", "FORGID", "生产组织"),
    "FSETTLEORGID": ("T_ORG_ORGANIZATIONS", "FORGID", "结算组织"),
    "FPAYORGID": ("T_ORG_ORGANIZATIONS", "FORGID", "付款组织"),
    "FOWNERORGID": ("T_ORG_ORGANIZATIONS", "FORGID", "货主组织"),
}


def _dedupe(items):
    seen = set()
    result = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


_MRP_COMPANIONS = {
    "T_MRP_DEMANDDATA": ["T_MRP_COMPUTEBILL", "T_MRP_MATERIALDATA", "T_PLN_PLANORDER", "T_PLN_PLBOMENTRY"],
    "T_MRP_MATERIALDATA": ["T_MRP_COMPUTEBILL", "T_MRP_DEMANDDATA"],
    "T_PLN_PLANORDER": ["T_PLN_PLBOMENTRY", "T_MRP_COMPUTEBILL"],
    "T_PLN_PLBOMENTRY": ["T_PLN_PLANORDER", "T_MRP_COMPUTEBILL"],
}


def expand_related_tables(db: str, tables: list[str], requirement: str = "", max_tables: int = 24) -> list[str]:
    """需求关联表发现：从头表/分录、基础资料、多语言名称表、MRP/计划业务表扩展出相关表清单。
    仅返回数据字典中真实存在的表，保持核心表优先顺序，并限制总数量避免上下文膨胀。
    """
    from . import metadata

    core = _dedupe([str(t).strip() for t in (tables or []) if str(t).strip()])
    if not core or not db:
        return core
    conn = store._connect()
    try:
        existing_rows = conn.execute(
            "SELECT name FROM meta_tables WHERE db = ?", (db,)
        ).fetchall()
        existing = {r["name"].upper(): r["name"] for r in existing_rows}
        ordered: list[str] = []

        def add(name: str) -> None:
            real = existing.get(str(name or "").upper())
            if not real:
                return
            if real not in ordered and len(ordered) < max_tables:
                ordered.append(real)

        for name in metadata._expand_entry_tables(db, core):
            add(name)

        def get_columns(names: list[str]) -> dict[str, list[str]]:
            if not names:
                return {}
            placeholders = ",".join("?" for _ in names)
            cols: dict[str, list[str]] = {}
            for r in conn.execute(
                f"SELECT table_name, column_name FROM meta_columns "
                f"WHERE db = ? AND table_name IN ({placeholders}) ORDER BY ordinal",
                [db, *names],
            ):
                cols.setdefault(r["table_name"].upper(), []).append(r["column_name"])
            return cols

        req_up = (requirement or "").upper()
        core_upper = {n.upper() for n in ordered}
        # 1) 业务相近表（MRP / 计划订单 / 交货计划）
        for name in list(ordered):
            for companion in _MRP_COMPANIONS.get(name.upper(), []):
                add(companion)
        if any(k in (requirement or "") for k in ("原材料", "MRP", "BOM", "用料清单", "毛需求", "净需求", "子项")):
            for name in ("T_MRP_COMPUTEBILL", "T_MRP_DEMANDDATA", "T_MRP_MATERIALDATA", "T_PLN_PLANORDER", "T_PLN_PLBOMENTRY"):
                add(name)
        if any(k in (requirement or "") for k in ("未完成", "未交付", "未出", "剩余", "交货", "交期", "发货")):
            if "T_SAL_ORDERENTRY" in core_upper:
                add("T_SAL_ORDERENTRYDELIPLAN")

        # 2) 基础资料与多语言名称表（从当前表字段出发迭代扩展一轮）
        for _ in range(2):
            cols = get_columns(ordered)
            for table_upper in list(ordered):
                for col in cols.get(table_upper, []):
                    rule = _BASE_REF_RULES.get(col.upper())
                    if not rule:
                        continue
                    base, _, _ = rule
                    add(base)
                    add(base + "_L")
                if not table_upper.endswith("_L") and table_upper + "_L" in existing:
                    add(table_upper + "_L")
    finally:
        conn.close()
    return ordered


def build_relationship_guide(db: str, tables: list[str], primary_tables: list[str] | None = None) -> str:
    """根据本地数据字典自动推导所选表的业务关系，作为 AI 的业务逻辑上下文。"""
    selected = _dedupe([str(t).strip() for t in (tables or []) if str(t).strip()])
    primary = _dedupe([str(t).strip() for t in (primary_tables or []) if str(t).strip()])
    primary_upper = {t.upper() for t in primary}
    if not selected or not db:
        return ""
    conn = store._connect()
    try:
        table_rows = conn.execute(
            "SELECT name, COALESCE(NULLIF(note, ''), description, '') AS label FROM meta_tables WHERE db = ?",
            (db,),
        ).fetchall()
        all_tables = {r["name"].upper(): {"name": r["name"], "label": r["label"] or ""} for r in table_rows}

        needed: list[str] = []
        core_needed: list[str] = []

        def add_needed(name: str) -> None:
            if name in all_tables and name not in needed:
                needed.append(name)

        def add_core(name: str) -> None:
            if name in all_tables:
                add_needed(name)
                if name not in core_needed:
                    core_needed.append(name)

        primary_list = primary or selected
        for table in primary_list:
            add_core(table.upper())
            up = table.upper()
            for suffix in ("ENTRY3", "ENTRY2", "ENTRY"):
                if up.endswith(suffix) and len(up) > len(suffix):
                    add_core(up[: -len(suffix)])
                    break
            if up.endswith("_L"):
                add_needed(up[:-2])
            else:
                add_needed(up + "_L")
        for table in selected:
            add_needed(table.upper())

        def fetch_columns(targets: list[str]) -> dict[str, list[str]]:
            if not targets:
                return {}
            placeholders = ",".join("?" for _ in targets)
            names = [all_tables[t]["name"] for t in targets]
            rows = conn.execute(
                f"SELECT table_name, column_name FROM meta_columns WHERE db = ? AND table_name IN ({placeholders}) ORDER BY ordinal",
                [db, *names],
            ).fetchall()
            result: dict[str, list[str]] = {}
            for r in rows:
                result.setdefault(r["table_name"].upper(), []).append(r["column_name"])
            return result

        cols = fetch_columns(needed)
        for table_upper in list(needed):
            for col in cols.get(table_upper, []):
                rule = _BASE_REF_RULES.get(col.upper())
                if rule:
                    base, _, _ = rule
                    add_needed(base.upper())
                    add_needed(base.upper() + "_L")
        cols = fetch_columns(needed)

        lines: list[str] = []
        snapshot_tables = [
            all_tables[t]["name"]
            for t in core_needed
            if "FCOMPUTEID" in {c.upper() for c in cols.get(t, [])}
        ]
        if snapshot_tables:
            lines.append(
                "- 多批次快照表（含 FCOMPUTEID，按运算批次保存历史快照）："
                + "、".join(snapshot_tables)
                + "；必须先选定最新有效运算批次，且同批次表之间关联必须带 FCOMPUTEID，禁止跨批次直接 JOIN"
            )
        core_names_upper = {all_tables[t]["name"].upper() for t in core_needed}
        if "T_MRP_DEMANDDATA" in core_names_upper or "T_MRP_COMPUTEBILL" in core_names_upper:
            lines.append(
                "- MRP 运算批次字段：T_MRP_COMPUTEBILL 的批次标识字段是 FID（主键），表中没有 FCOMPUTEID 列；"
                "T_MRP_DEMANDDATA/T_MRP_MATERIALDATA/T_MRP_SUPPLYDATA 等结果表的 FCOMPUTEID 应等于 T_MRP_COMPUTEBILL.FID"
            )
        if "T_MRP_DEMANDDATA" in core_names_upper:
            lines.append(
                "- MRP 顶层需求：通过 FRELATIONINTERID/FRELATIONENTRYID 或 FSRCINTERID/FSRCENTRYID 直接关联销售订单的 "
                "T_MRP_DEMANDDATA 记录是成品自身需求（FPARENTINTERID 为空），不是原材料需求；原材料需求必须来自 BOM 展开、"
                "计划订单 BOM 子项（T_PLN_PLANORDER + T_PLN_PLBOMENTRY）或子级需求（FPARENTINTERID/FPARENTENTRYID 非空，"
                "注意空值可能是空格 ' '，必须用 NULLIF(LTRIM(RTRIM(字段)), '') IS NOT NULL 判断）"
            )
        if "T_SAL_ORDERENTRYDELIPLAN" in core_names_upper:
            lines.append(
                "- 交货计划多行风险：T_SAL_ORDERENTRYDELIPLAN 同一订单分录可能有多条交货计划，"
                "关联订单分录前必须按 FENTRYID 预聚合（如 SUM(FBASEDELIREMAINQTY)）避免行数放大"
            )
        # 1) 数据库实际外键
        if needed:
            placeholders = ",".join("?" for _ in needed)
            names = [all_tables[t]["name"] for t in needed]
            fks = conn.execute(
                f"SELECT table_name, column_name, ref_table, ref_column FROM meta_fks "
                f"WHERE db = ? AND table_name IN ({placeholders})",
                [db, *names],
            ).fetchall()
            for fk in fks:
                lines.append(
                    f"- 外键：{fk['table_name']}.{fk['column_name']} -> {fk['ref_table']}.{fk['ref_column']}"
                )

        # 2) 单据头表与分录表
        for table_upper in needed:
            for suffix in ("ENTRY3", "ENTRY2", "ENTRY"):
                if table_upper.endswith(suffix) and len(table_upper) > len(suffix):
                    header_upper = table_upper[: -len(suffix)]
                    header = all_tables.get(header_upper)
                    if header and table_upper in cols and header_upper in cols:
                        lines.append(
                            f"- 单据头/分录：{header['name']}（头） JOIN {all_tables[table_upper]['name']}（分录）"
                            f" ON {all_tables[table_upper]['name']}.FID = {header['name']}.FID"
                        )
                    break

        # 3) 多语言表关联（使用业务内码列，固定简体中文）
        for table_upper in needed:
            if not table_upper.endswith("_L"):
                continue
            base_upper = table_upper[:-2]
            base = all_tables.get(base_upper)
            lang = all_tables.get(table_upper)
            if not base or not lang:
                continue
            base_cols = cols.get(base_upper, [])
            lang_cols = cols.get(table_upper, [])
            if "FLOCALEID" not in [c.upper() for c in lang_cols]:
                continue
            common_ids = [
                c for c in base_cols
                if c.upper() in {x.upper() for x in lang_cols}
                and c.upper().startswith("F")
                and c.upper().endswith("ID")
                and c.upper() not in ("FID", "FMASTERID")
            ]
            key = common_ids[0] if common_ids else "FID"
            lines.append(
                f"- 多语言名称：{base['name']}.{key} = {lang['name']}.{key} AND {lang['name']}.FLOCALEID = 2052"
                f"（简体中文，名称取 {lang['name']}.FNAME）"
            )

        # 4) 常见基础资料编码/名称关联指引
        added_refs: set[tuple[str, str]] = set()
        for table_upper in core_needed:
            table = all_tables[table_upper]
            for col in cols.get(table_upper, []):
                rule = _BASE_REF_RULES.get(col.upper())
                if not rule:
                    continue
                base_upper, key, meaning = rule
                if table_upper == base_upper:
                    continue
                base = all_tables.get(base_upper)
                if not base:
                    continue
                sig = (col.upper(), base_upper)
                if sig in added_refs:
                    continue
                added_refs.add(sig)
                base_cols = {c.upper() for c in cols.get(base_upper, [])}
                code_hint = "，编码取 FNUMBER" if "FNUMBER" in base_cols else ""
                lang_upper = base_upper + "_L"
                lang = all_tables.get(lang_upper)
                if lang and key in (cols.get(lang_upper) or []):
                    lines.append(
                        f"- 基础资料（{meaning}）：{table['name']}.{col} → {base['name']}.{key}{code_hint}；"
                        f"名称关联 {lang['name']}.{key} AND FLOCALEID = 2052 取 FNAME"
                    )
                else:
                    lines.append(
                        f"- 基础资料（{meaning}）：{table['name']}.{col} → {base['name']}.{key}{code_hint}"
                    )
    finally:
        conn.close()

    if not lines:
        return ""
    return "### 从数据表关系推导的业务逻辑（自动生成）\n" + "\n".join(lines[:80])
