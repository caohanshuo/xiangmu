# 酒价查询 · 库存流水 + 成本快照 + 毛利报表 架构设计与任务分解

> 架构师：高见远（Gao） · 团队 `software-jiujia-inventory-profit`
> 版本：v1.0 · 输入：许清楚 PRD（P0-1 ~ P0-12） + 主理人齐活林裁决（Q1~Q9）
> 项目路径：`C:\Users\LENOVO\Desktop\python学习\酒价查询\`
> 本次范围：**P0 全量（12 项）**。P1 / P2 不做。
> 设计原则：**双存储等价**、**库存与流水同事务**、**草稿期铁律不破**、**历史数据诚实展示**

---

## 0. 前置代码走查结论（已逐文件核对，非猜测）

### 0.1 已读文件与核对结论

| 文件 | 核对结论 |
|------|----------|
| `app.py`（51.7 KB / 1229 行） | 46 个路由；`from store import *` 导入 A 组门面；`admin_add` / `admin_edit` / `admin_toggle` **绕过 `store.add_wine/update_wine`**，直接 `load_data() → 改 → save_data()` |
| `store/__init__.py`（688 行） | `__all__` 登记 62 项；`_backend()` 惰性分发；`init_app()` 挂「一请求一事务」 |
| `store/json_backend.py`（1200+ 行） | 8 个 JSON 文件常量 + `set_base_dir()`；B 组为读-改-写等价实现 |
| `store/db_backend.py`（1600+ 行） | `_txn(write)` 统一事务上下文；`_wines_for_update()` 行锁；铁律「绝不返回 ORM 实体」 |
| `store/dto.py`（811 行） | 纯函数层；`can_actor_touch_draft` 策略内核；`WineIndexMapper` |
| `models.py`（355 行） | 10 张表 + `TRUNCATE_ORDER` + `ALL_MODELS` |
| `db.py`（269 行） | `SEQ_DEFAULTS` 7 项；`next_seq/bump_seq/reset_seq`；SQLite `BEGIN IMMEDIATE` |
| `migrate_to_db.py`（110 行） | 「表为空才导入」的幂等迁移，**不含任何 ALTER** |
| `templates/*.html`（27 个） | 老板端 `topbar + .topnav`（8 项）；业务员端 `topbar + .tabs`（3 项） |
| `static/style.css`（241 行） | 已有 `.badge-low`(橙) / `.badge-out`(红) / `.row` / `.chart .bar` / `.tabs` |

### 0.2 现状数据形状（与 PRD 一致，已确认）

| 实体 | 现有字段 | 缺口 |
|------|----------|------|
| 酒品 `data.json` / `wines` | `name/price/box_price/box_qty/stock/abv/aroma/origin/volume/desc/color/img?/deleted` | 缺 `cost_price`、`safety_stock` |
| 销售 `sales.json` / `sales` | `wine_index/quantity/total/date/staff_id/order_id/type?` | 缺 `cost_unit`、`cost_total` |
| 订单行 `orders[].items[]` | `wine_index/wine_name/mode/qty/unit_price/bottles/subtotal` | ⚠️ 整箱模式下 `unit_price` 是**箱价**，`bottles` 才是瓶数 |
| 库存流水 | **不存在** | 需新建实体 + 新表 + 新 JSON 文件 |

实测：`data.json` 6 条酒品，`sales.json` 149 条历史流水（均无成本），当前 0 条 `deleted=True`。

### 0.3 库存变动点全量清单（5 处，已逐一定位）

| # | 位置 | 现状行为 | 本次挂载的流水类型 |
|---|------|----------|--------------------|
| 1 | `json_backend.create_order` L373-375 / `db_backend.create_order` L717-719 | 按 item 扣 `bottles`，`max(0, …)` 兜底 | `order_out`（每个 item 一条） |
| 2 | `json_backend.confirm_sale_draft` L588 / `db_backend.confirm_sale_draft` L954 | 扣 `qty` 瓶 | `draft_confirm_out`（一条） |
| 3 | `json_backend.register_offline_sale` L403 / `db_backend.register_offline_sale` L753 | 扣 `qty` 瓶（**遗留函数，当前无路由调用**） | `offline_sale_out`（一条） |
| 4 | `json_backend.complete_return` L826 / `db_backend.complete_return` L1211 | 按 item 回补 `bottles or qty` | `return_in`（每个 item 一条） |
| 5 | `app.py::admin_edit` L619-634 | 直改 `stock`，**目前零记录** | `edit_adjust`（差异时一条） |
| 新 | `stocktake()` | — | `stocktake` |
| 新 | `stock_in()` | — | `purchase_in` |

> `admin_toggle`（上下架）只改 `deleted`、不动 `stock` → **不挂流水**。

### 0.4 走查新发现的两个陷阱（PRD 未列，必须一并处理）

| 编号 | 陷阱 | 证据 | 影响 |
|------|------|------|------|
| **T4** | **`loop.index0` 被当作 `wine_index`，一旦列表被过滤即错位** | `templates/delivery_sell_list.html` L26 `href="/delivery/wine/{{ loop.index0 }}/sell"`，而路由 L739 已 `[w for w in load_data() if not w.get("deleted")]` 过滤 | **现存潜伏 bug**：当前 0 条下架故未爆；老板一旦下架任一酒品，业务员端「登记」按钮就指向**错误的酒品**。本次 P0-4 要给 `admin_wines.html` 加「低库存筛选」，同一坑会立刻在老板端复现 |
| **T5** | `admin_wines.html` L22 使用 `pending_count`，但 `app.py::admin_wines` L577-582 **未传该变量** | Jinja2 默认 `Undefined` 渲染为空串 | 「待配送」统计格长期显示空白。P0-4 要改这块 stats，顺手补齐 |

---

## 1. 实现方案与框架选型

### 1.1 选型结论：零新增框架

| 维度 | 决策 | 理由 |
|------|------|------|
| Web 框架 | **沿用 Flask + Jinja2 服务端渲染** | 现有 27 个模板全是 SSR；引入前端框架会撕裂设计系统 |
| 图表 | **沿用纯 CSS 柱状图**（`.chart .bar` + inline `height:%`） | `admin_wines.html` 的 30 天图已是此方案，毛利日柱图直接复刻，**不引入 ECharts / Chart.js** |
| 页内 Tab | **`?tab=` 查询参数 + 服务端渲染 + 复用 `.tabs` 样式** | 无 JS 依赖；`.tabs` CSS 已存在，零新增样式 |
| ORM | **沿用 SQLAlchemy 2.x 声明式** | 新表 `InventoryLog` 直接进 `models.Base` |
| 迁移 | **手写幂等 ALTER 脚本**，不引入 Alembic | 项目只有 1 张新表 + 4 个新列；Alembic 需要初始化 `versions/` 与基线快照，对单店铺量级是过度工程 |
| 第三方依赖 | **零新增** | 见 §6 |

### 1.2 库存流水如何挂到 5 个变动点

**核心抽象：一个「变动点」= 一次 `(stock_before → stock_after)` 的状态跃迁 + 一条不可变审计记录。**

两个后端各实现一个**私有 helper**，所有变动点统一调用，杜绝散落写法：

```python
# store/db_backend.py
def _add_inventory_log(session, wine, change_type, stock_before, stock_after,
                       operator_role, operator_name, reason="",
                       order_id=None, draft_id=None, return_id=None,
                       staff_id=None, unit_cost=None, idx2id=None):
    """在【调用方已持有的 session】里追加一条库存流水。绝不自开事务。"""
```

```python
# store/json_backend.py
def _append_inventory_log(logs, wine_index, wine_name, change_type,
                          stock_before, stock_after, operator_role, operator_name,
                          reason="", order_id=None, draft_id=None, return_id=None,
                          staff_id=None, unit_cost=None):
    """把一条流水 append 进【调用方持有的 logs 列表】。绝不自己 save。"""
```

> ★ **两个 helper 都不做 IO / 不开事务**，只在调用方已有的事务（DB）或已有的内存列表（JSON）上追加。
> 这是「库存与流水同事务」能落地的结构前提。

**`qty_change` 的取值规则（铁律）**：

```
qty_change = stock_after - stock_before     # 永远用实测差值，绝不用入参 qty
```

理由：现有代码普遍用 `max(0, stock - qty)` 做负数兜底。若库存 3 瓶而扣 5 瓶，实际只减 3，此时 `qty_change` 必须是 `-3` 而不是 `-5`，否则「流水累加 ≠ 库存现值」，审计链当场断裂。

**各变动点的挂载参数**：

| 变动点 | change_type | 条数 | 关联 id | operator_role / name |
|--------|-------------|------|---------|----------------------|
| `create_order` | `order_out` | 每 item 一条 | `order_id=新单号` | `"customer"` / `info.customer or "客户"` |
| `confirm_sale_draft` | `draft_confirm_out` | 1 | `draft_id`, `order_id`, `staff_id=draft.staff_id` | `actor_role` / `actor_name`（已是入参） |
| `register_offline_sale` | `offline_sale_out` | 1 | `staff_id` | 新增可选入参，默认 `"admin"` / `"老板"` |
| `complete_return` | `return_in` | 每 item 一条 | `return_id`, `order_id`, `staff_id=order.staff_id` | 新增可选入参，默认 `"admin"` / `"老板"` |
| `update_wine`（admin_edit） | `edit_adjust` | 差异时 1 条，无差异不写 | — | 新增可选入参 |
| `stocktake` | `stocktake` | 差异时 1 条，盘平不写 | — | 必填入参 |
| `stock_in` | `purchase_in` | 1 | `unit_cost` 留档 | 必填入参 |

### 1.3 DB 模式的原子性保证

现有 `db_backend._txn(write=True)` 已提供两层保障，**本次不新增事务机制，只保证新代码全部落在既有边界内**：

```
请求作用域（store.init_app 挂 before_request / teardown_request）
└── 一个 HTTP 请求 = 一个 session = 一个事务
    └── _txn(write=True) 复用该 session，不单独 commit
        └── _lock_global(session)  ← id_seq['_lock_global'] 行锁
            ├── MySQL：SELECT ... FOR UPDATE 真行锁
            └── SQLite：触发 db.py 注册的 BEGIN IMMEDIATE，等价写锁
```

**落地规则（工程师必须逐条遵守）**：

| 规则 | 说明 |
|------|------|
| R1 | 库存变更（`wine.stock = …`）与 `_add_inventory_log()` **必须在同一个 `with _txn(write=True) as session` 块内**，中间不得 `commit()` |
| R2 | `_add_inventory_log()` **只 `session.add()` + `session.flush()`**，绝不 `commit()` / 绝不 `db.get_session()` 另开会话 |
| R3 | 读库存必须走 `_wines_for_update(session)` 拿行锁，禁止用 `load_data()`（那是 A 组整表读，无锁且会二次开会话） |
| R4 | 任意校验失败 → `raise BizError` 或 `return False`；异常由 `_txn` / `teardown_request` 统一 `rollback()`，**库存与流水一起回滚** |
| R5 | **`return False` 分支必须零副作用**：在 `session.add()` 之前完成全部 guard 判定（现有 `confirm_sale_draft` 已是此结构，照抄） |
| R6 | `InventoryLog.id` 由 `db.next_seq(session, "inventory_log_id")` 分配，**在同一 session 内**，并发不重号 |

### 1.4 JSON 模式的一致性策略（诚实降级）

JSON 后端**没有事务**，这是既有契约（`json_backend` 模块 docstring 已声明「不保证并发安全」）。本次不做假原子，而是：

1. **固定写盘顺序**：业务实体 → `sales.json` → `inventory_logs.json` → **`data.json`（库存）永远最后**。
2. **理由**：若在中途崩溃，产生的是「有流水记录但库存未变更」，这种偏差**可被盘点（P0-3）发现并修正**；反之「库存变了但没流水」是静默丢失，无从察觉。
3. **单函数内一次性写盘**：一个 store API 内 `load_*` 全部前置、`save_*` 全部后置，中间不穿插 IO，把窗口压到最小。
4. **文档化**：在 `json_backend` 模块 docstring 补一段「库存流水在 JSON 模式为尽力而为，原子性仅 DB 模式提供」。

### 1.5 成本快照方案（Q1 / Q2 / Q3 / Q6 落地）

```
酒品.cost_price（老板手动维护，单瓶成本）
        │  下单 / 确认 / 登记时读取当下值
        ▼
sale.cost_unit  = wine.cost_price          ← 快照，落库，此后不随 cost_price 变动
sale.cost_total = cost_unit × quantity     ← quantity 是【瓶数】
        │
        ▼
毛利 = Σ(sale.total) - Σ(sale.cost_total)  ← 实时算，不落库（Q2）
```

**T3 防线（成本按瓶算）**：`sales` 表的 `quantity` 语义在现有 4 个写入点全部是**瓶数**，已逐一核对：

| 写入点 | quantity 取值 | 是否瓶数 |
|--------|---------------|----------|
| `create_order` | `it["bottles"]`（= `box_qty × qty`） | ✅ 瓶 |
| `confirm_sale_draft` | `qty`（草稿只支持按瓶） | ✅ 瓶 |
| `register_offline_sale` | `qty` | ✅ 瓶 |
| `complete_return` | `-it["bottles"]` | ✅ 瓶（负） |

因此 `cost_total = cost_unit × quantity` 在四处**统一成立**。
⛔ **绝对禁止**用 `order_items.unit_price` 或 `qty` 参与成本计算 —— 整箱模式下 `unit_price` 是箱价、`qty` 是箱数。

**退货成本反查（`complete_return`）**：

```
对订单的每个 item：
  1. 反查同 order_id + 同 wine_index 的【正向】sale（quantity > 0），取第一条 cost_unit is not None
  2. 命中 → cost_unit = 原值； cost_total = -(cost_unit × bottles)
  3. 未命中 → cost_unit = None, cost_total = None   ← 归入「成本待补」
```

> ★ **不做兜底取当前 `cost_price`**。若原单没有成本快照（149 条历史流水就是这种），退货冲减也不该凭空造一个成本。
> 这样设计有一个漂亮的自洽性：**原单在「成本待补」桶，退货冲减也在同一个桶，两者一起被排除在毛利之外，绝不会出现「退货冲减了成本但原单没算成本」导致的负毛利假象。**

**Q6 落地**：`stock_in(..., unit_cost, ...)` 的 `unit_cost` 只写进 `inventory_logs.unit_cost` 列留档，
⛔ 代码中**不得出现** `wine.cost_price = unit_cost` 这一行。QA 需专门断言。

### 1.6 历史数据诚实展示（P0-11 / Q9）

| 判定 | 规则 |
|------|------|
| 有成本 | `cost_total is not None` → 直接用；否则 `cost_unit is not None` → `cost_unit × quantity` |
| 成本待补 | `cost_unit` 与 `cost_total` **都缺失或为 None** → 计入待补桶，**营收与成本都不进毛利分子分母** |
| ⛔ 严禁 | 把缺失成本当 `0`（会让毛利率虚高到 100%） |

统一由 `dto.sale_cost(sale) -> int | None` 一个纯函数裁决，JSON / DB 两端与报表共用同一份逻辑。

报表顶部固定横幅（无论是否为 0 都渲染，为 0 时显示绿色「全部流水均有成本快照」）：

> ⚠️ 共 **149** 笔历史流水无成本快照，未计入毛利统计（涉及营收 ¥XXX,XXX）。

---

## 2. 文件列表（相对 `酒价查询\`）

### 2.1 新增文件（6 个）

| 路径 | 用途 |
|------|------|
| `migrate_add_inventory.py` | **T2 解药**：幂等迁移脚本。ALTER 4 列 + 建 `inventory_logs` 表 + 播种 `id_seq('inventory_log_id')` + 可选回填 `data.json` |
| `inventory_logs.json` | JSON 模式的流水文件（首次运行由 `load_inventory_logs()` 惰性返回 `[]`，无需预建） |
| `templates/admin_inventory.html` | 库存流水页 `/admin/inventory`（筛选 + 表格） |
| `templates/admin_profit.html` | 毛利报表页 `/admin/profit`（三 Tab + 待补横幅） |
| `templates/wine_stocktake.html` | 盘点表单页 |
| `templates/wine_stockin.html` | 手动入库表单页 |

### 2.2 修改文件（17 个）

| 路径 | 改什么 |
|------|--------|
| `models.py` | 新增 `class InventoryLog`；`Wine` 加 `cost_price` / `safety_stock`；`Sale` 加 `cost_unit` / `cost_total`；`TRUNCATE_ORDER` 头部插 `"inventory_logs"`；`ALL_MODELS` 追加 `InventoryLog` |
| `db.py` | `SEQ_DEFAULTS` 加 `"inventory_log_id": 1` |
| `store/dto.py` | 新增 `DEFAULT_WAREHOUSE` / `CHANGE_TYPES` / `CHANGE_TYPE_LABELS` / `OUT_TYPES` 常量；新增 `inventory_log_to_dict` / `apply_inventory_log` / `merge_wine_fields` / `stock_status` / `sale_cost` / `inventory_date_bounds`；扩 `wine_to_dict` / `apply_wine` / `sale_to_dict` / `apply_sale` |
| `store/json_backend.py` | 加 `INVENTORY_LOGS_FILE` 常量 + `set_base_dir` 同步；加 `load/save_inventory_logs`、`list_inventory_logs`、`stocktake`、`stock_in`、`low_stock_wines`、`_append_inventory_log`、`_next_log_id`；改造 `create_order` / `confirm_sale_draft` / `register_offline_sale` / `complete_return` / `add_wine` / `update_wine` |
| `store/db_backend.py` | 加 `load/save_inventory_logs`、`list_inventory_logs`、`stocktake`、`stock_in`、`low_stock_wines`、`_add_inventory_log`；改造同上 6 个函数 |
| `store/__init__.py` | `__all__` 追加 7 项；补 7 个转发函数 + 3 个既有函数的新增可选形参 |
| `app.py` | 改 `admin_wines` / `admin_add` / `admin_edit`；新增 `admin_inventory` / `admin_stocktake` / `admin_stockin` / `admin_profit` + 私有 `_profit_agg` |
| `templates/admin_wines.html` | 加「成本 / 安全库存 / 状态」列、预警行底色、低库存 stats 格、`?filter=low`、**改用显式 `idx` 而非 `loop.index0`（T4）**、topnav 加 2 项 |
| `templates/admin_edit.html` | 加 `cost_price` / `safety_stock` 两个 input（**P0-8 表单侧**） |
| `templates/admin_report.html` | topnav 加 2 项 |
| `templates/admin_orders.html` | topnav 加 2 项 |
| `templates/admin_staff.html` | topnav 加 2 项 |
| `templates/admin_returns.html` | topnav 加 2 项 |
| `templates/admin_messages.html` | topnav 加 2 项 |
| `templates/sale_drafts.html` | topnav 加 2 项（老板端分支） |
| `templates/delivery_sell_list.html` | **修 T4**：`loop.index0` → 显式 `idx`；库存列加缺货/预警 badge（P0-12） |
| `static/style.css` | 加 `.row-warn`（浅红行底）、`.topnav{flex-wrap:wrap}`；`?v=6` → `?v=7`（`base.html` 同步）|

> `config.py` / `migrate_to_db.py` / `store/dto.py` 的 `can_actor_touch_draft` 区段 **不动**。

---

## 3. 数据结构与接口

### 3.1 新实体 `InventoryLog`（库存变动流水）

| 字段 | JSON 键 | DB 列 / 类型 | 可空 | 说明 |
|------|---------|--------------|------|------|
| id | `id` | `BigInteger` PK, autoincrement=False | ✗ | JSON 用 `max(id)+1`；DB 用 `id_seq('inventory_log_id')`，均从 1 起 |
| — | — | `wine_id INTEGER FK(wines.id) ON DELETE SET NULL` | ✓ | 仅 DB 内部，DTO **不回吐** |
| wine_index | `wine_index` | `Integer NOT NULL DEFAULT 0` | ✗ | 列表下标，业务层唯一认的 key |
| wine_name | `wine_name` | `String(128) NOT NULL DEFAULT ''` | ✗ | 变动时名称快照（酒品改名后流水不失真） |
| change_type | `change_type` | `String(24) NOT NULL` | ✗ | 见 §3.2 枚举 |
| qty_change | `qty_change` | `Integer NOT NULL DEFAULT 0` | ✗ | **有符号**，恒等于 `stock_after - stock_before` |
| stock_before | `stock_before` | `Integer NOT NULL DEFAULT 0` | ✗ | 变动前库存 |
| stock_after | `stock_after` | `Integer NOT NULL DEFAULT 0` | ✗ | 变动后库存 |
| order_id | `order_id` | `BigInteger` | ✓ | **不建 FK** |
| draft_id | `draft_id` | `Integer` | ✓ | **不建 FK** |
| return_id | `return_id` | `BigInteger` | ✓ | **不建 FK** |
| staff_id | `staff_id` | `Integer` | ✓ | **不建 FK**（业务员可被物理删除，陷阱 P5） |
| operator_role | `operator_role` | `String(16) NOT NULL DEFAULT 'admin'` | ✗ | `admin` / `delivery` / `customer` / `system` |
| operator_name | `operator_name` | `String(64) NOT NULL DEFAULT ''` | ✗ | 展示名快照 |
| reason | `reason` | `String(255) NOT NULL DEFAULT ''` | ✗ | 自由文本 |
| unit_cost | `unit_cost` | `Integer` | ✓ | **仅 `purchase_in` 使用**：入库进价留档（Q6），永不回写 `cost_price` |
| warehouse | `warehouse` | `String(32) NOT NULL DEFAULT '默认仓'` | ✗ | Q4 预留，本期恒为「默认仓」 |
| date | `date` | `date_raw String(32) NOT NULL` + `log_date DateTime` | ✗ / ✓ | 沿用项目「日期双写」惯例，DTO 优先回吐 `date_raw` |

**索引**：`idx_invlog_wine(wine_index)`、`idx_invlog_type(change_type)`、`idx_invlog_date(date_raw)`。

**为什么 `order_id` / `return_id` 不建 FK（与 `Sale` 的做法有意不同）**：
`Sale` 建了 `ON DELETE SET NULL` 的 FK；而流水是**审计记录**，其价值恰恰在于「事后仍能说清当时挂在哪张单上」。
若建 FK + SET NULL，订单被清理时审计链会被数据库悄悄抹掉。故一律弱引用。**此项须写进代码注释。**

### 3.2 `change_type` 枚举（定义在 `dto.py`，双端唯一真相源）

```python
DEFAULT_WAREHOUSE = "默认仓"

CHANGE_TYPES = (
    "order_out",         # 客户下单扣减        （负）
    "draft_confirm_out", # 登记草稿确认扣减    （负）
    "offline_sale_out",  # 线下销售扣减(遗留)  （负）
    "return_in",         # 退货回补            （正）
    "purchase_in",       # 手动入库            （正）
    "stocktake",         # 盘点调整            （正/负）
    "edit_adjust",       # 后台编辑直改库存    （正/负）
)

OUT_TYPES = ("order_out", "draft_confirm_out", "offline_sale_out")

CHANGE_TYPE_LABELS = {
    "order_out": "订单出库", "draft_confirm_out": "登记确认出库",
    "offline_sale_out": "线下销售出库", "return_in": "退货入库",
    "purchase_in": "采购入库", "stocktake": "盘点调整", "edit_adjust": "编辑调整",
}
```

### 3.3 扩展字段

**`Wine` / `data.json`（P0-1 / P0-5）**

| 字段 | 类型 | 默认 | 语义 |
|------|------|------|------|
| `cost_price` | `Integer NOT NULL DEFAULT 0` | `0` | 单瓶成本（元，整数），老板手动维护 |
| `safety_stock` | `Integer NOT NULL DEFAULT 0` | `0` | 安全库存（瓶） |

读取一律用 `.get("cost_price", 0)` / `_int(w.cost_price)` 兜底 → **旧 JSON 无需强制回填也能跑**。

**`Sale` / `sales.json`（P0-6）**

| 字段 | 类型 | 默认 | 语义 |
|------|------|------|------|
| `cost_unit` | `Integer NULL` | `None` | 单瓶成本快照。`None` = 成本待补 |
| `cost_total` | `Integer NULL` | `None` | `cost_unit × quantity`，退货为负。`None` = 成本待补 |

> ⚠️ 两列**必须可空**，`_opt_int` 映射（不是 `_int`）。用 `0` 做默认会直接毁掉 P0-11。

**状态判定（P0-1，纯函数）**

```python
def stock_status(stock, safety_stock):
    """→ '缺货' | '预警' | '正常'。deleted 由调用方另行判定，本函数不管。"""
    s, ss = _int(stock), _int(safety_stock)
    if s <= 0:            return "缺货"
    if s <= ss:           return "预警"   # ss=0 时不会命中
    return "正常"
```

### 3.4 store 门面新增 API

#### A 组（整表读写，与既有 `load_*/save_*` 同构）

| 签名 | 返回 | 说明 |
|------|------|------|
| `load_inventory_logs()` | `list[dict]` | 按 `id` 升序（写入顺序）。文件/表不存在返回 `[]` |
| `save_inventory_logs(data)` | `None` | 整表写回。DB 侧收尾必须 `db.bump_seq(session, "inventory_log_id", max(id)+1)`（铁律 #3） |

#### 查询 API

```python
list_inventory_logs(wine_index=None, change_type=None,
                    date_from=None, date_to=None, limit=None) -> list[dict]
```

| 参数 | 类型 | 语义 |
|------|------|------|
| `wine_index` | `int \| None` | 精确匹配；`None` 不过滤 |
| `change_type` | `str \| None` | 精确匹配；非法值返回 `[]`（不报错） |
| `date_from` / `date_to` | `"YYYY-MM-DD" \| None` | **闭区间**（含首尾整天） |
| `limit` | `int \| None` | `None` 或 `<=0` 表示不限 |

**排序**：`date DESC, id DESC`（先按时间倒序，同刻按 id 倒序）。`limit` 在排序**之后**截断。

**双端等价的日期边界**（唯一真相源，两个后端都调它）：

```python
def inventory_date_bounds(date_from, date_to):
    """→ (lo, hi)：lo = "YYYY-MM-DD 00:00" 或 None；hi = "YYYY-MM-DD 23:59" 或 None。
    date_raw 格式恒为 "%Y-%m-%d %H:%M"，字典序 == 时间序，故可直接字符串比较。"""
```

- `json_backend`：Python 侧 `lo <= d["date"] <= hi`
- `db_backend`：SQL 侧 `InventoryLog.date_raw >= lo` / `<= hi`

#### 写 API

```python
stocktake(wine_index, actual, reason, operator_role, operator_name) -> dict | False
stock_in(wine_index, qty, unit_cost, reason, operator_role, operator_name) -> dict | False
```

**统一返回契约**：

```python
{
  "wine_index": 3, "wine_name": "国窖1573 52°",
  "stock_before": 90, "stock_after": 88,
  "qty_change": -2,
  "changed": True,          # False = 无差异，未写流水
  "log_id": 27,             # changed=False 时为 None
}
```

| 情形 | 行为 |
|------|------|
| `wine_index` 越界 / 酒品不存在 | `return False`（**零副作用**，与 `confirm_sale_draft` 同风格） |
| `stocktake`：`actual` 非整数或 `< 0` | `raise BizError("盘点数量必须是不小于 0 的整数", 400)` |
| `stocktake`：`actual == stock_before` | 返回 `{"changed": False, "log_id": None, ...}`，**不写流水**（避免零差异记录污染审计） |
| `stock_in`：`qty <= 0` | `raise BizError("入库数量必须大于 0", 400)` |
| `stock_in`：`unit_cost < 0` | `raise BizError("入库进价不能为负", 400)`；允许 `0` / `None`（表示未填） |
| `stock_in`：`qty > 0` | 恒写流水（入库必留痕） |

> **设计取舍说明**：主理人给了「返回 True/False 或 dict」的自由度，此处选 **dict**，因为路由要用 `stock_before → stock_after` 拼回显文案（「88 → 148（+60）」）；若返回裸 `bool`，路由就得再 `load_data()` 读一次，既多一次 IO 又可能读到并发后的新值。

```python
low_stock_wines() -> list[dict]
```

返回 `[{"wine_index": int, "name": str, "stock": int, "safety_stock": int, "cost_price": int, "status": "缺货"|"预警"}]`

| 规则 | 说明 |
|------|------|
| 口径 | 「低于安全库存」= `缺货` ∪ `预警`（`缺货` 是低库存的极端形态，一并计入） |
| 排除 | `deleted=True`（已下架）的酒品**不计入** |
| 排序 | `缺货` 在前，其次按 `stock` 升序 |
| 用途 | 首页 stats「N 款低于安全库存」的 N = `len(low_stock_wines())` |

#### 既有 API 的**向后兼容**扩展（追加可选关键字参数，位置参数一律不动）

| 函数 | 新签名 | 兼容性 |
|------|--------|--------|
| `register_offline_sale` | `(index, qty, staff_id, operator_role="admin", operator_name="老板")` | ✅ 旧调用不变 |
| `complete_return` | `(rid, operator_role="admin", operator_name="老板")` | ✅ 旧调用不变 |
| `update_wine` | `(index, fields, operator_role=None, operator_name=None)` | ✅ 旧调用不变；**但内部语义由「整条替换」改为「merge」**，见下 |
| `create_order` / `confirm_sale_draft` | **签名完全不变** | 操作者信息从既有入参推导 |

> `add_wine(fields)` / `update_wine(...)` 经全仓 grep 确认**当前无任何调用方**（`app.py` 与所有 `_qa_*.py` 均未使用），
> 因此改语义的爆炸半径为零，本次正好让 `app.py::admin_edit` 改走它。

#### `update_wine` 的新语义（P0-8 / T1 解药）

```python
def merge_wine_fields(current, form):
    """current: 现存酒品 dict（wine_to_dict 或 data.json 原条目）
       form:    本次表单【实际提交】的键（未提交的键必须不在 dict 里）
       → 合并后的完整 dict。form 覆盖 current，current 兜底。"""
    merged = dict(current or {})
    merged.update(form or {})
    return merged
```

调用契约（**工程师最容易写错的一处**）：

- ✅ `app.py::admin_edit` 只把**表单里真实存在的字段**放进 `form`，其余键一个都不放。
- ⛔ 禁止 `form = {..., "deleted": request.form.get("deleted")}` 这种「不存在就给 None」的写法 —— 那等于把 `deleted` 显式改成 `None`，T1 换个姿势复活。
- `img` 沿用既有特例：表单提交空串时**不放进 `form`**（保留旧图），非空才放。

### 3.5 DTO 映射函数

```python
def inventory_log_to_dict(l) -> dict     # ORM → 游离普通 dict（⛔ 不回吐 wine_id）
def apply_inventory_log(l, r, idx2id=None) -> None   # dict → ORM 就地赋值，顺带回填 wine_id
```

`inventory_log_to_dict` 输出键（与 JSON 文件条目**逐键同形**，A 组 round-trip 无损）：

```
id, wine_index, wine_name, change_type, qty_change, stock_before, stock_after,
order_id, draft_id, return_id, staff_id, operator_role, operator_name,
reason, unit_cost, warehouse, date
```

`wine_to_dict` 追加 → `"cost_price": _int(w.cost_price), "safety_stock": _int(w.safety_stock)`
`apply_wine` 追加 → `w.cost_price = _int(r.get("cost_price")); w.safety_stock = _int(r.get("safety_stock"))`
`sale_to_dict` 追加 → `"cost_unit": _opt_int(s.cost_unit), "cost_total": _opt_int(s.cost_total)`
`apply_sale` 追加 → `s.cost_unit = _opt_int(r.get("cost_unit")); s.cost_total = _opt_int(r.get("cost_total"))`

**成本裁决纯函数（报表与 QA 共用）**

```python
def sale_cost(sale):
    """→ int（含负数）或 None。None 表示【成本待补】，调用方必须单列，严禁当 0。"""
    ct = sale.get("cost_total")
    if ct is not None:
        return _int(ct)
    cu = sale.get("cost_unit")
    if cu is not None:
        return _int(cu) * _int(sale.get("quantity"))
    return None
```

### 3.6 新增路由

| 路由 | 方法 | Handler | 鉴权 | 说明 |
|------|------|---------|------|------|
| `/admin/inventory` | GET | `admin_inventory()` | **admin only** | 库存流水；query：`wine_index` / `change_type` / `date_from` / `date_to` |
| `/admin/wine/<int:index>/stocktake` | GET, POST | `admin_stocktake(index)` | **admin only** | 盘点 |
| `/admin/wine/<int:index>/stockin` | GET, POST | `admin_stockin(index)` | **admin only** | 手动入库 |
| `/admin/profit` | GET | `admin_profit()` | **admin only** | 毛利报表；query：`tab=wine\|date\|staff` |

> **Q8 硬约束**：这 4 条路由的 guard 一律是 `if not session.get("admin"): return redirect("/admin/login")`。
> ⛔ **绝不允许**出现 `or session.get("delivery")`。库存流水页含 `unit_cost`（进价）、毛利页含成本，
> 两者都是商业机密，业务员一律不可见。业务员端 `.tabs` 也**不新增任何入口**。

### 3.7 迁移脚本契约 `migrate_add_inventory.py`（T2 解药）

```
用法：
    python migrate_add_inventory.py            # 按 STORAGE_MODE 自动处理
    python migrate_add_inventory.py --db       # 只跑关系库 ALTER / CREATE
    python migrate_add_inventory.py --json     # 只回填 data.json 的新键（可选，纯美化）
    python migrate_add_inventory.py --check    # 只体检不改动，打印当前 schema 差异
```

| 步骤 | 实现要点 |
|------|----------|
| 1 幂等探测 | `sqlalchemy.inspect(engine).get_columns("wines" / "sales")` 取现有列名集合 |
| 2 ALTER 列 | 缺则执行，方言无关（SQLite / MySQL 均支持常量默认值的 `ADD COLUMN`）：<br>`ALTER TABLE wines ADD COLUMN cost_price INTEGER NOT NULL DEFAULT 0`<br>`ALTER TABLE wines ADD COLUMN safety_stock INTEGER NOT NULL DEFAULT 0`<br>`ALTER TABLE sales ADD COLUMN cost_unit INTEGER NULL`<br>`ALTER TABLE sales ADD COLUMN cost_total INTEGER NULL` |
| 3 建新表 | `models.InventoryLog.__table__.create(db.get_engine(), checkfirst=True)` |
| 4 播种序号 | `INSERT INTO id_seq VALUES('inventory_log_id', 1)` if not exists（`db_backend.ensure_schema()` 亦会兜底） |
| 5 JSON 回填 | `--json`：给 `data.json` 每条补 `cost_price=0` / `safety_stock=0`（**先备份 `data.json.bak`**） |
| 6 自检 | 收尾复跑步骤 1，打印「wines: cost_price ✓ safety_stock ✓ / sales: cost_unit ✓ cost_total ✓ / inventory_logs ✓」 |

**幂等性要求**：连续跑 3 次结果必须完全一致，且**绝不触碰任何业务数据行**（只改 schema）。
**执行时机**：DB 模式下**必须先跑本脚本再启动 app**，否则 `SELECT wines.cost_price` 会报 `no such column`。

---

## 4. 程序调用流程

> 完整 Mermaid 时序图见 `docs/sequence-diagram-inventory-profit.mermaid`（5 幕）。此处给关键流程的文字契约。

### 4.1 盘点：路由 → store.stocktake → 改库存 + 写流水（同事务）

```
POST /admin/wine/3/stocktake  { actual: 88, reason: "月末盘点" }
  │
  ├─ app: session.get("admin") 校验 → 否则 302
  ├─ app: actual = request.form.get("actual", type=int)；None 或 <0 → 回显错误（前端 min=0 + 后端兜底）
  │
  └─ store.stocktake(3, 88, "月末盘点", "admin", "老板")
       │
       ├─[db]─ with _txn(write=True) as session:          ← 复用请求事务 + 全局锁
       │        wine = SELECT ... FOR UPDATE (sort_index=3)
       │        if wine is None: return False              ← 零副作用
       │        stock_before = wine.stock            (90)
       │        if 88 == 90: return {"changed": False}     ← 盘平不写流水
       │        wine.stock = 88                            ← ① 改库存
       │        _add_inventory_log(session, wine,          ← ② 写流水（同 session）
       │            change_type="stocktake",
       │            stock_before=90, stock_after=88,
       │            qty_change 由 helper 内部算 = -2,
       │            operator_role="admin", operator_name="老板",
       │            reason="月末盘点", warehouse="默认仓")
       │        session.flush()
       │      # ① ② 同 commit / 同 rollback —— 原子
       │
       └─[json] load_data() + load_inventory_logs()
                → 内存改 → save_inventory_logs()  ← 先
                        → save_data()             ← 后（库存永远最后落盘）
  │
  └─ 302 /admin/inventory?notice=盘点完成：国窖1573 90 → 88（-2）
```

⛔ **全程不碰 `sales`**：盘点是库存事实修正，不是销售行为，**不影响营收、不影响毛利**（P0-3 明确要求）。

### 4.2 `confirm_sale_draft` 内部新增的流水 + 成本快照

在**既有函数内部**插入，判定顺序一行不改（取行 → 状态 → 角色对等 → 归属 guard → 业务校验 → 生效）：

```
… 既有 guard 全部通过 …
  ├─ stock_before = wine.stock                          【新增】
  ├─ cost_unit  = int(wine.cost_price or 0)             【新增】P0-6
  ├─ cost_total = cost_unit * qty                       【新增】T3：qty 是瓶数
  ├─ 写 Order + OrderItem                                （既有）
  ├─ 写 Sale（quantity, total, + cost_unit, cost_total） 【扩字段】
  ├─ wine.stock = max(0, stock_before - qty)             （既有）
  ├─ stock_after = wine.stock                            【新增】
  ├─ _add_inventory_log(change_type="draft_confirm_out", 【新增】P0-2
  │      qty_change = stock_after - stock_before,
  │      draft_id=draft.id, order_id=new_oid,
  │      staff_id=draft.staff_id,
  │      operator_role=actor_role, operator_name=actor_name)
  ├─ draft.status = "confirmed"                          （既有）
  └─ flush
```

**草稿期铁律（必须逐条 QA）**：

| 路径 | sales | inventory_logs | wine.stock | 结论 |
|------|:-----:|:--------------:|:----------:|------|
| `create_sale_draft` | ⛔ | ⛔ | ⛔ | 只写 `sale_drafts` |
| `reject_sale_draft` | ⛔ | ⛔ | ⛔ | 只改 `status` |
| `cancel_sale_draft` | ⛔ | ⛔ | ⛔ | 只改 `status` |
| `assign_sale_draft` | ⛔ | ⛔ | ⛔ | 只改 `staff_id` |
| `confirm_sale_draft` **返回 False 的每一个分支** | ⛔ | ⛔ | ⛔ | **零副作用** |
| `confirm_sale_draft` 成功 | ✅ | ✅ | ✅ | 唯一生效点 |

### 4.3 毛利报表聚合（**留在 app 层，不下沉 store**）

```python
def _profit_agg(sales, wines, staff_map, days=30):
    """单次遍历 sales，同时喂三个 Tab 的桶。O(n)，149 条数据 <1ms。"""
```

| 步骤 | 逻辑 |
|------|------|
| 1 | `cost = dto.sale_cost(s)` |
| 2 | `cost is None` → `pending_cnt += 1; pending_revenue += s["total"]`；**`continue`（不进任何毛利桶）** |
| 3 | 有成本 → 三个桶同时累加 `(revenue, cost)`：<br>`by_wine[s["wine_index"]]` / `by_day[s["date"][:10]]` / `by_staff[s.get("staff_id")]` |
| 4 | 退货冲减是负数 sale（`total<0`、`cost_total<0`）→ **天然冲减**，无需特判 |
| 5 | 收尾：`profit = revenue - cost`；`margin = round(profit / revenue * 100, 1) if revenue else None`（`None` 渲染为 `—`） |
| 6 | 日柱图：从今天倒推 29 天补齐空日为 0（复刻 `admin_wines` L567-575 的写法），`chart_max = max(abs(v))` |

**为什么不下沉到 store**：`store` 的职责是「取数 + 保证双存储一致」，聚合是展示逻辑。
下沉会导致 `json_backend` / `db_backend` 各写一份聚合，双份实现必然漂移 —— 这正是 `dto.can_actor_touch_draft` 当初被抽成纯函数的同一个教训。

**Tab 渲染**：三个桶一次算完全部塞给模板，`?tab=` 只控制模板显示哪一块（服务端 `{% if tab == 'wine' %}`），切 Tab 不重算。

### 4.4 `admin_edit` 修 T1 + `edit_adjust` 留痕

```python
form = {}                                      # 只放【表单确实提交了】的键
form["name"]        = request.form["name"]
form["price"]       = int(request.form["price"])
form["box_price"]   = int(request.form.get("box_price") or 0)
form["box_qty"]     = int(request.form.get("box_qty") or 1)
form["stock"]       = int(request.form["stock"])
form["cost_price"]  = int(request.form.get("cost_price") or 0)     # 【新增】P0-5
form["safety_stock"]= int(request.form.get("safety_stock") or 0)   # 【新增】P0-1
form["abv"] = …; form["aroma"] = …; form["origin"] = …
form["volume"] = …; form["desc"] = …; form["color"] = …
img = request.form.get("img", "").strip()
if img: form["img"] = img                      # 空串不放 → 保留旧图（既有特例）
# ⛔ deleted 一个字都不写进 form → merge 时自动沿用旧值（T1 的 deleted 丢失 bug 就此修复）

store.update_wine(index, form, operator_role="admin", operator_name="老板")
```

`store.update_wine` 内部：`merged = merge_wine_fields(current, form)` → `apply_wine` → 若 `stock` 有差异则写 `edit_adjust` 流水（P0-9）。

`admin_add` 同步补 `cost_price` / `safety_stock`（P0-8 的另一半），改走 `store.add_wine(form)`；新增酒品的初始库存**不写流水**（不是「变动」，是建账）。

---

## 5. 任务列表（有序 · 含依赖 · 可直接开写）

> **关于任务数**：主理人建议的 T-A ~ T-F（6 个）中，T-E「修陷阱」在文件维度与 T-A/T-B/T-D 完全重叠
> （T2 属数据层、T3 属 store 层、T1/T4/T5 属路由与模板层）。
> 单独成任务会造成「同一文件被两个任务反复打开」的返工。
> 故合并为 **5 个任务**，并用下表保证**零遗漏**：

| 主理人建议 | 落到本设计 |
|------------|------------|
| T-A 数据模型与迁移 | **T-A**（原样） |
| T-B store 双后端流水+成本快照 | **T-B**（原样） |
| T-C store 门面 API | **T-C**（原样） |
| T-D 路由与页面 | **T-D**（原样） |
| T-E 修 T1/T2/T3 陷阱 | T2 → **T-A/3**；T3 → **T-B/2**；T1 → **T-D/2**；新增 T4/T5 → **T-D/5** |
| T-F 双模式 QA | **T-E**（重编号） |

---

### T-A · 数据地基：模型 / 序号 / DTO 映射 / 迁移脚本

**优先级 P0** · **依赖：无** · **可独立验收**

| # | 文件 | 改什么 |
|---|------|--------|
| A1 | `models.py` | 新增 `class InventoryLog`（§3.1 全字段 + 3 个索引 + `MYSQL_TABLE_ARGS`）；`Wine` 加 `cost_price` / `safety_stock`（`Integer NOT NULL default=0`）；`Sale` 加 `cost_unit` / `cost_total`（`Integer nullable=True`）；`TRUNCATE_ORDER` **首位**插 `"inventory_logs"`；`ALL_MODELS` 追加 `InventoryLog` |
| A2 | `db.py` | `SEQ_DEFAULTS` 加 `"inventory_log_id": 1` |
| A3 | **`migrate_add_inventory.py`（新建）** | 按 §3.7 契约实现 6 步 + 4 个命令行开关。**解 T2** |
| A4 | `store/dto.py` | 加常量 `DEFAULT_WAREHOUSE` / `CHANGE_TYPES` / `OUT_TYPES` / `CHANGE_TYPE_LABELS`；加纯函数 `stock_status` / `sale_cost` / `merge_wine_fields` / `inventory_date_bounds`；加 `inventory_log_to_dict` / `apply_inventory_log` |
| A5 | `store/dto.py` | 扩 `wine_to_dict` / `apply_wine`（2 键）、`sale_to_dict` / `apply_sale`（2 键，**必须 `_opt_int`**） |

**验收**：`python migrate_add_inventory.py --check` 全绿；连跑 3 次 `--db` 结果一致；DB 模式启动 app 不报 `no such column`；`sale_to_dict(历史行)["cost_unit"] is None`（**不是 0**）。

---

### T-B · store 双后端：5 个变动点挂流水 + 成本快照

**优先级 P0** · **依赖：T-A**

| # | 文件 · 函数 | 改什么 |
|---|-------------|--------|
| B1 | `json_backend` 顶部 | 加 `INVENTORY_LOGS_FILE` 常量；`set_base_dir()` 同步重定向；加 `load/save_inventory_logs`、`_next_log_id(logs)`、`_append_inventory_log(...)` |
| B2 | `db_backend` | 加 `load/save_inventory_logs`（save 收尾 `db.bump_seq("inventory_log_id", max+1)`）、`_add_inventory_log(session, ...)`（**只 add + flush，不 commit**） |
| B3 | 双端 `create_order` | 每 item：记 `stock_before` → 扣库存 → 记 `stock_after` → 写 `order_out` 流水；Sale 写 `cost_unit=wine.cost_price`、`cost_total=cost_unit×bottles`（**T3：用 `bottles` 不用 `qty`/`unit_price`**）；`operator_role="customer"` |
| B4 | 双端 `confirm_sale_draft` | 按 §4.2 插入；`draft_confirm_out`；`operator_role/name` 用既有 `actor_*`。**guard 判定顺序一行不改；`return False` 分支保持零副作用** |
| B5 | 双端 `register_offline_sale` | 加可选参 `operator_role="admin", operator_name="老板"`；写 `offline_sale_out` + 成本快照 |
| B6 | 双端 `complete_return` | 加可选参；每 item 写 `return_in`；负数 Sale 按 §1.5 **反查原正向流水 `cost_unit`**，查不到则 `cost_unit=cost_total=None`（⛔ 不兜底取当前 `cost_price`） |
| B7 | 双端 `add_wine` / `update_wine` | `update_wine` 改 merge 语义（`merge_wine_fields`）+ 可选 `operator_role/name` + `stock` 差异时写 `edit_adjust`。**解 T1 的存储层半边** |
| B8 | `json_backend` docstring | 补「库存流水在 JSON 模式非原子，写盘顺序：实体 → sales → inventory_logs → data.json」 |

**验收**：同一组操作分别在 `STORAGE_MODE=json` 与 `db` 下执行，`list_inventory_logs()` 返回的 dict **逐键相等**（除 `id` 允许起点差异）；DB 模式下人为在 `_add_inventory_log` 后 `raise`，确认库存与流水**一起回滚**。

---

### T-C · store 门面：新 API 登记与转发

**优先级 P0** · **依赖：T-B**

| # | 文件 | 改什么 |
|---|------|--------|
| C1 | `store/__init__.py` | `__all__` 追加 `"load_inventory_logs", "save_inventory_logs", "list_inventory_logs", "stocktake", "stock_in", "low_stock_wines"` |
| C2 | `store/__init__.py` | 补 6 个转发函数（Google 风格 docstring，与既有风格一致） |
| C3 | `store/__init__.py` | `register_offline_sale` / `complete_return` / `update_wine` 三个转发函数补可选形参并透传 |
| C4 | 双后端 | 实现 `stocktake` / `stock_in` / `low_stock_wines` / `list_inventory_logs`（§3.4 契约，含 `False` / `BizError` / `changed` 三态） |

**验收**：`python -c "import store; print(len(store.__all__))"` 正常；`store.stocktake(999, …)` 返回 `False` 且**未产生任何写入**；`store.stock_in(0, 10, 500, …)` 后 `load_data()[0]["cost_price"]` **保持原值不变**（Q6 断言）。

---

### T-D · 路由与页面（含 T1 / T4 / T5 修复）

**优先级 P0** · **依赖：T-C**

| # | 文件 | 改什么 |
|---|------|--------|
| **D0** | — | **⚠️ 先做：导航容量实测并回报主理人（Q7）**。在 1280 / 1024 / 768 三个宽度截图 `topnav` 加到 10 项后的换行情况，回报后再落 D5 |
| D1 | `app.py` | 新增 4 个路由 `admin_inventory` / `admin_stocktake` / `admin_stockin` / `admin_profit` + 私有 `_profit_agg`。**四者 guard 一律 admin only（Q8）** |
| D2 | `app.py::admin_add` / `admin_edit` | 按 §4.4 改：补 `cost_price` / `safety_stock`，改走 `store.add_wine/update_wine`，`deleted` 绝不进 `form`。**解 T1 的路由层半边（P0-8 + P0-9）** |
| D3 | `app.py::admin_wines` | 加 `low_stock_wines()` 统计与 `?filter=low` 筛选；**构造 `rows=[{"idx": i, "w": w, "status": …}]` 显式携带下标**；补传 `pending_count`（**解 T5**） |
| D4 | 新建 4 个模板 | `admin_inventory.html` / `admin_profit.html` / `wine_stocktake.html` / `wine_stockin.html`，全部 `extends base.html` + `topbar` + `.topnav` |
| D5 | 7 个老板端模板 | `admin_wines/report/orders/staff/returns/messages` + `sale_drafts`（admin 分支）topnav 统一加「库存」「利润」两项（按 D0 结论） |
| D6 | `admin_wines.html` | 表格加「成本 / 安全库存 / 状态」列；预警行 `class="row-warn"`；缺货 `badge-out`、预警 `badge-low`；stats 加「N 款低于安全库存」格链到 `?filter=low`；**全部 `loop.index0` → `r.idx`** |
| D7 | `admin_edit.html` | 加「单瓶成本(元)」「安全库存(瓶)」两个 `<input type="number">`，`value="{{ wine.cost_price if wine else 0 }}"` |
| D8 | `delivery_sell_list.html` | **修 T4**：路由改传 `[(i, w) …]`，模板 `loop.index0` → 显式 `idx`；库存列加缺货/预警 badge（P0-12） |
| D9 | `sale_draft_form.html` | P0-12：库存已显示，补「库存不足」内联提示；`stock==0` 时禁用提交按钮（后端 `BizError` 兜底已有，前端只做展示） |
| D10 | `static/style.css` | 加 `.row-warn{background:var(--red-soft);}`；`.topnav{flex-wrap:wrap;}`；`base.html` 缓存串 `?v=6` → `?v=7` |

**验收**：老板端 10 项导航在 1024px 不溢出；`/admin/profit` 顶部横幅正确显示 149 笔待补；下架任一酒品后，老板端与业务员端「编辑 / 登记」按钮仍指向**正确**的酒品（T4 回归）。

---

### T-E · 双模式 QA（json + db 全量回归）

**优先级 P0** · **依赖：T-D** · 隔离 Python：`C:\Users\LENOVO\.workbuddy\binaries\python\envs\default\Scripts\python.exe`

| # | 用例组 | 断言要点 |
|---|--------|----------|
| E1 | 迁移幂等 | `migrate_add_inventory.py` 连跑 3 次；业务数据行数前后不变 |
| E2 | 5 个变动点 | 每个变动点各跑一次，`Σ qty_change == stock_after - 初始 stock`（审计链闭合） |
| E3 | **草稿期铁律** | `create/reject/cancel/assign` 各跑一次 + `confirm` 的 5 个 `False` 分支：`sales` 与 `inventory_logs` **条数一条不增**、`stock` 不变 |
| E4 | 成本快照 | 整箱下单（`box_qty=6, qty=2`）→ `cost_total == cost_price × 12`（**T3 回归**，不是 × 2、不是 × 箱价） |
| E5 | 历史诚实 | 149 条无成本流水：`sale_cost()` 返回 `None`；毛利分母不含它们；横幅数字 == 149 |
| E6 | 退货自洽 | ①有成本单退货 → 毛利归零；②无成本单退货 → 双方都进待补桶，毛利**不出现负值** |
| E7 | Q6 断言 | `stock_in(idx, 50, 999, …)` 后 `wine["cost_price"]` **未被改写** |
| E8 | Q8 断言 | delivery 会话直接访问 `/admin/profit` 与 `/admin/inventory` → 均 302 到登录页 |
| E9 | 双端等价 | 同一操作序列在 json / db 下，`list_inventory_logs()` 与 `load_sales()` 输出逐键比对 |
| E10 | DB 原子性 | 注入异常验证库存与流水同回滚；越界 `stocktake` 返回 `False` 且零写入 |

**产出**：`_qa_inventory_profit.py`（沿用现有 `_qa_*.py` 风格），json / db 双模式各跑一轮，全绿方可交付。

### 5.1 任务依赖图

```mermaid
graph LR
    TA["T-A 数据地基<br/>models / db.py / dto<br/>migrate_add_inventory.py<br/>【解 T2】"]
    TB["T-B store 双后端<br/>5 变动点挂流水<br/>+ 成本快照【解 T3】"]
    TC["T-C store 门面<br/>stocktake / stock_in<br/>list / low_stock"]
    TD["T-D 路由与页面<br/>4 新路由 + 4 新模板<br/>【解 T1 / T4 / T5】"]
    TE["T-E 双模式 QA<br/>json + db 全量回归"]
    D0{{"D0 导航容量实测<br/>★ 回报主理人 (Q7)"}}

    TA --> TB --> TC --> TD --> TE
    TC -.-> D0
    D0 -.前置.-> TD

    style TA fill:#FAF7F2,stroke:#7A1F2B,stroke-width:2px
    style TB fill:#FAF7F2,stroke:#7A1F2B,stroke-width:2px
    style TC fill:#FAF7F2,stroke:#7A1F2B,stroke-width:2px
    style TD fill:#FAF7F2,stroke:#7A1F2B,stroke-width:2px
    style TE fill:#FAF7F2,stroke:#C9A24B,stroke-width:2px
    style D0 fill:#FFF0E3,stroke:#FF7A1A,stroke-width:2px
```

**串行原因**：本次是「地基改造」型需求 —— `dto` 的映射函数是双后端的共同依赖，双后端是门面的依赖，门面是路由的依赖。强行并行会导致接口反复对不齐。5 个任务粒度均衡（每个 3~10 个文件），单人顺序推进最省返工。

---

## 6. 依赖包列表

**结论：零新增第三方依赖。**

| 包 | 现状 | 本次是否需要 |
|----|------|--------------|
| `Flask` | 已装 | 沿用 |
| `SQLAlchemy` (2.x) | 已装 | 沿用（`InventoryLog` 用现有声明式 API，无新特性） |
| `PyMySQL` | 已装 | 沿用（MySQL 模式） |
| `Werkzeug` | 已装 | 沿用 |
| `requests` | 已装 | 未涉及 |
| Alembic / pandas / ECharts / Chart.js | — | ⛔ **不引入** |

`requirements.txt` **不需要改动**。图表继续用纯 CSS 柱状图，报表聚合用 Python 标准库 `dict` / `datetime`。

---

## 7. 共享知识（跨文件约定 · 工程师必读）

| # | 约定 | 说明 |
|---|------|------|
| K1 | **store 只返回普通 dict** | 任何新 API 出参必须经 `dto.*_to_dict()`。⛔ 绝不返回 ORM 实体（路由会往返回值塞临时字段，会被 SQLAlchemy 自动 flush 写库） |
| K2 | **成本一律按瓶算** | `cost_total = cost_unit × quantity(瓶)`。⛔ 禁止让 `unit_price` / `qty`（整箱模式下是箱价 / 箱数）参与任何成本计算 |
| K3 | **库存与流水同事务** | DB 模式：同一个 `with _txn(write=True) as session`，中间不 commit；helper 只 `add + flush` |
| K4 | **`qty_change` 恒等于 `stock_after - stock_before`** | 绝不用入参 `qty`。`max(0, …)` 兜底会让两者不等，取实测差值才能保证审计链闭合 |
| K5 | **DB 模式 `False` 分支零副作用** | 所有 guard 判定必须排在第一次 `session.add()` 之前 |
| K6 | **草稿期不碰库存 / 流水** | `create/reject/cancel/assign_sale_draft` 与 `confirm` 的全部 `False` 分支，一律不写 `sales`、不写 `inventory_logs`、不动 `stock` |
| K7 | **缺失成本 ≠ 0** | `cost_unit`/`cost_total` 用 `_opt_int` 映射为 `None`。判定统一走 `dto.sale_cost()`，返回 `None` 即「成本待补」 |
| K8 | **`warehouse` 恒为「默认仓」** | 常量 `dto.DEFAULT_WAREHOUSE`。⛔ 本期不做多仓，不加任何仓库选择 UI，字段只作 Q4 预留 |
| K9 | **进价只留档不回写** | `stock_in` 的 `unit_cost` 只写 `inventory_logs.unit_cost`。⛔ 代码中不得出现 `wine.cost_price = unit_cost` |
| K10 | **迁移脚本契约** | 新增列 / 新表 **必须**同步更新 `migrate_add_inventory.py`（`ensure_schema()` = `create_all()` 只建新表、**永不 ALTER 已存在的表**） |
| K11 | **JSON 写盘顺序** | 实体 → `sales.json` → `inventory_logs.json` → `data.json`（库存最后）。JSON 模式非原子是既有契约，不做假原子 |
| K12 | **日期格式唯一** | 全项目 `dto.DT_FMT = "%Y-%m-%d %H:%M"`；DB 侧 `date_raw` + `log_date` 双写，读取优先 `date_raw`。⛔ 禁止在任何文件硬编码格式串 |
| K13 | **`wine_index` 永远显式传递** | ⛔ 禁止在模板里用 `loop.index0` 当 `wine_index`（列表一旦被过滤即错位，见 T4）。路由构造 `rows=[{"idx": i, …}]` |
| K14 | **毛利页 / 库存页 admin only** | Q8：guard 只认 `session.get("admin")`，业务员端 `.tabs` 不新增任何入口 |
| K15 | **审计流水弱引用** | `inventory_logs` 的 `order_id`/`draft_id`/`return_id`/`staff_id` **一律不建 FK**，主表被清理时审计链不得被连带抹掉 |
| K16 | **设计系统** | 酒红 `#7A1F2B` / 金箔 `#C9A24B` / 米白 `#FAF7F2`；老板端 `topbar + .topnav`，业务员端 `topbar + .tabs`；⛔ 不引入 bottom-nav；复用既有 `.badge-low`(橙) / `.badge-out`(红) / `.chart .bar` |

---

## 8. 待明确事项

主理人已裁决 Q1~Q9，剩余为**实现期需要一次确认**的小项：

| # | 事项 | 我的默认假设（无异议即按此执行） | 需谁拍板 |
|---|------|----------------------------------|----------|
| **U1** | **导航容量（Q7 契约）** | topnav 从 8 项加到 10 项（+「库存」+「利润」），并给 `.topnav` 加 `flex-wrap:wrap` 兜底。**T-D0 实测截图后回报主理人**，若 1024px 下明显拥挤，降级方案：「报表」与「利润」合并为一个入口，用页内 Tab 切换 | 主理人（已约定回报） |
| **U2** | `inventory_logs.unit_cost` 列 | PRD 的字段清单未列该列，但 Q6「进价留档」没有字段就无处可留。**我按最小必要扩展加了 `unit_cost INT NULL`**。若老板更希望塞进 `reason` 文本，改动很小但会失去可查询性 | 主理人 |
| **U3** | 盘平（`actual == 现库存`）是否留痕 | **不写流水**，返回 `changed=False`，页面提示「盘点无差异」。理由：避免零差异记录淹没审计视图。若老板要「每次盘点都留痕」，改一行即可 | 老板 |
| **U4** | 新增酒品的初始库存是否记流水 | **不记**（建账不是变动）。P0-9 只要求 `admin_edit` 留痕 | 老板 |
| **U5** | 无成本单退货的成本 | **`cost_unit=cost_total=None`**，与原单一起进「成本待补」桶（§1.5 已论证自洽性）。⛔ 不兜底取当前 `cost_price` | 已按 P0-11 精神定，供确认 |
| **U6** | `/admin/inventory` 分页 | 当前 149 条流水，**先不做分页**，默认 `limit=200` + 日期筛选。超过 500 条时再加分页（列入 P1） | 无需拍板，告知 |
| **U7** | 149 条历史流水是否补录成本 | 本期**不补**（Q9 已定为单列展示）。若老板后续想补，建议做成一次性脚本 `backfill_sale_cost.py`（P1），而非在 UI 上开编辑口子 | 老板（后续） |

---

## 9. 交付物清单

| 文件 | 内容 |
|------|------|
| `docs/system_design_inventory_profit.md` | 本文档（实现方案 / 文件列表 / 数据结构与接口 / 调用流程 / 任务分解 / 依赖 / 共享知识 / 待明确） |
| `docs/class-diagram-inventory-profit.mermaid` | 类图：门面 / 双后端 / DTO 纯函数 / ORM 模型 / 路由层及其关系 |
| `docs/sequence-diagram-inventory-profit.mermaid` | 时序图 5 幕：盘点 / 入库 / 确认草稿(成本快照+流水) / 编辑修 T1 / 毛利聚合 |

> 本次设计**未修改任何业务代码**，`app.py` / `store/` / `templates/` / `config.py` / `db.py` / `models.py` / `migrate_to_db.py` 均保持只读走查。
