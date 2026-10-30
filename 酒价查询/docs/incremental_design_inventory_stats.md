# 增量架构设计：库存管理 — 数量统计与出入库管理

| 项 | 内容 |
|---|---|
| 文档类型 | **增量设计**（仅描述变更；已有架构不重写，见 `system_design_inventory_profit.md`） |
| 模块 | 库存管理 `/admin/inventory` |
| 架构师 | 高见远 |
| 上游输入 | `docs/incremental_prd_inventory_stats.md`（产品经理 许清楚） |
| Language | 中文 |
| Programming Language | Python 3 + Flask + Jinja2（沿用现有栈） |
| 变更范围 | `app.py`（聚合内核 + `admin_inventory` 路由）、`templates/admin_inventory.html` |
| store 层 | **零改动**（只读复用，不改签名、不加函数） |
| DB | **零迁移**（不改 schema、不加字段） |
| 依赖 | **零新增**（含前端，不引图表库） |
| CSS | **零新增**（全部复用 `static/style.css` 既有类，不改该文件） |

---

## 〇、现状核实结论（动手前的事实基线）

设计前已逐行核实代码，以下事实全部成立，工程师可直接依赖：

| # | 核实项 | 结论 |
|---|---|---|
| F1 | `app.py:1093` `@app.route("/admin/inventory")` → `admin_inventory()` | 当前仅取 `logs(limit=300)` + `low`，**无任何聚合**，改造空间干净 |
| F2 | `app.py:10` `from store import *` | 门面 `__all__`（`store/__init__.py:32`）已导出 `CHANGE_TYPES` / `OUT_TYPES` / `CHANGE_TYPE_LABELS` / `stock_status` / `snapshot_cost_unit` / `cost_total_of` / `inventory_date_bounds` → **路由内可直接调用，无需新增 import** |
| F3 | `app.py:4` `from datetime import datetime, timedelta` | 时间预设（近 7/30 天、本月）**所需模块已在顶部导入**，无需新增 |
| F4 | `store.list_inventory_logs(...)` (`store/__init__.py:730`) | 签名含 `limit`，文档明确「`None` 或 `<=0` 表示不限」，且**先按 `date DESC, id DESC` 排序再截断** ← 这是下文 D2 优化的前提 |
| F5 | `store.low_stock_wines()` (`store/__init__.py:790`) | 返回含 `wine_index/name/stock/safety_stock/cost_price/status`，**已下架不计**，口径与统计区一致 |
| F6 | `dto.snapshot_cost_unit()` (`store/dto.py:692`) | `cost_price <= 0` → `None`（未维护），**绝不落 0**。正是「成本待补」的唯一真相源，直接复用 |
| F7 | `dto.cost_total_of()` (`store/dto.py:717`) | `cost_unit is None` 时返回 `None`，对缺成本安全 |
| F8 | `static/style.css` | 已有 `.stats/.stat/.stat .num(.green/.orange/.wine)/.lbl`、`.tabs a/.tabs a.on`、`.rank-bar/.rank-bar-track`、`.num-pos/.num-neg/.num-mute`、`.note-pending`、`.table-scroll`、`.badge-out/.badge-low`、`.mini/.mini-strong` |
| F9 | `@media (max-width:640px)` | `.stats` 自动降为 2 列、`.table-scroll` 自动横向滚动 → **PRD 6.3.3 的窄屏要求已被现有 CSS 满足，零工作量** |

> **F8 + F9 的直接后果**：PRD 要的统计卡、占比条、分类 Tab 选中态、方向色标、窄屏折行，**全部有现成类可用**。因此本设计裁定 **不新建 CSS 文件、不改 `static/style.css`**，改动面严格锁死在 2 个文件内。

---

## 一、实现方案

### 1.1 总体策略：路由层聚合，store 层只读

```
┌────────────────────────────────────────────────────────────────┐
│  templates/admin_inventory.html   （纯展示，零计算）             │
│  区块A ov / 区块B low / 区块C inout / 区块D logs                 │
└────────────────────────▲───────────────────────────────────────┘
                         │ render_template(context)
┌────────────────────────┴───────────────────────────────────────┐
│  app.py                                                         │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │ 聚合内核（新增 4 个纯函数 + 2 个常量，无副作用、可单测）      │  │
│  │  _stock_overview()  _inout_summary()                      │  │
│  │  _resolve_period()  _build_qs_links()                     │  │
│  └──────────────────────────────────────────────────────────┘  │
│  admin_inventory()  ← 只做「取数 → 调内核 → 装 context」        │
└────────────────────────▲───────────────────────────────────────┘
                         │ 只读调用，签名一字不改
┌────────────────────────┴───────────────────────────────────────┐
│  store 门面（零改动）                                            │
│  list_inventory_logs() / low_stock_wines() / load_data()        │
│  CHANGE_TYPES / OUT_TYPES / CHANGE_TYPE_LABELS                  │
│  snapshot_cost_unit() / cost_total_of() / stock_status()        │
└─────────────────────────────────────────────────────────────────┘
```

**为什么聚合放路由层而不下沉 store（裁决 Q4）**：

1. 数据量级：当前流水表规模在千条以内，Python 单次遍历（O(n)）耗时 < 1ms，**性能不是瓶颈**。
2. 下沉的代价是给 store 加新函数 → 意味着 **json / db 双后端都要各实现一遍 + 双端等价性断言（E9）要加新用例**，为一个展示层聚合付出双倍实现成本和回归风险，收益为零。
3. 归并口径（入库类/出库类/调整类）是**纯展示层概念**，store 层不认识也不该认识它。把展示口径写进数据层是架构污染。
4. 逃生门已留好：若日后流水超万条，只需把 `_inout_summary()` 的实现换成 store 聚合函数，**其返回结构与模板契约不变**，模板零改动。

### 1.2 三个关键实现裁决（比 PRD 更优的等价方案）

#### D1　分类筛选（mode）走路由层后过滤，绝不碰 change_type 的透传逻辑

`store.list_inventory_logs` 只支持**单个** `change_type` 精确匹配，不支持类型列表。若要支持「入库类」（2 种类型）就得改签名 —— 违反约束。

**方案**：store 查询照旧（`change_type` 原样透传），拿到结果后在 Python 层按归并表过滤。

```python
logs_raw = list_inventory_logs(..., change_type=f_change_type or None, limit=None)
logs_scope = [l for l in logs_raw if _in_mode(l["change_type"], f_mode)]
```

**语义是 AND（交集），必须严格如此**：

| `change_type` | `mode` | 结果 | 说明 |
|---|---|---|---|
| `purchase_in` | `in` | 采购入库记录 | 交集非空 |
| `purchase_in` | `out` | **`[]`（空）** | ⚠️ 交集为空，**必须返回空，不得"取其一"降级** |
| `不存在的值` | 任意 | `[]` | store 已返回 `[]`，过滤空列表仍为空 → **P0-5 验收点3 天然满足** |
| `""` | `in` | 全部入库类 | mode 单独生效 |

> ⛔ **绝对禁止**：`if f_mode: change_type = None`（用 mode 覆盖 change_type）或 `if f_change_type: mode 不生效`。任何一种"取其一"都会让两个筛选器互相吞掉，用户以为叠加了其实没有 —— 这正是 P0-5 验收点3 要防的那类静默失真。

#### D2　一次全量查询 + 切片，替代「查两次」

PRD P0-4 验收点1 要求汇总单独查一次 `limit=None`，并允许「或由架构决定等价方案」。本设计采纳**更优的等价方案**：

```python
logs_raw   = list_inventory_logs(..., limit=None)     # 全量，仅此一次
logs_scope = [l for l in logs_raw if _in_mode(...)]   # mode 过滤后的本期全集
inout      = _inout_summary(logs_scope)               # 汇总：吃全量
total_count = len(logs_scope)                         # N
logs       = logs_scope[:DETAIL_LIMIT]                # 明细：切片，M ≤ 300
shown_count = len(logs)                               # M
truncated  = total_count > DETAIL_LIMIT
```

**为什么这比查两次好**（三条硬收益）：

1. **正确性**：F4 已核实 store 是「先排序再截断」，故 `limit=300` 的结果 ≡ 全量结果的前 300 条，切片与再查一次**逐条等价**。
2. **一致性**：查两次存在竞态 —— 两次查询之间若有人下单扣库存，汇总和明细会来自两个不同快照，「上面说进了 100 瓶、下面明细对不上」，正是 P0-4 验收点2 要防的。一次查询从物理上消灭这个竞态。
3. **性能**：DB 后端下少一次往返；`N`（总条数）与 `M`（展示条数）来自同一份数据，截断提示天然准确，无需额外 count 查询。

#### D3　出入库汇总统一按「每条记录 qty_change 正负」拆分，使账平成为恒等式

不按「类型归类决定方向」，而是**每一条记录都按自己的 `qty_change` 符号拆进 up / down 两个桶**，三类共用同一套结构，展示层各取所需：

```
每条 log:
    qty > 0  →  bucket.up_count += 1;   bucket.up_bottles   += qty
    qty < 0  →  bucket.down_count += 1; bucket.down_bottles += (-qty)
    qty == 0 →  仅 count（理论上不存在，防御性保留，不影响账）
```

| 归类 | 展示取值 | 正常情况 |
|---|---|---|
| 入库类 | 取 `up` | `down` 恒为 0 |
| 出库类 | 取 `down` | `up` 恒为 0 |
| 调整类 | `up` / `down` **两列并列展示** | 双向都可能有 |

**这样做的价值（这是本设计最重要的一个技术决定）**：

- P0-4 验收点4「入库合计 − 出库合计 + 调整增 − 调整减 == 净变动」从"需要小心维护的巧合"变成**数学恒等式**：
  `net = Σ(all up_bottles) − Σ(all down_bottles) ≡ Σ qty_change`，恒成立。
- **对脏数据免疫**：假如库里出现一条 `order_out` 却 `qty_change=+5` 的脏记录，"按类型定方向 + abs()"的写法会把它算成出库 5 瓶，而净变动 +5，**账直接不平且没人发现**；本方案会把它自动记进出库类的 `up` 桶，净变动依旧对得上，异常还能被看见。
- 同时天然满足 PRD 第四节的告警：`stocktake` 盘亏（负数）**不可能**被算成进货。

> **工程师必须实现的自检**：`_inout_summary()` 内部独立累加一份 `net_check = Σ qty_change`，返回前 `assert net == net_check`（或至少在 QA 用例中断言）。这是 P0-4 验收点4 的机器化保障。

### 1.3 新增 context 变量清单

| 变量 | 类型 | 用途 | 受时间筛选影响 |
|---|---|---|---|
| `ov` | dict | **区块A**：概览卡 + 健康度 + 香型分布 | ❌ **否**（全局库存快照） |
| `inout` | dict | **区块C**：出入库汇总 | ✅ 是 |
| `f_mode` | str | 当前分类（`""`/`in`/`out`/`adj`） | — |
| `f_preset` | str | 当前时间预设（`30d`/`7d`/`month`/`all`/`""`自定义） | — |
| `mode_links` | list[dict] | 区块C 分类按钮组（含 URL 与选中态） | — |
| `preset_links` | list[dict] | 区块C 时间快捷按钮组 | — |
| `period_label` | str | 期间口径文案，如「近 30 天」「2026-08-01 ~ 2026-08-10」「全部历史」 | — |
| `total_count` | int | 本期全量条数 N | ✅ 是 |
| `shown_count` | int | 明细展示条数 M | ✅ 是 |
| `truncated` | bool | `N > M`，截断提示开关 | ✅ 是 |
| `type_dir` | dict | `change_type → "in"/"out"/"adj"`，明细行方向图标用 | — |
| `detail_limit` | int | `300`，提示文案用 | — |

**原样保留、一字不改**：`logs` `low` `wine_opts` `labels` `change_types` `f_wine_index` `f_change_type` `f_date_from` `f_date_to`。

---

## 二、文件列表及相对路径

| # | 文件 | 状态 | 改动内容 | 预估增量 |
|---|---|---|---|---|
| 1 | `app.py` | **修改** | ① 新增 2 个模块级常量（`INOUT_GROUPS` / `DETAIL_LIMIT`）② 新增 4 个纯函数聚合内核 ③ 改造 `admin_inventory()` 装配 context | +约 190 行（内核）／路由体 +约 25 行 |
| 2 | `templates/admin_inventory.html` | **修改** | ① 新增区块A ② 区块B 保留（仅位置下移）③ 新增区块C ④ 区块D 增强 | 113 → 约 290 行 |

**明确不改的文件**（供工程师自检，误改即违规）：

- ❌ `store/__init__.py`、`store/dto.py`、`store/json_backend.py`、`store/db_backend.py`
- ❌ `models.py`、`db.py`、`docs/schema.sql`、任何 `migrate_*.py`
- ❌ `static/style.css`（F8 已证明现有类够用）
- ❌ `requirements.txt`（零新增依赖）

### 2.1 `app.py` 内代码落位（明确插入点）

```
app.py
├─ 1045  _int_arg()                        ← 现有
├─ 1067  _wine_options()                   ← 现有
├─ ★★★  【新增区：库存统计聚合内核】       ← 插入点 A（_wine_options 之后、路由之前）
│         DETAIL_LIMIT / INOUT_GROUPS / TYPE_DIR / PERIOD_PRESETS
│         _stock_overview() / _inout_summary() / _resolve_period() / _build_qs_links()
├─ 1093  @app.route("/admin/inventory")    ← 修改函数体
├─ 1121  admin_stocktake()                 ← 现有，不动
├─ 1152  admin_stockin()                   ← 现有，不动
└─ 1191  _profit_agg()                     ← 现有，不动（新内核与它同属"路由层聚合"，风格对齐）
```

> **落位理由**：紧贴 `_wine_options()` 之后，与 `_profit_agg()`（`app.py:1191`，同为路由层纯聚合函数）形成风格呼应；且在 `admin_inventory` 正上方，阅读时"内核 → 消费者"顺序自然。**不放文件顶部**，避免与 `_seed_*` 等启动期代码混杂。

---

## 三、数据结构 / 接口契约

### 3.0 类图

```mermaid
classDiagram
    class StoreFacade {
        <<module · 零改动 · 只读>>
        +CHANGE_TYPES tuple
        +OUT_TYPES tuple
        +CHANGE_TYPE_LABELS dict
        +list_inventory_logs(wine_index, change_type, date_from, date_to, limit) list~dict~
        +low_stock_wines() list~dict~
        +load_data() list~dict~
        +snapshot_cost_unit(cost_price) int|None
        +cost_total_of(cost_unit, bottles) int|None
        +stock_status(stock, safety_stock) str
    }

    class AggKernel {
        <<app.py · 新增 · 纯函数无副作用>>
        +DETAIL_LIMIT int$
        +INOUT_GROUPS tuple$
        +TYPE_DIR dict$
        +PERIOD_PRESETS tuple$
        +_stock_overview(wines, low) Overview
        +_inout_summary(logs) InoutSummary
        +_resolve_period(preset, date_from, date_to) tuple
        +_build_qs_links(base_args, key, options) list~dict~
        -_in_mode(change_type, mode) bool
    }

    class AdminInventoryRoute {
        <<app.py · 修改>>
        +admin_inventory() Response
    }

    class Overview {
        <<dict · 区块A · 全局快照>>
        +wine_count int
        +total_bottles int
        +total_value int
        +pending_cost_count int
        +pending_cost_bottles int
        +health Health
        +aroma_rows list~AromaRow~
    }

    class Health {
        <<dict>>
        +out int
        +warn int
        +normal int
        +low_total int
    }

    class AromaRow {
        <<dict>>
        +aroma str
        +wine_count int
        +bottles int
        +value int
        +pct float
    }

    class InoutSummary {
        <<dict · 区块C · 本期变动>>
        +groups list~InoutGroup~
        +in_bottles int
        +in_count int
        +out_bottles int
        +out_count int
        +adj_up_bottles int
        +adj_down_bottles int
        +adj_count int
        +adj_net int
        +net_change int
        +total_count int
    }

    class InoutGroup {
        <<dict>>
        +key str
        +label str
        +icon str
        +rows list~InoutRow~
        +count int
        +up_bottles int
        +down_bottles int
    }

    class InoutRow {
        <<dict>>
        +type str
        +label str
        +dir str
        +count int
        +up_count int
        +up_bottles int
        +down_count int
        +down_bottles int
        +net int
    }

    class InventoryTemplate {
        <<admin_inventory.html · 修改>>
        +区块A 库存统计区 : 新增
        +区块B 低库存看板 : 保留不改
        +区块C 出入库管理区 : 新增
        +区块D 变动流水明细 : 保留+增强
    }

    AdminInventoryRoute ..> StoreFacade : 只读调用
    AdminInventoryRoute ..> AggKernel : 调用聚合
    AggKernel ..> StoreFacade : 复用纯函数
    AggKernel ..> Overview : 产出
    AggKernel ..> InoutSummary : 产出
    Overview *-- Health
    Overview *-- AromaRow
    InoutSummary *-- InoutGroup
    InoutGroup *-- InoutRow
    AdminInventoryRoute --> InventoryTemplate : render_template(context)
```

### 3.1 模块级常量（`app.py` 插入点 A）

```python
#: 流水明细展示上限。汇总恒用全量，仅明细受此限制（P0-6 截断提示据此判定）。
DETAIL_LIMIT = 300

#: 出入库三类归并表（★ 展示层约定，不新增 store 枚举，见 PRD 第四节）。
#: 顺序即页面展示顺序；成员必须是 CHANGE_TYPES 的子集且三组并集 == CHANGE_TYPES。
INOUT_GROUPS = (
    {"key": "in",  "label": "入库类", "icon": "⬆",
     "types": ("purchase_in", "return_in")},
    {"key": "out", "label": "出库类", "icon": "⬇",
     "types": OUT_TYPES},                       # ← 直接引用 store 常量，不复写字面量
    {"key": "adj", "label": "调整类", "icon": "⚖",
     "types": ("stocktake", "edit_adjust")},
)

#: change_type → 归类 key，明细行方向图标用（由 INOUT_GROUPS 反查生成，杜绝两处不一致）。
TYPE_DIR = {t: g["key"] for g in INOUT_GROUPS for t in g["types"]}

#: 时间预设。("" 表示自定义日期，不在此表内)
PERIOD_PRESETS = (
    {"key": "7d",    "label": "近7天",  "days": 7},
    {"key": "30d",   "label": "近30天", "days": 30},
    {"key": "month", "label": "本月",   "days": None},
    {"key": "all",   "label": "全部",   "days": None},
)
```

> ⚠️ **工程师启动自检（写完常量立刻验）**：
> `set(TYPE_DIR) == set(CHANGE_TYPES)` 必须为 True。
> 若 store 日后新增了变动类型而这里漏加，该类型会在汇总表中**静默消失**（P0-4 验收点3 要求 7 种全出现）。建议在模块加载处或 QA 用例里加这一行断言。

### 3.2 `_stock_overview(wines, low)` → 区块A

**签名刻意不接受任何日期参数** —— 从函数签名上物理杜绝「把全局快照按时间过滤」的误用（PRD 6.3.2 的核心风险）。

```python
def _stock_overview(wines, low):
    """库存全局快照统计（P0-1 / P0-2 / P0-3）。

    ⛔ 本函数是「当前时点的实际库存」，与时间筛选无关，
       故签名不收 date_from/date_to —— 防止有人误加过滤把快照算成期间量。

    Args:
        wines: load_data() 全量酒品（含已下架，本函数内部过滤）。
        low:   low_stock_wines() 结果，仅用于健康度计数。

    Returns:
        dict: 见下表。
    """
```

**返回结构**：

```jsonc
{
  "wine_count": 28,               // 在售款数（deleted 为假）
  "total_bottles": 1240,          // Σ stock（含缺成本酒品的瓶数！）
  "total_value": 186400,          // Σ (stock × cost_price)，仅 cost_price 有效者
  "pending_cost_count": 3,        // 成本待补款数
  "pending_cost_bottles": 40,     // 成本待补酒品占的瓶数（可选展示，增强说服力）
  "health": {
    "out": 2,                     // 缺货数  ← 只从 low 计数
    "warn": 5,                    // 预警数  ← 只从 low 计数
    "normal": 21,                 // = wine_count - out - warn
    "low_total": 7                // = len(low)，模板可直接用于「有无预警」判断
  },
  "aroma_rows": [
    {"aroma": "酱香型", "wine_count": 12, "bottles": 620, "value": 96000, "pct": 50.0},
    {"aroma": "浓香型", "wine_count": 10, "bottles": 430, "value": 62400, "pct": 34.7},
    {"aroma": "清香型", "wine_count":  6, "bottles": 190, "value": 28000, "pct": 15.3},
    {"aroma": "未分类", "wine_count":  1, "bottles":   0, "value":     0, "pct":  0.0}
  ]
}
```

**计算口径（逐条对应 PRD 验收点）**：

| 字段 | 算法 | 对应验收点 |
|---|---|---|
| `wine_count` | `sum(1 for w in wines if not w.get("deleted"))` | P0-1 范围 / Q7 裁决 |
| `total_bottles` | `Σ int(w.stock)`（在售）**含缺成本者** | P0-1 验收点3 |
| `total_value` | `cu = snapshot_cost_unit(w.cost_price)`；`cu is not None` 时 `+= cost_total_of(cu, stock)` | P0-1 口径 / Q2 |
| `pending_cost_count` | `snapshot_cost_unit(...) is None` 的**款数**（与库存多少无关） | P0-1、US-6 |
| `health.out/warn` | 遍历 `low` 按 `r["status"]` 计数 | P0-2 验收点1 |
| `health.normal` | `wine_count - out - warn` | P0-2 |
| `aroma_rows` | 按 `(w.aroma or "").strip()` 分桶，空 → `"未分类"` | P0-3 验收点1 |
| `pct` | `bottles * 100 / total_bottles`，保留 1 位；`total_bottles == 0` 时**全部为 0.0**（防除零） | P0-3 |

**四条必须遵守的实现细则**：

1. ⛔ **健康度只从 `low` 计数，绝不用 `stock_status()` 重算全量**。重算看似等价，但只要 `low_stock_wines()` 的后端实现与 `stock_status()` 有任何细微差异（如 `safety_stock` 缺省处理），就会出现「健康度说预警 5 款、下面预警表列了 6 行」的自相矛盾。**以 `low` 为唯一真相源**，P0-2 验收点1 才是恒等式。
2. `health.normal` **不做 `max(0, ...)` 兜底**。若算出负数，说明 `low` 里混进了下架酒品（store 层 bug），应当暴露而非用兜底掩盖 —— 与本项目「假数据比没数据更危险」的一贯价值观一致。QA 用例中断言 `normal >= 0`。
3. **香型桶只收录确实存在在售酒品的香型**（`wine_count >= 1`），瓶数为 0 时**行仍保留**（P0-3 验收点3）；「未分类」桶**仅在确有 `aroma` 为空的在售酒品时才出现**，不凭空造一个 0 行（PRD 6.1 图中的 0 行是示意，不是要求造假行）。
4. **排序**：按 `bottles` 降序；`"未分类"` **恒置末位**（无论瓶数多少），避免它插在中间干扰阅读。

### 3.3 `_inout_summary(logs)` → 区块C

```python
def _inout_summary(logs):
    """出入库汇总（P0-4）。按每条 qty_change 的正负拆 up/down，账恒平。

    Args:
        logs: 已完成全部筛选（酒品/类型/日期/分类）的**全量**流水列表。
              ⛔ 绝不可传入被 limit 截断的明细列表（会静默少算）。

    Returns:
        dict: 见下表。net_change 恒 == Σ qty_change。
    """
```

**返回结构**：

```jsonc
{
  "groups": [
    {
      "key": "in", "label": "入库类", "icon": "⬆",
      "count": 18, "up_bottles": 320, "down_bottles": 0,
      "rows": [
        {"type":"purchase_in","label":"采购入库","dir":"in",
         "count":15,"up_count":15,"up_bottles":300,"down_count":0,"down_bottles":0,"net":300},
        {"type":"return_in","label":"退货入库","dir":"in",
         "count":3,"up_count":3,"up_bottles":20,"down_count":0,"down_bottles":0,"net":20}
      ]
    },
    { "key":"out", "label":"出库类", "icon":"⬇", "count":64,
      "up_bottles":0, "down_bottles":215, "rows":[ /* order_out / draft_confirm_out / offline_sale_out */ ] },
    { "key":"adj", "label":"调整类", "icon":"⚖", "count":5,
      "up_bottles":4, "down_bottles":10, "rows":[ /* stocktake / edit_adjust */ ] }
  ],

  "in_count": 18,  "in_bottles": 320,      // 入库合计（正数展示）
  "out_count": 64, "out_bottles": 215,     // 出库合计（正数展示，UI 前面加「-」号）
  "adj_count": 5,  "adj_up_bottles": 4, "adj_down_bottles": 10, "adj_net": -6,
  "net_change": 99,                        // = 320 - 215 + 4 - 10  ≡  Σ qty_change
  "total_count": 87                        // 参与汇总的流水总条数
}
```

**实现细则**：

1. **必须预建全部 7 种类型的行**（用 `INOUT_GROUPS` 展开初始化，全部字段置 0），再遍历 `logs` 累加。**不可用「遇到才建桶」**，否则本期无记录的类型会消失，违反 P0-4 验收点3。
2. 组内 `rows` 顺序固定按 `INOUT_GROUPS[i]["types"]` 的声明顺序，保证每次刷新表格行顺序稳定。
3. 未知 `change_type`（不在 `TYPE_DIR` 中的脏数据）：**计入 `total_count` 与 `net_change`，但不归入任何组**。理由：净变动必须包含全部记录才能与流水对得上；同时不能凭空捏造一个归类。若担心其被忽略，可在 QA 中断言 `Σ(groups.count) == total_count`，不等即存在脏类型。
4. 返回前自检 `net_change == Σ qty_change`（D3）。

### 3.4 `_resolve_period(preset, date_from, date_to)` → 时间口径（Q1 裁决落地）

```python
def _resolve_period(preset, date_from, date_to):
    """裁决本期时间范围（Q1：默认近 30 天）。

    优先级（★ 顺序不可颠倒）：
      1) 用户显式填了 date_from 或 date_to  → 完全尊重用户，preset 置空（自定义态）
      2) preset 命中预设                    → 按预设算 from/to
      3) 两者皆空（首次进页面）             → 默认 "30d"

    Returns:
        tuple[str, str, str, str]: (date_from, date_to, preset, period_label)
    """
```

| 输入 | 输出 `date_from` | 输出 `date_to` | `preset` | `period_label` |
|---|---|---|---|---|
| 首次进入（全空） | `今天-29` | `今天` | `30d` | `近 30 天` |
| `preset=7d` | `今天-6` | `今天` | `7d` | `近 7 天` |
| `preset=month` | `本月1日` | `今天` | `month` | `本月` |
| `preset=all` | `""` | `""` | `all` | `全部历史` |
| 手填 `date_from=2026-08-01` | `2026-08-01` | 原值（可空） | `""` | `2026-08-01 起` / `A ~ B` |

> **⚠️ 一处需主理人拍板的微调**：任务书写的是 `date_from = 今天-30`，本设计取 **`今天-29`**。理由：「近 30 天」在自然语义上是含今天在内的 30 个自然日，`今天-30` 实为 31 天。差异极小、不影响任何验收点，但口径应当自洽。**若主理人坚持 `今天-30`，改一个数字即可（`days=30` → 传入 `timedelta(days=days)` 而非 `days-1`），无连锁影响。**
>
> **⚠️ 附带影响（需在 UI 上化解）**：默认改为近 30 天后，页面「重置」链接 `/admin/inventory` 回到的是**近 30 天**而非全部历史。这不是 bug 而是 Q1 的必然结果，化解方式：区块C 标题**必须**明示当前口径（`period_label`），且「全部」按钮常驻可见。这条已写入 T-4 验收点。

### 3.5 `_build_qs_links(base_args, key, options)` → 按钮组 URL（模板零逻辑）

分类 Tab 与时间快捷按钮都需要「保留其它全部筛选参数，只改自己那一个」。**在路由层预生成完整 URL**，模板只负责渲染，不做任何字符串拼接。

```python
def _build_qs_links(base_args, key, options):
    """为按钮组生成「保留其它筛选、只改 key」的 URL 列表。

    Args:
        base_args: 当前全部有效筛选参数 dict（空值键需先剔除）。
        key: 本组要覆写的参数名，如 "mode" / "preset"。
        options: [{"key": 值, "label": 显示名, "icon": 可选}]

    Returns:
        list[dict]: [{"key","label","icon","url","on"}]，on 为选中态布尔。
    """
```

实现使用标准库 `urlencode`（`app.py:5` 已 `from urllib.parse import quote`，扩展为 `from urllib.parse import quote, urlencode`）。

> **这不是新增依赖** —— `urllib.parse` 是 Python 标准库，`requirements.txt` 不变。

**⚠️ 切换 `preset` 时必须同时清空 `date_from`/`date_to`**，否则用户手填过日期后再点「近7天」，旧日期还挂在 URL 上会与预设打架。同理，切换 `mode` 时**必须保留** `preset`/`date_*`/`wine_index`/`change_type` 全部原值。

---

## 四、调用流程

### 4.1 时序图

```mermaid
sequenceDiagram
    autonumber
    actor Boss as 老板（浏览器）
    participant R as app.py::admin_inventory
    participant K as app.py 聚合内核<br/>(_stock_overview/_inout_summary/…)
    participant S as store 门面（只读）
    participant T as admin_inventory.html

    Boss->>R: GET /admin/inventory?mode=in&preset=30d&wine_index=&change_type=&date_from=&date_to=

    R->>R: session.get("admin") 鉴权，未登录 → redirect /admin/login

    Note over R: ① 解析筛选参数
    R->>R: f_wine_index = _int_arg("wine_index")
    R->>R: f_change_type = args["change_type"].strip()  ★原样保留，不做合法性改写
    R->>R: f_mode = args["mode"] if in ("in","out","adj") else ""
    R->>K: _resolve_period(preset, date_from, date_to)
    K-->>R: (f_date_from, f_date_to, f_preset, period_label)  ★默认近30天

    Note over R,S: ② 区块A 数据源（全局快照，★不带任何日期条件）
    R->>S: load_data()
    S-->>R: wines[]（含已下架）
    R->>S: low_stock_wines()
    S-->>R: low[]（仅在售，含 status）
    R->>K: _stock_overview(wines, low)
    K->>S: snapshot_cost_unit(cost_price) / cost_total_of(cu, stock)
    S-->>K: 成本快照（<=0 → None，绝不当 0）
    K-->>R: ov{wine_count,total_bottles,total_value,pending_cost_*,health,aroma_rows}

    Note over R,S: ③ 区块C/D 数据源（本期流水，★一次全量查询）
    R->>S: list_inventory_logs(wine_index, change_type, date_from, date_to, limit=None)
    Note right of S: change_type 非法 → store 裁决返回 []<br/>（现有行为，路由绝不绕过）
    S-->>R: logs_raw[]（已按 date DESC, id DESC 排序）

    R->>R: logs_scope = [l for l in logs_raw if _in_mode(l.change_type, f_mode)]
    Note right of R: mode 为路由层归并概念，store 不认识<br/>与 change_type 是 AND 交集语义，交集为空即返回空

    R->>K: _inout_summary(logs_scope)   ★吃全量，不吃截断后的明细
    K->>K: 按 INOUT_GROUPS 预建 7 种类型行（全 0）
    loop 每条 log
        K->>K: qty>0 → up 桶；qty<0 → down 桶（按记录符号，不按类型）
    end
    K->>K: assert net_change == Σ qty_change   ★账平恒等式自检
    K-->>R: inout{groups,in_*,out_*,adj_*,net_change,total_count}

    Note over R: ④ 明细切片（等价于再查一次 limit=300，但无竞态）
    R->>R: total_count = len(logs_scope)
    R->>R: logs = logs_scope[:DETAIL_LIMIT]；shown_count = len(logs)
    R->>R: truncated = total_count > DETAIL_LIMIT

    Note over R: ⑤ 按钮组 URL（模板零逻辑）
    R->>K: _build_qs_links(base_args, "mode", 四个分类)
    K-->>R: mode_links[]
    R->>K: _build_qs_links(base_args, "preset", 四个时间预设)
    K-->>R: preset_links[]

    R->>T: render_template(ov, inout, logs, low, wine_opts, labels,<br/>change_types, type_dir, mode_links, preset_links,<br/>period_label, total_count, shown_count, truncated, f_*)

    T->>T: 区块A 渲染 ov（.stats/.stat + .rank-bar 占比条）
    T->>T: 区块B 渲染 low（★原样保留；无预警时仍出 ✅ 提示，但A区照常显示）
    T->>T: 区块C 渲染 inout + mode_links/preset_links（.tabs a.on 选中态）
    T->>T: 区块D 渲染 logs（方向色标 + 中文名 + 共N条/展示M条 + 截断提示）
    T-->>Boss: HTML
```

### 4.2 文字版关键路径

1. **鉴权** → 未登录跳 `/admin/login`（现有逻辑，不动）。
2. **参数解析** → `wine_index` / `change_type`（**原样透传**）/ `date_from` / `date_to`（现有 4 个）+ `mode` / `preset`（新增 2 个）。
3. **区块A 取数**：`load_data()` + `low_stock_wines()` → `_stock_overview()`。**全程不碰日期参数**。
4. **区块C/D 取数**：`list_inventory_logs(limit=None)` **一次** → `mode` 后过滤 → `logs_scope`。
5. **汇总**：`_inout_summary(logs_scope)`（全量）。**明细**：`logs_scope[:300]`（切片）。二者同源 → 口径 100% 一致。
6. **渲染**：模板只做展示，零计算。

---

## 五、任务列表（按实现顺序，含依赖）

> 共 **5 个任务**。T-1/T-2 为 `app.py`（先内核后装配），T-3/T-4/T-5 为模板三区块。
> 原任务书草案中的「T-6 样式补充」**已合并消化**：F8 核实证明所需样式类（`.stats/.stat`、`.tabs a.on`、`.rank-bar`、`.num-pos/.num-neg`、`.note-pending`）现有 CSS 全部具备，本期**不改 `static/style.css`**，个别微调用内联 `style` 即可，故不单列任务。

### T-1　路由层聚合内核（常量 + 4 个纯函数）

| 项 | 内容 |
|---|---|
| **文件** | `app.py`（插入点 A：`_wine_options()` 之后、`@app.route("/admin/inventory")` 之前） |
| **依赖** | 无（可立即开工） |
| **优先级** | P0 |

**做什么**：

1. 顶部 import 扩展：`from urllib.parse import quote` → `from urllib.parse import quote, urlencode`（标准库，非新依赖）。
2. 新增常量：`DETAIL_LIMIT = 300`、`INOUT_GROUPS`、`TYPE_DIR`、`PERIOD_PRESETS`（结构见 §3.1）。`INOUT_GROUPS` 的出库类**必须直接引用 `OUT_TYPES`**，不复写字面量。
3. 实现 `_stock_overview(wines, low)`（§3.2）。
4. 实现 `_inout_summary(logs)`（§3.3），含 `net_change` 账平自检。
5. 实现 `_resolve_period(preset, date_from, date_to)`（§3.4）。
6. 实现 `_build_qs_links(base_args, key, options)` 与内部 `_in_mode(change_type, mode)`（§3.5 / §1.2-D1）。
7. 每个函数写 Google 风格 docstring，风格对齐 `_profit_agg`（`app.py:1191`），**把"为什么"写进去**（如为何健康度只从 low 计数）。

**验收点**：

- [ ] `set(TYPE_DIR) == set(CHANGE_TYPES)` 为 True（7 种类型无遗漏）
- [ ] `_stock_overview` 签名**不含**任何日期参数
- [ ] `_inout_summary` 对空列表 `[]` 返回全 0 结构（7 种类型行俱在），不抛异常
- [ ] `_inout_summary` 返回值满足 `in_bottles - out_bottles + adj_up_bottles - adj_down_bottles == net_change == Σ qty_change`
- [ ] `total_bottles == Σ aroma_rows[].bottles`（P0-3 验收点2）
- [ ] `health.out + health.warn == len(low)`（P0-2 验收点1）
- [ ] `total_bottles == 0` 时 `pct` 全为 `0.0`，不抛 ZeroDivisionError
- [ ] `_in_mode` 对 `mode=""` 恒返回 True（不过滤）
- [ ] 全程未 import store 之外的新库，未修改 store 任何文件

---

### T-2　`admin_inventory` 路由装配 context

| 项 | 内容 |
|---|---|
| **文件** | `app.py`（`admin_inventory()` 函数体，约 1093–1119 行） |
| **依赖** | **T-1** |
| **优先级** | P0 |

**做什么**：

1. 新增解析 `f_mode`（白名单 `in`/`out`/`adj`，非法 → `""`）与 `f_preset`。
2. 调 `_resolve_period()` 得到最终 `f_date_from` / `f_date_to` / `f_preset` / `period_label`。
3. 区块A：`_stock_overview(load_data(), low)` → `ov`。**注意 `low` 只取一次，同时喂给 `ov` 和模板区块B**，避免两次调用导致数字打架。
4. 区块C/D：`list_inventory_logs(..., limit=None)` **一次** → `mode` 过滤 → `logs_scope` → 汇总 + 切片（§1.2-D2）。
5. 构造 `base_args`（**剔除空值键**，避免 URL 上挂一串 `&date_to=`）→ 生成 `mode_links` / `preset_links`。切换 `preset` 时清空 `date_from`/`date_to`。
6. `render_template` 补齐 §1.3 全部新增 context，**原有 9 个参数一个不删**。

**验收点**：

- [ ] ⛔ `change_type` 仍为 `f_change_type or None` 原样透传，**未新增任何合法性判断**（P0-5 验收点3）
- [ ] `mode` 与 `change_type` 为 AND 语义：`?change_type=purchase_in&mode=out` 返回**空列表**，而非降级为其中之一
- [ ] `list_inventory_logs` 在本路由中**只被调用一次**，且 `limit=None`
- [ ] 明细 `logs` 由 `logs_scope[:DETAIL_LIMIT]` 切片得到，`total_count`/`shown_count` 同源
- [ ] 首次访问 `/admin/inventory`（无参）时，`f_preset == "30d"` 且 `period_label == "近 30 天"`
- [ ] `?preset=all` 时 `f_date_from`/`f_date_to` 为空串，查询不带日期条件
- [ ] 手填 `date_from` 时 `f_preset` 为 `""`，用户输入不被预设覆盖
- [ ] 原有 4 个筛选器行为与改造前完全一致（回归）

---

### T-3　模板区块A：库存统计区（P0-1 / P0-2 / P0-3）

| 项 | 内容 |
|---|---|
| **文件** | `templates/admin_inventory.html`（插入到 topbar 之后、现有「库存预警」标题之前） |
| **依赖** | **T-2** |
| **优先级** | P0 |

**做什么**：

1. **概览卡**：复用 `<div class="stats">` + 4 个 `<div class="stat">`：
   - 在售酒品 `ov.wine_count` 款
   - 总库存 `ov.total_bottles` 瓶
   - 库存总价值 `¥{{ '{:,}'.format(ov.total_value) }}`（用 `.num.wine` 红色，与利润页成本色一致）
   - 库存健康度：`缺货 {{ov.health.out}} / 预警 {{ov.health.warn}}`，副行 `正常 {{ov.health.normal}}`
2. **成本待补提示**：`{% if ov.pending_cost_count %}` → 复用 `.note-pending` 橙色条，文案「⚠️ 库存价值不含 **N** 款成本待补酒品（约 M 瓶），请到「酒品 → 编辑」补齐进价」。`N == 0` 时整条隐藏（P0-1 验收点2）。
3. **香型分布表**：`.card.table-scroll` + `.table`，列 = 香型 / 款数 / 库存瓶数 / 占比。占比列复用 `.rank-bar-track` + `.rank-bar`，宽度 `style="width:{{ r.pct }}%"`，右侧跟 `{{ r.pct }}%` 文字。
4. **口径小字**：区块A 标题旁加 `<span class="mini">当前库存快照 · 不受下方时间筛选影响</span>`（PRD 6.3.2）。
5. 区块B（低库存看板）**原样保留**，仅整体下移到区块A 之后 —— 现有 `{% if low %}...{% else %}✅ 所有在售酒品库存充足{% endif %}` 结构**一个字符都不改**。

**验收点**：

- [ ] 4 张卡在**任何**情况下都渲染：无预警、无流水、零库存、`ov.total_value == 0`（P0-1 验收点1）
- [ ] 无预警时页面**不再只有一句「库存充足」**，区块A 完整显示（P0-2 验收点3，本次用户吐槽的核心）
- [ ] `ov.pending_cost_count == 0` 时橙色提示条不出现
- [ ] 香型某行 `bottles == 0` 时该行**仍显示**（P0-3 验收点3）
- [ ] 现有低库存预警表 HTML 与改造前逐字一致（含 `r.wine_index` 的「去入库」链接，不得改回 `loop.index0`）
- [ ] 窄屏（<640px）下 `.stats` 自动 2×2 折行（现有 CSS 已支持，仅需目视确认）
- [ ] **未新增任何 CSS 类**，未改 `static/style.css`

---

### T-4　模板区块C：出入库管理区（P0-4 / P0-5）

| 项 | 内容 |
|---|---|
| **文件** | `templates/admin_inventory.html`（插入到区块B 之后、「变动流水」标题之前） |
| **依赖** | **T-2**（与 T-3 无依赖，可并行） |
| **优先级** | P0 |

**做什么**：

1. **区块标题**：`出入库管理 · {{ period_label }}` + 小字「本期变动 · 与上方当前库存口径不同，勿相加」（PRD 6.3.2）。
2. **时间快捷按钮组**：`<div class="tabs">` 遍历 `preset_links`，`{% if l.on %}class="on"{% endif %}`。
3. **汇总条**：4 个数字并排（复用 `.stats`/`.stat` 或 `.grid2`）：
   - ⬆ 本期入库 `+{{inout.in_bottles}}` 瓶（`{{inout.in_count}}` 笔）→ `.num-pos`
   - ⬇ 本期出库 `-{{inout.out_bottles}}` 瓶（`{{inout.out_count}}` 笔）→ `.num-neg`
   - ⚖ 调整净额 `{{ '%+d'|format(inout.adj_net) }}` 瓶（`{{inout.adj_count}}` 笔）
   - Σ 净变动 `{{ '%+d'|format(inout.net_change) }}` 瓶
4. **汇总明细表**：遍历 `inout.groups` → `group.rows`。组内第一行用 `rowspan` 显示「归类 + icon」。**入库类**显示 `+up_bottles`；**出库类**显示 `-down_bottles`；**调整类**同行并列显示 `增 +{{r.up_bottles}}（{{r.up_count}}笔）/ 减 -{{r.down_bottles}}（{{r.down_count}}笔）`（Q8 裁决：保留拆分）。
5. **分类筛选按钮组**：`<div class="tabs">` 遍历 `mode_links`（全部 / ⬆入库类 / ⬇出库类 / ⚖调整类）。

**验收点**：

- [ ] **7 种变动类型全部出现**在汇总表中，本期无记录者显示 0，不隐藏（P0-4 验收点3）
- [ ] 页面上肉眼可验：`入库 − 出库 + 调整增 − 调整减 == 净变动`（P0-4 验收点4）
- [ ] `stocktake` 盘亏（负数）出现在「调整减」列，**绝不出现在入库列**（PRD 第四节红线）
- [ ] 汇总数字与区块D 明细在同一筛选下自洽（P0-4 验收点2）；构造 >300 条数据验证**汇总不被 300 截断**（P0-4 验收点1，本期最易错点）
- [ ] 点击分类按钮后 URL 保留 `wine_index`/`change_type`/`date_*`/`preset`，选中态可见，刷新/分享后保持（P0-5 验收点2）
- [ ] 点击时间按钮后 `date_from`/`date_to` 被清空，不与预设打架
- [ ] 标题明示当前时间口径（近 30 天默认口径的必要化解，见 §3.4）
- [ ] 汇总表包在 `.table-scroll` 内，窄屏可横向滚动

---

### T-5　模板区块D 明细增强 + 筛选表单参数透传 + 全链路联调

| 项 | 内容 |
|---|---|
| **文件** | `templates/admin_inventory.html`（现有筛选表单与流水表） |
| **依赖** | **T-2、T-3、T-4** |
| **优先级** | P0 |

**做什么**：

1. **⚠️ 筛选表单补 hidden 字段**（本任务最易漏的一步）：现有 `<form method="get">` 内必须加
   `<input type="hidden" name="mode" value="{{ f_mode }}">` 与
   `<input type="hidden" name="preset" value="{{ f_preset }}">`。
   否则用户选了「入库类」再点「筛选」，`mode` 会被表单提交冲掉，分类静默失效。
   > 注：`preset` 与手填日期共存时，`_resolve_period` 的优先级①会让手填日期胜出，行为正确。
2. **条数与截断提示**（P0-6 验收点2）：表头上方一行
   `共 {{ total_count }} 条，当前展示 {{ shown_count }} 条`；
   `{% if truncated %}` 追加醒目提示 `⚠️ 已截断，请缩小筛选范围（时间/酒品/类型）` —— 用 `.note-pending` 橙条。
   **删除**现有第 108 行那句无条件的「最多显示最近 300 条」（它在未截断时是误导）。
3. **方向图标**：类型列在中文名后按 `type_dir.get(l.change_type)` 追加 `⬆`/`⬇`/`⚖`（P0-6 验收点1）。中文名与 `qty_change` 正负色标**现有模板已实现**（第 91、93 行），保留即可。
4. **`stock_after` 保留**（现有第 96 行 `{{ l.stock_before }} → <b>{{ l.stock_after }}</b>`，P0-6 验收点3）。
5. **全链路联调自测**（覆盖 §六 的共享约定）。

**验收点**：

- [ ] 选中分类 → 点「筛选」→ 分类**不丢失**（hidden 字段生效）
- [ ] `total_count <= 300` 时**不显示**截断提示；`> 300` 时提示醒目出现
- [ ] 「共 N 条 / 展示 M 条」与区块C 汇总的 `total_count` 一致（同源）
- [ ] `?change_type=不存在的值` → 明细区显示空态 `📭 没有符合条件的库存流水`，且区块C 汇总全 0（透传行为保留，未退化成"不筛"）
- [ ] `?mode=乱填` → 回退「全部」且**四个分类按钮均无选中态**（用户能看出未生效）
- [ ] 现有 4 个筛选器 + 重置按钮行为与改造前一致
- [ ] 空数据场景（新库、无任何流水）四个区块均正常渲染不报错
- [ ] `python -c "import app"` 无语法错误；启动后 `/admin/inventory` 各筛选组合均 200

---

### 5.1 任务依赖图

```mermaid
graph TD
    T1["T-1 聚合内核<br/>app.py 常量+4纯函数<br/>P0"]
    T2["T-2 路由装配 context<br/>app.py::admin_inventory<br/>P0"]
    T3["T-3 区块A 库存统计区<br/>模板 P0-1/2/3"]
    T4["T-4 区块C 出入库管理区<br/>模板 P0-4/5"]
    T5["T-5 区块D 明细增强+联调<br/>模板 P0-6"]

    T1 --> T2
    T2 --> T3
    T2 --> T4
    T3 --> T5
    T4 --> T5

    style T1 fill:#E8F5E9,stroke:#0E5A33
    style T2 fill:#E8F5E9,stroke:#0E5A33
    style T3 fill:#E3F2FD,stroke:#1565C0
    style T4 fill:#E3F2FD,stroke:#1565C0
    style T5 fill:#FFF3E0,stroke:#E65100
```

> **T-3 与 T-4 可并行**（同文件不同区块，注意合并时避免冲突；若单人开发则顺序执行）。

---

## 六、共享知识（跨文件约定，工程师必读）

| # | 约定 | 说明 |
|---|---|---|
| K-1 | **归并映射唯一真相源** | `INOUT_GROUPS` 定义在 `app.py` 插入点 A（`_wine_options` 之后）。`TYPE_DIR` 由它**反查生成**，绝不手写第二份。出库类**直接引用 `store.OUT_TYPES`**，不复写字面量 —— store 改了这里自动跟随。 |
| K-2 | **成本待补判定** | 唯一入口 `dto.snapshot_cost_unit(cost_price)`（返回 `None` 即待补）。⛔ 禁止在 `app.py` 里写 `cost_price or 0` / `if cost_price > 0` 这类平行判定；金额相乘一律用 `cost_total_of(cu, bottles)`（对 `None` 安全）。 |
| K-3 | **绝不用售价兜底成本** | Q2/Q3 已裁决：库存价值只用 `cost_price`。⛔ 禁止 `w.cost_price or w.price`。缺成本就显式标注「成本待补」。假数据比没数据危险。 |
| K-4 | **健康度只从 `low` 计数** | `low_stock_wines()` 是缺货/预警的唯一真相源。⛔ 禁止用 `stock_status()` 重算全量得出 out/warn（口径一旦有偏差，健康度与下方预警表数字会打架）。`normal = wine_count − out − warn`。 |
| K-5 | **统计区不受时间筛选** | 区块A 是**当前库存快照**，区块C/D 是**期间流水**。`_stock_overview()` 签名不收日期参数即为此。UI 上两处必须各自标注口径，防止用户把二者相加。 |
| K-6 | **汇总吃全量，明细吃切片** | `list_inventory_logs(limit=None)` 查一次 → `logs_scope` → 汇总用全量、明细用 `[:DETAIL_LIMIT]`。⛔ 禁止把截断后的 `logs` 传进 `_inout_summary()`（超 300 条后统计静默失真，是本期最容易踩的坑）。 |
| K-7 | **截断提示判定** | `truncated = total_count > DETAIL_LIMIT`（等价于 `shown_count < total_count`）。未截断时**不得**显示「最多显示 300 条」这类无条件文案 —— 现有第 108 行必须删。 |
| K-8 | **非法 `change_type` 原样透传** | 路由维持 `change_type=f_change_type or None`，由 store 裁决返回 `[]`。⛔ 禁止新增白名单校验、禁止改写成 `""`。新增的 `mode` 参数**不得**绕过或改写这条逻辑。 |
| K-9 | **`mode` 与 `change_type` 是 AND** | 交集为空就返回空。⛔ 禁止任何"取其一/择优降级"的写法。 |
| K-10 | **`mode` 非法值处理与 `change_type` 不同** | `mode` 是纯展示层概念，store 不认识，故非法值由路由裁决回退「全部」，且**四个按钮均不显选中态**让用户可察觉。这与 K-8 不矛盾：`change_type` 是领域枚举（用户明确指定了一个不存在的类型，返回空才诚实），`mode` 是 UI 分组（打错参数返回空页会让人以为系统坏了）。 |
| K-11 | **零新增 CSS** | 复用 `.stats/.stat(.num.green/.orange/.wine)/.lbl`、`.tabs a/.tabs a.on`、`.rank-bar/.rank-bar-track`、`.num-pos/.num-neg/.num-mute`、`.note-pending`、`.table-scroll`、`.badge-out/.badge-low`、`.mini/.mini-strong`。微调用内联 `style`。⛔ 不改 `static/style.css`。 |
| K-12 | **数字格式** | 金额 `¥{{ '{:,}'.format(v) }}`（千分位，与利润页一致）；带符号数 `{{ '%+d'|format(v) }}`（与现有第 94 行一致）；占比 `round(x, 1)` 保留 1 位。 |
| K-13 | **URL 参数命名** | 新增仅两个：`mode`（`in`/`out`/`adj`/空）、`preset`（`7d`/`30d`/`month`/`all`/空）。与现有 `wine_index`/`change_type`/`date_from`/`date_to` 共用同一 query string。**切 `preset` 清空 `date_*`；切 `mode` 保留全部其它参数**；筛选表单必须用 hidden 带上 `mode`/`preset`。 |
| K-14 | **`low` 只取一次** | `low_stock_wines()` 在路由中调用**一次**，结果同时喂给 `_stock_overview()` 和模板区块B。⛔ 禁止调两次（两次之间数据若变，健康度与预警表会打架）。 |
| K-15 | **空数据防御** | `total_bottles == 0` → `pct` 全 0（防除零）；`logs == []` → 汇总返回 7 行全 0 结构而非空表；`wines == []` → 概览卡全 0 正常渲染。所有区块在空库场景必须不报错。 |

---

## 七、待明确事项（裁决记录）

### 7.1 已裁决，可直接开工（无需再等确认）

| # | 问题 | **裁决** | 依据 |
|---|---|---|---|
| **Q1** | 「本期」默认时间范围 | ✅ **默认近 30 天**。区块A 为全局快照**不受**时间筛选；区块C/D 受影响。标题以 `period_label` 明示口径，「全部」按钮常驻。 | 采纳主理人指示 + PRD 建议 |
| **Q2** | 库存价值口径 | ✅ **只用进价 `cost_price`**，不展示售价口径（列 P1）。 | 采纳；混展易误读 |
| **Q3** | 缺成本是否兜底估算 | ✅ **不兜底**，显式标注「成本待补」，复用 `snapshot_cost_unit`。 | 采纳；K-3 |
| **Q4** | 汇总是否下沉 store | ✅ **不下沉**，路由层 Python 聚合，`list_inventory_logs(limit=None)`。**且优化为一次查询 + 切片**（§1.2-D2），比"查两次"更正确（无竞态）也更快。 | 采纳并优化；逃生门见 §1.1 |
| **Q5** | 统计区 CSV 导出 | ✅ **本期不做**，留 P2-1。 | 采纳 |
| **Q6** | 明细是否改分页 | ✅ **本期不做分页**，只加截断提示（P0-6），分页留 P2-2。 | 采纳 |
| **Q7** | 下架酒品口径 | ✅ **统计区只算在售**（`deleted` 为假），与 `low_stock_wines()` 一致。 | 采纳 |
| **Q8** | 调整类增/减是否拆分 | ✅ **保留拆分**（盘盈/盘亏性质不同），汇总条同时给「调整净额」。**且本设计让全部三类统一按记录符号拆 up/down**（§1.2-D3），使账平成为恒等式。 | 采纳并强化 |
| **A-1** | 香型「未分类」空桶 | ✅ **仅在确有 `aroma` 为空的在售酒品时才出现**，不凭空造 0 行（PRD 6.1 图中该行为示意）。有酒品的香型即使瓶数为 0 也保留行。 | 架构裁决，§3.2 细则3 |
| **A-2** | 香型排序 | ✅ 按瓶数降序，`未分类` 恒置末位。 | 架构裁决 |
| **A-3** | 非法 `mode` 处理 | ✅ 回退「全部」+ 四按钮均无选中态（与非法 `change_type` 的处理刻意不同，理由见 K-10）。 | 架构裁决 |
| **A-4** | 未知 `change_type` 脏数据 | ✅ 计入 `total_count` 与 `net_change`，不归入任何组；QA 断言 `Σ(groups.count) == total_count` 可发现。 | 架构裁决，§3.3 细则3 |

### 7.2 仍需主理人 / 用户最终确认（不阻塞开工，改动成本均极低）

> **给主理人齐活林的一句话**：以下 2 项**均不阻塞 T-1 开工**，改动成本都是「改一个数字 / 加一行」，可在联调时（T-5）拍板；若无异议则按本设计默认执行。

| # | 待确认 | 本设计默认 | 若否决的改动量 |
|---|---|---|---|
| **C-1** | 「近 30 天」是 `今天-29`（含今天共 30 天）还是任务书写的 `今天-30`（实为 31 天）？ | 取 **`今天-29`**（语义自洽） | 改 `_resolve_period` 内一处 `days-1` → `days`，**1 个字符**，无连锁影响 |
| **C-2** | 默认改近 30 天后，「重置」按钮回到的是**近 30 天**而非全部历史。老板是否接受？ | **接受**（Q1 的必然结果），以标题明示口径 + 「全部」按钮常驻化解 | 若要求重置回全部历史，把 `_resolve_period` 的兜底 preset 由 `"30d"` 改为 `"all"`，**1 行** |

---

## 八、非目标（本期明确不做，越界即违规）

- ❌ 不改 `store` 任何文件（签名、返回结构、新增函数一律禁止）
- ❌ 不改 DB schema、不加字段、不写迁移脚本
- ❌ 不新增第三方依赖（`requirements.txt` 不变）；不引前端框架 / 图表库
- ❌ 不新增变动类型枚举（`CHANGE_TYPES` / `OUT_TYPES` / `CHANGE_TYPE_LABELS` 一字不改）
- ❌ 不改 `static/style.css`（F8 已证明现有类够用）
- ❌ 不重新实现入库 / 盘点（`/admin/stockin`、`/admin/stocktake` 已有，模板顶部现有跳转按钮保留即可）
- ❌ 不做多仓、批次/效期、供应商维度
- ❌ 不做 P1-2 单品出入库明细表、P1-4 成本待补清单跳转、P1-5 香型价值列（`aroma_rows.value` 字段虽已产出但本期可不展示，留作 P1 零成本开关）
- ❌ 不做 P2 全部（CSV 导出、分页、价值趋势、多仓统计）

---

## 九、给工程师的开工检查单（复制到工位）

**开工前**
- [ ] 已读 `docs/incremental_prd_inventory_stats.md` 第四节（三类归并红线）
- [ ] 已确认 `git status` 干净，或已备份 `app.py` / `templates/admin_inventory.html`

**编码中（最容易翻车的 7 条）**
- [ ] `_inout_summary` 吃的是**全量** `logs_scope`，不是 `logs[:300]`　←【K-6，本期头号坑】
- [ ] 三类汇总按**每条记录 `qty_change` 正负**拆，不按类型定方向　←【D3，盘亏不能算进货】
- [ ] `change_type` **原样透传**，未加任何白名单　←【K-8】
- [ ] `mode` 与 `change_type` 是 **AND**，交集为空返回空　←【K-9】
- [ ] 筛选表单加了 `mode` / `preset` 的 **hidden** 字段　←【T-5 步骤1】
- [ ] 健康度**只从 `low` 计数**，`low_stock_wines()` **只调一次**　←【K-4 / K-14】
- [ ] 缺成本走 `snapshot_cost_unit`，**瓶数照常计入总瓶数**，只是不计入价值　←【P0-1 验收点3】

**提交前**
- [ ] 空库 / 无流水 / 无预警 / >300 条 四种场景各跑一遍，页面均正常
- [ ] 账平：`入库 − 出库 + 调整增 − 调整减 == 净变动`
- [ ] 对数：`香型瓶数之和 == 总瓶数`；`缺货 + 预警 == len(low)`；`共N条` 与汇总同源
- [ ] `git diff --stat` 只有 **2 个文件**：`app.py`、`templates/admin_inventory.html`
