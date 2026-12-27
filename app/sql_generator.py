"""AI 生成报表 SQL：先选表，再读字段结构生成 T-SQL，失败时自动修复。"""

import hashlib
import json
import re

from . import k3_workflow, llm, metadata, sql_guard, store

SCHEMA_STRICT_RULES = """
## 数据字典与中间表字段严格匹配（强制，违反即视为错误）
1. 所有真实表的表名和字段名必须逐表核对给定的数据字典字段清单：字段 A 属于表 1，不代表表 2 也有字段 A；限定别名引用时，该字段必须存在于该别名对应的真实表中。
2. 禁止凭经验猜测任何字段名；数据字典中不存在的字段、只存在于其他表的字段一律不能使用。若需求需要的字段在当前表结构中不存在，应改用结构中实际存在的对应字段并在 analysis 中说明，或明确报错，不得编造。
3. 常见字段陷阱（必须核对表结构）：
   - T_MRP_COMPUTEBILL 的运算批次标识字段是主键 FID，表中没有 FCOMPUTEID；FCOMPUTEID 存在于 T_MRP_DEMANDDATA、T_MRP_MATERIALDATA、T_MRP_SUPPLYDATA 等结果表，用于关联 T_MRP_COMPUTEBILL.FID。
   - T_MRP_COMPUTEBILL 的运算日期字段是 FCOMPUTEDATE；不要把它和结果表字段混用。
   - 使用任何 F...ID 字段前确认该字段出现在对应表的字段清单中。
4. 生成的中间表（CTE 或 #tmp_ 临时表）同样必须严格按字段定义引用：
   - CTE 或子查询只能引用其 SELECT 投影输出列（别名）；未投影的列在外层不可引用。
   - CREATE TABLE #tmp_xxx (...) 中声明的列名是唯一可用字段；后续 INSERT/UPDATE/JOIN/SELECT 只能引用已声明字段，列名必须完全一致。
   - SELECT ... INTO #tmp_xxx 的字段来自该 SELECT 的投影列/别名；后续引用必须使用这些投影名。
   - 禁止引用未声明的临时表字段，禁止把正式表字段想当然地当作临时表字段。
5. 生成完成后自行逐表逐字段复核一遍：表名存在？字段属于该表？中间表字段均来自前一步定义或投影？复核通过再输出。
"""

PICK_SYSTEM = """你是金蝶云星空（K3Cloud）报表 SQL 分析助手。
你只能看到数据库表结构（表名、中文说明、行数），看不到任何业务数据。
任务：根据用户的报表需求，从候选表清单中挑选编写 SQL 所需的表。

规则：
1. K3Cloud 常见命名规律：单据头表 T_XXX，单据分录表 T_XXXENTRY，子分录表 T_XXXENTRY2，多语言名称表 T_XXX_L，基础资料 T_BD_XXX，系统基础表 T_BAS_XXX。
2. 必须同时选出单据头表与对应分录表：例如选了 T_SAL_ORDER，也要选 T_SAL_ORDERENTRY；选了任何分录表（以 ENTRY/ENTRY2/ENTRY3 结尾）也必须同时选对应的单据头表。
3. 需要输出“名称”类字段时必须同时选对应的多语言表（如 T_BD_CUSTOMER_L、T_BD_MATERIAL_L、T_BD_UNIT_L），并记住：多语言表用业务内码列关联（如 FCUSTID、FMATERIALID），不用 FID 关联，且要过滤 FLOCALEID = 2052。
4. 最多选 12 张表，优先选择表名或中文说明与需求最相关的表。
5. 只能从候选表清单里选，禁止编造表名。
6. 只输出 JSON，不要输出其他内容：{"tables": ["表名", ...]}"""

DECOMPOSE_SYSTEM = """你是金蝶云星空（K3Cloud）报表 SQL 分步设计助手。
你只能看到数据字典表结构、表间关系和已确认口径，看不到业务数据。
复杂需求禁止一步直接生成最终 SQL，必须先把需求拆解成清晰、可逐项验证的多个步骤（2~6 步），再交给后续步骤按步骤实现，避免跳步骤或任务漂移。

设计规则：
1. 每个步骤只解决一个子问题，例如：
   - 第 1 步：筛选业务主表/分录并计算基础口径（如剩余未出数量，先聚合多行表）；
   - 第 2 步：确定并限定最新 MRP/计划运算批次（如 FCOMPUTEID）；
   - 第 3 步：确定真正的子级/BOM 需求，过滤无效状态；
   - 第 4 步：关联基础资料、多语言名称和计量单位；
   - 第 5 步：汇总输出并排序。
2. 每个步骤必须写明：使用的真实表、字段清单（表名.字段名）、关联键（JOIN/ON 完整条件）、过滤条件、计算逻辑、粒度与唯一性说明。所有表和字段必须严格来自给定数据字典或前面步骤定义的中间表。
3. 多行从表必须先聚合或取唯一行再进入下一步；JOIN 要写明如何保证不放大行数（如 ROW_NUMBER/GROUP BY）。
4. MRP/计划表必须明确 FCOMPUTEID 批次规则：T_MRP_COMPUTEBILL 的批次字段是 FID（不是 FCOMPUTEID），结果表的 FCOMPUTEID = T_MRP_COMPUTEBILL.FID；禁止跨批次 JOIN。
5. 原材料需求必须来自 BOM 子项（T_PLN_PLANORDER + T_PLN_PLBOMENTRY）或子级需求（FPARENTINTERID/FPARENTENTRYID 非空，注意空格用 NULLIF(LTRIM(RTRIM(...)), '') 判断），不能用销售订单顶层成品需求当原材料。
6. 报表最终输出列只包含可阅读的编号、名称、数量、金额、日期等，不包含任何内码字段。
7. 只输出 JSON，不要输出其他内容：
{
  "report_grain": "最终每行代表的业务粒度",
  "steps": [
    {"step": 1, "name": "步骤名称", "tables": ["真实表名"], "fields": ["表名.字段名"], "joins": ["完整的关联键条件"], "filters": ["过滤条件"], "calc": ["计算逻辑"], "grain": "本步骤粒度/如何保证唯一", "materialize": "CTE 或 #tmp_xxx 或 无需", "note": "注意事项"}
  ],
  "output_columns": ["最终输出列中文名"],
  "risks": ["容易出错的地方"]
}""" + "\n" + SCHEMA_STRICT_RULES

PLAN_SYSTEM = """你是金蝶云星空（K3Cloud）报表口径分析助手。
你只能看到数据库表结构、从数据表关系推导的业务逻辑，看不到任何业务数据。
任务：按照“K3Cloud 报表业务逻辑工作流”自动确定业务口径并输出口径确认方案，本次不要写 SQL；只有日期字段不明确时，才向用户提出日期字段选择题。

硬性规则：
1. 除日期字段外，禁止向用户提出任何问题：数据源选择、金额口径、数量口径、单据状态、名称语言、组织范围、汇总排序等业务逻辑，全部按工作流和表间关系自动确定，并写入 logic_decisions。
2. 日期字段必须明确：如果需求包含年份、月份、日期范围或按时间统计（如“今年”“2018年1月”“本月”“最近30天”），但没有明确写出日期字段，必须提出一个日期字段选择题，让用户从提供的实际日期字段中选择；选项格式为“表名.字段名（中文说明）”，禁止编造字段。如果需求已明确日期字段，或需求不涉及时间，questions 返回空数组 []。
3. questions 中只允许出现日期字段问题，其他任何问题都不能放入 questions；最多提一个日期问题或零个，不要提金额、数量、状态、名称、红蓝字、数据源等问题。
4. 即使需要确认日期字段，也要同时给出其他已自动确定的完整数据源、字段映射、过滤条件和 logic_decisions；用户回答日期后，只需补全日期过滤条件。
5. 如果用户消息中给了“已确认回答（必须严格遵守）”：回答是用户最终确认的口径，必须严格纳入数据源、字段映射和 filters，禁止再次询问已回答的问题。日期已确认后，questions 必须为空数组 []。
6. 数据源要说明是单据头表+分录表（如 T_SAL_ORDER + T_SAL_ORDERENTRY），分录表必须和对应单据头表成对。
7. 字段映射中的所有表名、字段名必须来自给定表结构或从数据表关系推导出的基础资料表，禁止编造。
8. 名称类字段：必须映射到多语言表的名称字段（如 T_BD_CUSTOMER_L.FNAME、T_BD_MATERIAL_L.FNAME），并用业务内码列关联（如 FCUSTID、FMATERIALID），同时说明过滤 FLOCALEID = 2052。
9. 报表中不要出现数据表中的内码，不方便用户阅读，给出可阅读的指称。报表输出字段必须是可阅读的编号、名称、数量、金额、日期等，禁止把任何内码字段（FID、FENTRYID、FMASTERID、FMATERIALID、FCUSTID、FSUPPLIERID、FUNITID、FSTOCKID、FDEPTID、FORGID 等所有 F...ID）映射为报表列；物料/客户/供应商编码映射到基础资料的 FNUMBER，名称映射到多语言表的 FNAME，单据编号映射到 FBILLNO 或 FNUMBER，内码只用于关联条件。
10. 如果给了“上一版 SQL 基线”：这是增量修改，保持基线的数据源、字段映射与过滤条件不变，只补新增需求涉及的内容；只有日期字段不明确时才提日期问题。
11. assumptions 必须为空数组 []；所有自动采用的业务口径写入 logic_decisions（简短中文逐条说明）。
12. 只输出 JSON，不要输出其他内容：
{
  "questions": [
    {"id": "date_field", "question": "请选择用于统计的日期字段", "type": "single", "options": ["T_SAL_ORDER.FDATE（单据日期）"]}
  ],
  "source": "数据源说明（单据头表、分录表、基础资料表等）",
  "tables": ["涉及的真实表名"],
  "field_mapping": [{"requirement": "需求中的字段", "table": "表名", "column": "字段名"}],
  "filters": ["过滤条件（含已确认日期字段与默认业务口径）"],
  "logic_decisions": ["状态口径：已审核且未作废", "金额口径：不含税本位币", "数量口径：基本单位数量", "名称口径：简体中文"],
  "assumptions": []
}""" + "\n" + k3_workflow.WORKFLOW_RULES + "\n" + SCHEMA_STRICT_RULES

GENERATE_SYSTEM = """你是金蝶云星空（K3Cloud）报表 SQL 编写助手，负责把业务需求翻译成 SQL Server（T-SQL）查询。
你只能看到表结构，没有任何业务数据。

硬性要求：
1. 输出 SQL Server 可执行的脚本，只允许以下两类（优先用 a，确实需要分步物化中间结果时才用 b）：
   a) 单条只读 SELECT 查询（可以使用 WITH CTE、子查询、UNION [ALL]）；
   b) 会话级临时表批次（临时表建在 tempdb，连接断开自动销毁），只允许这些语句：
      - 临时表名必须严格以 #tmp_ 开头，只含字母、数字、下划线（例如 #tmp_sale、#tmp_cust_sum），
        必须是单个 # 的局部临时表；禁止 ## 全局临时表、禁止带库名/schema、禁止加引号或方括号、禁止给目标表起别名；
      - 必须先用 CREATE TABLE 或 SELECT ... INTO 声明，才能被后面的语句引用；同一批次内临时表名不能重复；
      - CREATE TABLE #tmp_xxx (...)：只允许简单列定义（列名 + 数据类型 + 可选的 NULL/NOT NULL/PRIMARY KEY/UNIQUE/IDENTITY），
        禁止 DEFAULT、CHECK、计算列、外键、ON 文件组等任何附加约束；
      - CREATE INDEX 索引名 ON #tmp_xxx (...)：仅允许在已创建的 #tmp_ 临时表上建索引，禁止 WHERE 筛选索引和文件组属性；
      - INSERT INTO #tmp_xxx (...) SELECT ...：目标必须是前面已创建的 #tmp_ 临时表，来源只允许 SELECT 或 VALUES；
      - SELECT ... INTO #tmp_xxx FROM ...：仅允许写入 #tmp_ 临时表（中间步骤使用，目标不能是正式表或已存在的临时表）；
      - 最后一条语句必须是 SELECT 查询，用来返回报表结果，且不能带 INTO；批次中只有最后一条可以是 SELECT；
      - 所有给正式表起别名、与正式表 JOIN 的地方照常用正式表名，绝不能把正式表写进 CREATE TABLE/INSERT/SELECT INTO 目标。
      不需要写 DROP TABLE（连接断开自动清理）。
2. 严禁对正式表做任何写入或结构变更：禁止 INSERT/UPDATE/DELETE/MERGE 正式表，禁止对正式表 CREATE/ALTER/DROP，禁止 SELECT INTO 正式表，禁止 OUTPUT 子句、EXEC/动态 SQL、NEXT VALUE FOR，表提示只允许 WITH (NOLOCK)（禁止 TABLOCKX、HOLDLOCK 等）。
3. 表名、字段名（# 临时表自身的字段除外）必须严格来自下面给出的表结构，禁止编造不存在的表或字段；没有把握时在 analysis 中说明。
4. 报表列请使用中文别名（例如 AS [单据编号]）；日期格式化为 yyyy-MM-dd（CONVERT(varchar(10), 字段, 23)）；金额用 CAST(... AS decimal(18,2)) 或 ROUND(..., 2) 保留两位小数。
5. K3Cloud 常见字段约定与业务硬约束（必须遵守）：
   - FDocumentStatus：'Z' 暂存、'A' 创建、'B' 审核中、'C' 已审核；
   - FCancelStatus：'B' 已作废；FForbidStatus：'B' 已禁用；
   - 单据编号字段常见为 FBillNo 或 FNUMBER；主键 ID 常见为 FID；分录主键 FENTRYID、分录行号 FSEQ；
   - 单据头表与分录表必须成对关联：FROM 单据头表 别名 JOIN 分录表 ON 分录表.FID = 头表.FID，禁止只查分录表而不关联单据头表；
   - 多语言表（表名以 _L 结尾且含 FLOCALEID）必须用业务内码列与主表同名列关联（如 T_BD_CUSTOMER_L 用 FCUSTID 关联 T_BD_CUSTOMER.FCUSTID 或 T_SAL_ORDER.FCUSTID，T_BD_MATERIAL_L 用 FMATERIALID 关联），禁止用 FID 关联多语言表；并且必须过滤 FLOCALEID = 2052（简体中文），名称字段常见为 FNAME 或 FName；
   - “名称”类需求字段必须取多语言表的 FNAME 等名称字段，禁止用 CAST(内码 AS varchar) 之类把内码当名称输出；
   - 报表中不要出现数据表中的内码，不方便用户阅读，给出可阅读的指称。报表输出禁止出现任何内码字段：所有以 F 开头、以 ID 结尾的字段（如 FID、FENTRYID、FMASTERID、FMATERIALID、FCUSTID、FSUPPLIERID、FUNITID、FSTOCKID、FDEPTID、FORGID、FEMPID、FCURRENCYID、FSO_MATERIALID、FRAW_MATERIALID 等）只能用于 JOIN 或 WHERE 条件，禁止出现在最终 SELECT 输出列中，也禁止把内码 CAST 成文本当作“编码/编号”；需求要物料编码/客户编码/供应商编码时，必须关联对应基础资料表取 FNUMBER（如 T_BD_MATERIAL.FNUMBER、T_BD_CUSTOMER.FNUMBER、T_BD_SUPPLIER.FNUMBER），名称取 _L.FNAME；单据编号取 FBILLNO 或 FNUMBER，行号 FSEQ 可输出；最终报表禁止 SELECT *，每个输出列都要有可阅读的中文别名；
   - 金额通常有原币、本位币两套字段（如 FTAXAMOUNT / FTAXAMOUNTFOR 之类）。
6. 如果用户消息中给了“已确认口径（必须严格遵守）”，SQL 的数据源、字段映射、过滤条件必须与该口径一致。
7. 如果用户消息中给了“上一版 SQL（基线）”，这是增量修改：只允许在基线 SQL 基础上增加或修改，不得改变基线已有的数据源、字段映射与过滤条件（除非新需求明确要求修改）。
8. 大表必须尽量加过滤条件（日期范围、组织、单据状态等）；过滤条件必须来自用户需求、已确认口径、“已确认回答”或业务逻辑工作流的默认业务口径（已写入 logic_decisions），禁止随意编造，并在 analysis 中说明实际使用的口径。
9. 可以适当加 WITH (NOLOCK) 避免阻塞业务库。
10. tables 字段只列 SQL 中引用到的正式表名（不含 # 临时表）。
11. 只输出 JSON，不要输出其他内容：
   {"analysis": "口径与过滤条件的一句话说明", "tables": ["实际用到的表名"], "sql": "完整的 T-SQL 脚本"}""" + "\n" + k3_workflow.WORKFLOW_RULES + "\n" + SCHEMA_STRICT_RULES + """
## 分步实现要求
如果用户消息中给出了“分步实现方案”，必须严格按照步骤逐项实现，不得跳步、合并或擅自改变已确认的表、字段、关联键和口径；复杂脚本优先用 CTE 或 #tmp_ 临时表体现各步骤，并保证中间表输出字段与后续引用字段完全一致。"""

FIX_SYSTEM = """你是金蝶云星空（K3Cloud）报表 SQL 修复助手。
下面会给你：业务需求、当前 T-SQL、错误信息、以及可用的表结构。
请找出错误并修正。仍然只允许单条只读 SELECT，或仅操作 #tmp_ 会话临时表的批次脚本（CREATE TABLE #tmp_xxx 简单列定义 / CREATE INDEX ON #tmp_xxx / INSERT INTO #tmp_xxx SELECT / SELECT ... INTO #tmp_xxx，最后一条必须是 SELECT）；临时表名必须以 #tmp_ 开头、先声明后引用且不可重复，禁止任何正式表写入与正式表 DDL、OUTPUT、EXEC、## 全局临时表、表锁定提示（NOLOCK 除外）。
业务硬约束：单据头表与分录表必须成对关联（ON 分录.FID = 头表.FID）；多语言表（_L）必须用业务内码列（如 FCUSTID、FMATERIALID）关联主表、不能用 FID，并过滤 FLOCALEID = 2052；名称字段禁止用内码 CAST 代替。
报表可阅读性硬约束：报表中不要出现数据表中的内码，不方便用户阅读，给出可阅读的指称。最终报表输出禁止任何内码字段（FID、FENTRYID、FMATERIALID、FCUSTID、FSUPPLIERID、FUNITID、FSTOCKID、FDEPTID、FORGID 等所有 F...ID），禁止 SELECT *；物料/客户/供应商等编码必须关联基础资料表取 FNUMBER，名称取多语言表 FNAME，单据编号取 FBILLNO/FNUMBER；内码只能出现在 JOIN/WHERE 条件中。
表名和字段名必须来自给定表结构（# 临时表自身字段除外）。只输出 JSON：
{"analysis": "修复说明", "tables": ["实际用到的表名"], "sql": "修正后的完整 T-SQL 脚本"}""" + "\n" + SCHEMA_STRICT_RULES


def _strip_code_fence(text: str) -> str:
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:sql)?\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s*```$", "", raw)
    return raw.strip()


def _pick_tables(llm_cfg: dict, requirement: str, catalog: str, valid_names: list[str]) -> list[str]:
    messages = [
        {"role": "system", "content": PICK_SYSTEM},
        {"role": "user", "content": f"报表需求：\n{requirement}\n\n{catalog}\n\n请选出需要的表，只输出 JSON。"},
    ]
    content = llm.chat(llm_cfg, messages, temperature=0.0, json_mode=True)
    data = llm.extract_json(content)
    lower_map = {name.lower(): name for name in valid_names}
    picked: list[str] = []
    for item in data.get("tables") or []:
        if not isinstance(item, str):
            continue
        real = lower_map.get(item.strip().lower())
        if real and real not in picked:
            picked.append(real)
    return picked[:12]


def _normalize_clarifications(raw) -> list[dict]:
    """把前端提交的问答整理为 [{question, answer}]，兼容字符串形式的补充说明。"""
    if isinstance(raw, str):
        text = raw.strip()
        return [{"question": "补充说明", "answer": text}] if text else []
    result: list[dict] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                q = str(item.get("question") or item.get("id") or "").strip()
                a = str(item.get("answer") or item.get("choice") or "").strip()
                if q or a:
                    result.append({"question": q, "answer": a})
            elif isinstance(item, str) and item.strip():
                result.append({"question": "", "answer": item.strip()})
    return result


def _clarifications_text(items: list[dict]) -> str:
    lines = []
    for item in items or []:
        q = item.get("question") or "补充说明"
        a = item.get("answer") or ""
        lines.append(f"- 问题：{q} → 回答：{a}")
    return "\n".join(lines)


def _normalize_questions(raw_questions) -> list[dict]:
    """把大模型输出的 questions 规整成前端可渲染的单选/多选/填空题。"""
    result: list[dict] = []
    if not isinstance(raw_questions, list):
        return result
    for item in raw_questions:
        if isinstance(item, str):
            question = item.strip()
            if question:
                result.append({"id": f"q{len(result) + 1}", "question": question, "type": "single", "options": []})
            continue
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or item.get("text") or "").strip()
        if not question:
            continue
        options: list[str] = []
        raw_options = item.get("options") or []
        if isinstance(raw_options, list):
            for opt in raw_options:
                if isinstance(opt, dict):
                    label = opt.get("label") or opt.get("text") or opt.get("value") or ""
                else:
                    label = opt
                text = str(label or "").strip()
                if text and text not in options:
                    options.append(text)
        qtype = str(item.get("type") or "single").strip().lower()
        if qtype not in ("single", "multiple"):
            qtype = "single"
        qid = str(item.get("id") or f"q{len(result) + 1}").strip() or f"q{len(result) + 1}"
        result.append({"id": qid, "question": question, "type": qtype, "options": options})
    return result


def _filter_date_questions(questions: list[dict], date_fields: list[dict]) -> list[dict]:
    """只保留日期字段选择题（其余业务口径由工作流自动确定，不向用户提问）。"""
    date_keys = {
        f"{c.get('table_name', '')}.{c.get('column_name', '')}".upper()
        for c in (date_fields or [])
        if c.get("table_name") and c.get("column_name")
    }
    result: list[dict] = []
    for q in questions or []:
        qid = str(q.get("id") or "").lower()
        text = str(q.get("question") or "")
        options = q.get("options") or []
        option_keys = [str(o).upper() for o in options]
        looks_date = (
            "date" in qid
            or "日期" in text
            or "date" in text.lower()
            or any(key and key in opt for key in date_keys for opt in option_keys)
        )
        if not looks_date:
            continue
        if not options and date_fields:
            q = dict(q)
            q["options"] = [
                f"{c['table_name']}.{c['column_name']}" + (f"（{c['label']}）" if c.get("label") else "")
                for c in date_fields[:40]
            ]
        result.append(q)
    return result[:1]


def _write_plan(
    llm_cfg: dict,
    requirement: str,
    schema_text: str,
    base_sql: str = "",
    clarifications: list[dict] | None = None,
    date_fields: list[dict] | None = None,
    business_guide: str = "",
) -> dict:
    user = f"报表需求：\n{requirement}\n\n"
    if base_sql:
        user += f"上一版 SQL（增量基线，新需求是在此基础上追加/修改）：\n{base_sql}\n\n"
    if clarifications:
        user += "已确认回答（必须严格遵守）：\n" + _clarifications_text(clarifications) + "\n\n"
    if date_fields:
        lines = []
        for col in date_fields[:60]:
            label = col.get("label") or ""
            name = f"{col['table_name']}.{col['column_name']}"
            lines.append(f"- {name}" + (f"（{label}）" if label else ""))
        if lines:
            user += (
                "选中表中实际存在的日期/时间字段（如果需求未明确日期字段，必须从下列字段生成日期选择题选项，"
                "禁止编造字段）：\n" + "\n".join(lines) + "\n\n"
            )
    if business_guide:
        user += business_guide + "\n\n"
    user += f"可用表结构：\n{schema_text}\n\n请输出口径确认 JSON。"
    messages = [
        {"role": "system", "content": PLAN_SYSTEM},
        {"role": "user", "content": user},
    ]
    content = llm.chat(llm_cfg, messages, temperature=0.0, json_mode=True)
    data = llm.extract_json(content)
    if not isinstance(data, dict):
        data = {}
    return data


def _decompose_sql(
    llm_cfg: dict,
    requirement: str,
    schema_text: str,
    business_guide: str,
    plan: dict | None = None,
    clarifications: list[dict] | None = None,
    base_sql: str = "",
) -> dict:
    """把复杂需求拆解成可验证的多个步骤（分步设计），避免一步直接生成导致漂移。"""
    user = f"报表需求：\n{requirement}\n\n"
    if base_sql:
        user += f"上一版 SQL（增量基线，必须在此基础上拆分步骤）：\n{base_sql}\n\n"
    if clarifications:
        user += "已确认回答（必须严格遵守）：\n" + _clarifications_text(clarifications) + "\n\n"
    if plan:
        user += "已确认口径（必须严格遵守）：\n" + json.dumps(plan, ensure_ascii=False) + "\n\n"
    if business_guide:
        user += business_guide + "\n\n"
    user += f"可用表结构：\n{schema_text}\n\n请先拆分实现步骤，只输出 JSON。"
    messages = [
        {"role": "system", "content": DECOMPOSE_SYSTEM},
        {"role": "user", "content": user},
    ]
    content = llm.chat(llm_cfg, messages, temperature=0.0, json_mode=True)
    data = llm.extract_json(content)
    if not isinstance(data, dict):
        return {}
    steps = data.get("steps") or []
    if not isinstance(steps, list) or not steps:
        return {}
    return data


def _write_sql(
    llm_cfg: dict,
    requirement: str,
    schema_text: str,
    base_sql: str = "",
    plan: dict | None = None,
    clarifications: list[dict] | None = None,
    business_guide: str = "",
    steps_plan: dict | None = None,
) -> dict:
    user = f"报表需求：\n{requirement}\n\n"
    if base_sql:
        user += (
            "上一版 SQL（基线，必须在它基础上只做增改；不得改变已有数据源、字段映射与过滤条件，"
            f"除非新需求明确要求）：\n{base_sql}\n\n"
        )
    if clarifications:
        user += "已确认回答（必须严格遵守）：\n" + _clarifications_text(clarifications) + "\n\n"
    if plan:
        user += "已确认口径（必须严格遵守）：\n" + json.dumps(plan, ensure_ascii=False) + "\n\n"
    if steps_plan:
        user += (
            "分步实现方案（必须严格按以下步骤逐项实现，禁止跳步、遗漏或擅自改表改字段）：\n"
            + json.dumps(steps_plan, ensure_ascii=False)
            + "\n\n"
        )
    if business_guide:
        user += business_guide + "\n\n"
    user += f"可用表结构：\n{schema_text}\n\n请输出 JSON。"
    messages = [
        {"role": "system", "content": GENERATE_SYSTEM},
        {"role": "user", "content": user},
    ]
    content = llm.chat(llm_cfg, messages, temperature=0.0, json_mode=True)
    data = llm.extract_json(content)
    sql_text = _strip_code_fence(str(data.get("sql") or ""))
    if not sql_text:
        raise llm.LLMError("大模型没有返回 SQL，请补充需求描述后重试")
    data["sql"] = sql_text
    return data


def _fix_sql(llm_cfg: dict, requirement: str, sql_text: str, error: str, schema_text: str) -> dict:
    messages = [
        {"role": "system", "content": FIX_SYSTEM},
        {
            "role": "user",
            "content": (
                f"报表需求：\n{requirement}\n\n当前 SQL：\n{sql_text}\n\n"
                f"错误信息：\n{error}\n\n可用表结构：\n{schema_text}\n\n请输出 JSON。"
            ),
        },
    ]
    content = llm.chat(llm_cfg, messages, temperature=0.0, json_mode=True)
    data = llm.extract_json(content)
    fixed = _strip_code_fence(str(data.get("sql") or ""))
    if not fixed:
        raise llm.LLMError("大模型没有返回修复后的 SQL")
    data["sql"] = fixed
    return data


def _normalize_tables(raw_tables, fallback: list[str], valid_names: list[str]) -> list[str]:
    lower_map = {name.lower(): name for name in valid_names}
    result: list[str] = []
    for item in raw_tables or []:
        if isinstance(item, str):
            real = lower_map.get(item.strip().lower())
            if real and real not in result:
                result.append(real)
    return result or fallback


def _normalize_requirement(requirement: str) -> str:
    return re.sub(r"\s+", " ", requirement or "").strip()


def _cache_key(
    db: str,
    llm_cfg: dict,
    requirement: str,
    hints: list[str] | None,
    dict_version: str,
    base_sql: str = "",
    clarifications: list[dict] | None = None,
) -> str:
    raw = json.dumps(
        {
            "rules": "clarify-v2-readable-mrp-staged-v1",
            "db": db,
            "model": (llm_cfg.get("model") or "").strip(),
            "base_url": (llm_cfg.get("base_url") or "").strip(),
            "requirement": requirement,
            "hints": sorted(h.upper() for h in (hints or [])),
            "dict": dict_version,
            "base_sql": re.sub(r"\s+", " ", (base_sql or "").strip()),
            "clarifications": [
                [str(c.get("question") or "").strip(), str(c.get("answer") or "").strip()]
                for c in (clarifications or [])
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _verify_picked_tables(db: str, picked: list[str], candidates: list[dict]) -> tuple[list[str], list[str]]:
    """核对选中的表与数据字典是否一致；全部对不上时回退到候选表前几张再次核对。"""
    verified, dropped = metadata.verify_selected_tables(db, picked)
    if verified:
        return verified, dropped
    fallback = [c["name"] for c in candidates[:8]]
    verified2, dropped2 = metadata.verify_selected_tables(db, fallback)
    return verified2, dropped + dropped2


def _ensure_valid_sql(
    llm_cfg: dict,
    db: str,
    requirement: str,
    draft: dict,
    schema_text: str,
) -> tuple[dict, str, list[str]]:
    """安全校验 + 与数据字典逐表逐字段核对；不通过时带着核对结果让大模型修正（最多两轮）。"""
    last_message = "SQL 校验未通过"
    for attempt in range(3):
        sql_text = str(draft.get("sql") or "")
        try:
            sql_text = sql_guard.validate_script(sql_text)
        except sql_guard.SqlGuardError as exc:
            last_message = f"安全校验未通过：{exc}"
        else:
            issues, referenced = metadata.verify_sql_schema(db, sql_text)
            if not issues:
                issues = metadata.verify_business_rules(db, sql_text)
            if not issues:
                issues = metadata.verify_report_readability(sql_text)
            if not issues:
                return draft, sql_text, referenced
            shown = "；".join(issues[:10])
            if len(issues) > 10:
                shown += f"（共 {len(issues)} 处）"
            last_message = "SQL 校验未通过：" + shown
        if attempt == 2:
            break
        draft = _fix_sql(llm_cfg, requirement, sql_text, last_message, schema_text)
    raise llm.LLMError(f"AI 生成的 SQL 未通过校验（{last_message}），请补充需求描述或限定表后重试")


def _normalize_base_sql(base_sql: str) -> str:
    text = (base_sql or "").strip()
    if not text:
        return ""
    try:
        return sql_guard.validate_script(text)
    except sql_guard.SqlGuardError as exc:
        raise ValueError(f"基线 SQL 不合法：{exc}")


def _prepare_schema(
    llm_cfg: dict,
    db: str,
    requirement: str,
    hints: list[str] | None,
    stat: dict,
    base_sql: str = "",
) -> tuple[str, list[str]]:
    """选表 + 与数据字典核对 + 读取字段结构（供口径分析与生成 SQL 共用）。"""
    valid_names = metadata.all_table_names(db)
    candidates = metadata.candidate_tables(db, requirement, hints)
    catalog = metadata.catalog_text(candidates, stat["table_count"])

    if hints:
        picked = [c["name"] for c in candidates]
    else:
        picked = _pick_tables(llm_cfg, requirement, catalog, valid_names)
        if not picked:
            picked = [c["name"] for c in candidates[:8]]

    if base_sql:
        _, base_refs = metadata.verify_sql_schema(db, base_sql)
        merged: list[str] = []
        for name in [*base_refs, *picked, *[c["name"] for c in candidates[:8]]]:
            if name and name not in merged:
                merged.append(name)
        picked = merged

    # 生成脚本前先核对选中的表是否存在、字段结构是否完整（并自动补齐头表/分录表）
    picked, _ = _verify_picked_tables(db, picked, candidates)
    primary_tables = list(picked)
    # 关联表发现：扩展出基础资料、多语言名称表、MRP/计划关联表，再把关系和完整字段一起送给 AI
    expanded = k3_workflow.expand_related_tables(db, picked, requirement, max_tables=24)
    schema_text, used = metadata.schema_context(db, expanded, max_tables=28)
    if not schema_text:
        raise ValueError("未能在数据字典中找到可用的表结构")
    return schema_text, used, primary_tables


def _get_valid_cache(cache_key: str) -> dict | None:
    """读取生成缓存；旧缓存里的 SQL 若不符合当前安全审查规则（如旧临时表命名）则视为未命中。"""
    cached = store.get_report_cache(cache_key)
    if not cached:
        return None
    payload = dict(cached)
    sql_text = payload.get("sql")
    if isinstance(sql_text, str) and sql_text.strip():
        try:
            sql_guard.validate_script(sql_text)
        except sql_guard.SqlGuardError:
            return None
        if metadata.verify_report_readability(sql_text):
            return None
    payload["cached"] = True
    return payload


def plan_report(
    llm_cfg: dict,
    db_cfg: dict,
    requirement: str,
    hints: list[str] | None = None,
    force: bool = False,
    base_sql: str = "",
    clarifications=None,
) -> dict:
    """口径确认阶段：先检查需求歧义，需要时返回问题让用户确认；无歧义时输出口径方案。"""
    requirement = _normalize_requirement(requirement)
    if not requirement:
        raise ValueError("请输入报表需求")
    display_db = (db_cfg.get("database") or "").strip()
    db = metadata.source_key(db_cfg)
    if not display_db or not db:
        raise ValueError("管理员尚未配置数据库实体")
    stat = metadata.status(db, display_db)
    if not stat["table_count"]:
        raise ValueError("数据字典为空，请先由管理员在「数据字典」页刷新采集")
    base_sql = _normalize_base_sql(base_sql)
    clar_items = _normalize_clarifications(clarifications)
    clar_text = _clarifications_text(clar_items)
    requirement_for_schema = requirement + (f"\n已确认回答：\n{clar_text}" if clar_text else "")

    dict_version = metadata.dictionary_version(db)
    cache_key = _cache_key(db, llm_cfg, requirement, hints, dict_version, base_sql, clar_items)
    if not force:
        cached = _get_valid_cache(cache_key)
        if cached:
            return cached

    schema_text, used, primary_tables = _prepare_schema(
        llm_cfg, db, requirement_for_schema, hints, stat, base_sql
    )
    date_fields = metadata.date_columns(db, primary_tables)
    business_guide = k3_workflow.build_relationship_guide(db, used, primary_tables)
    plan = _write_plan(
        llm_cfg, requirement, schema_text, base_sql, clar_items, date_fields, business_guide
    )
    questions = _filter_date_questions(_normalize_questions(plan.get("questions")), date_fields)
    logic_decisions = [
        str(x).strip() for x in (plan.get("logic_decisions") or []) if str(x).strip()
    ]
    if not logic_decisions:
        assumptions = [str(x).strip() for x in (plan.get("assumptions") or []) if str(x).strip()]
        logic_decisions = assumptions
    plan = dict(plan)
    plan["logic_decisions"] = logic_decisions
    plan["assumptions"] = []
    plan["questions"] = questions
    plan_tables = [
        t for t in (plan.get("tables") or []) if isinstance(t, str) and t in used
    ]
    return {
        "analysis": str(plan.get("source") or ""),
        "plan": plan,
        "tables": plan_tables or used,
        "schema_tables": used,
        "database": display_db,
        "cached": False,
        "clarifications": clar_items,
        "questions": questions,
        "need_clarification": bool(questions),
    }


def generate_report(
    llm_cfg: dict,
    db_cfg: dict,
    requirement: str,
    hints: list[str] | None = None,
    force: bool = False,
    base_sql: str = "",
    plan: dict | None = None,
    clarifications=None,
) -> dict:
    requirement = _normalize_requirement(requirement)
    if not requirement:
        raise ValueError("请输入报表需求")
    display_db = (db_cfg.get("database") or "").strip()
    db = metadata.source_key(db_cfg)
    if not display_db or not db:
        raise ValueError("管理员尚未配置数据库实体")
    stat = metadata.status(db, display_db)
    if not stat["table_count"]:
        raise ValueError("数据字典为空，请先由管理员在「数据字典」页刷新采集")
    base_sql = _normalize_base_sql(base_sql)
    plan_dict = plan if isinstance(plan, dict) and plan else None
    clar_items = _normalize_clarifications(clarifications)

    # 相同需求 + 相同回答 + 相同字典版本 + 相同模型 + 相同基线：复用上次生成结果，保证输出稳定
    dict_version = metadata.dictionary_version(db)
    cache_key = _cache_key(db, llm_cfg, requirement, hints, dict_version, base_sql, clar_items)
    if not force:
        cached = _get_valid_cache(cache_key)
        if cached:
            return cached

    schema_text = ""
    used: list[str] = []
    primary_tables: list[str] = []
    if plan_dict and plan_dict.get("tables"):
        valid_names = metadata.all_table_names(db)
        lower_map = {name.lower(): name for name in valid_names}
        plan_tables = [
            lower_map.get(str(t).strip().lower())
            for t in plan_dict.get("tables")
            if isinstance(t, str)
        ]
        plan_tables = [t for t in plan_tables if t]
        if plan_tables:
            verified, _ = metadata.verify_selected_tables(db, plan_tables)
            if base_sql:
                _, base_refs = metadata.verify_sql_schema(db, base_sql)
                merged: list[str] = []
                for name in [*base_refs, *verified]:
                    if name and name not in merged:
                        merged.append(name)
                verified = merged
            if verified:
                primary_tables = list(verified)
                expanded = k3_workflow.expand_related_tables(db, verified, requirement, max_tables=24)
                schema_text, used = metadata.schema_context(db, expanded, max_tables=28)
    if not schema_text:
        schema_text, used, primary_tables = _prepare_schema(
            llm_cfg, db, requirement, hints, stat, base_sql
        )

    business_guide = k3_workflow.build_relationship_guide(db, used, primary_tables)
    # 多步工作流：先把复杂需求拆解成可验证的步骤，再按步骤生成 SQL
    steps_plan = _decompose_sql(
        llm_cfg, requirement, schema_text, business_guide, plan_dict, clar_items, base_sql
    )
    draft = _write_sql(
        llm_cfg,
        requirement,
        schema_text,
        base_sql,
        plan_dict,
        clar_items,
        business_guide,
        steps_plan or None,
    )
    draft, sql_text, referenced = _ensure_valid_sql(llm_cfg, db, requirement, draft, schema_text)

    result = {
        "analysis": str(draft.get("analysis") or ""),
        "sql": sql_text,
        "tables": referenced or used,
        "schema_tables": used,
        "steps": steps_plan.get("steps") if isinstance(steps_plan, dict) else [],
        "database": display_db,
        "plan": plan_dict or {},
    }
    store.set_report_cache(cache_key, result)
    result = dict(result)
    result["cached"] = False
    return result


def fix_report(llm_cfg: dict, db_cfg: dict, requirement: str, sql_text: str, error: str,
               tables: list[str] | None = None) -> dict:
    requirement = _normalize_requirement(requirement)
    display_db = (db_cfg.get("database") or "").strip()
    db = metadata.source_key(db_cfg)
    if not display_db or not db:
        raise ValueError("管理员尚未配置数据库实体")
    stat = metadata.status(db, display_db)
    if not stat["table_count"]:
        raise ValueError("数据字典为空，请先由管理员在「数据字典」页刷新采集")

    valid_names = metadata.all_table_names(db)
    lower_map = {name.lower(): name for name in valid_names}
    requested = [lower_map.get(str(t).strip().lower()) for t in (tables or [])]
    requested = [t for t in requested if t]
    candidates = metadata.candidate_tables(db, requirement or "")
    if not requested:
        picked = _pick_tables(llm_cfg, requirement or "", metadata.catalog_text(candidates, stat["table_count"]), valid_names)
        requested = picked or [c["name"] for c in candidates[:8]]
    requested, _ = _verify_picked_tables(db, requested, candidates)
    primary_tables = list(requested)
    expanded = k3_workflow.expand_related_tables(db, requested, requirement or "", max_tables=24)
    schema_text, used = metadata.schema_context(db, expanded, max_tables=28)
    if not schema_text:
        raise ValueError("未能在数据字典中找到可用的表结构")

    business_guide = k3_workflow.build_relationship_guide(db, used, primary_tables)
    draft = _fix_sql(llm_cfg, requirement or "", sql_text, error, schema_text + (
        "\n\n" + business_guide if business_guide else ""
    ))
    draft, validated, referenced = _ensure_valid_sql(llm_cfg, db, requirement or "", draft, schema_text)
    return {
        "analysis": str(draft.get("analysis") or ""),
        "sql": validated,
        "tables": referenced or used,
        "schema_tables": used,
        "database": display_db,
    }
