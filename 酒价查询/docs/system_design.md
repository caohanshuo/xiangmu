# 酒类销售系统 · JSON → MySQL 存储迁移 架构设计与任务拆解

> 架构师：高见远（Gao）
> 版本：v1.0
> 项目路径：`C:\Users\LENOVO\Desktop\python学习\酒价查询\`
> 设计原则：**功能零变更（bug-for-bug 兼容）**、**存储可回退**、**app.py 业务逻辑一行不改**

---

## 0. 前置调研结论（基于真实代码，非猜测）

### 0.1 已读文件

| 文件 | 行数/条目 | 状态 |
|------|-----------|------|
| `app.py` | 1155 行 | 已通读，含 14 个 `load_*/save_*` 与 40+ 路由 |
| `config.py` | 9 行 | 已读 |
| `data.json` | 6 条酒品 | 已读，字段形状确认 |
| `customers.json` | 10 个客户 | 已读，含嵌套 `addresses[]` |
| `staff.json` | 2 名业务员 | 已读 |
| `orders.json` | 当前空 `[]` | 从 `_bak/orders.json`（4 单）还原真实形状 |
| `returns.json` | 当前空 `[]` | 从 `_bak/returns.json` 还原 |
| `messages.json` | 当前空 `[]` | 从 `_bak/messages.json` 还原 |
| `sales.json` | 当前空 `[]` | 从 `app.py` 三处写入点反推形状 |
| `_qa_walkthrough.py` | 66 项断言 | 已通读，**关键：它直接 `jload()` 读 JSON 文件** |
| `templates/*.html` | 24 个模板 | 已扫描字段访问方式 |

### 0.2 环境探测结果

| 项 | 探测结果 | 结论 |
|----|----------|------|
| Python | 3.13（`__pycache__` 为 `cpython-313`） | 满足 SQLAlchemy 2.x |
| Flask / SQLAlchemy / PyMySQL | **均未安装** | T01 需 `pip install` |
| MySQL / MariaDB | **本机未安装**（`Program Files` 下无 MySQL/MariaDB/XAMPP/phpStudy） | **必须新增"安装数据库"步骤，见 §5.T01** |

> ⚠️ **数据库服务端选型决定**：本机零 MySQL 环境。选 **MariaDB 11.x LTS（Windows MSI，GPL 免费）** 作为首选——安装包约 70MB、安装向导只需设 root 密码、默认 utf8mb4、协议 100% 兼容 MySQL、PyMySQL 直连无需改代码；备选 MySQL 8.4 LTS Community。
> 因为整个持久层走 SQLAlchemy，**代码对二者无感知**；CI/无库场景可再退化到 SQLite（`sqlite:///dev.db`）而不改一行业务代码。

### 0.3 七类数据的真实字段形状

#### ① `data.json` — 酒品（**位置下标 = `wine_index`**）

```json
{ "name":"飞天茅台 53°", "price":1499, "box_price":8500, "box_qty":6, "stock":9,
  "abv":"53%vol", "aroma":"酱香型", "origin":"贵州仁怀", "volume":"500ml",
  "desc":"...", "color":"#c0392b", "deleted":false }
```
- 可缺失键：`deleted`（仅 index 0 显式为 false）、`img`（data URI 或 http URL，**可能极长**）
- 运行时注入不落盘：`img`(make_svg)、`sold_7d`、`sold_total`

#### ② `orders.json` — 订单

```json
{ "order_id":3, "items":[{...}], "total":10698, "bottles":8,
  "customer":"QA测试客户", "phone":"13985546766", "address":"...", "district":"浦东新区",
  "address_id":1, "remark":"...", "pay_method":"货到付款", "pay_status":"已结清",
  "status":"已退货", "staff_id":1, "customer_id":1, "date":"2026-08-01 09:12",
  "has_return":true }
```
- `items[]`：`wine_index, wine_name, mode(瓶/箱), qty, unit_price, bottles, subtotal`
- `order_id` **从 0 开始**，由 `max(order_id)+1` 生成（app.py:292）
- `load_orders()`（app.py:38-65）带**历史兼容补全**逻辑，迁移脚本必须复用

#### ③ `sales.json` — 销售流水（**无主键**）

```json
{ "wine_index":0, "quantity":6, "total":8500, "date":"2026-08-01 09:12",
  "staff_id":1, "order_id":3, "type":"退货冲减" }
```
- `quantity`/`total` **可为负**（退货冲减，app.py:869-877）
- `order_id` 为 `None` = 后台手工登记的线下销售（app.py:749）
- `type` 键**仅退货冲减行才存在**

#### ④ `customers.json` — 客户

```json
{ "id":1, "username":"user01", "pw_hash":"scrypt:32768:8:1$...(162字符)",
  "name":"张伟", "phone":"13901000001", "district":"浦东新区",
  "addresses":[{"id":1,"name":"..","phone":"..","district":"..","detail":"..","tag":"家","is_default":true}],
  "created_at":"2026-08-01 11:50" }
```
- `addresses[].id` 是**客户内局部自增**（app.py:506 `max([a["id"]])+1`），`orders.address_id` 引用它

#### ⑤ `staff.json` — 业务员

```json
{ "id":1, "name":"李师傅", "phone":"13800000001", "area":"浦东新区",
  "username":"lishifu", "pw_hash":"scrypt:..." }
```
- ⚠️ 后台"新增业务员"（app.py:1059-1064）**不写 `username`/`pw_hash`** → 两字段必须可空
- 运行时注入不落盘：`total, done, sales_amt, sales_qty`（app.py:1043-1049）
- `admin_staff_delete`（app.py:1085）是**物理删除**

#### ⑥ `returns.json` — 退换货

```json
{ "return_id":0, "order_id":3, "type":"退货", "reason":"...", "bottles":8,
  "amount":10698, "status":"已完成", "date":"2026-08-01 09:12" }
```
- `return_id` **从 0 开始**
- 运行时注入不落盘：`customer, phone, items_txt`（app.py:836-838）

#### ⑦ `messages.json` — 客户留言

```json
{ "id":1, "customer_id":1, "customer_name":"...", "customer_phone":"...",
  "staff_id":1, "staff_name":"李师傅", "staff_area":"浦东新区",
  "content":"...", "reply":"...", "status":"已回复", "date":"2026-08-01 09:12" }
```
- `id` 从 1 开始

### 0.4 ⚠️ 五个必须处理的架构陷阱（读代码才发现的）

| # | 陷阱 | 后果 | 对策 |
|---|------|------|------|
| **P1** | 路由层对 `load_*()` 返回的 dict 做**临时字段注入且不保存**（`home` 注 `img`、`detail` 注 `sold_7d`、`admin_staff` 注 `total/done/sales_amt`、`admin_returns` 注 `customer/items_txt`） | 若持久层返回 **ORM 实体**，这些赋值会被 SQLAlchemy 自动 flush **写进数据库**，产生列不存在异常或脏数据 | **硬约束：store 层只返回游离的普通 `dict`（DTO），绝不返回 ORM 实体** |
| **P2** | `order_id` / `return_id` **从 0 开始**，MySQL `AUTO_INCREMENT` 从 1 开始，且默认 sql_mode 下插入 0 会被替换为自增值 | 迁移会把历史 `order_id=0` 改成 1，破坏 `returns.order_id` 引用 | 业务可见序号**不用 AUTO_INCREMENT**，改用 `id_seq` 序号表（行锁分配），语义与 `max(...)+1` 完全一致且支持从 0 起 |
| **P3** | `date` 字段是字符串 `"%Y-%m-%d %H:%M"`，报表逻辑靠**字符串前缀/字典序比较**（app.py:650-652 `d.startswith(today_str)`、`d >= week_start`） | 若只存 DATETIME 再格式化回来，遇到脏数据/时区偏差会让报表数字漂移 | 每张带日期的表**同时保留 `date_raw VARCHAR(32)`（原文，DTO 优先回吐）+ `xxx_date DATETIME`（供索引/排序）**，无损 |
| **P4** | `home()`/`cart()` 对**过滤后**的酒品列表 `enumerate` 生成 `index`，而 `detail()`/`order_create()` 用**完整列表**下标取货（app.py:178+234 vs 187+271） | 一旦有酒品被下架，首页/购物车的 `index` 与后端错位 —— **这是既有 BUG** | 本轮**原样保留（bug-for-bug）**，`sort_index` 列忠实复刻"完整列表下标"语义；BUG 修复另立工单，见 §7.3 |
| **P5** | `admin_staff_delete` 物理删除员工，但 `orders.staff_id`/`sales.staff_id` 仍指向该 id（模板显示 `业务员#N`） | 若加外键，删除会被拒绝或被级联置 NULL，**行为改变** | `orders.staff_id`/`sales.staff_id`/`messages.staff_id` **不建外键**，只建索引 |

---

# Part A — 系统设计

## 1. Implementation Approach（实现方案）

### 1.1 核心难点

1. **零功能变更的硬约束**：66 项 QA 断言逐条校验字段值、金额、库存差值，任何 DTO 形状偏差都会挂。
2. **`wine_index` 是位置下标**：URL（`/wine/<int:index>`）、模板（`loop.index0`）、订单行、销售流水全部依赖它，不能直接换成数据库自增 id。
3. **`load_*/save_*` 是整表读写语义**：`save_orders(全量列表)` 这种 API 天生无法解决并发丢更新，必须分两阶段演进。
4. **嵌套结构**：`orders.items[]`、`customers.addresses[]` 需要关系化，且 `addresses[].id` 是客户内局部序号。
5. **必须可回退**：无数据库环境下 JSON 模式行为一字不变。

### 1.2 框架选型

| 组件 | 选型 | 理由 |
|------|------|------|
| 数据库 | **MariaDB 11.x LTS**（备选 MySQL 8.4 LTS） | 开源免费、Windows MSI 安装轻量、utf8mb4 默认、协议兼容 |
| ORM | **SQLAlchemy 2.x**（Core + 声明式 ORM） | DB 无关抽象，MySQL/MariaDB/SQLite 一套代码；连接池内置；支持 `with_for_update()` 行锁 |
| 驱动 | **PyMySQL 1.1.x** | 纯 Python，Windows 免编译，`mysql+pymysql://` |
| Web | **Flask（不动）** | 明确不引入 Flask-SQLAlchemy —— 它会把 session 绑到 app context，而本项目 `app.py` 是全局函数式风格，引入会造成更大改动面 |
| 前端 | **不动** | 模板/静态资源零改动 |

> ❌ 明确不用：Flask-SQLAlchemy、Flask-Migrate、Alembic（本轮只有一次性 schema，`schema.sql` 足够；引入 Alembic 增加学习成本，收益为零）。

### 1.3 架构模式：**四层 + 双后端**

```
┌──────────────────────────────────────────────────────┐
│  app.py（路由/业务逻辑）  ← 只改 import，业务逻辑 0 改动    │
└───────────────────────┬──────────────────────────────┘
                        │ 调用同名 14 个函数 + 细粒度事务 API
┌───────────────────────▼──────────────────────────────┐
│  store/__init__.py（门面 Facade + 模式路由器）           │
│    根据 config.STORAGE_MODE 分发                        │
└──────┬───────────────────────────────┬───────────────┘
       │ json                          │ mysql
┌──────▼────────────────┐   ┌──────────▼────────────────┐
│ store/json_backend.py │   │ store/mysql_backend.py    │
│ （原 JSON 实现原样搬迁）│   │ （SQLAlchemy 仓储实现）      │
└───────────────────────┘   └──────────┬────────────────┘
                            ┌──────────▼────────────────┐
                            │ models.py（ORM 模型）       │
                            │ store/dto.py（行↔dict 契约）│
                            │ db.py（Engine/Session/事务）│
                            └───────────────────────────┘
```

**关键设计：`store` 层对外暴露两组 API**

- **A 组｜兼容门面（Compat Facade）**：与 `app.py` 现有 14 个函数**同名同签名同返回形状**。
  → 让"改 app.py"这件事退化为**删掉 92 行函数体 + 加一行 import**，风险趋近于零，66 项断言天然全过。
- **B 组｜细粒度事务 API**：`create_order()` / `complete_return()` / `assign_order()` / `settle_order()` …
  → 单事务 + 行锁，**这才是真正解决"并发写丢数据"的地方**。

> **为什么必须两组？**
> A 组的 `save_orders(整个列表)` 语义是"整表覆盖"。即使换成 MySQL 的整表 upsert，**并发丢更新依然存在**：请求 A 载入全表改订单 1、请求 B 载入全表改订单 2，谁后写谁把对方的改动用陈旧副本盖掉。所以 A 组只保证**正确性与可迁移性**，B 组才保证**并发安全**。两组共存、逐路由灰度替换，是本次迁移风险最低的路径。

---

## 2. File List（文件清单）

### 2.1 新增文件

| 相对路径 | 职责 | 归属任务 |
|----------|------|----------|
| `requirements.txt` | 依赖声明（Flask/SQLAlchemy/PyMySQL/requests） | T01 |
| `.env.example` | 环境变量样例（STORAGE_MODE、DB_*），**不含真实密码** | T01 |
| `schema.sql` | 建库 + 9 张表 DDL + `id_seq` 初始化，可 `mysql < schema.sql` 直接执行 | T01 |
| `db.py` | SQLAlchemy `Engine` 单例、`SessionLocal` 工厂、`session_scope()` 上下文管理器、`ping()` 健康检查、连接池参数 | T01 |
| `models.py` | 9 张表的 SQLAlchemy 声明式 ORM 模型 | T02 |
| `store/dto.py` | **DTO 契约层**：ORM 行 ↔ 普通 dict 的双向转换、日期格式常量 `DT_FMT`、可缺失键策略、`wine_index ↔ wine_id` 映射器 | T02 |
| `store/__init__.py` | 门面 + 模式路由器，导出 A 组 14 个函数 + B 组细粒度 API + `ensure_seed()` | T03 |
| `store/json_backend.py` | 原 `app.py:9-109` 的 JSON 读写实现原样搬迁（含 `load_orders` 兼容补全逻辑） | T03 |
| `store/mysql_backend.py` | SQLAlchemy 仓储实现（A 组 + B 组） | T03 |
| `store/seed.py` | `init_data()`/`init_staff()` 的双模式版：JSON 模式判文件、MySQL 模式判表空 | T04 |
| `json_to_mysql.py` | 一次性迁移脚本（7 类 JSON → 9 张表，含 `wine_index→wine_id` 回填） | T04 |
| `verify_migration.py` | 迁移后逐表对拍校验（JSON 原文 vs DB 读出的 DTO，深度 diff） | T04 |
| `qa_data.py` | QA 用双模式数据快照读取器，替换 `_qa_walkthrough.py` 里的 `jload()` | T05 |
| `_concurrency_test.py` | 并发写压测：证明 MySQL 模式不丢数据、JSON 模式会丢 | T05 |
| `docs/system_design.md` | 本文档 | — |
| `docs/class-diagram.mermaid` / `docs/sequence-diagram.mermaid` | 图表源文件 | — |

### 2.2 修改文件

| 文件 | 改动范围 | 改动量 |
|------|----------|--------|
| `config.py` | 追加 `STORAGE_MODE`、`DB_*`、`DATABASE_URL`、连接池、`SQL_ECHO` | +25 行 |
| `app.py` | 删除 L9-15（7 个 `*_FILE` 常量）、L18-109（14 个函数）、L150-173（`init_data`/`init_staff`）；改为 `from store import ...` + `store.ensure_seed()` | **-115 行 / +6 行**，业务路由 **0 行改动**（阶段一） |
| `_qa_walkthrough.py` | 仅第 17-19 行的 `jload()` 改为委托 `qa_data.load()`；**66 项断言逻辑一字不动** | 3 行 |

---

## 3. 数据结构与接口（MySQL 库表设计 + 类图）

### 3.1 库与字符集

```sql
CREATE DATABASE IF NOT EXISTS wine_shop
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;
```

> **为什么 `utf8mb4_unicode_ci`（不区分大小写）**：`app.py:346` 与 `:404` 用 `username.lower()` 做**大小写不敏感**的登录匹配与重名校验。`_ci` 排序规则让 `UNIQUE KEY` 天然复刻这一语义。若用 `_bin` 会导致 `ZhangSan` 和 `zhangsan` 都能注册成功——**行为改变**。

### 3.2 表清单总览（7 类 → 9 张表 + 1 张序号表）

| # | 表名 | 对应 JSON | 说明 |
|---|------|-----------|------|
| 1 | `wines` | `data.json` | `id` 自增代理键 + `sort_index` 兼容原 `wine_index` |
| 2 | `staff` | `staff.json` | |
| 3 | `customers` | `customers.json` | 主体 |
| 4 | `customer_addresses` | `customers.json` → `addresses[]` | **嵌套数组关系化** |
| 5 | `orders` | `orders.json` | 主体 |
| 6 | `order_items` | `orders.json` → `items[]` | **嵌套数组关系化** |
| 7 | `sales` | `sales.json` | |
| 8 | `order_returns` | `returns.json` | ⚠️ 不叫 `returns`：**`RETURNS` 是 MySQL 保留字** |
| 9 | `messages` | `messages.json` | |
| — | `id_seq` | （新增基础设施） | 业务可见序号分配（复刻 `max(x)+1`，支持从 0 起） |

> **为什么是 9 张不是 7 张**：`orders.items[]` 与 `customers.addresses[]` 是嵌套数组。**必须关系化而非用 JSON 列**，理由见 §7.1。

### 3.3 建表 DDL

#### 3.3.1 `id_seq`（业务序号分配器）

```sql
CREATE TABLE id_seq (
  seq_name VARCHAR(32) NOT NULL COMMENT 'order_id|return_id|customer_id|staff_id|message_id|wine_sort',
  next_val BIGINT      NOT NULL COMMENT '下一个可用值',
  PRIMARY KEY (seq_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 空库初始值（迁移脚本会按 MAX(已有值)+1 覆盖）
INSERT INTO id_seq (seq_name, next_val) VALUES
  ('wine_sort', 0), ('order_id', 0), ('return_id', 0),
  ('customer_id', 1), ('staff_id', 1), ('message_id', 1);
```

**分配协议（事务内，行锁）**：
```sql
SELECT next_val FROM id_seq WHERE seq_name = :name FOR UPDATE;   -- 阻塞并发
UPDATE id_seq SET next_val = next_val + 1 WHERE seq_name = :name;
```
→ 与原 `max([o.get("order_id",0) for o in orders], default=-1) + 1` 语义完全一致，且**并发下不会分配出重复 id**（JSON 模式会）。

#### 3.3.2 `wines`（← `data.json`）

```sql
CREATE TABLE wines (
  id         INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '稳定主键，替代 wine_index 作为外键目标',
  sort_index INT UNSIGNED NOT NULL              COMMENT '兼容列：原 data.json 列表下标(wine_index)，URL/模板仍用它',
  name       VARCHAR(128) NOT NULL,
  price      INT          NOT NULL DEFAULT 0    COMMENT '瓶价(元,整数)',
  box_price  INT          NOT NULL DEFAULT 0    COMMENT '箱价，0=不支持整箱',
  box_qty    INT          NOT NULL DEFAULT 1    COMMENT '每箱瓶数',
  stock      INT          NOT NULL DEFAULT 0    COMMENT '库存(瓶)',
  abv        VARCHAR(32)  NOT NULL DEFAULT '',
  aroma      VARCHAR(32)  NOT NULL DEFAULT '',
  origin     VARCHAR(64)  NOT NULL DEFAULT '',
  volume     VARCHAR(32)  NOT NULL DEFAULT '',
  `desc`     VARCHAR(512) NOT NULL DEFAULT ''   COMMENT '⚠️ desc 为保留字，所有裸 SQL 必须反引号',
  color      VARCHAR(16)  NOT NULL DEFAULT '#3b82f6',
  img        MEDIUMTEXT   NULL                  COMMENT 'data:image/svg+xml,… 可能极长；NULL 表示"键不存在"',
  deleted    TINYINT(1)   NOT NULL DEFAULT 0    COMMENT '软下架',
  created_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_wines_sort (sort_index),
  KEY idx_wines_deleted (deleted)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

> **`wine_index` → `wine_id` 的映射规则（核心）**
> - `wines.sort_index` **就是**原来的 `wine_index`，1:1 无损。
> - `wines.id` 是**新引入的稳定主键**，供 `order_items.wine_id` / `sales.wine_id` 做外键。
> - `store` 层维护双向映射：`index_to_id(idx)` / `id_to_index(wid)`（进程内 dict 缓存，写 `wines` 表时失效）。
> - **对外行为完全不变**：`load_data()` 返回 `ORDER BY sort_index ASC` 的列表，列表下标 == `sort_index` == 原 `wine_index`。
> - 新增酒品：`sort_index = id_seq('wine_sort')++`，等价于原来的"追加到列表末尾"。

#### 3.3.3 `staff`（← `staff.json`）

```sql
CREATE TABLE staff (
  id         INT UNSIGNED NOT NULL              COMMENT '沿用 staff.json 的 id，由 id_seq 分配',
  name       VARCHAR(64)  NOT NULL,
  phone      VARCHAR(32)  NOT NULL DEFAULT '',
  area       VARCHAR(64)  NOT NULL DEFAULT ''   COMMENT '负责片区，与 customers.district 做模糊匹配',
  username   VARCHAR(64)  NULL                  COMMENT '⚠️ 后台新增业务员不写此字段，必须可空',
  pw_hash    VARCHAR(255) NULL                  COMMENT 'werkzeug scrypt，实测 162 字符',
  created_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_staff_username (username)       -- MySQL 中多行 NULL 不冲突，符合"可缺失"语义
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

#### 3.3.4 `customers`（← `customers.json` 主体）

```sql
CREATE TABLE customers (
  id             INT UNSIGNED NOT NULL,
  username       VARCHAR(64)  NOT NULL,
  pw_hash        VARCHAR(255) NOT NULL,
  name           VARCHAR(64)  NOT NULL DEFAULT '',
  phone          VARCHAR(32)  NOT NULL DEFAULT '',
  district       VARCHAR(64)  NOT NULL DEFAULT '',
  created_at_raw VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '原文 "%Y-%m-%d %H:%M"，DTO 优先回吐',
  created_at     DATETIME     NULL                COMMENT '解析值，供排序/索引',
  PRIMARY KEY (id),
  UNIQUE KEY uk_customers_username (username),    -- _ci 排序规则 = 大小写不敏感，复刻 .lower() 校验
  KEY idx_customers_phone (phone)                 -- customer_orders 用 phone 兜底匹配订单
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

#### 3.3.5 `customer_addresses`（← `customers.json` → `addresses[]`）

```sql
CREATE TABLE customer_addresses (
  id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '新增全局代理键',
  customer_id INT UNSIGNED NOT NULL,
  local_id    INT UNSIGNED NOT NULL COMMENT '客户内序号 = 原 addresses[].id；orders.address_id 引用它',
  name        VARCHAR(64)  NOT NULL DEFAULT '',
  phone       VARCHAR(32)  NOT NULL DEFAULT '',
  district    VARCHAR(64)  NOT NULL DEFAULT '',
  detail      VARCHAR(255) NOT NULL DEFAULT '',
  tag         VARCHAR(16)  NOT NULL DEFAULT '家',
  is_default  TINYINT(1)   NOT NULL DEFAULT 0,
  sort_no     INT          NOT NULL DEFAULT 0 COMMENT '保持原数组顺序，DTO 按此升序输出',
  PRIMARY KEY (id),
  UNIQUE KEY uk_addr_cust_local (customer_id, local_id),
  KEY idx_addr_default (customer_id, is_default),
  CONSTRAINT fk_addr_customer FOREIGN KEY (customer_id)
    REFERENCES customers(id) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

> `local_id` 分配：**不走 `id_seq`**，仍按客户维度 `MAX(local_id)+1`，且必须在**持有该 customer 行锁**（`SELECT ... FROM customers WHERE id=? FOR UPDATE`）的事务内计算，复刻 `app.py:506/538` 的 `max([a["id"]], default=0)+1` 语义并消除并发重号。

#### 3.3.6 `orders`（← `orders.json` 主体）

```sql
CREATE TABLE orders (
  order_id    BIGINT       NOT NULL COMMENT '沿用 orders.json 的 order_id，从 0 起，由 id_seq 分配',
  customer_id INT UNSIGNED NULL     COMMENT 'NULL = 历史游客单',
  customer    VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '下单时填写的收货人姓名快照',
  phone       VARCHAR(32)  NOT NULL DEFAULT '',
  address     VARCHAR(255) NOT NULL DEFAULT '',
  district    VARCHAR(64)  NOT NULL DEFAULT '',
  address_id  INT UNSIGNED NULL     COMMENT '引用 customer_addresses.local_id（同 customer_id 下），不建 FK',
  remark      VARCHAR(255) NOT NULL DEFAULT '',
  total       INT          NOT NULL DEFAULT 0,
  bottles     INT          NOT NULL DEFAULT 0,
  pay_method  VARCHAR(16)  NOT NULL DEFAULT '货到付款',
  pay_status  VARCHAR(16)  NOT NULL DEFAULT '未结清' COMMENT '未结清|已结清',
  status      VARCHAR(16)  NOT NULL DEFAULT '待处理' COMMENT '待处理|已配送|已退货',
  staff_id    INT UNSIGNED NULL     COMMENT '⚠️ 不建 FK：员工被物理删除后订单需保留原 id（陷阱 P5）',
  has_return  TINYINT(1)   NOT NULL DEFAULT 0,
  date_raw    VARCHAR(32)  NOT NULL DEFAULT ''  COMMENT '原文 "%Y-%m-%d %H:%M"，DTO 优先回吐',
  order_date  DATETIME     NULL,
  PRIMARY KEY (order_id),
  KEY idx_orders_customer (customer_id),
  KEY idx_orders_staff_status (staff_id, status),  -- delivery_orders 主查询
  KEY idx_orders_status (status),                  -- admin_orders 分页签
  KEY idx_orders_phone (phone),                    -- customer_orders 手机号兜底匹配
  CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id)
    REFERENCES customers(id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

#### 3.3.7 `order_items`（← `orders.json` → `items[]`）

```sql
CREATE TABLE order_items (
  id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  order_id   BIGINT       NOT NULL,
  line_no    INT          NOT NULL DEFAULT 0 COMMENT '保持 items 数组原顺序',
  wine_id    INT UNSIGNED NULL  COMMENT '★ 迁移脚本由 wine_index 回填；酒品被硬删则置 NULL',
  wine_index INT          NOT NULL COMMENT '★ 兼容列：DTO 直接回吐，与 wines.sort_index 一致',
  wine_name  VARCHAR(128) NOT NULL DEFAULT '' COMMENT '下单时名称快照（酒品改名不影响历史单）',
  mode       VARCHAR(8)   NOT NULL DEFAULT '瓶' COMMENT '瓶|箱',
  qty        INT          NOT NULL DEFAULT 0 COMMENT '按 mode 计的数量',
  unit_price INT          NOT NULL DEFAULT 0 COMMENT '按 mode 计的单价快照',
  bottles    INT          NOT NULL DEFAULT 0 COMMENT '折算瓶数 = qty * (mode==箱 ? box_qty : 1)',
  subtotal   INT          NOT NULL DEFAULT 0,
  PRIMARY KEY (id),
  UNIQUE KEY uk_item_order_line (order_id, line_no),
  KEY idx_item_wine (wine_id),
  CONSTRAINT fk_items_order FOREIGN KEY (order_id)
    REFERENCES orders(order_id) ON DELETE CASCADE ON UPDATE CASCADE,
  CONSTRAINT fk_items_wine FOREIGN KEY (wine_id)
    REFERENCES wines(id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

> **同时存 `wine_id` 和 `wine_index` 是刻意的冗余**：`wine_id` 是关系完整性锚点（未来供应链扩展要用），`wine_index` 是零成本回吐给 `app.py` 的兼容值。二者由 `store` 层保证同步（写入时用 `index_to_id()` 换算，读取时直接取 `wine_index` 列）。

#### 3.3.8 `sales`（← `sales.json`）

```sql
CREATE TABLE sales (
  id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '新增主键（原 JSON 无主键）',
  wine_id    INT UNSIGNED NULL COMMENT '★ 迁移由 wine_index 回填',
  wine_index INT          NOT NULL COMMENT '★ 兼容列，DTO 直接回吐',
  quantity   INT          NOT NULL DEFAULT 0 COMMENT '⚠️ 可为负 = 退货冲减',
  total      INT          NOT NULL DEFAULT 0 COMMENT '⚠️ 可为负',
  staff_id   INT UNSIGNED NULL COMMENT '不建 FK（陷阱 P5）',
  order_id   BIGINT       NULL COMMENT 'NULL = 后台手工登记的线下销售',
  `type`     VARCHAR(16)  NULL COMMENT "仅 '退货冲减' 或 NULL",
  date_raw   VARCHAR(32)  NOT NULL DEFAULT '',
  sale_date  DATETIME     NULL,
  PRIMARY KEY (id),
  KEY idx_sales_order (order_id),   -- assign_order 批量回填 staff_id 的驱动索引
  KEY idx_sales_wine (wine_id),
  KEY idx_sales_staff (staff_id),   -- 业务员业绩排行
  KEY idx_sales_date (sale_date),   -- 近30天曲线
  CONSTRAINT fk_sales_order FOREIGN KEY (order_id)
    REFERENCES orders(order_id) ON DELETE SET NULL ON UPDATE CASCADE,
  CONSTRAINT fk_sales_wine FOREIGN KEY (wine_id)
    REFERENCES wines(id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

#### 3.3.9 `order_returns`（← `returns.json`）

```sql
-- ⚠️ 不能命名为 returns：RETURNS 是 MySQL 8.0 / MariaDB 保留字
CREATE TABLE order_returns (
  return_id   BIGINT       NOT NULL COMMENT '沿用 returns.json 的 return_id，从 0 起，由 id_seq 分配',
  order_id    BIGINT       NOT NULL,
  `type`      VARCHAR(8)   NOT NULL DEFAULT '退货' COMMENT '退货|换货',
  reason      VARCHAR(255) NOT NULL DEFAULT '',
  bottles     INT          NOT NULL DEFAULT 0,
  amount      INT          NOT NULL DEFAULT 0,
  status      VARCHAR(16)  NOT NULL DEFAULT '待处理' COMMENT '待处理|已完成',
  date_raw    VARCHAR(32)  NOT NULL DEFAULT '',
  return_date DATETIME     NULL,
  PRIMARY KEY (return_id),
  KEY idx_ret_order (order_id),
  KEY idx_ret_status (status),
  CONSTRAINT fk_ret_order FOREIGN KEY (order_id)
    REFERENCES orders(order_id) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

#### 3.3.10 `messages`（← `messages.json`）

```sql
CREATE TABLE messages (
  id             INT UNSIGNED NOT NULL COMMENT '由 id_seq 分配，从 1 起',
  customer_id    INT UNSIGNED NULL,
  customer_name  VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '留言时快照',
  customer_phone VARCHAR(32)  NOT NULL DEFAULT '',
  staff_id       INT UNSIGNED NULL COMMENT '不建 FK（陷阱 P5）',
  staff_name     VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '留言时快照',
  staff_area     VARCHAR(64)  NOT NULL DEFAULT '',
  content        TEXT         NOT NULL,
  reply          TEXT         NULL COMMENT 'DTO 回吐时 NULL→""，复刻原始默认值',
  status         VARCHAR(16)  NOT NULL DEFAULT '待回复' COMMENT '待回复|已回复',
  date_raw       VARCHAR(32)  NOT NULL DEFAULT '',
  msg_date       DATETIME     NULL,
  PRIMARY KEY (id),
  KEY idx_msg_customer (customer_id),
  KEY idx_msg_staff (staff_id),
  KEY idx_msg_status (status),
  CONSTRAINT fk_msg_customer FOREIGN KEY (customer_id)
    REFERENCES customers(id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

### 3.4 ★ DTO 契约（`store/dto.py`）—— 本次迁移最容易翻车的地方

**铁律**：`store` 层返回的**每一个 dict 必须与原 JSON 逐键同形**。DTO 层是唯一负责这件事的地方，必须有单元测试。

#### 规则 R1：可缺失键的输出策略

| 键 | 原 JSON 是否总存在 | 代码访问方式 | DTO 策略 |
|----|-------------------|-------------|----------|
| `wines.img` | ❌ 可缺失 | `if "img" not in w:`（app.py:180, 190）**用 `in` 判存在性** | **⚠️ 唯一特例：DB 为 NULL 时不输出该键**，否则 `make_svg()` 不会执行 |
| `wines.deleted` | ❌ 可缺失 | `w.get("deleted")`（app.py:178,272,1031）、模板 `w.get('deleted')` | 总输出 `True/False` |
| `orders.has_return` | ❌ 可缺失 | 模板 `o.get('has_return')` | 总输出 `True/False` |
| `sales.type` | ❌ 可缺失 | `s.get("type")` | 总输出 `"退货冲减"` 或 `None` |
| `staff.username/pw_hash` | ❌ 可缺失 | `s.get("username")` / `s.get("pw_hash","")`（app.py:378-379） | 总输出 `str` 或 `None` |
| 其余键 | ✅ 总存在 | 直接下标 | 总输出 |

> 已逐一核对 `app.py` + 24 个模板：**除 `img` 外，所有可缺失键均通过 `.get()` 或 Jinja 属性访问（缺失即 Undefined，falsy）访问**，因此显式输出 `None/False` 与"键不存在"行为等价。`img` 是唯一用 `in` 判断的，必须特殊处理。

#### 规则 R2：日期

```python
DT_FMT = "%Y-%m-%d %H:%M"     # 全局唯一常量，禁止硬编码
# 读：date_raw 非空 → 直接返回 date_raw；否则 xxx_date.strftime(DT_FMT)
# 写：同时写 date_raw = 原字符串，xxx_date = datetime.strptime(原字符串, DT_FMT)（解析失败则 NULL）
```

#### 规则 R3：类型

| DB 类型 | Python DTO 类型 | 说明 |
|---------|----------------|------|
| `TINYINT(1)` | `bool` | 必须 `bool(v)`，不能回吐 `0/1`（`is False` 断言会挂） |
| `INT` | `int` | |
| `VARCHAR/TEXT` | `str` | `NULL → ""`（除 `img` 外） |
| `NULL`（可空外键） | `None` | `staff_id`/`customer_id`/`order_id`/`address_id` |

#### 规则 R4：排序

| DTO | 排序 | 依据 |
|-----|------|------|
| `load_data()` | `ORDER BY sort_index ASC` | 列表下标必须 == `wine_index` |
| `load_orders()` | `ORDER BY order_id ASC` | 路由多处 `.reverse()` 取最新，依赖升序 |
| `load_sales()` | `ORDER BY id ASC` | 保持写入顺序 |
| `load_returns()` | `ORDER BY return_id ASC` | `admin_returns` 会 `.reverse()` |
| `load_customers()` | `ORDER BY id ASC`；`addresses` 按 `sort_no ASC` | |
| `load_staff()` | `ORDER BY id ASC` | |
| `load_messages()` | `ORDER BY id ASC` | 两处 `.reverse()` |

### 3.5 类图（Class Diagram）

```mermaid
classDiagram
    direction LR

    class Config {
        +str STORAGE_MODE
        +str DATABASE_URL
        +str DB_HOST
        +int DB_PORT
        +str DB_USER
        +str DB_PASSWORD
        +str DB_NAME
        +int POOL_SIZE
        +int POOL_RECYCLE
        +bool SQL_ECHO
        +str ADMIN_PASS
        +str SECRET_KEY
    }

    class Db {
        -Engine _engine
        -sessionmaker _SessionLocal
        +get_engine() Engine
        +session_scope() ContextManager
        +ping() bool
        +next_seq(session, name) int
    }

    class StoreFacade {
        <<Facade / Router>>
        -Backend _backend
        +load_data() list~dict~
        +save_data(list) None
        +load_orders() list~dict~
        +save_orders(list) None
        +load_sales() list~dict~
        +save_sales(list) None
        +load_returns() list~dict~
        +save_returns(list) None
        +load_staff() list~dict~
        +save_staff(list) None
        +load_customers() list~dict~
        +save_customers(list) None
        +load_messages() list~dict~
        +save_messages(list) None
        +ensure_seed() None
        +create_order(cid, form, items) int
        +register_offline_sale(idx, qty, sid) None
        +assign_order(oid, sid) None
        +set_order_status(oid, status, sid) bool
        +settle_order(oid, sid) bool
        +create_return(oid, type, reason) int
        +complete_return(rid) bool
        +toggle_wine(idx) None
        +add_address(cid, form) dict
    }

    class JsonBackend {
        <<Backend>>
        +DATA_FILE str
        +ORDERS_FILE str
        +load_data() list~dict~
        +save_data(list) None
        +_read(path) list
        +_write(path, data) None
        +_normalize_orders(list) list
    }

    class MysqlBackend {
        <<Backend>>
        +load_data() list~dict~
        +save_data(list) None
        +create_order(cid, form, items) int
        +complete_return(rid) bool
        -_sync_list(session, Model, rows, pk) None
    }

    class Dto {
        <<Contract>>
        +DT_FMT str
        +wine_to_dict(Wine) dict
        +order_to_dict(Order) dict
        +sale_to_dict(Sale) dict
        +customer_to_dict(Customer) dict
        +staff_to_dict(Staff) dict
        +return_to_dict(OrderReturn) dict
        +message_to_dict(Message) dict
        +parse_dt(str) datetime
        +fmt_dt(datetime) str
    }

    class WineIndexMapper {
        -dict _idx2id
        -dict _id2idx
        +index_to_id(idx) int
        +id_to_index(wid) int
        +invalidate() None
        +reload(session) None
    }

    class Wine {
        <<ORM>>
        +int id PK
        +int sort_index UK
        +str name
        +int price
        +int box_price
        +int box_qty
        +int stock
        +str abv
        +str aroma
        +str origin
        +str volume
        +str desc
        +str color
        +str img
        +bool deleted
    }

    class Customer {
        <<ORM>>
        +int id PK
        +str username UK
        +str pw_hash
        +str name
        +str phone
        +str district
        +str created_at_raw
    }

    class CustomerAddress {
        <<ORM>>
        +int id PK
        +int customer_id FK
        +int local_id
        +str name
        +str phone
        +str district
        +str detail
        +str tag
        +bool is_default
        +int sort_no
    }

    class Order {
        <<ORM>>
        +int order_id PK
        +int customer_id FK
        +str customer
        +str phone
        +str address
        +str district
        +int address_id
        +str remark
        +int total
        +int bottles
        +str pay_method
        +str pay_status
        +str status
        +int staff_id
        +bool has_return
        +str date_raw
    }

    class OrderItem {
        <<ORM>>
        +int id PK
        +int order_id FK
        +int line_no
        +int wine_id FK
        +int wine_index
        +str wine_name
        +str mode
        +int qty
        +int unit_price
        +int bottles
        +int subtotal
    }

    class Sale {
        <<ORM>>
        +int id PK
        +int wine_id FK
        +int wine_index
        +int quantity
        +int total
        +int staff_id
        +int order_id FK
        +str type
        +str date_raw
    }

    class OrderReturn {
        <<ORM>>
        +int return_id PK
        +int order_id FK
        +str type
        +str reason
        +int bottles
        +int amount
        +str status
        +str date_raw
    }

    class Staff {
        <<ORM>>
        +int id PK
        +str name
        +str phone
        +str area
        +str username UK
        +str pw_hash
    }

    class Message {
        <<ORM>>
        +int id PK
        +int customer_id FK
        +str customer_name
        +str customer_phone
        +int staff_id
        +str staff_name
        +str staff_area
        +str content
        +str reply
        +str status
        +str date_raw
    }

    class IdSeq {
        <<ORM>>
        +str seq_name PK
        +int next_val
    }

    class FlaskApp {
        <<app.py 路由层 - 业务逻辑不改>>
        +home()
        +detail(index)
        +order_create()
        +admin_orders()
        +admin_assign_do(oid)
        +admin_return_complete(rid)
        +delivery_settle(oid)
    }

    class JsonToMysql {
        <<Migration Script>>
        +main(args) int
        +migrate_wines(session) dict
        +migrate_staff(session) None
        +migrate_customers(session) None
        +migrate_orders(session, idx2id) None
        +migrate_sales(session, idx2id) None
        +migrate_returns(session) None
        +migrate_messages(session) None
        +reset_sequences(session) None
        +truncate_all(session) None
    }

    class VerifyMigration {
        <<QA Script>>
        +compare(name, json_rows, db_rows) list
        +main() int
    }

    FlaskApp ..> StoreFacade : 唯一数据出入口
    StoreFacade o-- JsonBackend : STORAGE_MODE=json
    StoreFacade o-- MysqlBackend : STORAGE_MODE=mysql
    StoreFacade ..> Config : 读取模式开关
    MysqlBackend ..> Db : session_scope()
    MysqlBackend ..> Dto : ORM 行 → 游离 dict
    MysqlBackend ..> WineIndexMapper : wine_index ↔ wine_id
    Db ..> Config : DATABASE_URL / 连接池
    Db ..> IdSeq : next_seq() 行锁分配

    Dto ..> Wine
    Dto ..> Order
    Dto ..> Sale
    Dto ..> Customer
    Dto ..> Staff
    Dto ..> OrderReturn
    Dto ..> Message

    Customer "1" *-- "0..*" CustomerAddress : 嵌套数组关系化
    Order "1" *-- "1..*" OrderItem : 嵌套数组关系化
    Customer "1" o-- "0..*" Order : customer_id (FK)
    Order "1" o-- "0..*" Sale : order_id (FK)
    Order "1" o-- "0..*" OrderReturn : order_id (FK)
    Wine "1" o-- "0..*" OrderItem : wine_id (FK)
    Wine "1" o-- "0..*" Sale : wine_id (FK)
    Customer "1" o-- "0..*" Message : customer_id (FK)
    Staff "1" ..> "0..*" Order : staff_id (无 FK, 陷阱 P5)
    Staff "1" ..> "0..*" Sale : staff_id (无 FK, 陷阱 P5)

    JsonToMysql ..> JsonBackend : 读源数据(复用兼容补全)
    JsonToMysql ..> Db : 写目标库
    VerifyMigration ..> StoreFacade : 双模式对拍
```

---

## 4. Program Call Flow（程序调用流程）

### 4.1 应用启动 + 模式路由

```mermaid
sequenceDiagram
    autonumber
    participant OS as 环境变量/.env
    participant App as app.py
    participant Cfg as config.py
    participant St as store/__init__.py
    participant Db as db.py
    participant My as mysql_backend
    participant Js as json_backend
    participant DB as MySQL/MariaDB

    App->>Cfg: import config
    Cfg->>OS: os.environ.get("STORAGE_MODE","json")
    OS-->>Cfg: "mysql"
    Cfg->>OS: DB_HOST/PORT/USER/PASSWORD/DB_NAME 或 DATABASE_URL
    Cfg-->>App: STORAGE_MODE / DATABASE_URL

    App->>St: import store
    St->>Cfg: 读 STORAGE_MODE
    alt STORAGE_MODE == "mysql"
        St->>Db: get_engine()
        Db->>DB: create_engine(pool_pre_ping, pool_recycle=3600, READ COMMITTED)
        Db->>DB: SELECT 1  (ping 健康检查)
        alt 连接失败 且 STORAGE_FALLBACK=1
            Db-->>St: 抛出 OperationalError
            St->>Js: 降级绑定 JSON 后端 + 打印告警
        else 连接失败 且 STORAGE_FALLBACK=0
            St-->>App: 启动失败并 fail-fast（生产默认）
        else 连接成功
            St->>My: _backend = mysql_backend
        end
    else STORAGE_MODE == "json"
        St->>Js: _backend = json_backend
    end

    App->>St: ensure_seed()
    St->>My: ensure_seed()
    My->>DB: SELECT COUNT(*) FROM wines
    alt 表为空
        My->>DB: 插入 6 支示例酒（复刻 init_data 的字面量）
        My->>DB: 插入 李师傅/王师傅（复刻 init_staff，含 pw_hash）
        My->>DB: 更新 id_seq
    end
    Note over App,DB: 5000 与 5001 两个进程各自建连接池，共享同一份 DB 数据
```

### 4.2 下单主链路（`order_create`）—— 阶段一 vs 阶段二

```mermaid
sequenceDiagram
    autonumber
    participant U as 买家浏览器
    participant App as app.py::order_create
    participant St as store
    participant My as mysql_backend
    participant DB as MySQL

    U->>App: POST /order/create (items JSON, 收货信息)
    App->>App: session.get("customer_id") 校验，未登录 401

    rect rgb(240,248,255)
    Note over App,DB: 阶段一（T05 前半）：兼容门面，app.py 业务逻辑 0 改动
    App->>St: load_data()
    St->>My: load_data()
    My->>DB: SELECT * FROM wines ORDER BY sort_index ASC
    DB-->>My: rows
    My->>My: dto.wine_to_dict() × N（游离 dict）
    My-->>App: list[dict]（下标 == wine_index）
    App->>App: 服务端重算价格/校验库存/校验下架（原逻辑不动）
    App->>St: load_orders() → max(order_id)+1
    App->>St: save_orders(全量列表)
    App->>St: load_sales() / save_sales(全量列表)
    App->>St: save_data(全量酒品列表)
    end

    rect rgb(255,248,240)
    Note over App,DB: 阶段二（T05 后半）：细粒度事务 API，真正解决并发
    App->>St: create_order(customer_id, form, raw_items)
    St->>My: create_order(...)
    My->>DB: BEGIN
    My->>DB: SELECT id,sort_index,name,price,box_price,box_qty,stock,deleted<br/>FROM wines WHERE sort_index IN (...) FOR UPDATE
    Note right of DB: 行锁：并发下单串行化，库存不会被超卖
    My->>My: 重算 unit_price / bottles / subtotal（与原逻辑逐行等价）
    alt 库存不足 / 已下架 / 不支持整箱
        My->>DB: ROLLBACK
        My-->>App: 抛 BizError(msg)
        App-->>U: 400 + 原文案（"【X】库存不足，仅剩 N 瓶"）
    else 校验通过
        My->>DB: SELECT next_val FROM id_seq WHERE seq_name='order_id' FOR UPDATE
        My->>DB: UPDATE id_seq SET next_val = next_val+1
        My->>DB: INSERT INTO orders (...)
        My->>DB: INSERT INTO order_items (...) × N  [wine_id 由 index_to_id 换算]
        My->>DB: INSERT INTO sales (...) × N        [order_id 回填]
        My->>DB: UPDATE wines SET stock = GREATEST(0, stock - :n) WHERE id = :wid  × N
        My->>DB: COMMIT
        My-->>App: order_id
    end
    end

    App-->>U: 渲染 order_done.html（items/total/bottles/customer/remark）
```

### 4.3 退货完成（`complete_return`）—— 幂等 + 多表原子

```mermaid
sequenceDiagram
    autonumber
    participant B as 老板浏览器
    participant App as app.py::admin_return_complete
    participant St as store
    participant My as mysql_backend
    participant DB as MySQL

    B->>App: GET /admin/return/<rid>/complete
    App->>St: complete_return(rid)
    St->>My: complete_return(rid)
    My->>DB: BEGIN

    My->>DB: UPDATE order_returns SET status='已完成'<br/>WHERE return_id=:rid AND status<>'已完成'
    Note right of DB: ★ 用 rowcount 做幂等闸门<br/>对应 QA 断言「重复完成同一退货单不会重复冲减营收」
    alt rowcount == 0
        My->>DB: ROLLBACK
        My-->>App: False（已完成过 / 不存在）
        App-->>B: redirect /admin/returns
    else rowcount == 1
        My->>DB: SELECT `type`, order_id FROM order_returns WHERE return_id=:rid
        alt type == '换货'
            Note over My,DB: 换货：库存不变、营收不冲减、订单状态不改
            My->>DB: COMMIT
        else type == '退货'
            My->>DB: SELECT * FROM order_items WHERE order_id=:oid ORDER BY line_no
            My->>DB: SELECT id FROM wines WHERE id IN (...) FOR UPDATE
            My->>DB: UPDATE wines SET stock = stock + :bottles WHERE id=:wid  × N
            My->>DB: UPDATE orders SET status='已退货' WHERE order_id=:oid
            My->>DB: INSERT INTO sales (wine_id, wine_index, quantity, total,<br/>staff_id, order_id, `type`) VALUES (..., -bottles, -subtotal, ..., '退货冲减') × N
            My->>DB: COMMIT
        end
        My-->>App: True
        App-->>B: redirect /admin/returns
    end
```

### 4.4 分配/改派业务员（`assign_order`）—— 跨表一致性

```mermaid
sequenceDiagram
    autonumber
    participant B as 老板
    participant App as app.py::admin_assign_do
    participant My as mysql_backend
    participant DB as MySQL

    B->>App: GET /admin/assign/<oid>?sid=2
    App->>My: assign_order(oid, sid)
    My->>DB: BEGIN
    My->>DB: UPDATE orders SET staff_id=:sid WHERE order_id=:oid
    My->>DB: UPDATE sales SET staff_id=:sid WHERE order_id=:oid
    Note right of DB: 全量覆盖 → 天然幂等；改派不会两人都计业绩<br/>对应 QA 断言「改派后业绩转移给王师傅（不重复计）」
    My->>DB: COMMIT
    App-->>B: redirect /admin/orders?t=pending
```

### 4.5 数据迁移（`json_to_mysql.py`）

```mermaid
sequenceDiagram
    autonumber
    participant Dev as 工程师
    participant Mig as json_to_mysql.py
    participant Js as json_backend
    participant DB as MySQL
    participant Ver as verify_migration.py

    Dev->>Mig: python json_to_mysql.py --dry-run
    Mig->>Js: load_data/orders/sales/customers/staff/returns/messages
    Note right of Js: ★ 复用 json_backend 的 _normalize_orders()<br/>历史兼容补全逻辑只写一份
    Mig->>Mig: 清洗：类型规整 / 缺失键补默认 / 日期解析 / 脏数据统计
    Mig-->>Dev: 打印每表条数 + 告警清单（不写库）

    Dev->>Mig: python json_to_mysql.py --commit
    Mig->>DB: BEGIN
    Mig->>DB: SET FOREIGN_KEY_CHECKS=0
    Mig->>DB: TRUNCATE 9 张表（幂等：可反复重跑）
    Mig->>DB: INSERT INTO wines (sort_index=数组下标, ...) 按顺序
    Mig->>Mig: 构建 idx2id = {sort_index: wines.id}
    Mig->>DB: INSERT INTO staff
    Mig->>DB: INSERT INTO customers + customer_addresses(local_id=原 addresses[].id, sort_no=数组序)
    Mig->>DB: INSERT INTO orders
    Mig->>DB: INSERT INTO order_items (wine_id = idx2id[wine_index], line_no=数组序)
    Mig->>DB: INSERT INTO sales (wine_id = idx2id[wine_index])
    Mig->>DB: INSERT INTO order_returns
    Mig->>DB: INSERT INTO messages
    Mig->>DB: UPDATE id_seq SET next_val = MAX(各表业务id)+1
    Mig->>DB: SET FOREIGN_KEY_CHECKS=1
    Mig->>DB: COMMIT
    Mig->>Dev: 归档源文件到 _migrated_YYYYMMDD_HHMM/

    Dev->>Ver: python verify_migration.py
    Ver->>Js: 7 类 JSON 原文
    Ver->>DB: STORAGE_MODE=mysql 下 load_* 的 DTO
    Ver->>Ver: 逐条逐键深度 diff（忽略 img 的存在性特例）
    Ver-->>Dev: PASS / 差异明细表
```

---

## 5. Anything UNCLEAR（不确定项与假设）

见 §7.4「待主理人/用户拍板」。

---

# Part B — 任务拆解

## 6. Required Packages（依赖清单）

```txt
# requirements.txt
Flask>=3.0,<4.0              # Web 框架（现有，需补装）
Werkzeug>=3.0,<4.0           # generate_password_hash / check_password_hash（Flask 依赖）
requests>=2.31               # AI 问答 + QA 脚本
SQLAlchemy>=2.0,<2.1         # ORM，DB 无关抽象层
PyMySQL>=1.1                 # MySQL/MariaDB 纯 Python 驱动，Windows 免编译
python-dotenv>=1.0           # 可选：读取 .env（不装则纯环境变量）
```

**数据库服务端（非 pip 包，需单独安装）**
- 首选：**MariaDB 11.4 LTS** Windows MSI — https://mariadb.org/download/
- 备选：**MySQL 8.4 LTS** Community Server
- 兜底（无管理员权限/CI）：SQLite —— 把 `DATABASE_URL` 改成 `sqlite:///wine_shop.db`，**代码零改动**

## 7. Task List（按依赖排序）

---

### **T01｜项目基础设施：数据库环境 + 配置层 + 连接层**

| 项 | 内容 |
|----|------|
| **优先级** | P0 |
| **依赖** | 无 |
| **产出文件** | `requirements.txt`（新）、`.env.example`（新）、`schema.sql`（新）、`db.py`（新）、`config.py`（改） |

**做什么**

1. **装库**（本机当前无 MySQL/MariaDB，这一步不能省）
   - 安装 MariaDB 11.4 LTS Windows MSI，root 密码记入 `.env`（不入库不提交）
   - 建库建账号：
     ```sql
     CREATE DATABASE wine_shop DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
     CREATE USER 'wine'@'localhost' IDENTIFIED BY '<强密码>';
     GRANT ALL PRIVILEGES ON wine_shop.* TO 'wine'@'localhost';
     FLUSH PRIVILEGES;
     ```
2. **`schema.sql`**：把 §3.3 的 10 段 DDL 全量落盘，末尾带 `id_seq` 初始化 INSERT。执行：
   `mysql -u wine -p wine_shop < schema.sql`
3. **`config.py` 追加**（连接串集中在此，环境变量优先）：
   ```python
   STORAGE_MODE   = os.environ.get("STORAGE_MODE", "json").strip().lower()   # json | mysql
   STORAGE_FALLBACK = os.environ.get("STORAGE_FALLBACK", "0") == "1"          # 连库失败是否降级到 json
   DB_HOST = os.environ.get("DB_HOST", "127.0.0.1")
   DB_PORT = int(os.environ.get("DB_PORT", "3306"))
   DB_USER = os.environ.get("DB_USER", "wine")
   DB_PASSWORD = os.environ.get("DB_PASSWORD", "")
   DB_NAME = os.environ.get("DB_NAME", "wine_shop")
   DB_CHARSET = "utf8mb4"
   DATABASE_URL = os.environ.get("DATABASE_URL") or (
       f"mysql+pymysql://{DB_USER}:{quote_plus(DB_PASSWORD)}@{DB_HOST}:{DB_PORT}/{DB_NAME}?charset={DB_CHARSET}")
   DB_POOL_SIZE, DB_MAX_OVERFLOW, DB_POOL_RECYCLE = 5, 10, 3600
   SQL_ECHO = os.environ.get("SQL_ECHO", "0") == "1"
   ```
   ⚠️ 密码含特殊字符必须 `urllib.parse.quote_plus`。
4. **`db.py`**：
   - `get_engine()` 懒加载单例：`create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=3600, pool_size=5, max_overflow=10, isolation_level="READ COMMITTED", echo=SQL_ECHO, future=True)`
   - `session_scope()` 上下文管理器：`try: yield s; s.commit() / except: s.rollback(); raise / finally: s.close()`
   - `ping()` 健康检查（`SELECT 1`）
   - `next_seq(session, name)`：`id_seq` 行锁分配

**验收**：`python -c "import db; print(db.ping())"` → `True`；`SHOW TABLES` 显示 10 张表。

---

### **T02｜ORM 模型层 + DTO 契约层**

| 项 | 内容 |
|----|------|
| **优先级** | P0 |
| **依赖** | T01 |
| **产出文件** | `models.py`（新）、`store/dto.py`（新）、`store/__init__.py`（新，仅占位 + 导出骨架）、`tests/test_dto.py`（新，可选但强烈建议） |

**做什么**

1. **`models.py`**：9 张表的声明式 ORM 模型，字段/类型/约束严格对齐 §3.3。
   - `Wine.desc` 列名是保留字 → 用 `desc_ = Column("desc", String(512), ...)`（SQLAlchemy 自动加引号）
   - `Order.items` / `Customer.addresses` 用 `relationship(..., order_by=..., cascade="all, delete-orphan", lazy="selectin")`
   - **不定义任何跨 staff 的 relationship**（陷阱 P5）
2. **`store/dto.py`**：实现 §3.4 的四条规则
   - `DT_FMT = "%Y-%m-%d %H:%M"`、`parse_dt()` / `fmt_dt()`
   - 7 个 `xxx_to_dict()` + 7 个 `dict_to_xxx()`（写路径用）
   - `WineIndexMapper`：进程内 `{sort_index: id}` 双向缓存 + `invalidate()`
   - **`img` 的存在性特例**必须在此实现并注释清楚
3. **`tests/test_dto.py`**：拿 `_bak/*.json` 的真实样本做 round-trip 断言
   `dict → ORM → dict == 原 dict`（键集合、类型、值全等）

**验收**：`_bak/orders.json` 4 条订单、`_bak/messages.json`、`_bak/returns.json`、`customers.json` 10 条、`data.json` 6 条 round-trip 全等。

---

### **T03｜持久层双后端 + 门面路由器**

| 项 | 内容 |
|----|------|
| **优先级** | P0 |
| **依赖** | T02 |
| **产出文件** | `store/__init__.py`（补全）、`store/json_backend.py`（新）、`store/mysql_backend.py`（新） |

**做什么**

1. **`store/json_backend.py`**：把 `app.py:9-15` 的 7 个 `*_FILE` 常量 + `app.py:18-109` 的 14 个函数**原样搬迁**（含 `load_orders()` 的历史兼容补全循环），一行逻辑不改。
2. **`store/mysql_backend.py`**：
   - **A 组｜兼容门面**（14 个同名函数）
     - `load_*()`：一次查询 + DTO 转换，返回游离 dict 列表
     - `save_*(rows)`：整表 **diff-sync**（按主键 upsert + 删除不在列表中的行），单事务
   - **B 组｜细粒度事务 API**（见 §3.5 类图 StoreFacade）
     - `create_order` / `register_offline_sale` / `assign_order` / `set_order_status` / `settle_order` / `create_return` / `complete_return` / `toggle_wine` / `add_address` / `update_address` / `delete_address` / `set_default_address` / `add_customer` / `add_staff` / `update_staff` / `delete_staff` / `add_message` / `reply_message` / `add_wine` / `update_wine`
     - 每个 API = 一个 `session_scope()` = 一个事务；涉及库存/序号的用 `FOR UPDATE` 行锁
3. **`store/__init__.py`**：
   ```python
   import config
   if config.STORAGE_MODE == "mysql":
       try:
           from .mysql_backend import *   # 显式 __all__
           import db; db.ping()
       except Exception as e:
           if not config.STORAGE_FALLBACK: raise
           warn(...); from .json_backend import *
   else:
       from .json_backend import *
   ```
   → **两个后端接口签名必须完全一致**（可用 `Protocol`/abc 约束）。JSON 后端对 B 组 API 提供**基于读改写的等价实现**（保证 `STORAGE_MODE=json` 时功能仍完整，只是不保证并发安全 —— 与今天现状一致）。

**验收**：`STORAGE_MODE=json python -c "import store; print(len(store.load_data()))"` 与 `STORAGE_MODE=mysql ...` 输出一致。

---

### **T04｜数据迁移脚本 + 一致性校验 + 种子数据**

| 项 | 内容 |
|----|------|
| **优先级** | P0 |
| **依赖** | T02（表结构/DTO）、T03（复用 json_backend 读源） |
| **产出文件** | `json_to_mysql.py`（新）、`verify_migration.py`（新）、`store/seed.py`（新） |

**做什么**

1. **`json_to_mysql.py`**
   - CLI：`--dry-run`（默认，只打印不写库）/ `--commit` / `--truncate`（默认随 commit 执行）/ `--archive`
   - **顺序**：wines → staff → customers(+addresses) → orders(+items) → sales → order_returns → messages → id_seq
   - **`wine_index → wine_id` 回填**：插完 wines 后构建 `idx2id = {sort_index: wines.id}`；`order_items` / `sales` 插入时 `wine_id = idx2id.get(wine_index)`，**同时原样保留 `wine_index` 列**；越界 index（脏数据）→ `wine_id=NULL` 并计入告警
   - **清洗规则**：
     | 情形 | 处理 |
     |------|------|
     | 缺失键 | 按 DDL DEFAULT 补齐（`deleted→0`、`remark→''`、`pay_method→'货到付款'`、`pay_status→'未结清'`、`has_return→0`、`reply→''`） |
     | 旧版订单无 `items` | **复用 `json_backend._normalize_orders()`**，逻辑只写一份 |
     | `date` 解析失败 | `date_raw` 存原文，`xxx_date=NULL`，计入告警 |
     | `order_id` 重复 | 后者跳过并告警（PK 会挡） |
     | `username` 重复（大小写不同） | 保留 id 小者，后者跳过并告警（UNIQUE + `_ci` 会挡） |
     | `returns.order_id` 指向不存在订单 | FK 会挡 → 跳过并告警（`_bak` 里未出现，但要兜底） |
     | `addresses[].id` 重复 | 按数组序重新分配 `local_id`，**并同步修正引用它的 `orders.address_id`** |
   - **幂等性**：每次 `--commit` 都先 `SET FOREIGN_KEY_CHECKS=0` + `TRUNCATE` 9 张表再全量导入 → **可无限次重跑，结果一致**
   - **回滚方式**：三层
     1. 单次运行全程包在一个事务里，任何异常 → `ROLLBACK`，库回到运行前状态
     2. 运行前自动 `mysqldump wine_shop > _dbbak_YYYYMMDD_HHMM.sql`（若 `mysqldump` 不可用则跳过并告警）
     3. **源 JSON 文件永不删除**，只归档复制到 `_migrated_YYYYMMDD_HHMM/`；最终极回滚 = `STORAGE_MODE=json`，一个环境变量切回去
2. **`verify_migration.py`**：分别以 json / mysql 两种模式调 `store.load_*()`，逐条逐键深度 diff（`img` 走存在性特例、`date` 比 `date_raw`），输出差异表；退出码非 0 表示不一致。
3. **`store/seed.py`**：`ensure_seed()` 双模式
   - JSON：保持 `os.path.exists(FILE)` 判断（原逻辑）
   - MySQL：`SELECT COUNT(*)` 判表空；插入 `app.py:153-159` 的 6 支示例酒与 `app.py:166-171` 的 2 名业务员（**pw_hash 现场 `generate_password_hash` 生成**，`lishifu/li6688`、`wangshifu/wang6688`）；同步 `id_seq`

**验收**：`python json_to_mysql.py --commit && python verify_migration.py` → 全 PASS，退出码 0；连跑三次结果一致（幂等）。

---

### **T05｜app.py 接线 + 关键写路径事务化 + 双模式回归验证**

| 项 | 内容 |
|----|------|
| **优先级** | P0 |
| **依赖** | T03、T04 |
| **产出文件** | `app.py`（改）、`_qa_walkthrough.py`（改 3 行）、`qa_data.py`（新）、`_concurrency_test.py`（新） |

**做什么**

**阶段 5A｜接线（先保功能，零业务逻辑改动）**

| app.py 位置 | 动作 |
|-------------|------|
| L3 `import requests, json, os` | 保留（`json` 仍被 `/ask`、`cart`、`admin_orders` 用于序列化） |
| L9-15 七个 `*_FILE` 常量 | **删除**（迁至 `store/json_backend.py`） |
| L18-109 十四个 `load_*/save_*` | **删除**，替换为一行 `from store import (load_data, save_data, load_sales, save_sales, load_orders, save_orders, load_returns, save_returns, load_staff, save_staff, load_customers, save_customers, load_messages, save_messages)` |
| L150-160 `init_data()` + 调用 | **删除**，改为 `import store; store.ensure_seed()` |
| L162-173 `init_staff()` + 调用 | **删除**（并入 `ensure_seed()`） |
| L175-1155 全部路由 | **一行不动** |

> 此时跑 `_qa_walkthrough.py`（MySQL 模式）应当 66/66 全过。**这是本任务的第一个质量闸门，没过不许进 5B。**

**阶段 5B｜关键写路径事务化（解决并发丢数据）**

按风险从高到低替换（每替换一个跑一次全量回归）：

| 序 | app.py 函数（行号） | 现状问题 | 替换为 |
|----|---------------------|----------|--------|
| 1 | `order_create` (245-329) | orders/sales/wines 三次独立整表写，非原子；并发超卖 | `store.create_order()` 单事务 + `FOR UPDATE` 锁库存 |
| 2 | `admin_return_complete` (843-880) | 四表联动，中途失败会半完成 | `store.complete_return()` 单事务 + `UPDATE...WHERE status<>'已完成'` rowcount 幂等闸门 |
| 3 | `admin_assign_do` (1099-1116) | orders + sales 两次整表写 | `store.assign_order()` 单事务两条 UPDATE |
| 4 | `admin_sell` (732-757) | sales + wines 两次整表写 | `store.register_offline_sale()` |
| 5 | `delivery_settle` (955-967) | 读改写整表，重复点击靠内存判断 | `store.settle_order()`：`UPDATE ... WHERE status='已配送' AND pay_status<>'已结清'` |
| 6 | `admin_order_done`(785-795) / `delivery_done`(942-953) | 读改写整表 | `store.set_order_status(oid, '已配送', require_staff_id=sid)` |
| 7 | `admin_return_new` (798-825) | returns + orders 两次整表写 | `store.create_return()` |
| 8 | 客户地址 5 个路由 (496-592) | 每次整表重写 customers.json | `store.add_address / update_address / delete_address / set_default_address` |
| 9 | `register` (390-422) | 应用层查重，并发可重号 | `store.add_customer()` + UNIQUE 索引 + 捕获 `IntegrityError` → 原文案 "该用户名已被注册" |
| 10 | `customer_contact`(594-624) / `admin_messages`(883-901) | 整表写 | `store.add_message()` / `store.reply_message()` |
| 11 | 员工 CRUD (1052-1092) | 整表写 | `store.add_staff / update_staff / delete_staff` |
| 12 | `admin_toggle` (1025-1033) | 整表写 | `store.toggle_wine(index)` → `UPDATE wines SET deleted = 1-deleted WHERE sort_index=:idx` |
| 13 | `admin_add`(678-702) / `admin_edit`(704-730) | 整表写 | `store.add_wine()` / `store.update_wine()`（注意 `admin_edit` 是**整条替换**，会抹掉 `deleted`——**原行为如此，必须原样保留**） |

> ⚠️ 5B 每一步的**唯一验收标准是"66 项断言仍全过 + 页面渲染肉眼一致"**。任何一步引入断言失败，立即回退该步。

**阶段 5C｜回归与并发验证**（详见 §8）

**验收**：见 §8。

---

### 7.1 任务依赖图

```mermaid
graph TD
    T01["T01 基础设施<br/>装 MariaDB + config.py + db.py + schema.sql<br/>P0"]
    T02["T02 ORM 模型 + DTO 契约<br/>models.py + store/dto.py + test_dto.py<br/>P0"]
    T03["T03 双后端 + 门面<br/>store/__init__ + json_backend + mysql_backend<br/>P0"]
    T04["T04 迁移 + 校验 + 种子<br/>json_to_mysql.py + verify_migration.py + store/seed.py<br/>P0"]
    T05["T05 app.py 接线 + 事务化 + 回归<br/>app.py + qa_data.py + _concurrency_test.py<br/>P0"]

    T01 --> T02
    T02 --> T03
    T02 --> T04
    T03 --> T04
    T03 --> T05
    T04 --> T05

    G1{{"闸门 1：DTO round-trip 全等"}}
    G2{{"闸门 2：verify_migration 全 PASS + 幂等"}}
    G3{{"闸门 3：66 项断言双模式全过"}}
    G4{{"闸门 4：并发压测不丢数据"}}

    T02 -.-> G1
    T04 -.-> G2
    T05 -.-> G3
    T05 -.-> G4

    style T01 fill:#e3f2fd,stroke:#1565c0
    style T02 fill:#e8f5e9,stroke:#2e7d32
    style T03 fill:#fff3e0,stroke:#ef6c00
    style T04 fill:#fce4ec,stroke:#c2185b
    style T05 fill:#f3e5f5,stroke:#6a1b9a
    style G1 fill:#fffde7,stroke:#f9a825
    style G2 fill:#fffde7,stroke:#f9a825
    style G3 fill:#fffde7,stroke:#f9a825
    style G4 fill:#fffde7,stroke:#f9a825
```

---

## 8. 验证方案

### 8.1 用现有 `_qa_walkthrough.py` 跑 MySQL 模式 66 项回归

**核心障碍**：QA 脚本第 17-19 行 `jload()` **直接读物理 JSON 文件**。MySQL 模式下这些文件不再更新，66 项断言会大面积误报。

**解法（改动量最小 = 3 行）**：新增 `qa_data.py`，把 `jload` 变成双模式快照读取器。

```python
# qa_data.py（新增）
"""QA 数据快照读取器：让 _qa_walkthrough.py 在 json / mysql 两种模式下都能断言落库结果。
   注意：必须每次现读，不能缓存 —— 断言依赖"HTTP 请求后立刻观察落库结果"。"""
import io, json, os
import config
_MAP = {"data.json": "load_data", "orders.json": "load_orders", "sales.json": "load_sales",
        "customers.json": "load_customers", "staff.json": "load_staff",
        "returns.json": "load_returns", "messages.json": "load_messages"}

def load(name):
    if config.STORAGE_MODE == "mysql":
        import importlib, store
        importlib.reload(store)          # 或用 store.expire_all() 清 session 缓存
        return getattr(store, _MAP[name])()
    with io.open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), encoding="utf-8") as f:
        return json.load(f)
```

```python
# _qa_walkthrough.py 第 17-19 行改为：
import qa_data
def jload(name):
    return qa_data.load(name)
```

> **66 项断言逻辑一字不动**，`get_order()`、`stock_before/after`、营收对账等全部继续可用。
> ⚠️ 关键实现细节：QA 进程与 Flask 进程是**两个进程**，QA 侧必须**每次新开 session / `expire_all()`**，否则 SQLAlchemy 的 identity map 会返回陈旧快照，导致"下单后库存没变"的假失败。

**执行矩阵**（每格都必须 66/66）

| # | 场景 | 命令 |
|---|------|------|
| 1 | JSON 模式基线（迁移前跑一次，留底） | `set STORAGE_MODE=json` → 起 5002/5003 → `python _qa_walkthrough.py` |
| 2 | MySQL 模式 · 空库（`ensure_seed` 造种子） | `set STORAGE_MODE=mysql` → 清库 → 起服务 → 跑 |
| 3 | MySQL 模式 · 迁移后（带 `_bak` 历史数据） | `json_to_mysql.py --commit` → 跑 |
| 4 | 回退验证：切回 JSON 仍能跑 | `set STORAGE_MODE=json` → 跑 |
| 5 | 双端口共享数据（5000 商城 + 5001 后台同库） | 场景 2/3 已隐含覆盖（QA 本身就是双端口） |

> QA 脚本会在 `orders.json` 等文件上做前置断言（如 "未登录下单未产生脏订单" 要求 `len==0`）。**MySQL 模式跑之前必须清空 9 张表并重置 `id_seq`**，提供 `python json_to_mysql.py --reset-empty` 一键完成。

### 8.2 证明"并发写不再丢数据"

**`_concurrency_test.py`（新增）** —— 三个场景，两种模式各跑一遍，用**对比结果**说话。

| 场景 | 构造 | 断言 | JSON 模式预期 | MySQL 模式预期 |
|------|------|------|--------------|---------------|
| **C1 并发下单** | 库存置 100；20 个线程各自 `POST /order/create` 买 1 瓶同一支酒 | ① `orders` 恰好 20 条<br/>② `order_id` 无重复、无空洞<br/>③ `wines.stock == 80`<br/>④ `sales` 恰好 20 条、金额合计正确 | **FAIL**：整表覆盖导致丢单、`max+1` 并发重号、库存多扣/少扣 | **PASS**：`id_seq` 行锁保证 id 唯一，`FOR UPDATE` 保证库存串行 |
| **C2 并发跨实体写** | 10 线程改订单 A 状态 + 10 线程改订单 B 状态（同时进行） | 两张单的最终状态都正确（互不覆盖） | **FAIL**：后写者用陈旧全表副本盖掉前者 | **PASS**：行级 UPDATE，互不影响 |
| **C3 双进程交叉写** | 5000 与 5001 两个进程同时高频下单 | 全局 `order_id` 唯一、总条数 == 请求数 | **FAIL**：两进程各读各写整个文件 | **PASS** |

**输出物**：一张对照表 + 命令行日志，直接贴进验收报告，例如
```
C1 并发下单 ×20（库存 100）
  STORAGE_MODE=json   orders=13/20  order_id 重复 4 个  stock=93（应 80）  ❌
  STORAGE_MODE=mysql  orders=20/20  order_id 唯一       stock=80          ✅
```

**辅助佐证（DB 侧）**
```sql
-- 唯一性由 schema 兜底，压测后应为 0 行
SELECT order_id, COUNT(*) c FROM orders GROUP BY order_id HAVING c > 1;
-- 库存与流水对账
SELECT w.sort_index, w.stock, COALESCE(SUM(s.quantity),0) sold FROM wines w
  LEFT JOIN sales s ON s.wine_id = w.id GROUP BY w.id;
```
另在 `_concurrency_test.py` 里打印 `SHOW ENGINE INNODB STATUS` 的死锁计数，确认 `FOR UPDATE` 加锁顺序一致（**统一按 `wines.id ASC` 加锁**）不会死锁。

### 8.3 性能与稳定性冒烟

- 6 支酒 / 数千订单量级下，所有页面 P95 < 200ms（`SQL_ECHO=1` 观察是否有 N+1；`order_items` 用 `lazy="selectin"` 批量加载）
- 长时间空闲后首次请求不报 `MySQL server has gone away`（验证 `pool_pre_ping` + `pool_recycle=3600` 生效）

---

## 9. Shared Knowledge（共享约定）

> 工程师照这份约定写，跨文件不会打架。

### 9.1 硬性约定

| # | 约定 | 理由 |
|---|------|------|
| 1 | **`store` 层只返回游离的普通 `dict`，永不返回 ORM 实体** | 路由层会往返回值里塞临时字段（陷阱 P1），ORM 实体会被自动 flush 写库 |
| 2 | **日期格式常量只有一个：`store.dto.DT_FMT = "%Y-%m-%d %H:%M"`**，禁止任何文件硬编码 | 报表靠字符串前缀比较（陷阱 P3） |
| 3 | **带日期的表一律 `date_raw VARCHAR(32)` + `xxx_date DATETIME` 双列**，DTO 优先回吐 `date_raw` | 无损保真 |
| 4 | **业务可见序号（order_id / return_id / customer.id / staff.id / message.id / wine.sort_index）走 `id_seq` 表 + `FOR UPDATE`**；代理键（wines.id / sales.id / order_items.id / customer_addresses.id）走 `AUTO_INCREMENT` | order_id/return_id 从 0 起，AUTO_INCREMENT 做不到（陷阱 P2） |
| 5 | **字符集统一 `utf8mb4` / 排序规则统一 `utf8mb4_unicode_ci`**（库、表、列、连接串 `charset=utf8mb4` 四处都要） | 中文 + emoji；`_ci` 复刻 `username.lower()` 的大小写不敏感语义 |
| 6 | **嵌套数组一律关系化，不用 JSON 列**（`orders.items[]` → `order_items`，`customers.addresses[]` → `customer_addresses`） | 见 §9.2 |
| 7 | **`orders.staff_id` / `sales.staff_id` / `messages.staff_id` 不建外键，只建索引** | 员工可被物理删除，订单需保留悬空 id（陷阱 P5） |
| 8 | **一个 store 层写 API = 一个事务**（`with db.session_scope()`），禁止跨 API 拼事务；读 API 用短事务、立即转 DTO 后关闭 | 边界清晰，避免长事务持锁 |
| 9 | **加锁顺序统一：`wines`(按 id ASC) → `orders` → `order_items` → `sales` → `id_seq`** | 防死锁 |
| 10 | **隔离级别 `READ COMMITTED`**（非 MySQL 默认的 REPEATABLE READ） | 减少 gap lock 与幻读锁范围，更贴近"读-改-写"的业务语义 |
| 11 | **金额一律 `INT`（元，整数）**，沿用现状，**不改 DECIMAL** | 现有代码全是整数运算，改类型会引入 `Decimal` vs `int` 的比较/序列化差异 → 功能变更 |
| 12 | **`desc` 是 MySQL 保留字**；表名 **`order_returns` 而非 `returns`**（`RETURNS` 保留字） | 裸 SQL 必须反引号 |
| 13 | **`img` 是唯一用 `in` 判存在性的键**：DB 为 NULL 时 DTO **不输出该键** | 否则 `make_svg()` 不再执行（§3.4 R1） |
| 14 | **迁移脚本 / QA / 业务代码读源 JSON 一律走 `store.json_backend`**，不许各写一份 `json.load` | `load_orders()` 的历史兼容补全逻辑只能有一份 |
| 15 | **密码明文永不落库、永不进 git**：`.env` 加 `.gitignore`，仓库只留 `.env.example` | 现存 `_accounts.json` 明文密码是历史遗留，见 §7.4 |

### 9.2 关键决策记录（ADR 摘要）

**ADR-1：嵌套数组用子表，不用 MySQL JSON 列**
- 备选：`orders.items JSON`、`customers.addresses JSON`
- **选子表**。理由：① `items[].wine_index` 必须能映射 `wine_id` 并被外键约束、被 `退货回补库存` 与未来供应链报表 JOIN 查询；② `addresses[].id` 被 `orders.address_id` 引用，放 JSON 列就没法建唯一约束；③ MariaDB 的 JSON 实为 LONGTEXT 别名，索引/校验能力弱于 MySQL 8；④ 子表天然支持部分更新，JSON 列只能整块重写——**那就等于把 JSON 文件搬进了数据库，并发问题原地复现**。
- 代价：`order_items`/`customer_addresses` 两张额外表 + DTO 组装成本。可接受。

**ADR-2：兼容门面（A 组）与细粒度 API（B 组）并存，分两阶段落地**
- 备选：一步到位全改成细粒度 API
- **选两阶段**。理由：一步到位要同时改 40+ 路由，任一处偏差都会打穿 66 项断言且难定位；两阶段让"存储替换"与"并发治理"解耦，每一步都有可回归的绿色基线。

**ADR-3：不引入 Flask-SQLAlchemy / Alembic**
- 理由：`app.py` 是全局函数式风格，Flask-SQLAlchemy 的 app-context session 会强制改造所有数据访问点；Alembic 对"一次性 schema + 无历史版本"的场景纯属负担。`schema.sql` + `json_to_mysql.py` 足够。

**ADR-4：`wine_index` 保留为 `sort_index` 列，不做"用 id 替换 index"的语义升级**
- 理由：URL（`/wine/<int:index>`）、模板（`loop.index0`）、前端购物车 localStorage 里存的都是 index。改语义 = 改前端 + 改 URL + 让老用户的购物车数据失效 = **功能变更**。本轮明令禁止。
- `wines.id` 已就位，未来要升级时只需改 URL 与模板，DB 侧零迁移。

---

## 10. 风险与待明确

### 10.1 风险登记

| 等级 | 风险 | 触发条件 | 缓解 |
|------|------|----------|------|
| 🔴 高 | **DTO 形状偏差**导致 66 项断言零星失败，且症状离奇（如"报表少 468 元"） | 某个可缺失键的存在性/类型处理错 | T02 的 `test_dto.py` round-trip 单测 + T04 的 `verify_migration.py` 对拍，两道闸门前置拦截 |
| 🔴 高 | **`img` 键存在性特例**被工程师当成普通字段实现 | 未读 §3.4 R1 | 在 `dto.py` 该函数上方写显式注释 + 单测覆盖 |
| 🟠 中 | **QA 进程读到 SQLAlchemy 陈旧缓存**，误报"落库失败" | `qa_data.py` 复用了长生命周期 session | 每次 `load()` 新建 session 或 `expire_all()`；已在 §8.1 标注 |
| 🟠 中 | **本机无 MySQL**，T01 卡在安装环节（可能需管理员权限） | Windows 无管理员权限 | 兜底方案：`DATABASE_URL=sqlite:///wine_shop.db`，SQLAlchemy 抽象让代码零改动，先把 T02-T05 全跑通，装库后一条命令切回 |
| 🟠 中 | **`admin_edit` 整条替换会抹掉 `deleted` 字段**（app.py:713 用字面量重建 dict） | 编辑一个已下架商品 | **这是既有行为，必须原样保留**；`store.update_wine()` 也要显式把 `deleted` 重置为 0，否则就是功能变更 |
| 🟡 低 | 死锁（并发下单锁多支酒） | 两个订单以相反顺序锁酒品 | 统一按 `wines.id ASC` 排序后加锁；store 层对 `DeadlockDetected` 做 1 次重试 |
| 🟡 低 | 长连接被 MySQL `wait_timeout` 断开 | 服务空闲 8 小时 | `pool_pre_ping=True` + `pool_recycle=3600` |
| 🟡 低 | 首页/购物车的 `wine_index` 错位 BUG 被误认为是迁移引入的 | 有酒品被下架后测试 | §0.4 P4 已白纸黑字记录为**既有 BUG**，迁移前先在 JSON 模式复现留证 |

### 10.2 ⚠️ 待主理人 / 用户拍板（5 项）

| # | 问题 | 我的建议 | 影响面 |
|---|------|----------|--------|
| **Q1** | **MariaDB 还是 MySQL？** 本机都没装，安装可能需要管理员权限。 | 建议 **MariaDB 11.4 LTS**（更轻、开源纯粹、Windows MSI 顺滑）。若无管理员权限，先用 **SQLite** 把 T02-T05 全部跑通（代码零差异），装库后切 `DATABASE_URL` 即可。 | T01 能否开工 |
| **Q2** | **`_bak/orders.json` 里有明显的编码乱码脏数据**（`"customer": "%D1%E9֤%BF%CD"`、`"mode": "ƿ"`）。迁移时怎么处理？ | 建议 **原样迁入**（保真优先），只在迁移报告里列出告警清单，由用户人工决定是否清理。**不要在迁移脚本里做"聪明的"自动修复**——那是功能变更。 | 迁移脚本清洗策略 |
| **Q3** | **是否要保留 JSON 文件的"影子写入"**（MySQL 模式下同时写 JSON 作为热备）？ | **建议不要**。双写会重新引入 JSON 的并发问题，且两边不一致时无法判定谁是真相。回退靠 `mysqldump` + 源文件归档已经足够。 | store 层复杂度 |
| **Q4** | **`_accounts.json` 里 10 个客户的密码是明文 `123456`**，且文件在项目根目录。是否纳入本轮处理？ | 这是**安全问题不是存储问题**，建议**不纳入本轮**（严守"功能不变"），但单独立一个安全工单：删除该文件 / 加入 `.gitignore` / 强制改密。请用户确认是否接受本轮暂不处理。 | 范围边界 |
| **Q5** | **§0.4 P4 的 `wine_index` 错位 BUG**（下架商品后首页/购物车 index 与后端错位）——本轮修不修？ | 建议**本轮不修**（会改变 URL 语义、打穿"零功能变更"约束），但**必须写进交付报告**并单独立工单。已在 §9.2 ADR-4 中把 `wines.id` 预埋好，将来修复几乎零迁移成本。 | 是否扩大范围 |

---

## 附：交付检查清单（工程师自检用）

- [ ] `schema.sql` 可在空库上一次执行成功，`SHOW TABLES` = 10 张
- [ ] `python -c "import db; print(db.ping())"` → True
- [ ] `pytest tests/test_dto.py` → 全绿（`_bak` 真实样本 round-trip 全等）
- [ ] `STORAGE_MODE=json` 与 `STORAGE_MODE=mysql` 下 `store.load_*()` 输出深度相等
- [ ] `json_to_mysql.py --commit` 连跑 3 次，`verify_migration.py` 每次全 PASS（幂等）
- [ ] `app.py` 中 **`json.load` / `json.dump` / `open(` 的出现次数为 0**（除模板序列化用的 `json.dumps`）
- [ ] `_qa_walkthrough.py` 在 §8.1 的 5 个场景下均 **66/66 PASS，0 ISSUES**
- [ ] `_concurrency_test.py` 的 C1/C2/C3 三场景在 MySQL 模式全 PASS，并留有 JSON 模式的失败对照日志
- [ ] `.env` 已加入 `.gitignore`，仓库中无明文数据库密码
- [ ] 交付报告中列明：既有 BUG 清单（P4）、脏数据告警清单（Q2）、安全遗留（Q4）
