# K3Cloud 报表助手

面向金蝶云星空（K3Cloud）账套数据库的本地 Web 报表工具：工具负责保存数据库表结构（数据字典）、让大模型基于数据字典生成只读 T-SQL，再通过 ODBC 从 SQL Server 账套库抓取数据并生成报表。**业务数据不会发送给大模型**，数据安全与只读访问是核心设计约束。

## 核心特性

- **数据字典**：自动从 SQL Server 系统视图采集表、字段、主键、外键，并从 K3Cloud 内置元数据表补全表名、字段中文说明。
- **多账套隔离**：数据字典按 `服务器实例 | 数据库名` 作为复合键存储，切换账套不会串字典；支持旧版字典自动迁移、账套列表查看与管理员清理。
- **AI 报表生成**：支持需求口径确认、日期字段澄清、自动确定业务口径、分步 SQL 设计、生成、校验、自动修复与上一次 SQL 增量修改。
- **表关系驱动**：根据数据字典自动发现需求关联表，把单据头/分录、基础资料、多语言名称表、MRP/计划关联表及字段关系一起提供给 AI。
- **严格字段校验**：按 SELECT 作用域逐表核对真实字段，同时校验 CTE 输出列、`#tmp_` 中间表定义字段；字段缺失会在执行前拦截并交给 AI 修复。
- **只读安全保障**：SQL 守卫仅允许单条只读 SELECT，或只操作 tempdb 会话级 `#tmp_` 临时表的批次脚本；同时支持专用只读数据库账号体系。
- **稳定输出**：生成缓存 + 字典版本 + 规则版本 + 模型配置 + 已确认回答共同决定缓存键；支持强制重新生成。
- **历史与日志**：历史查询记录可配置保留天数与需求原文开关；提供「运行日志」页查看 SQL 分析、生成、修复、查询各阶段进度与耗时。
- **多用户权限**：管理员/普通用户登录隔离，系统配置、用户管理、字典刷新、历史清理等管理能力仅管理员可用。

## 技术栈

| 层 | 技术 |
| --- | --- |
| 后端 | Python 3.10+、FastAPI、Uvicorn |
| 前端 | 原生 HTML / CSS / JavaScript（无前端构建依赖） |
| 数据库 | SQLite（本地配置、字典、历史、日志）、SQL Server（K3Cloud 账套，经 ODBC 连接） |
| 大模型 | 兼容 OpenAI Chat Completions 的 JSON 模式接口（支持 DeepSeek、Qwen Token Plan 等，默认 DeepSeek） |
| SQL 解析 | sqlglot（T-SQL 方言） |
| 密码与密钥 | PBKDF2 密码哈希、Fernet 加密敏感配置 |
| 导出 | openpyxl（Excel）、CSV、浏览器打印 |

## 目录结构

```text
K3cloud_report/
├─ run.py                    # 启动入口（端口检测、浏览器打开）
├─ requirements.txt          # Python 依赖
├─ .gitignore                # 排除 data/、缓存与敏感文件
└─ app/
   ├─ main.py                # FastAPI 应用、静态资源、启动任务
   ├─ api.py                 # 全部 HTTP 接口、配置保存、查询执行、日志
   ├─ auth.py                # 用户、角色、会话、密码哈希
   ├─ store.py               # SQLite 表结构与数据访问（字典、历史、缓存、日志）
   ├─ security.py            # Fernet 加密配置密码/API Key
   ├─ paths.py               # 数据目录与静态目录路径
   ├─ odbc.py                # ODBC 连接、权限体检、只读账号创建、查询执行
   ├─ metadata.py            # 数据字典采集、中文补全、检索、严格 SQL 字段校验
   ├─ k3_workflow.py         # K3Cloud 业务逻辑工作流、表关系发现、MRP/多批次规则
   ├─ sql_generator.py       # 选表、口径分析、分步设计、SQL 生成与修复、缓存
   ├─ sql_guard.py           # SQL 安全白名单（仅 SELECT / #tmp_ 会话临时表）
   ├─ llm.py                 # 大模型 HTTP 客户端与 JSON 提取
   ├─ export.py              # Excel / CSV 导出
   └─ static/                # 前端页面、样式与脚本
      ├─ index.html
      ├─ app.js
      └─ style.css
```

运行后会自动生成 `data/` 目录，其中：

- `data/app.db`：SQLite 本地数据库（设置、用户、会话、字典、历史、生成缓存、运行日志）
- `data/secret.key`：Fernet 密钥，用于加解密已保存的 ODBC/模型密码或 API Key

> `data/` 目录已加入 `.gitignore`，不要提交到 GitHub。

## 快速开始

### 1. 环境准备

- Python 3.10 及以上
- Windows 上需安装 SQL Server ODBC 驱动（如 `ODBC Driver 17/18 for SQL Server` 或旧版 `SQL Server` 驱动）
- 可访问 K3Cloud 账套数据库的 SQL Server 连接
- 一个兼容 OpenAI 接口的大模型 API Key（支持 DeepSeek、Qwen Token Plan 等，默认 DeepSeek）

### 2. 安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 3. 启动服务

```powershell
python run.py
```

可选参数：

```powershell
python run.py --host 0.0.0.0 --port 8765       # 默认监听 0.0.0.0:8765，局域网可访问
python run.py --host 127.0.0.1 --port 8765    # 仅本机访问
python run.py --no-browser                    # 启动后不自动打开浏览器
```

访问地址：`http://127.0.0.1:8765`。如果端口被占用，启动器会自动尝试后续端口。

### 4. 首次使用

1. 使用默认管理员登录：`admin / admin123`，登录后立即在右上角「修改密码」修改密码。
2. 管理员进入「系统配置」：
   - 先查看权限体检与数据库连接配置，录入 SQL Server 地址、数据库/账套实体和初始管理员数据库账号；保存后后台会尝试创建/校验专用只读账号并切换到只读连接。
   - 连接成功后数据库账号/密码输入框会自动锁定，仅保留「恢复」按钮可重新录入，避免误改。
   - 配置大模型 API 地址、模型名称、温度与 API Key（DeepSeek、Qwen Token Plan 等兼容接口均可，温度留空表示不发送该参数）。
3. 进入「数据字典」，由管理员点击「刷新采集」，等待采集和 K3Cloud 中文说明补全完成。
4. 进入「生成报表」，输入报表需求，检查日期字段澄清、口径确认方案后生成 SQL。
5. 点击「确认并执行查询」，查看结果并可导出 Excel/CSV。
6. 长查询执行期间，切换到「运行日志」页查看当前阶段与耗时。

## 使用流程

```mermaid
flowchart TD
    A[输入报表需求] --> B[候选表检索]
    B --> C[AI 选表 + 数据字典核对]
    C --> D[关联表发现与字段/关系构造]
    D --> E[口径分析与日期字段澄清]
    E -->|日期字段未明确| F[用户确认日期字段]
    F --> E
    E -->|口径已明确| G[口径确认方案展示]
    G --> H[分步实现方案设计]
    H --> I[按步骤生成 SQL]
    I --> J[SQL 守卫校验]
    J --> K[数据字典/中间表字段严格校验]
    K -->|不通过| L[带错误让 AI 修复]
    L --> J
    K -->|通过| M[用户确认执行]
    M --> N[只读 ODBC 查询]
    N --> O[前端表格 / Excel / CSV 导出]
```

## 核心设计说明

### 1. 数据字典采集与中文补全

- 采集 SQL Server `sys.tables`、`sys.columns`、`sys.indexes`、`sys.foreign_keys`、`sys.extended_properties` 等系统视图（`metadata.py`）。
- 从 K3Cloud 内置元数据表（如 `T_META_OBJECTTYPEREF`、`T_META_OBJECTTYPENAMEEX_L`、`T_META_OBJECTTYPE` 的 `FKERNELXML` 等）补全简体中文表名和字段名。
- 人工标注（表备注、字段备注）优先级最高，刷新采集时保留已有备注，不会被覆盖。
- 字典版本由字典内容计算指纹，用于生成缓存隔离和版本失效。

### 2. 多账套数据字典隔离

- 字典键格式：`server.lower() | database.lower()`，由 `metadata.source_key(cfg)` 统一生成。
- `meta_tables`、`meta_columns`、`meta_fks` 均以该复合键作为 `db` 字段查询与写入，避免不同服务器上同名账套串字典。
- 兼容旧版仅按数据库名存储的字典：启动时 `migrate_legacy_source` 会在新复合键不存在时迁移旧记录。
- 数据字典页展示「已采集账套」列表，包含服务器、数据库、表数、字段数、最近采集时间；管理员可清理指定账套的本地字典。

### 3. 关联表发现与业务逻辑工作流

`k3_workflow.py` 把 K3Cloud 报表业务逻辑沉淀成可复用的工作流上下文：

- **关联表发现** `expand_related_tables`：
  - 单据头表/分录表成对补齐；
  - 根据字段规则补齐基础资料表与多语言 `_L` 表；
  - 涉及 MRP/计划订单/原材料/BOM 时补齐 `T_MRP_*`、`T_PLN_*` 关联表；
  - 涉及未交付/剩余/交货时补齐交货计划表 `T_SAL_ORDERENTRYDELIPLAN`。
- **关系与字段一起下发**：扩展后的表结构（完整字段、类型、中文说明）以及 `build_relationship_guide` 推导的业务关系一起提供给 AI。
- **自动业务口径**：
  - 默认有效单据：`FDocumentStatus='C'` 且 `FCancelStatus<>'B'`；
  - 排除作废/关闭/终止；
  - 金额默认不含税本位币，数量默认基本单位，名称默认简体中文 `FLOCALEID=2052`；
  - 自动确定的口径写入 `logic_decisions` 展示给用户。
- **唯一需要用户确认的字段是日期字段**：需求包含年份/月份/日期范围/时间统计但未明确日期字段时，列出所选表实际存在的日期字段供选择；如果需求已明确日期字段或不涉及时间，则不提问。

### 4. 需求澄清与口径确认

- `POST /api/sql/plan` 先做口径分析与澄清：
  - 后端会过滤掉非日期问题，保证不会因金额口径、数量口径、状态、名称等问题反复打断用户。
  - `questions` 最多保留一个日期字段问题。
  - 自动业务口径写入 `plan.logic_decisions`。
- 用户确认后进入口径确认页面，再点击生成 SQL。
- 所有大模型输出都需要经过安全与结构校验，避免直接执行不合规脚本。

### 5. 分步 SQL 生成与修复

`sql_generator.py` 的生成过程是分阶段的：

1. **选表**：候选表打分排序，AI 从候选表中选核心表，再按数据字典自动补齐关联表。
2. **口径分析**：按业务工作流生成口径方案与日期问题。
3. **分步设计**：复杂需求先拆成 2~6 个实现步骤，每一步明确表、字段、JOIN、过滤、计算、粒度与物化方式，避免直接一步生成导致偏离。
4. **生成 SQL**：按口径确认和分步方案逐项实现，优先单条 SELECT；确实需要中间结果时只允许 `#tmp_` 会话临时表批次或 CTE。
5. **校验与修复**：
   - `sql_guard.validate_script` 做 AST 安全白名单；
   - `metadata.verify_sql_schema` 按 SELECT 作用域严格核对表、字段、CTE 输出列、`#tmp_` 声明字段；
   - `metadata.verify_business_rules` 检查多语言过滤、分录/头表成对等；
   - `metadata.verify_report_readability` 检查输出中是否存在内码字段；
   - 未通过时把具体错误交给修复提示词重新生成，最多两轮。

### 6. 报表可读性：禁止内码

- 所有 `F...ID` 形式的内码字段（如 `FID`、`FENTRYID`、`FMATERIALID`、`FCUSTID`、`FUNITID`、`FORGID` 等）只能用于 JOIN/WHERE，不允许作为报表输出列。
- 物料/客户/供应商编码取基础资料表 `FNUMBER`，名称取 `_L` 多语言表 `FNAME`，单据编号取 `FBILLNO` 或 `FNUMBER`。
- 禁止 `SELECT *`，输出列必须有可读中文别名。
- 生成与修复后会检查输出列是否残留内码，旧缓存中的不可读结果会自动失效。

### 7. SQL 安全护栏与临时表

- 只允许两类脚本：
  1. 单条只读 SELECT（可包含 WITH CTE、子查询、UNION）；
  2. 含 `#tmp_` 会话级临时表的批次脚本：CREATE TABLE `#tmp_xxx`（简单列定义）→ INSERT INTO / SELECT INTO `#tmp_xxx` → 最终 SELECT。
- 强制规则：
  - 临时表名必须以 `#tmp_` 开头，仅含字母数字下划线；
  - 禁止 `##` 全局临时表、带库名/schema、引号或方括号包裹目标表；
  - 先声明后引用，同一批次不能重复创建同名临时表；
  - 禁止正式表任何写入/DDL、动态 SQL、EXEC、MERGE、OUTPUT、NEXT VALUE FOR、非 NOLOCK 表提示、系统视图等；
  - 连接断开后临时表由 SQL Server 自动销毁。
- 校验逻辑使用 sqlglot `read="tsql"` 解析 AST，并配合数据库只读账号作为最终兜底。

### 8. 严格字段校验与中间表字段匹配

`metadata.verify_sql_schema` 实现了作用域感知的字段校验：

- 每个 SELECT 只能引用当前 FROM/JOIN 来源表、外层关联子查询作用域、CTE 输出列或已声明临时表列中的字段。
- 防止“另一张表有同名字段就误放过”的问题，例如：
  - `T_MRP_COMPUTEBILL` 没有 `FCOMPUTEID` 列（它的批次标识是主键 `FID`）；
  - `T_MRP_DEMANDDATA` / `T_MRP_MATERIALDATA` 的 `FCOMPUTEID` 需与 `T_MRP_COMPUTEBILL.FID` 关联。
- 支持 CTAS（`SELECT ... INTO #tmp_xxx`）投影字段和 `CREATE TABLE #tmp_xxx` 列定义，后续引用未声明字段会直接报错。
- 修复阶段会把明确的字段错误返回给 AI，要求按错误和信息完整修正后再复核。

### 9. K3Cloud MRP / 多批次快照注意事项

开发过程中踩过的典型坑及固化规则：

- `T_MRP_DEMANDDATA`、`T_MRP_MATERIALDATA`、`T_MRP_SUPPLYDATA`、`T_PLN_PLANORDER` 等按 `FCOMPUTEID` 保存每次 MRP 运算的历史快照，同一业务数据可能有多条不同批次记录。
- 关联同批次表时必须带 `FCOMPUTEID`；不能只按物料+组织关联。
- `T_MRP_COMPUTEBILL` 是批次主表，批次标识列是 `FID`，没有 `FCOMPUTEID`，需要按 `FCOMPUTEDATE DESC, FID DESC` 取最新有效批次（已完成状态通常为 `FSTATUS='3'`）。
- 通过 `FRELATIONINTERID/FRELATIONENTRYID` 或 `FSRCINTERID/FSRCENTRYID` 挂在销售订单下的 `T_MRP_DEMANDDATA` 记录是成品自身顶层需求，不是原材料需求；原材料需求应来自 BOM 展开/计划订单 BOM 子项或 `FPARENTINTERID/FPARENTENTRYID` 非空的子级需求。
- K3Cloud 空字符串常存为单个空格 `' '`，判断非空应使用 `NULLIF(LTRIM(RTRIM(字段)), '') IS NOT NULL`。
- 一对多从表（如 `T_SAL_ORDERENTRYDELIPLAN` 交货计划）关联前应先按父键聚合或去重，避免结果行数被放大。

### 10. 只读账号与连接安全

- 支持 ODBC 账号权限体检：检查是否可写、角色、对象写权限、tempdb 建临时表能力；可写账号默认拦截保存，需要管理员确认。
- 保存连接后可在后台自动创建/校验专用只读账号（`db_datareader` + 允许 tempdb 会话临时表），并自动切换为只读连接。
- 连接成功后系统配置界面自动锁定数据库账号/密码输入框，仅保留「恢复」按钮重新录入；恢复只清除已保存管理员凭据，现有只读连接保持可用。
- 只读登录创建是幂等的，重复连接同一库不会重复创建。
- 数据库业务数据不进入 AI 提示词：AI 只接收表结构、字典说明、表关系和业务规则。

### 11. 稳定输出与缓存

- 生成缓存键包含：规则版本、字典复合键、模型、接口地址、需求文本、hints、字典版本、基线 SQL、已确认回答。
- 相同需求 + 相同字典版本 + 相同模型/规则/回答时直接复用缓存结果。
- 强制重新生成会绕过缓存。
- 规则升级时通过修改缓存规则版本号让旧的不合规/不准确缓存自动失效。
- 增量修改支持传入上一版 SQL 作为基线，只允许在基线上追加/修改，避免已正确字段被全量重写。

### 12. 查询结果、历史与运行日志

- 业务查询结果只保存在进程内存的有界 LRU 缓存中，不写入 SQLite；超过上限自动淘汰。
- 历史记录仅保存需求、SQL、行数、耗时、错误等元信息，默认保留 60 天；管理员可配置保留天数、是否记录需求原文、一键清空。
- 运行日志表 `run_logs` 记录任务类型、阶段、状态、耗时、错误信息，最多保留最近 5000 条：
  - 查询：收到请求、SQL 安全校验、连接数据库、提交 SQL、读取结果、完成/失败；
  - 生成：口径分析、SQL 生成、修复、字典采集等阶段；
  - 普通用户只能查看自己的日志，管理员可查看全部并清空；
  - 查询超时默认 600 秒，界面可调，最大 1800 秒。

### 13. 多用户与权限

- 使用 PBKDF2 密码哈希、服务端 sessions 表、HttpOnly Cookie 会话（默认 7 天）。
- 角色：`admin`、`user`。
- 管理员专属：系统配置、用户管理、数据字典刷新、人工标注、账套清理、历史清空等。
- 普通用户：生成/执行报表、导出、查看/检索当前账套字典、查看自己的运行日志。
- 前端同时做导航隐藏、路由切换守卫与退出登录缓存清理，后端接口统一 `require_admin` 返回 403。

### 14. 大模型接口兼容（DeepSeek / Qwen Token Plan）

`llm.py` 通过 OpenAI 兼容的 `/chat/completions` 接口调用大模型，支持 DeepSeek 与 Qwen Token Plan 等兼容服务，配置界面可切换不同接口地址、模型与 API Key。

常见配置示例：

| 服务 | Base URL | 模型名称 | 说明 |
| --- | --- | --- | --- |
| DeepSeek | `https://api.deepseek.com` | `deepseek-chat` | 默认方式，支持 `temperature` 与 `response_format=json_object` |
| Qwen Token Plan | `https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1` | `auto` | 使用 Token Plan 个人版 API Key，`auto` 模型会自动关闭思考模式并使用流式返回 |

兼容要点：

- `auto` 模型不发送 `temperature` 和 `response_format`，否则可能出现 `Invalid_parameter_error` 或 `Server disconnected without sending a response`。
- `auto` 请求自动附加 `enable_thinking: false`、`reasoning_effort: "none"`，并使用流式接收 + 断线自动重试，避免推理模型思考时间过长导致网关断开；DeepSeek 等普通模型仍走原有非流式逻辑。
- 非 `auto` 模型如果返回“不支持 temperature / response_format”，会自动去掉对应参数重试一次。
- 若使用 Qwen Token Plan，请确保 Base URL 与 API Key 属于同一个平台/区域，混用会返回 `InvalidApiKey`。
- 连接测试与生成共用同一套兼容逻辑；温度输入框允许留空。

## API 概览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/auth/login` | 登录 |
| POST | `/api/auth/logout` | 退出登录 |
| GET | `/api/auth/me` | 当前用户 |
| POST | `/api/auth/change-password` | 修改密码 |
| GET/POST/PATCH/DELETE | `/api/users` | 用户管理（管理员） |
| GET | `/api/config` | 读取系统配置（管理员） |
| POST | `/api/config/odbc/test` | 测试 ODBC 连接并做权限体检（管理员） |
| POST | `/api/config/odbc` | 保存数据库连接（管理员） |
| POST | `/api/config/odbc/restore-setup` | 恢复管理员录入状态（管理员） |
| GET/POST | `/api/config/llm` | 大模型配置（管理员） |
| GET | `/api/metadata/status` | 当前账套字典状态 |
| POST | `/api/metadata/refresh` | 刷新当前账套字典（管理员） |
| GET | `/api/metadata/sources` | 已采集账套列表 |
| DELETE | `/api/metadata/sources?key=...` | 清理指定账套字典（管理员） |
| GET | `/api/metadata/tables` | 表检索 |
| GET | `/api/metadata/tables/{table_name}` | 表字段详情 |
| PATCH | `/api/metadata/tables/{table_name}` | 修改表备注（管理员） |
| PATCH | `/api/metadata/columns/{table_name}/{column_name}` | 修改字段备注（管理员） |
| POST | `/api/metadata/find-tables` | 按字段清单找表 |
| POST | `/api/sql/plan` | 口径分析、日期澄清、口径确认方案 |
| POST | `/api/sql/generate` | 分步设计并生成 SQL |
| POST | `/api/sql/fix` | 修复 SQL |
| POST | `/api/query/execute` | 执行只读查询 |
| POST | `/api/query/export` | 导出 Excel / CSV |
| GET | `/api/logs` | 运行日志（普通用户仅自己，管理员全部） |
| DELETE | `/api/logs` | 清空运行日志（管理员） |
| GET/POST | `/api/history` | 查询历史与设置 |

## 开发过程与迭代记录

1. **项目骨架**：FastAPI + 原生 HTML/JS，SQLite 存储配置、字典、历史与缓存；敏感配置使用 Fernet 加密；SQL 严重依赖只读与 AST 校验。
2. **数据字典采集与中文补全**：从 SQL Server 系统视图采集表结构，随后从 K3Cloud 内置元数据表补全简体中文表名/字段名，解决字段全英文不可读的问题。
3. **多用户权限**：增加用户表、角色、会话与管理员保护；修复普通用户通过前端残留状态进入管理页的问题，增加导航隐藏、路由守卫和退出清理。
4. **字典隔离**：从单数据库名升级为 `服务器|数据库` 复合键，支持旧字典迁移、账套列表与清理，避免多服务器同名账套串字典。
5. **只读账号与连接安全**：加入权限体检、可写账号拦截、后台创建只读账号并自动切换、成功后锁定界面和恢复按钮；修复 ODBC 驱动超时设置位置等兼容问题。
6. **临时表安全增强**：允许 tempdb 会话级 `#tmp_` 临时表用于复杂报表分步计算；通过 AST 白名单限制命名、声明顺序、简单列定义、索引与禁止正式表写入；旧缓存 SQL 二次校验不合规自动失效。
7. **稳定输出与口径确认**：引入生成缓存、候选表稳定排序、字典二次核对、口径确认与增量修改；缓存键加入规则版本与确认回答。
8. **需求澄清改造**：最初多字段问答过于打断，后改为“业务口径由工作流自动确定，只对日期字段向用户确认”，并把自动口径以 `logic_decisions` 展示在口径确认中。
9. **业务逻辑工作流**：沉淀 `k3_workflow.py`，从数据表间关系自动推导基础资料、多语言、MRP/计划关联，并将表关系、完整字段和业务口径规则形成工作流上下文。
10. **MRP 重复与语义问题修复**：
    - 发现 MRP 查询返回 4 条重复行：2 个 MRP 批次快照 × 2 条物料计划数据，且把成品顶层需求误当原材料需求；
    - 修复方法：只取最新有效批次、同批次关联带 `FCOMPUTEID`、原材料必须来自 BOM/子级需求、空值用 `NULLIF(LTRIM(RTRIM(...)), '')`、多行交货计划预聚合；
    - 用户实际执行时出现 `列名 'FCOMPUTEID' 无效`，进一步定位为 `T_MRP_COMPUTEBILL` 的批次字段实际是 `FID`，并加入严格字段校验与分步生成。
11. **关联表发现与分步生成**：在生成前先扩展需求相关表并下发关系和字段；复杂需求先输出 2~6 步分步方案，再按步骤生成 SQL，降低长链路任务漂移。
12. **运行日志页**：增加长查询阶段日志（连接、提交、执行、读取、完成），支持自动刷新、筛选、管理员清理；查询超时从 60 秒提升到可配置 600~1800 秒。
13. **Qwen Token Plan 兼容**：Qwen `auto` 模型不支持 `temperature` 与 `response_format`，且长推理请求在非流式场景下约 60 秒会被网关断开；现已对 `auto` 自动关闭思考模式（`enable_thinking: false`、`reasoning_effort: none`）、改用流式返回并增加断线重试，同时不影响 DeepSeek 原有参数与行为。
14. **多账套 MRP 规则与可读输出**：固化 MRP 数据来源与防重复规则、禁止报表输出内码、严格字段/CTE/临时表字段校验、关联表发现与分步生成，并支持 Windows 独立可执行程序打包（PyInstaller，无需服务器安装 Python）。

## 开发注意事项与经验总结

- **pyodbc 超时要设置在连接对象上**，游标对象没有 `timeout` 属性。
- **不要让 AI 只看表名猜字段**：必须提供完整字段清单；生成后按作用域逐表校验，并结合真实错误自动修复。
- **注意“字段同名的误放过”**：多表 SQL 中不能用所有表字段并集判断未限定字段，需要按 SELECT 作用域和别名解析。
- **中间表字段必须与声明/投影一致**：CTE、`SELECT INTO #tmp_`、`CREATE TABLE #tmp_` 的输出列定义要参与校验。
- **K3Cloud 空字符串可能是空格**：判断 `FPARENTINTERID`、`FPARENTENTRYID` 等字段非空时要用 `LTRIM/RTRIM` + `NULLIF`。
- **MRP/计划结果是历史快照**：同一需求会在多个 `FCOMPUTEID` 出现，必须选最新有效批次并同批次关联，禁止跨批次直接 JOIN。
- **一对多从表先聚合**：如交货计划多行、BOM 多行，直接 JOIN 会放大结果；先按父键聚合或 ROW_NUMBER 去重。
- **报表不要输出内码**：编码取基础资料 `FNUMBER`，名称取 `_L` 表 `FNAME`，内码只用于关联；输出列要有中文别名。
- **日期字段是唯一需要问用户的口径**：其他业务口径由工作流自动确定并透明展示，避免问答疲劳。
- **html datalist 会被当前输入内容过滤**：数据库实体选择这类固定枚举应使用标准 `<select>` 下拉框。
- **前端权限不能只靠隐藏入口**：后端每个管理接口必须 `require_admin`，前端加路由守卫并在退出登录时清空用户与缓存状态。
- **缓存规则版本要随提示词/校验升级**：否则旧的错误 SQL 或旧业务口径可能一直被缓存复用。
- **Qwen Token Plan 与 DeepSeek 的接口差异**：Qwen `auto` 不接受 `temperature`、`response_format`，且长时间非流式请求容易被网关断开；统一在 `llm.py` 做参数适配、流式接收与重试，并保持 DeepSeek 参数不变。
- **业务数据不落 SQLite、不进大模型**：查询结果只放进程内存缓存，SQLite 只存配置、字典、历史元信息、运行日志和生成缓存。
- **默认账号与密钥必须修改/保护**：首次登录修改 `admin123`，公开仓库绝不能包含 `data/app.db` 与 `data/secret.key`。

## 部署与运维建议

- 建议部署在可访问 K3Cloud SQL Server 的内网机器，通过防火墙限制 8765 端口的访问来源。
- 线上更新：同步 `app/`、`run.py`、`requirements.txt` 后重启服务；服务启动时会自动执行历史清理、异常日志收尾和旧字典迁移。
- 备份：定期备份 `data/app.db` 与 `data/secret.key`（两者需要配套备份，否则加密配置无法解密）。
- 生产环境建议：
  - 使用专用只读 SQL 登录，仅授予 `db_datareader` 和 tempdb 会话临时表所需能力；
  - 修改默认管理员密码；
  - 大模型 API Key 通过界面保存并依赖 Fernet 加密；
  - 定期查看「运行日志」与历史查询，确认长查询与报错情况。

## 已知限制

- 当前为单机 SQLite + 单进程内存缓存架构，适合内网团队使用；多进程部署时缓存/会话清理需考虑共享存储。
- 大模型生成 SQL 依赖模型能力与提示词工作流，极其复杂的需求仍可能需要人工查看口径确认和分步方案。
- 报表结果取自当前数据库状态，历史 MRP 快照口径以工作流规则为准，具体业务口径可在口径确认中查看。
- 仅支持 SQL Server（T-SQL）；其他数据库方言需要扩展 `sql_guard.py` 与字典采集逻辑。
- 仓库不包含任何账套连接配置、数据字典库或用户数据，首次运行需要自行配置。

## License

本项目未附带特定开源许可证，默认仅供项目所有者及其授权人员使用。
