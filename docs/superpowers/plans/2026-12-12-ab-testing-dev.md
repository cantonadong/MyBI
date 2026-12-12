# MyBI A/B 实验分析 开发文档

- 日期：2026-12-12
- 需求文档：`docs/superpowers/specs/2026-12-12-ab-testing-prd.md`（下文"PRD §x"）
- 代码基线：`main` @ 5c5d24b（MyBI 1.8.1）
- 约定：直接在 `main` 开发；未经明确要求不运行测试、不提交/推送；每次改动后按现有流程构建（`scripts/build.ps1`）并重启 `MyBI.exe` 供验收。

---

## 1. 总体架构

```text
                ┌──────────────── 前端 (React/ECharts) ────────────────┐
                │ /experiments 列表 · 详情 · 编辑 · 指标库 · 数据来源      │
                │ 画布组件：实验记分卡 / 提升森林图 / 实验趋势             │
                └───────────────▲───────────────────────────────────────┘
                                │ /api/experiments/*  /api/metrics/* ...
┌───────────────────────────────┴──────────── 后端 backend/app/experiments/ ─┐
│ api.py ── 校验/CRUD/生命周期/发布                                           │
│ runner.py ── 租约 · 取消 · 失败保留 · 结果快照                              │
│ sql_builder.py ── 方言(PG/Redshift/DuckDB) → 充分统计量 SQL                │
│ stats.py ── 纯 Python 统计引擎（Welch/Delta/CUPED/序贯/贝叶斯/校正）        │
│ health.py ── SRM/多重曝光/越界/新鲜度/预期偏差                              │
│ power.py ── 样本量/MDE/天数                                                 │
└──────┬───────────────────────────────┬───────────────────────────────────────┘
       │ 动态来源：query_core.query_result │ 本地来源：DuckDB + Parquet 快照
       ▼ (MyQuery 共享核心 dll/so, %s 参数) ▼ (interpreted_source, query_slots)
   PostgreSQL / Redshift                 datasets/<id>/snapshots/*.parquet
```

核心原则：

1. **SQL 只算充分统计量**：每个 (指标, 变体[, 切片]) 返回一行 `n, Σy, Σy², Σx, Σx², Σxy`（平移后），统计推断全部在 `stats.py` 完成。原始统计量随结果快照保存，修改统计设置（α、贝叶斯、校正方式）时**无需重跑 SQL**即可重算。
2. **一个 SQL 生成器，三种方言**：下推（PostgreSQL / Redshift）与本地（DuckDB）共用同一套逻辑，避免两份口径。
3. **复用而不复制**：连接、对象目录、取消、租约、调度、任务图、清单文件、导出、同步、发布、权限、评论、标注、分页、Toast、PropertyDrill 全部沿用现有实现。
4. **零新增 Python 依赖**：`statistics.NormalDist` + 自实现不完全伽马函数即可覆盖所需分布（大样本正态近似；n<30 的组标记"样本过少"不出结论）。

---

## 2. 目录与文件规划

### 2.1 后端

| 文件 | 内容 |
| --- | --- |
| `backend/app/experiments/__init__.py` | 包 |
| `backend/app/experiments/models.py` | SQLAlchemy 模型（§3），由 `app/models.py` 导入以参与 `create_all` |
| `backend/app/experiments/schemas.py` | Pydantic 请求/文档模型与校验 |
| `backend/app/experiments/api.py` | 路由（§5），在 `main.py` 注册；公网只读子集在 `public_access.py` 注册 |
| `backend/app/experiments/sql_builder.py` | 方言抽象与 SQL 生成（§6） |
| `backend/app/experiments/stats.py` | 统计引擎（§7） |
| `backend/app/experiments/health.py` | 健康检查（§8） |
| `backend/app/experiments/power.py` | 功效分析（§9） |
| `backend/app/experiments/runner.py` | 执行、租约、快照、回填（§10） |
| `backend/app/experiments/storage.py` | 清单文件读写、指纹、同步/备份导入导出钩子（§11） |
| `backend/app/experiments/assignment.py` | P3：哈希分流、层、保留组（§14） |
| 修改 `scheduler.py` | 调度循环加入实验（§10.3） |
| 修改 `api/scheduled_queries.py` | `link_graph` 纳入实验节点 |
| 修改 `api/backup.py`、`api/cloud_sync.py`、`folder_sync.py`、`storage.py` | 新资源类型（§11） |
| 修改 `main.py` | 路由注册、SPA 路径 `/experiments`、`/experiments/{id}`、`/view/experiment/{id}` |
| 修改 `public_access.py` | 已发布实验的只读接口 |
| 修改 `settings.py` | `EXPERIMENT_ROOT`、`EXPERIMENT_MAX_SLICE_VALUES` 等 |

### 2.2 前端（`frontend/src/`）

| 文件 | 内容 |
| --- | --- |
| `experiments/ExperimentsPage.tsx` | 模块框架、页签（实验 / 指标库 / 数据来源 / 洞察） |
| `experiments/ExperimentList.tsx` | 列表（分页 10、筛选、操作列对齐 `actionsHeading.ts`） |
| `experiments/ExperimentEditor.tsx` | 新建/编辑（设置页布局，分段：基本、假设、变体、来源与人群、指标、统计、计划） |
| `experiments/ExperimentDetail.tsx` | 详情：概览 / 趋势 / 切片 / 健康 / 设计 / 决策 / 历史 / 讨论 |
| `experiments/Scorecard.tsx` | 记分卡表格 + 行内 CI 条 |
| `experiments/HealthPanel.tsx` | 健康检查列表与横幅 |
| `experiments/MetricLibrary.tsx`、`MetricEditor.tsx` | 指标库 |
| `experiments/SourcesPage.tsx`、`SourceEditor.tsx` | 实体、分流来源、事实来源；复用 `DynamicSource.tsx` 的连接/对象/校验组件 |
| `experiments/PowerCalculator.tsx` | 样本量计算器（弹窗 + 嵌入编辑器） |
| `experiments/DecisionForm.tsx` | 决策 |
| `experiments/api.ts`、`types.ts`、`format.ts` | 请求、类型、提升/CI/p 值格式化（复用 `fieldDisplay.ts`） |
| 修改 `charts/registry.ts`、`charts/options.ts`、`charts/ChartView.tsx` | 三个画布组件（§12.4） |
| 修改 `App.tsx` | 只加导航入口与路由分发，模块内容全部在 `experiments/` 中 |
| 修改 `Icon.tsx` | 新增 Lucide 映射：`FlaskConical`、`Gauge`、`ShieldCheck`、`ShieldAlert`、`Scale`、`Target`、`History`、`GitBranch`、`Calculator`、`Lightbulb` |
| 修改 `i18n.ts`、`locales/en.json` | 全部新文案 |
| 修改 `styles.css`、`docs/ui-guidelines.md` | 若新增"显著正/负/中性"语义色与 CI 条样式，同步登记到规范 |

---

## 3. 数据模型

所有新表均为新增，`Base.metadata.create_all` 即可建表，无需 ALTER 旧表。JSON 列沿用现有风格（`document`/`config`）。ID 为 UUID，用户可见编号用 `ResourceIdentity`（kind：`experiment`、`metric`、`exp_source`、`entity`，均 ≤20 字符）。

### 3.1 `experiment_entities`

| 列 | 类型 | 说明 |
| --- | --- | --- |
| id | String(36) PK | |
| name | String(255) unique | 如"玩家" |
| description | String(2000) | |
| version | Integer | 乐观锁 |

### 3.2 `experiment_sources`

| 列 | 类型 | 说明 |
| --- | --- | --- |
| id | String(36) PK | |
| kind | String(20) | `assignment` / `fact` |
| name | String(255) | |
| config | JSON | `{"origin": "dataset", "dataset_id": ...}` 或 `{"origin": "dynamic", "connection_id", "database", "mode": "sql|table|view|materialized_view", "sql", "schema_name", "object_name"}`；**只允许已保存连接**（同定时任务的 `validated()`），不存密码 |
| mapping | JSON | `{"timestamp": col, "units": {entity_id: col}, "experiment_key": col, "variant_key": col, "dimensions": [col...], "values": [col...]}`，按 kind 校验必填 |
| columns | JSON | 最近一次校验得到的列名与类型（用于生成 SQL 时校验标识符） |
| version | Integer | |
| validated_at | DateTime | |

### 3.3 `metric_definitions` / `metric_versions`

`metric_definitions`：id、name、status（`draft|certified|deprecated`）、owner、tags(JSON)、definition(JSON)、version、updated_at。

`metric_versions`：metric_id、version、definition、created_at、actor —— 认证后每次修改写一行。实验结果快照中**内嵌**当时使用的指标定义，不依赖历史表回放。

`definition` 结构（Pydantic `MetricDefinition`）：

```jsonc
{
  "type": "mean | proportion | retention | ratio | quantile",
  "entity_id": "...",
  "fact_source_id": "...",
  "value": {"column": "amount", "expression": null, "aggregation": "sum|count|count_distinct|max|min"},
  "denominator": null,                   // ratio：同结构的 {fact_source_id, value}
  "filters": [{"column": "store", "op": "in|not_in", "values": ["ios"]}],
  "window": {"delay_hours": 0, "length_hours": null},   // null = 到分析截止
  "retention": {"day_from": 7, "day_to": 7, "basis": "hours_24|calendar_day"},
  "proportion": {"min_count": 1},
  "winsorize": {"mode": "none|fixed|percentile", "upper": 0.999, "lower": null, "ignore_zeros": true},
  "direction": "increase | decrease",
  "cuped": {"enabled": true, "pre_days": 14, "covariate_metric_id": null},
  "guardrail_margin": 0.01,              // 相对非劣效边界
  "quantile": 0.9,                       // quantile 类型
  "format": {"kind": "integer|decimal|percent", "decimals": 2}
}
```

### 3.4 `experiments`

| 列 | 类型 | 说明 |
| --- | --- | --- |
| id | String(36) PK | |
| key | String(255) index | 分流来源中的实验 key |
| name | String(255) | |
| status | String(20) | `draft|running|stopped|decided|archived|aborted` |
| owner | String(255) | |
| document | JSON | 见下 |
| version | Integer | 乐观锁，冲突返回 409（同报表） |
| next_run_at / last_run_at | DateTime | |
| duration_seconds | Float | |
| last_error | String(2000) | |
| lease_until / lease_token | DateTime / String(36) | 同 `DynamicSource` |
| latest_result_id | String(36) | |

`document`：

```jsonc
{
  "description": "", "tags": [],
  "hypothesis": {"change": "", "metric": "", "expectation": "", "reason": ""},
  "entity_id": "...", "assignment_source_id": "...",
  "targeting": [{"column": "platform", "op": "in", "values": ["ios"]}],
  "variants": [{"key": "control", "name": "对照", "weight": 0.5, "is_control": true, "description": ""}, ...],
  "start": "2026-12-01T00:00:00", "end": null, "timezone": "Asia/Shanghai",
  "metrics": {"primary": ["m1"], "secondary": ["m2"], "guardrail": ["m3"], "post_hoc": ["m4"]},
  "stats": {"engine": "frequentist|bayesian", "test": "fixed|sequential", "alpha": 0.05, "power": 0.8,
            "cuped": true, "multiple_exposure": "exclude|first", "planned_units": 200000,
            "sequential_tuning_units": null, "bayes_prior_sd": null},
  "slices": ["platform", "country"],
  "schedule": {"enabled": true, "time": "09:00", "timezone": "Asia/Shanghai"},
  "depends_on": ["<scheduled task id or report id>"],
  "is_aa": false,
  "decision": {"type": "ship|no_ship|iterate|inconclusive", "variant": "b", "reason": "", "learnings": "",
               "next_steps": "", "links": [], "result_id": "...", "decided_at": "..."},
  "locked": {"at": "...", "fields_hash": "..."}       // 启动时预注册字段的哈希，用于"运行后修改"提示
}
```

### 3.5 `experiment_results`（不可变快照）

| 列 | 类型 | 说明 |
| --- | --- | --- |
| id | String(36) PK | |
| experiment_id | String(36) index | |
| created_at | DateTime | 计算完成时间 |
| as_of | DateTime | 分析截止时间（UTC） |
| kind | String(20) | `scheduled|manual|final|backfill` |
| inputs | JSON | 实验设计、内嵌指标定义、来源指纹（数据集快照 ID 或动态 SQL 指纹）、方言、SQL 哈希 |
| stats | JSON | 原始充分统计量（§6.6 输出原样） |
| analysis | JSON | 引擎输出（§7.10） |
| health | JSON | 健康检查输出 |
| duration_seconds | Float | |

保留策略：每实验每天保留最后一份 + 所有 `final`/被决策引用的快照；超过 180 天的日内快照在下次计算后清理（类比数据集 10 天快照策略，但实验需要更长）。

### 3.6 其他

- `experiment_events`（审计）：id、experiment_id、at、actor（`UserProfile.display_name`）、kind（`create|update|start|stop|abort|decide|archive|design_change|metric_added`）、detail(JSON，含字段 diff 与修改原因)。
- 权限：新表 `experiment_permissions`（experiment_id PK、role_ids、user_ids），语义与 `ReportPermission` 完全一致。
- 评论：复用 `chart_comments`，`dashboard_id = experiment_id`，`chart_id = '__experiment__'`；评论 API 加一个实验路由包装，不改表。
- 发布：`published_experiments`（id、name、document、results JSON（发布时的快照或 `follow_latest` 标记）、theme）。
- `DeletedResource.kind` 增加 `experiment|metric|exp_source|entity`。

---

## 4. 校验规则（`schemas.py`）

- 变体：2~10 个；key 唯一，匹配 `^[A-Za-z0-9_.:-]{1,100}$`；恰好一个 `is_control`；权重 >0 且和为 1（容差 1e-6）。
- 指标引用必须存在且非 `deprecated`（已在运行实验中的旧引用允许）；主指标 ≥1；同一指标不得同时出现在两组。
- `slices`、`targeting.column` 必须是分流来源 `mapping.dimensions` 中的文本/日期列（遵守"筛选只用文本和日期维度"规则）。
- 指标 `filters.column` 必须是事实来源的文本/日期列；`value.column` 必须是数值列（`count`/`count_distinct` 除外）。
- `expression` 交给 `compile_expression`，只允许 `[字段]`、数字、`+ - * /`、括号。
- `alpha ∈ [0.001, 0.2]`，`power ∈ [0.5, 0.99]`，`winsorize.upper ∈ (0.9, 1)`，`retention.day_from ≤ day_to ≤ 365`。
- 状态机：只允许 PRD §4.4.2 中的转换；`running` 后修改 `locked` 字段需 `reason`（≥5 字符），写审计并更新 `fields_hash` 差异标记。
- 时间：`start < end`（若有）；时区为合法 IANA（复用 `TimezoneSelect` 与后端校验）。

---

## 5. API 设计

前缀 `/api/experiments`（管理端，受现有 Basic 登录保护）。列表接口统一 `?page=&page_size=10&q=&status=...`，返回 `{items, total}`。

### 5.1 实体与来源

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET/POST | `/entities` | 列表/新建 |
| PUT/DELETE | `/entities/{id}` | 删除被引用时 409，`?confirm_references=true` 无效（实体被引用禁止删） |
| GET/POST | `/sources?kind=` | |
| PUT/DELETE | `/sources/{id}` | 删除被引用 → 409 |
| POST | `/sources/validate` | 执行 `SELECT * FROM (<source>) s LIMIT 20` + 列类型，返回 sample、columns、耗时；支持取消（同 `sources/validate`） |
| POST | `/sources/{id}/discover` | 分流来源：最近 30 天 `GROUP BY experiment_key, variant_key` 返回 key、变体、单元数、首末时间 |

### 5.2 指标

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET/POST | `/metrics` | |
| GET/PUT/DELETE | `/metrics/{id}` | 已认证指标 PUT 写 `metric_versions` |
| POST | `/metrics/{id}/certify` · `/deprecate` | |
| GET | `/metrics/{id}/versions` | 分页 |
| POST | `/metrics/preview` | 未保存定义 + 时间范围 + 人群：返回总体均值、方差、单元数、空值率（功效分析也用） |

### 5.3 实验

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET/POST | `` | 列表/新建 |
| GET/PUT/DELETE | `/{id}` | PUT 带 `version`，冲突 409 |
| POST | `/{id}/copy` | |
| POST | `/{id}/start` · `/stop` · `/abort` · `/archive` | 状态转换；`start` 返回未通过的启动前检查列表（422） |
| PUT | `/{id}/decision` | |
| POST | `/{id}/run` · `/cancel` | 手动计算 / 取消（取消信号沿用 `query_cancel` → DLL cancel 文件） |
| POST | `/{id}/backfill` | `{days: ≤60}` 逐日 as-of 计算，生成 `backfill` 快照（后台串行，可取消） |
| GET | `/{id}/results` | 快照列表（分页 10，仅元数据） |
| GET | `/{id}/results/{rid}` | 完整结果 |
| POST | `/{id}/results/{rid}/reanalyze` | 用新统计设置重算（不跑 SQL，不落库，用于"如果用贝叶斯看"） |
| GET | `/{id}/trend?metric=&variant=` | 从快照序列拼接趋势 |
| GET | `/{id}/sql` | 导出生成的 SQL（只读展示/复制，便于分析师核对，类似 `report_bundle` export-sql） |
| GET | `/{id}/events` | 审计日志分页 |
| GET/POST/PUT/DELETE | `/{id}/comments[...]` | 包装 `chart_comments` |
| GET/PUT | `/{id}/permissions` | |
| POST/DELETE | `/{id}/publish` | |
| POST | `/power` | 功效分析（§9） |
| POST | `/simulate-aa` | P1：本地模拟 A/A |
| GET | `/insights` | P2：胜率、元分析 |

### 5.4 公网只读（`public_access.py`）

- `GET /api/public/experiments/{id}`：仅返回已发布实验的 `published_experiments.document + results`，剔除 SQL、来源配置、连接、单元明细、评论、审计。
- 报表中的实验组件：发布报表时把引用到的实验一并登记，公网读取时校验"实验属于该已发布报表"（与数据集校验同一模式）。

---

## 6. SQL 生成（`sql_builder.py`）

### 6.1 方言抽象

```python
class Dialect(Protocol):
    name: str                       # 'postgres' | 'redshift' | 'duckdb'
    param: str                      # '%s'（共享核心）| '?'（DuckDB）
    def ident(self, name) -> str    # 双引号转义；调用前必须校验 name ∈ source.columns
    def add_hours(self, expr, hours: int) -> str
        # postgres: (expr + %s * INTERVAL '1 hour')  -> 参数化
        # redshift: DATEADD(hour, <int literal>, expr)  -> int() 校验后内联
        # duckdb:   (expr + to_hours(?))
    def percentile(self, expr, q) -> str
        # postgres/redshift: PERCENTILE_CONT(q) WITHIN GROUP (ORDER BY expr)
        # duckdb: quantile_cont(expr, q)
    def to_timestamp(self, expr, column_type) -> str   # 文本时间列解析；本地复用 sql_date/interpreted_source
    def day(self, expr, timezone) -> str               # 按实验时区取日期（每日 SRM、日历日留存）
```

- 方言来源：连接配置 `redshift` 标志 → `redshift`，否则 `postgres`；本地数据集 → `duckdb`。
- 字面量一律参数化（实验 key、时间边界、过滤值）；只有 Redshift 的 `DATEADD` 间隔为经 `int()` 校验后的整数内联。
- 标识符只来自 `experiment_sources.columns`（校验时取得），生成前逐一校验，不在其中直接 422。
- 用户 SQL 作为子查询 `(<sql>) AS src` 嵌入，与动态数据集相同边界，`read_only=True` 执行。

### 6.2 分析时间边界

- `analysis_start = experiment.start`，`analysis_end = min(now, experiment.end or ∞)`；`final` 快照用 `end`；回填用各日 as-of。
- 所有比较用 UTC 时间戳；`timezone` 只用于"日"的切分。

### 6.3 SQL 结构（PostgreSQL 示意，一个实验一条语句）

```sql
WITH
exposures AS (
  SELECT {unit} AS unit_id, CAST({variant} AS VARCHAR(100)) AS variant, {ts} AS ts {, dims}
  FROM ({assignment_source}) AS a
  WHERE {experiment_key} = %s AND {ts} >= %s AND {ts} < %s {AND targeting...}
),
ranked AS (                      -- 切片维度取首次曝光那一行的值
  SELECT e.*, ROW_NUMBER() OVER (PARTITION BY unit_id ORDER BY ts, variant) AS rn,
         COUNT(DISTINCT variant) OVER (PARTITION BY unit_id) AS variant_count   -- Redshift 不支持窗口 COUNT DISTINCT，见 6.5
  FROM exposures e
),
units_all AS (SELECT unit_id, variant, ts AS exposed_at, variant_count {, dims} FROM ranked WHERE rn = 1),
units AS (SELECT * FROM units_all WHERE variant_count = 1),      -- multiple_exposure = 'first' 时去掉此条件

-- 每个事实来源一个 CTE，同一来源的多个指标在同一次 JOIN 中算出
fact_1 AS (
  SELECT u.unit_id, u.variant {, u.dims},
    SUM(CASE WHEN f.ts >= {add_hours(u.exposed_at, delay)} AND f.ts < LEAST({add_hours(u.exposed_at, length)}, %s)
             {AND metric filters} THEN {value} END)                      AS m1_y,
    SUM(CASE WHEN f.ts >= {add_hours(u.exposed_at, -24*pre_days)} AND f.ts < u.exposed_at
             {AND metric filters} THEN {value} END)                      AS m1_x,     -- CUPED 协变量
    COUNT(CASE WHEN ... THEN 1 END)                                      AS m2_cnt,   -- 比例：后面 CASE WHEN m2_cnt >= min_count
    MAX(CASE WHEN f.ts >= {day_from 起点} AND f.ts < {day_to 终点} THEN 1 ELSE 0 END) AS m3_y  -- 留存
  FROM units u
  LEFT JOIN ({fact_source}) AS f
    ON f.{unit} = u.unit_id AND f.ts >= {add_hours(u.exposed_at, -24*max_pre_days)} AND f.ts < %s
  GROUP BY u.unit_id, u.variant {, u.dims}
),
unit_values AS (
  SELECT unit_id, variant {, dims},
         COALESCE(m1_y, 0) AS m1_y, COALESCE(m1_x, 0) AS m1_x,
         CASE WHEN m2_cnt >= {min_count} THEN 1 ELSE 0 END AS m2_y,
         CASE WHEN {add_hours(exposed_at, 24*(day_to+1))} <= %s THEN m3_y END AS m3_y   -- 未满窗口 = NULL，不计入分母
  FROM fact_1 JOIN units USING (unit_id, variant)
),
caps AS (           -- 百分位截尾：在合并样本上算上限（ignore_zeros 时仅非零值）
  SELECT {percentile('m1_y', 0.999)} AS m1_cap FROM unit_values WHERE m1_y <> 0
),
capped AS (SELECT v.*, LEAST(v.m1_y, c.m1_cap) AS m1_yc FROM unit_values v CROSS JOIN caps c),
shift AS (SELECT AVG(m1_yc) AS m1_ky, AVG(m1_x) AS m1_kx, AVG(m2_y) AS m2_ky, AVG(m3_y) AS m3_ky FROM capped)

SELECT 'm1' AS metric, variant, NULL AS slice_dim, NULL AS slice_value,
       COUNT(*) AS n,
       SUM(m1_yc - m1_ky) AS sy, SUM((m1_yc - m1_ky)*(m1_yc - m1_ky)) AS syy,
       SUM(m1_x - m1_kx) AS sx, SUM((m1_x - m1_kx)*(m1_x - m1_kx)) AS sxx,
       SUM((m1_yc - m1_ky)*(m1_x - m1_kx)) AS sxy,
       MAX(m1_ky) AS ky, MAX(m1_kx) AS kx, MAX(m1_cap) AS cap
FROM capped CROSS JOIN shift CROSS JOIN caps GROUP BY variant
UNION ALL ...                         -- 其余指标；留存用 COUNT(m3_y) 作为 n（只计已满窗口）
UNION ALL                             -- 切片：同上再按 (dim, value) 分组，值超过上限归入 '__other__'
UNION ALL                             -- 健康：units_all 按 variant 计数、多重曝光计数、越界计数
UNION ALL                             -- 每日 SRM：按 day(exposed_at, tz), variant 计数
```

要点：

- **平移求和**（减去合并均值 k）避免大额收入在 float64 下 `Σy² − nȳ²` 的灾难性抵消；`stats.py` 用 `ȳ = k + sy/n`，`var = (syy − sy²/n)/(n−1)`。
- 比率指标：分子/分母各自是单元级 y、x，同一行输出 `sy, syy, sx, sxx, sxy`（此时 x 是分母，不是 CUPED 协变量；比率 CUPED 留到 P2，需要 4 个变量的协方差）。
- JOIN 时就把事实表裁剪到 `[最早 pre 起点, analysis_end)`，减少仓库扫描。
- 多个事实来源 → 多个 `fact_k` CTE，最后 `units LEFT JOIN fact_1 ... LEFT JOIN fact_k`。
- 输出行数 = 指标数 × 变体数 ×（1 + Σ切片值数）+ 健康行，与单元数无关。

### 6.4 本地（DuckDB）模式

- 来源：数据集当前快照（`query_snapshot` + `interpreted_source(snapshot, types)`，日期解析与图表一致），参数 `?`。
- 执行：`with query_slots, duckdb.connect()`，`memory_limit='512MB'`、`threads=2`、超时 `Timer → interrupt`，与 `view_query` 相同。
- 本地模式额外开放：单元明细抽样（P2）、Bootstrap 分位数（P2）、模拟 A/A（P1）。

### 6.5 方言差异清单（需在实现时逐项验证）

| 点 | PostgreSQL | Redshift | DuckDB |
| --- | --- | --- | --- |
| 窗口 `COUNT(DISTINCT)` | 不支持 | 不支持 | 支持 |
| 替代 | `MIN(variant) OVER w <> MAX(variant) OVER w` 判断多重曝光 | 同左 | 同左（统一用这种写法） |
| `FILTER (WHERE)` | 支持 | 不支持 | 支持 → **统一用 `CASE WHEN`** |
| 时间加减 | `+ n * INTERVAL '1 hour'` | `DATEADD(hour, n, ts)` | `+ to_hours(n)` |
| 百分位 | `PERCENTILE_CONT ... WITHIN GROUP` | 同（不能与部分聚合混用，故单独 CTE） | `quantile_cont` |
| 时区日期 | `(ts AT TIME ZONE %s)::date` | `CONVERT_TIMEZONE('UTC', tz, ts)::date` | `(ts AT TIME ZONE ?)::DATE` |
| `LEAST` | 有 | 有 | 有 |

### 6.6 结果解析

`runner` 把查询结果按 `(metric, variant, slice_dim, slice_value)` 组织为：

```jsonc
{"metrics": {"m1": {"overall": {"control": {"n":..., "sy":..., "syy":..., "sx":..., "sxx":..., "sxy":..., "ky":..., "kx":..., "cap":...}, "b": {...}},
                     "slices": {"platform": {"ios": {...}, "android": {...}}}}},
 "health": {"units": {"control": 100231, "b": 99876}, "multi_exposed": 312, "out_of_window": 0,
            "unknown_variants": {"c": 12}, "daily": [{"day": "2026-12-01", "control": 5010, "b": 4987}, ...],
            "freshness": {"assignment_max_ts": "...", "fact_max_ts": {"fact_1": "..."}}}}
```

---

## 7. 统计引擎（`stats.py`）

纯函数、无 I/O，输入 §6.6 的统计量 + 设置，输出 §7.10。全部使用 `float`，`statistics.NormalDist()` 提供 Φ 与 Φ⁻¹。

### 7.1 基础量

对变体 v：`n`，`ȳ = ky + sy/n`，`s²_y = (syy − sy²/n)/(n−1)`，同理 `x̄, s²_x`，`s_xy = (sxy − sy·sx/n)/(n−1)`。
`n < 30`（任一组）或对照均值为 0（相对提升无定义）时，该比较标记 `insufficient` 不出结论。

### 7.2 均值 / 比例 / 留存

- 估计量方差 `V_v = s²_y / n_v`（比例/留存为 0/1 变量，公式自动等价于 `p(1−p)/n` 的无偏版本）。
- 绝对差 `Δ = ȳ_T − ȳ_C`，`Var(Δ) = V_T + V_C`。
- **相对提升（判定口径）**：`L = ȳ_T/ȳ_C − 1`，Delta 方法
  `Var(L) ≈ V_T/ȳ_C² + ȳ_T²·V_C/ȳ_C⁴`。
- 显著性、CI、颜色均基于相对提升；绝对差的 CI 同时展示。

### 7.3 比率指标（Delta 方法）

单元级分子 y、分母 x，`R_v = ȳ_v / x̄_v`：

`Var(R_v) ≈ (1/n)·( s²_y/x̄² − 2·ȳ·s_xy/x̄³ + ȳ²·s²_x/x̄⁴ )`

再按 §7.2 的相对提升公式，以 `R_v` 与 `Var(R_v)` 代入。分析单元 = 随机化单元，故无需聚类修正。

### 7.4 CUPED

- 协变量 x 为同一指标曝光前 `pre_days` 天的值（或指定协变量指标）。
- θ 用**合并组内**估计：`θ = Σ_v (n_v−1)·s_xy,v / Σ_v (n_v−1)·s²_x,v`。
- 调整均值 `ȳ_v* = ȳ_v − θ·(x̄_v − x̄_pool)`，`x̄_pool` 为全体加权均值。
- 调整方差 `V_v* = (s²_y − 2θ·s_xy + θ²·s²_x)/n_v`。
- 之后用 `ȳ*`、`V*` 走 §7.2。展示方差缩减比例 `1 − Σ V* / Σ V`；`Σ s²_x = 0`（如全新用户实验）时自动跳过。
- 预实验偏差检查（健康）：对 x̄ 做 §7.2 的检验，p < 0.001 告警。

### 7.5 固定样本检验

`z = L / SE(L)`，`p = 2·(1 − Φ(|z|))`，`CI = L ± z_{1−α'/2}·SE`，α' 为校正后的水平（§7.7）。
样本量未达 `planned_units` 时结论标记 `underpowered`，界面灰显结论（PRD §4.7.1）。

### 7.6 序贯检验（mSPRT，正态混合，始终有效 CI）

对估计量 `L`、方差 `V = Var(L)`、混合方差 `τ²`：

`half_width = sqrt( V·(V+τ²)/τ² · ( −2·ln α' + ln((V+τ²)/V) ) )`，`CI = L ± half_width`。

- 推导：混合似然比 `Λ = sqrt(V/(V+τ²))·exp(τ²L²/(2V(V+τ²)))`，`Λ ≥ 1/α'` 等价于上式边界。
- 始终有效 p 值：`p_t = min(1, min_{s≤t} 1/Λ_s)`，`runner` 从上一快照读取历史最小值累积（回填快照按日期顺序计算）。
- **τ² 调参**：令单位方差 `σ̂² = N·V`（N 为当前总单元数），在规划总量 `N*`（默认 `planned_units`，缺省取 `max(5000, 2N)`）处近似最优：
  `τ² = σ̂² · ( −2·ln α' + ln(−2·ln α' + 1) ) / N*`。
- 显著 ⇔ CI 不含 0。

### 7.7 多重比较

| 场景 | 固定样本 | 序贯 |
| --- | --- | --- |
| 多个实验组 vs 对照（主指标） | Holm-Bonferroni（按变体） | Bonferroni α/(k−1) |
| 多个主指标 | Holm（与上合并为一族） | Bonferroni |
| 次要指标 × 变体 | Benjamini-Hochberg（q = α）；CI 用 FCR 调整 α·R/m（Benjamini-Yekutieli） | Bonferroni |
| 护栏 | 不校正（单侧非劣效检验更保守） | 同左 |
| 切片 | BH，按 (指标, 切片维度) 为一族 | Bonferroni |

输出同时保留原始 p 与校正后 p/结论，界面默认显示校正后结论。

### 7.8 护栏（非劣效）

边界 m（相对，如 0.01）。以"越高越好"为例：
- 通过：单侧 `1−α` 下界 `L − z_{1−α}·SE > −m`；
- 失败：显著变差（双侧 CI 上界 < 0）；
- 其余：未定。方向为"越低越好"时符号取反。序贯模式用 §7.6 的边界替代 z。

### 7.9 贝叶斯视图

- 似然 `L ~ N(L̂, V)`；先验 `N(0, σ_p²)`，σ_p 缺省为无信息（σ_p→∞），可设组织级先验（如 0.3）。
- 后验 `μ = (L̂/V)/(1/V + 1/σ_p²)`，`σ² = 1/(1/V + 1/σ_p²)`。
- 胜出概率 `P(L>0) = Φ(μ/σ)`（方向为降低时取 `Φ(−μ/σ)`）。
- 期望损失（选实验组的风险）`E[max(0, −L)] = σ·φ(μ/σ) − μ·Φ(−μ/σ)`；对照同理。
- 95% 可信区间 `μ ± 1.96σ`。

### 7.10 输出结构

```jsonc
{"comparisons": [{
   "metric": "m1", "role": "primary", "variant": "b", "slice": null,
   "control": {"n": 100231, "mean": 0.0412, "var": ...}, "treatment": {...},
   "absolute": {"estimate": 0.0013, "ci": [0.0004, 0.0022]},
   "relative": {"estimate": 0.0316, "ci": [0.0101, 0.0531], "se": 0.0109},
   "p_value": 0.0037, "p_adjusted": 0.0074, "significant": true, "direction": "good|bad|neutral",
   "guardrail": "pass|fail|inconclusive|null",
   "cuped": {"theta": 0.61, "variance_reduction": 0.37},
   "bayes": {"chance_to_win": 0.998, "expected_loss": 0.00002, "credible_interval": [...]},
   "flags": ["underpowered", "insufficient", "post_hoc"]
 }],
 "summary": {"recommendation": "ship|no_ship|keep_running|investigate", "reasons": ["srm_ok", "primary_win", "guardrails_pass"]},
 "progress": {"units": 200107, "planned": 220000, "days": 12}}
```

`summary.recommendation` 是确定性规则：健康严重失败 → `investigate`；未达样本（固定）或 CI 未分离（序贯）→ `keep_running`；主指标显著变好且护栏无失败 → `ship`；主指标显著变差或护栏失败 → `no_ship`。界面文案由前端按 reasons 组装并本地化。

### 7.11 分位数（P2）

本地模式：单元级值上做 Poisson Bootstrap（每单元权重 ~Poisson(1)，B=1000，DuckDB 中用 `random()` 生成），取差值分位 CI；下推模式不支持分位数指标（编辑器中置灰并提示"需本地数据集"）。

---

## 8. 健康检查（`health.py`）

| 检查 | 实现 |
| --- | --- |
| SRM | `χ² = Σ (O_v − E_v)²/E_v`，`E_v = N·w_v`，df = k−1；p = 正则化上不完全伽马 `Q(df/2, χ²/2)`（自实现：级数 + 连分式，参照 Numerical Recipes `gammq`，单测对照已知值）；p < 0.001 → `critical` |
| 每日 SRM | 按 `health.daily` 每日做同一检验，标出首个 p<0.001 的日期 |
| 多重曝光 | `multi_exposed / units_all`：>1% warn，>5% critical |
| 曝光越界 | 来源中该 key 在 `[start, end)` 外的单元占比（单独计数，不进入分析） |
| 未知变体 | 不在 `variants` 中的 key 及单元数 → warn（这些单元不进入分析） |
| 新鲜度 | `max(ts)` of 分流/事实来源 < `as_of − 24h` → warn（动态来源从 SQL 健康行取；本地取快照 `created_at`） |
| 预实验偏差 | §7.4 |
| 空值率 | 指标 `COUNT(y 非零)/n` 低于 0.1% 且历史预览不是这样 → warn |
| 样本不足 | §7.5 |
| 冲突/交互（P2） | 同分流来源同时段运行中实验的单元交集：额外一条 SQL 统计交叉计数，做 k×j 卡方独立性检验 |

输出 `[{code, severity: info|warn|critical, value, threshold, detail}]`；任一 `critical` → 列表红色图标 + 详情红色横幅 + `recommendation = investigate`。

---

## 9. 功效分析（`power.py`）

- 输入：基线均值 μ、单位方差 σ²（`/metrics/preview` 估计或手填）、相对 MDE δ、α、1−β、变体权重 w、每日新增单元 r、CUPED 相关系数 ρ（可选，从预览的 x/y 协方差估计）。
- 固定样本，总样本量：
  `N = (z_{1−α'/2} + z_{1−β})² · σ²(1−ρ²) · (1/w_C + 1/w_T) / (δ·μ)²`，α' 为多变体 Bonferroni 后的水平；比例指标 σ² = p(1−p)。
- 天数 `D = ceil(N / r)`；同时输出 `D ∈ [7, 56]` 的 MDE 曲线（反解 δ）。建议运行天数至少 7 天以覆盖周周期，界面提示。
- 序贯：在 N 网格上求最小 N 使 `P(|L̂| > half_width_N) ≥ 1−β`，`L̂ ~ N(δ, V_N)`，`half_width_N` 用 §7.6（τ² 按该 N 设定）；输出相对固定样本的膨胀系数。
- 输出写回 `document.stats.planned_units`。

---

## 10. 执行与调度（`runner.py`）

### 10.1 计算流程

```text
claim(experiment, lease 3600s) ─失败→ 409 "正在计算"
  → 读取实验 + 内嵌指标定义 + 来源 → 生成 SQL（按来源分组：同一连接的来源合并为一条 SQL；
     来源跨连接或混合本地/动态时，按来源拆分为多条，统计量在 Python 端按 unit 无法合并 → 拒绝）
  → 执行：dynamic_slot() + query_result(config, sql, params, read_only=True) 或 DuckDB
  → 解析 §6.6 → health.py → stats.py → 写 experiment_results（事务内）+ 清单文件（原子写）
  → release(lease, last_run_at, duration, last_error=None, latest_result_id)
异常 → release(last_error=...)，不动 latest_result_id（失败保留上次成功结果）
```

- **一个实验的分流来源与全部事实来源必须在同一连接（或同为本地数据集）**：保存实验时校验，跨连接的 JOIN 无法下推。需要跨库时，用现有"定时任务"先把数据落到同一仓库/数据集。
- 取消：`POST /{id}/cancel` 设置该实验运行的 `Event`，经 `query_cancel` 传给共享核心 cancel 文件；DuckDB 走 `connection.interrupt()`。
- 前端运行状态复用 `RunStatus.tsx`、`RunNotifier.ts`（运行中图标、耗时、完成/失败 Toast）。

### 10.2 结果缓存

`inputs` 哈希（SQL + 参数 + 来源快照 ID/动态来源 `last_run_at`）与上一份快照相同且 `as_of` 同日时，手动计算直接返回上一份（`?force=true` 跳过），避免重复打仓库。

### 10.3 调度

- `scheduler.run` 循环中增加：`status in (running)` 且 `schedule.enabled`、到达每日时间、上游节点完成（`report_predecessors_done` 同语义）、租约空闲 → 后台线程计算。
- `stopped` 且无 `final` 快照 → 立即生成 `final`。
- `link_graph`（`api/scheduled_queries.py`）把实验作为节点纳入（`depends_on` 来自 `document.depends_on`），统一做环检测；任务流 UI 中实验节点用 `FlaskConical` 图标。
- `MYBI_SCHEDULER=false` 时 API 不跑调度（独立 scheduler 进程负责），与现有一致。
- 服务器多 worker：租约保证同一实验只算一次。

### 10.4 回填

`/backfill` 对 `as_of = start+1d … today` 逐日计算（最多 60 天，串行，单租约内），用于实验中途接入 MyBI 或修改指标后重建趋势；序贯 p 值按日期顺序累积。

---

## 11. 存储、同步、备份

### 11.1 清单文件

`settings.experiment_root`（默认 `MyBI.exe` 同级 `experiments/`，服务器可用环境变量 `EXPERIMENT_ROOT`）：

```text
experiments/<fingerprint>.json            实验（document + 状态 + 引用的指标/来源指纹）
experiments/<fingerprint>.results.jsonl   结果快照（每行一份，追加写；清理时整体原子重写）
metrics/<fingerprint>.json                指标（含 versions）
experiment-sources/<fingerprint>.json     实体与来源（只含 connection_id 引用，不含密码）
```

- 用 `storage.atomic_json`、`rollback_files`、`resource_identity`，路径通过新函数 `experiment_path()` 等获取，不硬编码。
- 引用通过指纹映射，导入时重映射（同 `report_path` 的数据集指纹映射）。

### 11.2 导出/导入（`api/backup.py`）

`export-all` ZIP 增加上述目录；`import-all` 合并（已存在保留）。实验引用的数据集必须一起导出（沿用报表导出逻辑）。

### 11.3 文件夹同步（`folder_sync.py`）

扫描新目录；校验引用的指标、来源、数据集存在，不完整资源跳过并记日志；`DeletedResource` 中的不再导入。

### 11.4 云同步（`api/cloud_sync.py`）—— 重点

- 新增资源类型作为**可选键**；对端缺少这些键（旧版本）时，**视为对端不支持，不视为删除**，本地数据保持不变。删除只能通过 `DeletedResource` 传播。（吸取旧版对端剥离报表任务、复活已删报表的教训。）
- merge 时实验 `version` 高者胜；结果快照按 id 并集，不覆盖。
- 公司版 `MYBI_CLOUD_SYNC=false` 时整个云同步不可用，实验同样不同步，无需额外处理。

---

## 12. 前端实现

### 12.1 导航与路由

- `App.tsx` 侧栏加 `FlaskConical` 按钮，`ModulePanel` 增加 `experiments`，`modulePaths.experiments = '/experiments'`；`main.py` 增加 SPA 路由 `/experiments`、`/experiments/{id}`、`/experiments/metrics`、`/experiments/sources`。
- 模块内容全部放在 `frontend/src/experiments/`，`App.tsx` 只做挂载，避免继续膨胀。

### 12.2 页面布局（遵守 `docs/ui-guidelines.md`）

- 列表页：§3.2 列表页布局；`Pagination.tsx` 10 行；`actionsHeading.ts` 对齐"操作"标题；行操作按钮等宽、紧凑；删除用 10 秒撤销 Toast。
- 编辑页：§3.3 设置页分段布局；二级设置（统计设置、指标窗口、截尾、CUPED）用 `PropertyDrill` 风格的下钻行（名称左、当前值 + `›` 右）。
- 详情页：顶部摘要条 + 页签；健康横幅置顶；记分卡为表格，CI 用行内条（共享 x 轴 0 线、两端须、点估计），颜色按方向语义色。
- 所有数值经 `format.ts` → `fieldDisplay.ts` 显示，不改原值；提升默认百分比 2 位，p 值 `<0.001` 形式。
- 搜索选择用 `SearchSelect.tsx`；时区用 `TimezoneSelect.tsx`；时间用 `TimePicker.tsx`。

### 12.3 状态与请求

- `experiments/api.ts` 封装请求，冲突 409 时提示"已被其他人修改，请刷新"（与报表一致）。
- 运行中实验详情每 15 秒轮询 `last_run_at`（同已打开报表的元数据轮询），有新快照则刷新；不触发计算。

### 12.4 画布组件

在 `charts/registry.ts` 新增三个"非数据集"类型（`source: 'experiment'`），`ChartView.tsx` 对该来源走 `/api/experiments/{id}/results/latest` 而非 `view-query`：

| 类型 | 属性栏配置 | 渲染 |
| --- | --- | --- |
| `experiment-scorecard` | 实验、变体、指标分组（主/次/护栏）、显示列（绝对差/p 值/胜出概率） | HTML 表格（复用 `Scorecard.tsx`） |
| `experiment-forest` | 实验、变体、指标 | ECharts `custom` 系列画误差条 + `scatter` 点估计，0 参考线用 `markLine` |
| `experiment-trend` | 实验、变体、指标、横轴（日期/曝光后天数） | ECharts 折线 + `line` 区域带（CI 上下界堆叠） |

- 组件从**工具栏**添加、在**属性栏**配置；不出现在筛选控件逻辑中（画布筛选不作用于实验组件，属性栏注明）。
- 报表发布：`publication-datasets` 同步收集引用的实验 ID；发布语义 `follow_latest`（默认，同动态数据集）或"固定当前快照"（同静态数据集）。
- 标注：报表时间序列图的 Annotation 设置中增加"实验事件"来源：选择实验后，开始/结束为竖线、运行期为区间、决策为点标注。

### 12.5 本地化

- 文案在代码中以中文 `t("…")` 书写，英文进 `locales/en.json`；统计术语统一表：
  提升 Lift、置信区间 Confidence interval、显著 Significant、护栏指标 Guardrail metric、样本比例失衡 Sample ratio mismatch (SRM)、胜出概率 Chance to win、期望损失 Expected loss、方差缩减 Variance reduction、序贯检验 Sequential testing、预注册 Pre-registration。
- 实验名、变体名、指标名、假设内容属用户数据，不翻译。

### 12.6 图标（仅 Lucide，经 `Icon.tsx`）

实验 `FlaskConical`、指标库 `Gauge`、数据来源 `Database`（已有则复用）、健康正常 `ShieldCheck`、健康异常 `ShieldAlert`、决策 `Scale`、主指标 `Target`、历史 `History`、样本量 `Calculator`、洞察 `Lightbulb`、分流层 `Layers`。

---

## 13. 权限与安全

- 管理端全部接口在现有登录之后；`experiment_permissions` 与报表权限同语义（账号体系接入后统一生效）。
- 公网只读入口只暴露已发布实验结果（§5.4）；`/sql`、来源、指标定义明细、审计、评论均不在公网路由中。
- SQL 生成安全：标识符白名单 + 转义；字面量参数化；用户 SQL 只能作为只读子查询；`read_only=True`。
- 日志不记录 SQL 参数中的用户数据与连接信息（沿用现有日志规范）。

---

## 14. P3 分流（`assignment.py`）

- 算法：`bucket = murmur3_x86_32(f"{salt}:{unit_id}".encode('utf-8'), seed=0) % 10000`。Python 端纯实现（~30 行），附测试向量（unit_id → bucket）供游戏服务端（C#/Go/Lua 等）对照。
- 层：`layers(id, name, salt, buckets_total=10000)`；层内实验分配不重叠桶段 `[from, to)`；实验内按权重再切分子段。
- 保留组：独立 salt 的全局层，`bucket < holdout_pct·10000` 的单元不进任何实验。
- 放量：只允许扩展桶段（新增桶分到各变体时保持已分配单元不变）；改变已有映射的操作强制新 salt 并把实验置为"需重新开始"。
- 规范导出：`GET /api/experiments/assignment-spec` 版本化 JSON（层、实验、桶段、定向规则、版本号、生成时间）。
- 只读分流接口：作为公网只读监听的可选路由（或独立端口，复用 `public_access.py` 的监听框架），`GET /assign?layer=&unit=&attrs=` 返回变体与规范版本；无写操作。
- 对账：用分流来源中的实际曝光与规范计算的期望变体比对，不一致率 > 0.1% → 健康检查 `assignment_mismatch` critical。

---

## 15. 测试计划（实现时编写；按项目规则，未经要求不运行）

| 测试 | 内容 |
| --- | --- |
| `backend/tests/experiments/test_stats.py` | 固定测试向量：Welch、比例、Delta 比率、CUPED、序贯半宽、贝叶斯、Holm/BH，与 R / scipy 离线结果对比（向量写死在测试里，不引入 scipy） |
| `test_health.py` | SRM 卡方 p 值（df=1..5 已知值）、多重曝光阈值 |
| `test_power.py` | 与 G*Power / R `power.prop.test` 结果对比 |
| `test_sql_builder.py` | 三方言快照测试；标识符白名单拒绝；DuckDB 下用合成 Parquet 端到端，与 Python 直接计算的单元级结果一致 |
| `test_runner.py` | 失败保留上次结果、租约冲突、取消、缓存命中、回填顺序与序贯 p 累积 |
| `test_experiments_api.py` | 状态机、锁定字段修改需理由、引用保护、乐观锁 409、导出/导入、云同步缺键不删除 |
| `tests/browser_experiments.py` | 列表分页与操作列对齐、编辑器、记分卡、画布组件添加与发布、中英切换 |
| 模拟 A/A | 1000 次 A/A × 30 次查看，序贯假阳性率 ≤ α，固定样本每日偷看假阳性率明显 > α（作为对照证明） |

---

## 16. 实施步骤

### P0（建议 4 个里程碑）

1. **M0-1 数据层**：模型（§3）、schemas、实体/来源/指标 CRUD API、来源校验与 key 自动发现、清单文件。前端：模块框架、导航、数据来源页、指标库（均值/比例/留存）。
2. **M0-2 引擎**：`sql_builder`（三方言，均值/比例/留存、窗口、截尾、健康行、每日 SRM）、`stats`（§7.1/7.2/7.5/7.6/7.7 Holm/Bonferroni、§7.8）、`health`（SRM、多重曝光、越界、未知变体、新鲜度、样本不足）、`power`（固定 + 序贯）。
3. **M0-3 实验**：实验 CRUD、状态机与锁定、审计、`runner`（租约/取消/快照/失败保留/缓存）、调度与任务图节点、`/sql` 导出。前端：列表、编辑器、样本量计算器、详情（概览/趋势/健康/历史）。
4. **M0-4 集成**：导出/导入、文件夹同步、云同步、本地化补齐、`ui-guidelines.md` 登记新模式、构建并重启 `MyBI.exe` 验收。

### P1
比率指标、CUPED、BH/FCR、贝叶斯与 reanalyze、维度切片、曝光后天数趋势、预实验偏差、空值率、决策与知识库、评论、权限、发布与公网只读、门户、画布三组件、实验标注、A/A 与模拟 A/A、模板、回填。

### P2
分位数 + Bootstrap、异质效应、冲突与交互、通知（应用内 + Webhook）、洞察与元分析、单元明细抽样、比率 CUPED。

### P3
§14 全部。

### 每个里程碑的交付动作
构建前端与 EXE → 重启 `MyBI.exe` → 用户验收；用户说「发布到公司」时按 `AGENTS.md` 流程发布。

---

## 17. 待确认事项

1. 公司统一曝光表的实际表名、列名与语义（"分配"还是"实际触发"），是否已有 `experiment_key` 列。
2. 随机化单元：玩家 ID 还是设备 ID；跨设备登录如何处理。
3. 主要指标所在的事实表是否与曝光表在同一个 Redshift 库（决定能否下推单条 SQL）。
4. 是否需要 P3 分流，还是游戏服务端已有分流系统（若已有，P3 只做"对账"）。
5. 组织默认统计设置：α=0.05、序贯检验默认开启、CUPED 14 天是否认可。
6. 结果快照保留期（默认 180 天）。

---

## 18. 历史开发进度（更新于 2026-12-12，第 4 轮）

状态：✅ 已完成　◐ 部分完成　⬜ 未开始。代码均在 `main` 工作区，未提交。验证方式：后端导入检查、前端类型检查与构建、DuckDB 合成数据冒烟脚本（统计、健康检查、功效、切片与异质效应、交互检验、模拟 A/A、单元抽样、分位数、比率 CUPED、曝光后天数），以及接口探测；尚未在真实曝光表上端到端运行。

### 18.1 P0

| 项 | 状态 | 实现位置 / 说明 |
| --- | --- | --- |
| 数据模型 | ✅ | `backend/app/experiments/models.py`：`experiment_sources`、`experiment_metrics`、`experiments`、`experiment_results`、`experiment_events`。与 §3 的差异：没有独立的 `experiment_entities` 表，单元字段由每个来源的 `mapping.unit` 指定；指标历史放在 `metric.history` JSON 里，不单独建 `metric_versions` 表 |
| 数据来源 CRUD + 实验 key 发现 | ✅ | `api.py` `/api/experiment-sources`；前端 `SourcesPage.tsx` |
| 指标库（均值 / 比例 / 留存 / 比率 / 分位数） | ✅ | 窗口、筛选（只能用文本 / 日期字段）、截尾（百分位 / 固定上限）、方向、CUPED、护栏边界、显示格式；认证、废弃、被引用时不能删；`MetricLibrary.tsx` |
| SQL 生成（PG / Redshift / DuckDB） | ✅ | `sql_builder.py`；只返回各组的充分统计量；动态数据集在同一个库时下推到数据库，否则用本地快照 |
| 统计引擎 | ✅ | `stats.py`：Delta 法相对提升、mSPRT 序贯检验、固定样本检验、Holm / BH / Bonferroni、护栏非劣效、贝叶斯、确定性建议 |
| 健康检查 | ✅ | `health.py`：SRM、每日 SRM、多重曝光、未知变体、开始前曝光、新鲜度、预实验偏差、样本不足、曝光空值率 |
| 功效分析 | ✅ | `power.py` + `PowerCalculator.tsx`（含序贯检验膨胀系数和 MDE 曲线） |
| 实验 CRUD、状态机、预注册锁定、审计日志 | ✅ | `api.py`；运行后修改锁定字段需要填原因，事后添加的指标标为 post hoc |
| 执行器（租约、取消、失败保留上次结果、清理） | ✅ | `runner.py`；清理规则按分析截止日保留每天最后一次结果 |
| 调度与依赖 ETL 定时任务 | ✅ | `scheduler.py` 调 `run_due()`：运行中的实验每日计算；停止后补最终结果，失败后每小时最多重试一次。实验文档 `depends_on` 可选若干独立定时任务（`/api/scheduled-queries`，不含报表上游任务）：到点后等这些任务在上次计算之后成功跑完（无租约、无错误）再算，最多等 12 小时（`runner.DEPENDENCY_WAIT`），之后照常计算，由新鲜度检查提示。与 §10.3 的差异：不作为报表任务图里的节点显示 |
| 前端：列表、编辑器、详情（结果 / 趋势 / 切片 / 健康 / 设计 / 历史 / 日志） | ✅ | `ExperimentsPage.tsx`、`ExperimentEditor.tsx`、`ExperimentDetail.tsx`。编辑器用分卡片表单，没有改成 `PropertyDrill` 下钻（§12.2）；运行中详情每 3 秒轮询 |
| 导出 / 导入、云同步 | ✅ | `api/backup.py` 的 MERGE_TABLES 和 `api/cloud_sync.py` 的 VOLATILE 字段；旧版对端缺表时不当作删除 |
| 清单文件 / 文件夹同步（§11.1、§11.3） | ⬜ | 有意推迟。实验数据只在数据库里，靠导出 / 导入和云同步迁移。文件夹同步要为来源、指标、实验各写一套文件格式、身份映射（同 `ResourceIdentity`）和删除墓碑，并处理指标被不同电脑分别修改的冲突；在两台电脑确实需要通过共享文件夹互通实验之前，收益不抵复杂度 |
| 本地化、UI 规范登记 | ✅ | `locales/en.json`；`docs/ui-guidelines.md` §3.3.1 |

### 18.2 P1

| 项 | 状态 | 实现位置 / 说明 |
| --- | --- | --- |
| 比率指标、CUPED、BH、贝叶斯、reanalyze 预览 | ✅ | 结果页可以临时切换检验方式、CUPED 和贝叶斯视图，不保存。CUPED 支持均值、比例和比率指标（比率见 18.3） |
| 预实验偏差 | ✅ | 健康检查 `pre_period_bias` |
| 空值率检查 | ✅ | 健康 SQL 新增 `null_rows`：当前实验 key 下单元、变体或时间为空（含时间无法解析）的曝光行。占比 > 20% 严重、> 1% 警告，否则只提示；健康页附排查说明 |
| 维度切片 + 异质效应 | ✅ | 实验文档 `slices`（分流来源中的文本 / 日期字段，最多 5 个）。每个维度一条 SQL，按（变体, 分组）聚合，单元数前 20 的分组单独列出，其余合并为 `__other__`，空值为 `__null__`。切片按固定样本检验，并对分组数做 Bonferroni 校正；异质效应用 Cochran Q 检验（p < 0.01）。切片结果不影响建议。详情页“切片”页签 |
| 回填 | ✅ | `POST /api/experiments/{id}/backfill`：从开始起每天本地零点为截止补算一次，已有结果的日期跳过，按时间顺序串联序贯 p 值，不计算切片，最多 180 天；趋势页“回填历史”按钮 |
| 决策与知识库 | ✅ | 记录决策（结论、理由、学到了什么、后续动作）；“洞察”页的决策知识库可搜索 |
| 画布组件 | ✅ | 与 §12.4 不同：没有做三个独立类型，而是一个 `experiment` 类型，用 `experimentView` 切换记分卡 / 提升区间图 / 累计提升趋势；从工具栏“实验结果”添加，在属性栏选实验、变体和指标分组。数据来自 `GET /api/experiments/{id}/tile`，载荷已裁剪，不含 SQL、来源、筛选和决策备注 |
| 发布与公网只读 | ✅ | `public_access.py` 的 `GET /api/public/{report}/experiments/{id}/tile` 只允许访问已发布报表中实验组件或画布实验标注引用的实验；门户沿用登录后的接口。离线导出页不显示实验结果 |
| 实验标注（叠加到报表时间序列图） | ✅ | 画布 `ReportTab.experimentAnnotations`：未选中组件时，属性栏“实验标注”下钻勾选实验（只列已开始的）。每个实验生成两条标注：运行区间（开始 → 结束，运行中到今天）和决策日期（附结论），与数据集标注合并后交给支持标注的图表。`CanvasTile.tsx` 的 `useExperimentAnnotations` / `ExperimentAnnotationSettings` |
| 评论 | ✅ | 实验组件显示评论按钮，沿用报表评论 |
| 权限 | ◐ | 沿用项目现状：`api/access.py` 的角色与报表权限目前只是配置，接口不做强制校验，实验接口与其他管理端接口一样在登录之后；发布后只读访问已按上行限制。等项目整体开始强制权限时再给实验加对象级权限 |
| A/A 测试 + 模拟 A/A | ✅ | 实验可标为 A/A，“洞察”页统计 A/A 假阳性次数。`POST /api/experiments/{id}/aa-simulation`：只取对照组单元，按 100 个盐值用 `md5(unit_id#salt)` 首位十六进制（0–7 / 8–f）一分为二，一条 SQL 返回（盐值, 半组）充分统计量；每个指标按固定样本检验统计显著比例，并给出上限 α + 2·√(α(1−α)/次数) 和随机拆分的提升 2.5%–97.5% 范围。设计页“诊断”卡片。合成数据下 4 个指标的假阳性率为 5%–9%（100 次） |
| 曝光后天数趋势 | ✅ | GET /api/experiments/{id}/exposure-days?days=14（3–28）、Build.exposure_days_sql：第 D 天只统计曝光后 [D, D+1) 天内的行为，只包含这一天已过完的单元，每个指标每天一组充分统计量，一条 SQL 按变体聚合。按天固定样本区间，不做多重校正，只用于看新奇 / 学习效应，不影响建议。支持均值和比例指标，固定上限截尾生效，百分位截尾不适用。趋势页
| 模板 | ◐ | 用“复制实验”代替（复制设计、指标和统计设置，状态回到草稿） |

### 18.3 P2

| 项 | 状态 | 实现位置 / 说明 |
| --- | --- | --- |
| 通知（应用内 + Webhook） | ✅ | `notify.py`：订阅的事件有建议变化、出现严重健康问题、达到计划样本量、最终结果。触发后写入日志（kind `alert`），配置了 Webhook 时同时推送；支持通用 JSON / Slack、企业微信、飞书、钉钉，消息可选中文或英文，编辑器里有“发送测试”。推送失败只记日志，不影响计算 |
| 洞察与元分析 | ✅ | `GET /api/experiments/insights` + `Insights.tsx`：上线率、显著率、上线实验主指标提升中位数、A/A 假阳性、决策知识库、指标敏感度 |
| 冲突检测 + 交互检验 | ✅ | `GET /api/experiments/{id}/overlaps` 列出同一分流来源上时间重叠的实验，key 相同时标红。`POST /api/experiments/{id}/interaction`（`other_id`）：把每个单元在另一实验中的变体（取最小值，未进入为 `__none__`）作为分组，复用切片统计；各分组提升差异用 Cochran Q 检验，显著即提示两个实验相互影响。设计页同期实验列表“检验交互”按钮。合成数据（两个独立实验）下各指标 p 均 > 0.08，未误报 |
| 分位数指标 | ✅ | 指标类型 `quantile`（`quantile.q`，1%–99%）。方法与 §7 的 Bootstrap 不同：仓库端按单元取值排序，用顺序统计量置信区间——秩 `q ± z·√(q(1−q)/n)` 处的取值作为下 / 上界，方差取 ((上 − 下) / 2z)²，再进入同一套 Delta 法、序贯检验和多重校正。不需要把单元数据拉回本地。Redshift 一条查询只允许一个排序聚合，所以每个分位数指标单独一条 SQL。不支持截尾和 CUPED，也不进入切片 |
| 单元明细抽样 | ✅ | `GET /api/experiments/{id}/sample`：按单元 ID 排序的前 100 个单元的变体、曝光时间和各指标单元级取值（截尾后）；设计页“诊断”卡片 |
| 比率指标 CUPED | ✅ | 协变量是同一单元曝光前的分子 a、分母 b。SQL 额外返回 Σa、Σb 以及 y、x、a、b 之间余下的 9 个二阶矩；stats.ratio_cuped 用 Delta 法把实验期比率和曝光前比率线性化（ψ = (y − R·x)/x̄，φ = (a − R'·b)/b̄），θ 跨变体合并 Cov(ψ, φ)/Var(φ)，估计 R − θ·(R' − R'_合并)，方差 (Var ψ − 2θ·Cov + θ²·Var φ)/n。曝光前分母合计为 0 时退回普通比率。合成数据下与逐单元直接计算的 θ、估计值、标准误完全一致 |

### 18.4 P3

| 项 | 状态 | 说明 |
| --- | --- | --- |
| 自建分流（哈希分桶、互斥层、保留组、分流规范导出、对账） | ⬜ | 先等 §17 第 4 项确认游戏服务端是否已有分流系统；已有时 P3 只做曝光对账 |

### 18.5 测试

按项目规则，未经要求不运行测试。已写的测试文件（未运行）：
- `backend/tests/experiments/test_stats.py`：卡方分位点（df = 1–5）、SRM、Holm / BH、z 值、比例功效与闭式解一致（23.86 万）、序贯膨胀系数、均值提升与区间、异质效应、分位数方差。
- `backend/tests/experiments/test_sql_builder.py`：字面量拒绝反斜杠 / 空字符、单引号转义；DuckDB 端到端均值指标与 Python 直接计算的 n、Σy、Σy² 一致；模拟 A/A 拆分可重复、只取对照组、两半大致均衡。
- `backend/tests/experiments/test_health.py`：SRM 正常 / 严重、多重曝光与曝光空值率的三档阈值、无单元、严重问题时不给上线建议。
- `backend/tests/experiments/test_experiments_api.py`：创建与乐观锁 409、变体校验（重复 key、无对照、权重之和）、开始前检查、复制为草稿、草稿不能回填、删除、未知前置任务、Webhook 协议、功效接口、洞察接口。

§15 中的 `test_runner.py`（需要数据集快照夹具）、`tests/browser_experiments.py` 和 1000 次 × 30 次查看的序贯模拟 A/A 还没写；`test_power.py` 的内容并入了 `test_stats.py`。

会话冒烟脚本用合成 Parquet 数据，已确认：
- 均值、比例、留存、比率四类指标正确，CUPED 有效。
- SRM 与卡方值和已知结果一致。
- 功效计算与 `power.prop.test` 量级一致。
- 切片能找出“只在 NZ 生效”的效应（Q = 44，p < 0.001）。
- 两个独立实验的交互检验不误报。
- 模拟 A/A 的假阳性率在 α 附近。
- 中位数指标的提升（实验组 +30% 的子群体带来约 +9%）及其区间。
- 比率 CUPED 与逐单元直接计算一致；曝光后天数各天的单元数随天数递减（D0 约 2.0 万，D13 约 0.7 万），提升稳定在 6%–7%。

### 18.6 下一步建议

1. 在公司 Redshift 的真实曝光表上做一次端到端验证（依赖 §17 第 1–3 项），重点看分位数和模拟 A/A 在大表上的耗时。
2. 补齐 §15 余下的测试文件。
3. 需要多机共享时再做清单文件 / 文件夹同步；项目开始强制权限时再做实验对象级权限。
4. P3 自建分流。

## 19. MyBI 1.8.3 集成记录（2026-12-12）

MyLab 是 MyBI 内置的 A/B 实验模块。启动 MyBI.exe，在左侧点烧瓶图标 MyLab，或打开 /experiments。复用 MyBI 的数据库、数据集、连接、定时任务、报表、设置和发布入口。无需单独安装或启动服务。以下进度取代第 18 节的待办记录。

- 实验、模板库、洞察、指标库、数据来源、分流、权限各有独立页面。模板不保存实验日期，复制为草稿后再选择起止时间。A/A 校准和护栏未通过非劣效检验时不建议上线。
- 分流使用 mmh3，按 UTF-8 和无符号 32 位结果取模。先设全局保留比例，再为草稿或运行中的实验选择层与左闭右开桶段。同层不得重叠，放量仅追加相邻桶段。变更已有映射时，复制实验，在新层使用新 salt 重新开始。定向属性使用曝光表字段名及字符串值。
- 管理端 GET /api/experiments/assignment-spec 导出规范，GET /api/experiments/assign 查询分流。只读服务的 /assign 默认关闭，需另行启用。接入端使用 demo/mylab/assignment.mjs 与 assignment.py，vectors.json 的 salt 为 MyLab。按 revision 更新规范，尤其在开始、停止、恢复及跨越实验时间边界时。实际曝光对账超过 0.1% 不一致时标为严重。
- 配置实验角色和用户后，匿名报表页隐藏受限结果。管理端沿用现有账号模型，用户目录与角色配置尚未接入公司登录体系。
- 每分钟按指纹同步 experiment-sources、metrics、experiments，支持 EXPERIMENT_ROOT。缺少依赖、版本相同但内容冲突时跳过并记录，已删除对象不复活。共享快照移除 SQL 和 Webhook。新快照压缩 SQL，历史未压缩快照仍可查看。备份保留实验、权限、分流和结果，Webhook 需要在目标环境重新设置。
- 进入 backend，使用项目 Python 分别执行 python -m pytest tests/experiments 和 python -m pytest tests/experiments/browser_experiments.py。合并后 45 项后端测试和中英文 CentBrowser 冒烟通过。覆盖合成 Parquet 计算、分流对账、异常拦截、权限、备份、同步、序贯 A/A 模拟 1000 次 × 30 次查看。浏览器截图在 artifacts/mylab-smoke。
- 性能复测使用 tests/experiments/benchmark_list.py、benchmark_million.py。合成数据不能替代公司 Redshift 真实曝光表、线上游戏服务端与多机同步验收。

## 20. MyBI 1.8.4 集成记录

- 实验列表按状态、负责人、标签和健康状态筛选，搜索覆盖假设。角标为日志中的提醒总数，列表打开时定期刷新。新实验可订阅序贯主指标首次显著和护栏失败，取消所有订阅后不再发送。
- 样本量计算支持绝对差值、相对提升及 2–10 组权重。编辑器选择分流来源、实验 key、变体和主指标后，可以按该 key 最近 1–365 天记录估算对照组均值、标准差、CUPED 相关系数和全组日均流量。没有历史数据时手填。比例、均值、留存支持历史估算。
- 实验详情复用评论面板。删除实验同时删除评论。决策可附最多 20 个 HTTP(S) 链接。报表实验组件默认跟随最新结果，也可固定发布时的快照，读取时检查权限。
- 洞察按团队、负责人和标签展示决策效果。胜率使用决策快照首个主指标，排除 A/A、严重异常和缺少效果值的记录。累计上线提升是估算，实际收益需要全局保留组对照。
- 在分流中设置全局保留比例。另建两组实验并勾选全局保留组对照，接入全量人群记录。对照组为保留用户，权重与配置一致。系统逐单元核对哈希，严重异常时不展示为有效对照。洞察按指标关联最近可用的对照快照，比较前应核对时间窗口和人群。
- 本次未运行测试，上一版的测试记录不代表本版本验收。公司 Redshift、游戏服务端及多机同步尚未联调。

## 21. MyBI 1.8.5 功能与资源核对

见 [逐项核对记录](2026-12-12-ab-testing-audit.md)。本轮构建已完成，运行验收与性能实测待执行。
