# 系统设计 · 双端确认草稿「归属 + 越权」改造（方案 A：一人一账号）

- 设计人：高见远（架构师）
- 输入：许清楚 PRD（方案 A 已采纳，P0-1 ~ P0-7）
- 范围：`/sale/drafts` 草稿链路补 `staff_id` 维度 + 服务端越权校验；P1 账号 CRUD 仅设计、可选实现
- 原则：**安全优先、校验下沉 store、双后端一份规则、路由零业务逻辑**

---

## 1. 实现方案与选型

### 1.1 结论：不引入任何新框架/新依赖

沿用 `Flask + Jinja2 + 原生 CSS + store 双后端`。本次是**权限维度补齐**，不是架构升级，任何新框架（Flask-Login / Flask-Principal / Casbin）都会把「一个老板 + 几个业务员」的小系统复杂化，且会与现有 `session["admin"] / session["delivery"] / session["staff_id"]` 三元身份产生两套真相。

### 1.2 核心技术难点与对策

| 难点 | 风险 | 对策 |
|---|---|---|
| D1 双后端行为漂移 | `json` 用 Python `==`，`db` 用 SQL `=`；`staff_id IS NULL` 时 SQL 恒 false、Python `None == None` 为 True → 同一用例两模式结论相反 | **把权限判定抽成 `store/dto.py` 的纯函数**，两后端都「先取行 → 转成 Python 值 → 调同一个函数」。**禁止**在 SQL `WHERE` 里做权限判等 |
| D2 越权校验写在路由 = 形同虚设 | 直接敲 URL `/sale/draft/9/confirm` 可绕过模板层按钮隐藏 | 校验**下沉到两个 backend 的写函数内部**，路由只负责「取身份 + 透传 + 渲染提示」 |
| D3 历史 `staff_id=None` 草稿 | 业务员端一旦按 `== sid` 过滤，`None` 草稿会漏进 admin 组或全都不可见，行为不确定 | 显式三态语义（见 §7.1）+ `can_actor_touch_draft()` 对 `None` **一律拒绝 delivery** |
| D4 签名变更打死旧调用 | `reject_sale_draft` 现无 role 入参，加参后 QA 脚本会静默走「未知身份」 | 新增参数一律带默认值（向后**语法**兼容），但语义上 `actor_role=None → 拒绝`（**安全默认**），并在 T04 强制更新全部调用点 |
| D5 草稿归属必填 vs 现状可空 | 表单 `required` 只在浏览器端，curl 可直接 POST 空值 | `create_sale_draft` 在 store 层做「非空 + 必须命中有效业务员 id」二次校验，抛 `BizError` |

### 1.3 分层（新增一层「策略内核」）

```
路由层  app.py                 只做：取 session 身份 → 透传 → 渲染
  ↓
门面层  store/__init__.py      只做：签名声明 + 分发（无逻辑）
  ↓
后端层  json_backend / db_backend   事务/IO + 调用策略内核
  ↓
策略层  store/dto.py（新增纯函数）   ★ 权限规则唯一真相，无 IO、无 ORM、两后端共用
```

> 把规则放进 `dto.py` 的理由：该模块已被 `json_backend` 与 `db_backend` 同时 import（两者均 `from .dto import DT_FMT, BizError`），零新增依赖边，且天然满足 P0-6「双后端行为一致」。

### 1.4 `staff_id` 如何写入草稿

`models.SaleDraft.staff_id` 列**已存在**（`Integer, nullable=True`），`dto.sale_draft_to_dict/apply_sale_draft` 也**已包含**该字段，`create_sale_draft(..., staff_id, ...)` 入参**已存在**。所以本次**不需要建表/迁移**，只需要收紧写入语义：

| 发起方 | staff_id 来源 | 校验点 |
|---|---|---|
| `delivery` 业务员 | **强制** `session["staff_id"]`，**永不读表单** | 路由层（app.py）负责取值；store 层再校验非空有效 |
| `admin` 老板 | 表单 `staff_id`（下拉必选） | 模板 `required`（体验）+ 路由 `type=int`（类型）+ **store `assert_draft_staff_id()`（真校验）** |

---

## 2. 文件列表（相对路径）

### 2.1 P0 必改（本迭代）

| # | 文件 | 类型 | 改动摘要 |
|---|---|---|---|
| F1 | `store/dto.py` | 改（**只新增**，不动既有函数） | 新增 `DRAFT_DENY_MSG`、`can_actor_touch_draft()`、`assert_draft_staff_id()`、`is_unassigned_draft()` |
| F2 | `store/json_backend.py` | 改 | `create/confirm/reject/cancel_sale_draft` 4 函数 + `_active_staff_ids()` |
| F3 | `store/db_backend.py` | 改 | 同 F2 的 4 函数 + `_active_staff_ids()`（取行后 Python 判定） |
| F4 | `store/__init__.py` | 改 | 3 个写 API 门面签名 + docstring；`create_sale_draft` 语义说明 |
| F5 | `app.py`（643–759 草稿段） | 改 | 新增 `_actor_staff_id()`；`sale_draft_new` / `sale_drafts` / `confirm` / `reject` / `cancel` 改造；**新增** `/sale/draft/<int:did>/assign` |
| F6 | `templates/sale_drafts.html` | 改 | 分组渲染（老板多一组「未分配」）、归属展示、指派表单、按钮可见性 |
| F7 | `templates/sale_draft_form.html` | 改 | admin 分支下拉必填提示 + 报错回显时保留已选业务员 |
| F8 | `config.py` | 改 | **删除** 第 9 行 `DELIVERY_PASS`（P0-7） |
| F9 | `.env.example` | 改 | **删除** 第 40 行 `DELIVERY_PASS=666666`（P0-7） |
| F10 | `_qa_saledraft_test.py` | 改 | 旧调用补 `actor_role/actor_staff_id`（否则按安全默认全 False） |
| F11 | `_qa_saledraft_ownership.py` | **新增** | 越权 + 归属 + None 兜底用例，`STORAGE_MODE=json|db` 各跑一遍（P0-6） |

### 2.2 P1 相关（本迭代可只设计，不实现）

| # | 文件 | 类型 | 改动摘要 |
|---|---|---|---|
| F12 | `models.py` | 改 | `Staff` 增 `active = Column(Boolean/Integer, nullable=False, default=1)` |
| F13 | `migrate_to_db.py` | 改 | 迁移时补 `active` 默认 1；老库需 `ALTER TABLE staff ADD COLUMN active` |
| F14 | `store/dto.py` | 改 | `staff_to_dict/apply_staff` 增 `active`、`username`（**绝不输出 `pw_hash` 给模板**） |
| F15 | `store/json_backend.py` / `store/db_backend.py` / `store/__init__.py` | 改 | `add_staff/update_staff` 扩参：`username, pw_hash, active`；新增 `set_staff_password/toggle_staff` |
| F16 | `app.py`（1033–1089 staff 段） | 改 | 改为调 store API；增账号/改密/停用 |
| F17 | `templates/admin_staff_edit.html` / `admin_staff.html` | 改 | 用户名、初始密码、启用开关 |

> **db.py 是否要改？** 不需要。`db.create_all()` 从 ORM 元数据建表，P0 不加列；P1 加 `active` 后，**新库自动生效，老库（`wine_shop.db` 已存在）必须走 F13 的 ALTER**——这是 P1 唯一的迁移动作。

### 2.3 明确「不改」

`db.py`（P0）、`models.py`（P0，`SaleDraft.staff_id` 已在）、`static/style.css`（沿用 `.badge/.deliver-card/.tabs` 既有类）、`templates/base.html`、其余全部业务路由。

---

## 3. 数据结构与接口

### 3.1 `SaleDraft` dict 字段（store 层唯一对外形状，**不含新增列**）

| 字段 | 类型 | 本次语义变化 |
|---|---|---|
| `id` | int | — |
| `wine_index` / `wine_name` / `qty` | int/str/int | — |
| `customer_*` | str | — |
| **`staff_id`** | **int \| None** | ★ 由「可空的业绩标签」升级为「**归属 + 可见域 + 操作权**三合一主键维度」。新建草稿**必为有效 int**；`None` 仅可能出现在历史行 |
| `initiator_role` | `"admin"` \| `"delivery"` | 仍只表示「谁发起」，**不再单独决定谁能操作** |
| `initiator_name` / `confirmed_by` / `rejected_by` | str | **仅展示**，严禁参与权限判定 |
| `status` | `pending`/`confirmed`/`rejected`/`cancelled` | — |
| `created_at` / `confirmed_at` / `rejected_at` | str(DT_FMT) | — |
| `customer_id` / `order_id` | int \| None | — |

### 3.2 新增策略内核（`store/dto.py`）

```python
#: 写操作被拒绝时的统一提示（不泄漏「这单属于谁」）
DRAFT_DENY_MSG = "该登记无法由当前账号操作（可能已处理，或不属于你）"


def can_actor_touch_draft(draft_staff_id, actor_role, actor_staff_id):
    """判断 actor 能否对该草稿执行写操作（confirm / reject / cancel / assign）。

    纯函数：无 IO、无 ORM、无 session —— json 与 db 后端共用同一份规则，
    这是「双存储后端行为一致（P0-6）」的唯一保证点。

    Args:
        draft_staff_id: 草稿归属业务员 id（int 或 None）。
        actor_role: "admin" | "delivery"；其他值（含 None）一律视为未知身份。
        actor_staff_id: 操作者业务员 id（老板为 None）。

    Returns:
        bool: True 放行；False 拒绝（调用方必须**零副作用**返回 False）。
    """
    if actor_role == "admin":
        return True
    if actor_role != "delivery":
        return False                     # 未知身份 → 安全默认拒绝
    if draft_staff_id is None or actor_staff_id is None:
        return False                     # 未分配草稿 / 会话缺 staff_id → 拒绝
    return int(draft_staff_id) == int(actor_staff_id)


def assert_draft_staff_id(staff_id, valid_staff_ids):
    """创建/指派草稿时校验归属业务员（必填 + 必须有效）。

    Returns:
        int: 归一化后的 staff_id。

    Raises:
        BizError: 为空 → "必须指定经手业务员"；不在有效集合 → "经手业务员不存在或已停用"。
    """


def is_unassigned_draft(draft_staff_id):
    """是否为历史未分配草稿（老板端标「未分配」并提供指派入口）。"""
    return draft_staff_id is None
```

### 3.3 store 写 API 新签名与返回语义

| API | 现签名 | **新签名** | 语法兼容 |
|---|---|---|---|
| `create_sale_draft` | `(wine_index, qty, customer_info, staff_id, initiator_role, initiator_name)` | **签名不变**，`staff_id` 语义改为「必填有效」，非法抛 `BizError` | ✅ |
| `confirm_sale_draft` | `(draft_id, confirmer_role, confirmer_name)` | `(draft_id, actor_role, actor_name, actor_staff_id=None)` | ✅ |
| `reject_sale_draft` | `(draft_id, rejecter_name, reason)` | `(draft_id, actor_name, reason, actor_role=None, actor_staff_id=None)` | ✅（前 3 位不动） |
| `cancel_sale_draft` | `(draft_id, initiator_role)` | `(draft_id, actor_role, actor_staff_id=None)` | ✅ |
| `assign_sale_draft`（**新增**，P0-4） | — | `(draft_id, staff_id, actor_role)` | 新 API |

**返回语义（三者统一，必须严格遵守）**

| 返回 | 含义 | 副作用 |
|---|---|---|
| `dict`（confirm） / `True`（reject/cancel/assign） | 成功 | 有（confirm 才写账面） |
| `False` | 拒绝：草稿不存在 / 状态非 `pending` / 角色不匹配 / **越权（staff_id 不符）** / 未知身份 | **零副作用、零异常、零栈** |
| `raise BizError` | **仅**业务校验失败（库存不足、数量非法、归属业务员非法） | 无 |

> ⚠️ 权限拒绝**绝不用 `BizError`**：`BizError.message` 会直接回显给用户，用于权限会泄漏「这单存在且属于别人」。统一用 `False` + `DRAFT_DENY_MSG`。

### 3.4 两后端内部判定顺序（**必须一致**）

```
1) 取草稿行（db: SELECT ... WHERE id=:id FOR UPDATE；json: 从整表列表 next() 命中）
2) 不存在 or status != "pending"                    → return False
3) 角色规则：
     confirm: draft.initiator_role == actor_role     → return False（双端复核，既有语义不变）
     cancel : draft.initiator_role != actor_role     → return False（仅发起方可撤回，既有语义不变）
     reject : 本次不新增角色对等校验（见 §9 Q2）
4) can_actor_touch_draft(draft.staff_id, actor_role, actor_staff_id) 为 False → return False   ★ 本次新增
5) 业务校验（库存等）→ 不通过 raise BizError
6) 生效写入
```

### 3.5 有效业务员集合（两后端各自实现，语义相同）

```python
def _active_staff_ids():
    """当前可承接业绩的业务员 id 集合。

    P0：等价于 {s["id"] for s in load_staff()}（尚无 active 字段）。
    P1：落地 Staff.active 后，仅在此函数内部加 `and s.get("active", 1)`，
        调用方（create/assign）零改动 —— 这是为 P1 预留的唯一收敛点。
    """
```

### 3.6 类图

见 `docs/class-diagram-saledraft-ownership.mermaid`。

```mermaid
classDiagram
    class Routes_app_py {
        +_sale_draft_role() str|None
        +_actor_staff_id() int|None
        +_delivery_name() str
        +sale_draft_new(index)
        +sale_drafts()
        +sale_draft_confirm(did)
        +sale_draft_reject(did)
        +sale_draft_cancel(did)
        +sale_draft_assign(did)
    }
    class StoreFacade {
        +create_sale_draft(wine_index, qty, customer_info, staff_id, initiator_role, initiator_name) dict
        +confirm_sale_draft(draft_id, actor_role, actor_name, actor_staff_id) dict|False
        +reject_sale_draft(draft_id, actor_name, reason, actor_role, actor_staff_id) bool
        +cancel_sale_draft(draft_id, actor_role, actor_staff_id) bool
        +assign_sale_draft(draft_id, staff_id, actor_role) bool
        -_backend() module
    }
    class JsonBackend {
        -_active_staff_ids() set
        +create_sale_draft(...) dict
        +confirm_sale_draft(...) dict|False
        +reject_sale_draft(...) bool
        +cancel_sale_draft(...) bool
        +assign_sale_draft(...) bool
    }
    class DbBackend {
        -_active_staff_ids() set
        +create_sale_draft(...) dict
        +confirm_sale_draft(...) dict|False
        +reject_sale_draft(...) bool
        +cancel_sale_draft(...) bool
        +assign_sale_draft(...) bool
    }
    class DraftGuard_dto {
        +DRAFT_DENY_MSG str
        +can_actor_touch_draft(draft_staff_id, actor_role, actor_staff_id) bool
        +assert_draft_staff_id(staff_id, valid_staff_ids) int
        +is_unassigned_draft(draft_staff_id) bool
    }
    class SaleDraftDict {
        +int id
        +int wine_index
        +str wine_name
        +int qty
        +str customer_name
        +str customer_phone
        +int|None staff_id
        +str initiator_role
        +str initiator_name
        +str status
        +str created_at
        +int|None order_id
    }
    class SaleDraft_ORM {
        +Integer id
        +Integer staff_id
        +String initiator_role
        +String status
    }
    class Staff {
        +int id
        +str name
        +str username
        +str pw_hash
        +bool active
    }

    Routes_app_py --> StoreFacade : 只透传 session 身份
    StoreFacade --> JsonBackend : STORAGE_MODE=json
    StoreFacade --> DbBackend : STORAGE_MODE=db
    JsonBackend ..> DraftGuard_dto : 共用同一份规则
    DbBackend ..> DraftGuard_dto : 共用同一份规则
    JsonBackend --> SaleDraftDict : 直接读写 sale_drafts.json
    DbBackend --> SaleDraft_ORM : ORM 行
    DbBackend ..> SaleDraftDict : sale_draft_to_dict() 出口转 dict
    SaleDraftDict --> Staff : staff_id（弱引用，无 FK，可悬空）
```

---

## 4. 程序调用流程

### 4.1 草稿确认（含越权拦截）

完整时序见 `docs/sequence-diagram-saledraft-ownership.mermaid`。

```mermaid
sequenceDiagram
    autonumber
    participant U as 业务员浏览器
    participant R as app.py sale_draft_confirm
    participant F as store 门面
    participant B as json_backend / db_backend
    participant G as dto.can_actor_touch_draft
    participant D as 数据(JSON 文件 / 关系库)

    U->>R: GET /sale/draft/12/confirm
    R->>R: role = _sale_draft_role()（session）
    R->>R: sid = _actor_staff_id()（delivery→session["staff_id"]；admin→None）
    alt 未登录
        R-->>U: 302 /admin/login
    else delivery 会话缺 staff_id
        R->>R: session.clear()
        R-->>U: 302 /admin/login?t=delivery
    end
    R->>F: confirm_sale_draft(12, role, name, actor_staff_id=sid)
    F->>B: 同名同参透传（门面无逻辑）
    B->>D: 取草稿（db: SELECT ... FOR UPDATE）
    D-->>B: draft 行
    alt 不存在 / status != pending
        B-->>F: False
    else initiator_role == actor_role
        B-->>F: False（需对方复核）
    else
        B->>G: can_actor_touch_draft(draft.staff_id, role, sid)
        alt 越权 / 未分配 / 身份未知
            G-->>B: False
            B-->>F: False（零副作用，不抛栈）
        else 放行
            G-->>B: True
            B->>D: 库存校验（不足 → raise BizError）
            B->>D: 关联/新建客户（按手机号）
            B->>D: 写 orders（已完成/已结清，staff_id=draft.staff_id）
            B->>D: 写 sales（进报表，staff_id=draft.staff_id）
            B->>D: 扣库存
            B->>D: 草稿置 confirmed + confirmed_by/at + customer_id/order_id
            B-->>F: {order_id, customer_id, customer_created, temp_password}
        end
    end
    F-->>R: dict | False
    alt False
        R-->>U: 302 /sale/drafts?notice=DRAFT_DENY_MSG
    else dict
        R-->>U: 302 /sale/drafts?notice=已确认，已扣库存并计入报表
    end
```

### 4.2 草稿列表分组（P0-1）

```
role = _sale_draft_role(); sid = _actor_staff_id(); drafts = load_sale_drafts()

if role == "delivery":
    mine            = [d for d in drafts if d.get("staff_id") == sid]   # sid 必非 None
    pending_for_me  = [d for d in mine if d["status"]=="pending" and d["initiator_role"]=="admin"]
    mine_pending    = [d for d in mine if d["status"]=="pending" and d["initiator_role"]=="delivery"]
    history         = [d for d in mine if d["status"]!="pending"]
    unassigned      = []                                                 # 业务员永不可见
else:  # admin，全量视角不变
    pending_for_me  = [d for d in drafts if d["status"]=="pending" and d["initiator_role"]=="delivery"]
    mine_pending    = [d for d in drafts if d["status"]=="pending" and d["initiator_role"]=="admin"]
    history         = [d for d in drafts if d["status"]!="pending"]
    unassigned      = [d for d in drafts if d.get("staff_id") is None]   # 新分组，可指派
```

> ⚠️ `d.get("staff_id") == sid`：`sid` 在 delivery 分支**保证非 None**（缺失即 `session.clear()` 踢回登录），因此不会出现 `None == None` 把未分配草稿误纳入的情况。这是 P0-4 在路由层的兜底，与 store 层的 `can_actor_touch_draft` 形成双保险。

### 4.3 老板发起草稿（P0-3）

```
POST /admin/wine/<index>/sell
  role == "admin" → staff_id = request.form.get("staff_id", type=int)   # 缺失/非数字 → None
  store.create_sale_draft(index, qty, info, staff_id, "admin", "老板")
      └─ backend: assert_draft_staff_id(staff_id, _active_staff_ids())
             None      → BizError("必须指定经手业务员")
             无效 id   → BizError("经手业务员不存在或已停用")
  BizError → 原页回显 error，且 select 保留用户已选值
```

### 4.4 老板指派未分配草稿（P0-4）

```
POST /sale/draft/<did>/assign  (仅 session["admin"])
  → store.assign_sale_draft(did, form.staff_id, actor_role="admin")
      backend: 取行 → status 必须 pending → assert_draft_staff_id() → 写 staff_id → True
  非 admin 访问 → 直接 302 /admin/login（路由拦）+ store 侧 actor_role!="admin" 返回 False（双保险）
```

---

## 5. 依赖包

**本次无任何新增第三方依赖。** `requirements.txt` 不改。

| 已有依赖 | 用途 | 是否涉及 |
|---|---|---|
| Flask | 路由 / session | 沿用 |
| Jinja2 | 模板 | 沿用 |
| Werkzeug (`check_password_hash`) | 业务员登录 | 沿用（P1 建账号时用 `generate_password_hash`） |
| SQLAlchemy | db 后端 | 沿用（P0 不加列，无迁移） |
| requests | QA 脚本 / Kimi | 沿用 |

---

## 6. 任务列表（有序、含依赖）

> 顺序即实现顺序：**先立规则内核 → 再下沉 store → 再改路由模板 → 再加固清理与双模式 QA → 最后 P1**。
> T02 完成即已堵住 URL 直敲越权（安全目标达成），T03 之后才是完整体验。

### T01 · 策略内核与接口契约（基础设施）— P0

| 项 | 内容 |
|---|---|
| 文件 | `store/dto.py`（只新增，不动既有）、`store/__init__.py`（仅签名+docstring）、`docs/system_design_saledraft_ownership.md`（本文档随任务入库） |
| 依赖 | 无 |
| 覆盖需求 | P0-2 规则、P0-6 一致性基础 |

改什么：
1. `store/dto.py` 新增：`DRAFT_DENY_MSG`、`can_actor_touch_draft()`、`assert_draft_staff_id()`、`is_unassigned_draft()`（实现见 §3.2，**纯函数，不 import 任何 IO/ORM 模块**）。
2. `store/__init__.py`：把 `confirm_sale_draft / reject_sale_draft / cancel_sale_draft` 改成 §3.3 新签名并透传；新增 `assign_sale_draft` 门面；`__all__` 追加 `assign_sale_draft`；`create_sale_draft` docstring 把 `staff_id` 从「可为 None」改为「必填有效，否则 BizError」。
3. 门面层**只透传，禁止写任何 if**。

验收：`python -c "from store.dto import can_actor_touch_draft as f; print(f(None,'delivery',None), f(None,'admin',None), f(3,'delivery',3), f(3,'delivery',4))"` → `False True True False`。

---

### T02 · store 双后端落地越权校验与归属必填（安全核心）— P0

| 项 | 内容 |
|---|---|
| 文件 | `store/json_backend.py`、`store/db_backend.py`、`store/__init__.py`（核对透传） |
| 依赖 | **T01** |
| 覆盖需求 | **P0-2**、P0-3（服务端）、P0-4（store 侧拒绝）、P0-6 |

改什么（两个后端**逐条对齐**）：

| 函数 | json_backend（行号参考） | db_backend（行号参考） | 改动 |
|---|---|---|---|
| `_active_staff_ids()` | 新增 | 新增 | §3.5；db 侧 `select(models.Staff.id)` |
| `create_sale_draft` | L407 | L757 | 入参 `staff_id` 先 `assert_draft_staff_id(staff_id, _active_staff_ids())` 归一化，再落库 |
| `confirm_sale_draft` | L468 | L821 | 签名加 `actor_staff_id=None`；形参 `confirmer_role/name` 更名 `actor_role/actor_name`；在「角色不同」判定**之后**插入 guard，不过则 `return False` |
| `reject_sale_draft` | L590 | L944 | 签名加 `actor_role=None, actor_staff_id=None`；json 侧现为 for 循环命中即改，**必须改成「先命中取出 → 判 guard → 再改」**，避免部分写入 |
| `cancel_sale_draft` | L616 | L971 | 签名加 `actor_staff_id=None`；在既有 `initiator_role` 判定后插入 guard |
| `assign_sale_draft`（新增） | 新增 | 新增 | `actor_role != "admin" → False`；行不存在/非 pending → False；`assert_draft_staff_id` → 写入 → True |

db 后端**红线**：
- 权限判定**只能**用 `can_actor_touch_draft(draft.staff_id, ...)`（Python 层）；**禁止**写 `.where(models.SaleDraft.staff_id == actor_staff_id)`——`NULL = x` 恒 false 会与 json 后端行为漂移。
- 继续保持 `with_for_update()` 取行；`return False` 分支**不得**产生任何 `session.add/flush` 副作用。
- 出口仍走 `sale_draft_to_dict()`，**绝不返回 ORM 实体**。

验收：不启 Flask，直接 `import store` 分别在 `STORAGE_MODE=json` / `db` 下调 4 个 API，越权入参一律得到 `False` 且数据文件/库 `mtime`、行内容不变。

---

### T03 · 路由与模板：身份过滤 / 归属必填 / 未分配指派 — P0

| 项 | 内容 |
|---|---|
| 文件 | `app.py`（643–759 草稿段）、`templates/sale_drafts.html`、`templates/sale_draft_form.html` |
| 依赖 | **T01、T02** |
| 覆盖需求 | **P0-1、P0-3、P0-4、P0-5** |

改什么：
1. `app.py` 新增 `_actor_staff_id()`：
   ```python
   def _actor_staff_id():
       """当前操作者的业务员 id：老板恒为 None，业务员取 session["staff_id"]。
       唯一来源是登录认证写入的 session，**绝不接受任何请求参数覆盖**（P0-5）。"""
       return session.get("staff_id") if session.get("delivery") else None
   ```
2. 新增 `_require_delivery_identity()`：delivery 会话缺 `staff_id` → `session.clear()` + 302 `/admin/login?t=delivery`（复刻 `delivery_orders` L919-924 现有姿势，草稿链路统一使用）。
3. `sale_drafts()`：按 §4.2 分组；`admin` 多传 `unassigned` 与 `staff`（供指派下拉）；`deny_msg` 从 `store.dto.DRAFT_DENY_MSG` 注入。
4. `sale_draft_confirm/reject/cancel`：先 `role = _sale_draft_role()`；delivery 走身份兜底；调用时透传 `actor_role` + `actor_staff_id`；`False` 一律回显 `DRAFT_DENY_MSG`（三处提示语统一）。
5. `sale_draft_new()`：`admin` 分支 `staff_id` 不再放行空值（交给 store 抛 `BizError` 后回显）；`delivery` 分支强制 `session["staff_id"]`，**删除任何从表单取 staff_id 的可能**。
6. **新增** `@app.route("/sale/draft/<int:did>/assign", methods=["POST"])`：仅 `session["admin"]`，调 `store.assign_sale_draft`。
7. `templates/sale_drafts.html`：
   - 标题按角色区分：业务员「待我确认 / 我登记的 / 我的历史」；老板「待我确认 / 我登记的 / 未分配（N）/ 历史」。
   - 每张卡片增「归属：{{ staff_map[d.staff_id].name if d.staff_id else '未分配' }}」，未分配用 `.badge badge-out` 标红。
   - 未分配分组内嵌 `POST /sale/draft/{{d.id}}/assign` 的 select+按钮（沿用 `.field`/`.btn-gold`）。
   - 业务员端**不渲染**未分配分组与指派入口（模板隐藏是体验，真拦截在 store）。
8. `templates/sale_draft_form.html`：`role=='admin'` 时下拉加「必选」文案；报错重渲染时 `{% if s.id == sel_staff_id %}selected{% endif %}` 保留选中（`sel_staff_id` 由路由回传）。

验收：业务员 A 用 curl 直敲属于 B 的 `/sale/draft/<id>/confirm|reject|cancel` → 302 回列表且账面零变化；老板视图三组数量与改造前一致 + 多出未分配组。

---

### T04 · 会话加固、共享密码清理、双后端一致性 QA — P0

| 项 | 内容 |
|---|---|
| 文件 | `config.py`、`.env.example`、`_qa_saledraft_test.py`、**新增** `_qa_saledraft_ownership.py` |
| 依赖 | **T02、T03** |
| 覆盖需求 | **P0-5、P0-6、P0-7** |

改什么：
1. `config.py` 删除 L9 `DELIVERY_PASS = ...`；`.env.example` 删除 L40 `DELIVERY_PASS=666666`。全库 `grep -rn DELIVERY_PASS` 必须**零命中**（当前仅这 2 处，`app.py` 已无引用）。
2. `_qa_saledraft_test.py`：L69/73/92/100/102/108/109 的调用补齐 `actor_role/actor_staff_id`；`create_sale_draft` 的 `staff_id` 补有效值（原用例若传 None 现在会抛 `BizError`，属预期）。
3. 新增 `_qa_saledraft_ownership.py`，**同一套用例函数**在 `STORAGE_MODE=json` 与 `db` 各跑一遍并比对结论：

| 用例 | 期望 |
|---|---|
| C1 delivery A 确认属于 B 的草稿 | `False`，库存/sales/orders 全部不变 |
| C2 delivery A 驳回属于 B 的草稿 | `False`，草稿 status 仍 pending |
| C3 delivery A 撤回属于 B 的草稿 | `False` |
| C4 delivery A 操作 `staff_id=None` 历史草稿（confirm/reject/cancel） | 全 `False` |
| C5 admin 操作 `staff_id=None` 历史草稿 | 放行（confirm 成功 / assign 成功） |
| C6 delivery A 操作属于自己的草稿 | 正常成功 |
| C7 `create_sale_draft(staff_id=None)` | 抛 `BizError` |
| C8 `create_sale_draft(staff_id=999999)` | 抛 `BizError` |
| C9 `actor_role=None`（未知身份）调三个写 API | 全 `False` |
| C10 `session["staff_id"]` 不受任何 query/form 参数影响 | Web 层探针：带 `?staff_id=2` 请求后 `/delivery/orders` 仍只出 A 的单 |
| C11 双模式结论一致 | C1~C9 在 json/db 两轮结果**逐条相等** |

验收：`STORAGE_MODE=json python _qa_saledraft_ownership.py` 与 `STORAGE_MODE=db python _qa_saledraft_ownership.py` 双绿；`_qa_saledraft_test.py`、`_qa_edward_attack_delivery_select.py`、`qa_e2e_check.py` 无回归。

---

### T05 · P1 业务员账号 CRUD（本迭代可选实现）— P1

| 项 | 内容 |
|---|---|
| 文件 | `models.py`、`migrate_to_db.py`、`store/dto.py`、`store/json_backend.py`、`store/db_backend.py`、`store/__init__.py`、`app.py`（1033–1089）、`templates/admin_staff_edit.html`、`templates/admin_staff.html` |
| 依赖 | **T01**（仅需 `_active_staff_ids` 收敛点；与 T02/T03 可并行） |
| 覆盖需求 | P1 账号 CRUD、停用 |

改什么：
1. `models.py` `Staff` 增 `active`（默认 1）；`migrate_to_db.py` 补默认值 + 老库 `ALTER TABLE staff ADD COLUMN active INTEGER NOT NULL DEFAULT 1`。
2. `store/dto.py` `staff_to_dict/apply_staff` 增 `username`、`active`；**`pw_hash` 不进模板上下文**。
3. 两后端 `add_staff/update_staff` 扩参 `username=None, pw_hash=None, active=1`；新增 `set_staff_password(sid, pw_hash)`、`toggle_staff(sid, active)`；`username` 唯一性校验下沉 store（db 侧已有 `uk_staff_username`，json 侧需手写查重，两边统一抛 `BizError("用户名已被占用")`）。
4. `app.py` staff 三个路由由「整表读写」改为调 store API；新增改密/停用入口。
5. **停用后**：`_active_staff_ids()` 内部加 `active` 过滤即自动生效（新草稿不能再指给停用账号）；登录分支需加 `and s.get("active", 1)`，否则停用账号仍可登录（**必须同时改，否则停用是假的**）。
6. 模板：`admin_staff.html` 增状态列，`admin_staff_edit.html` 增用户名/初始密码/启用开关。

验收：新建账号可登录并只见自己数据；停用后无法登录、不出现在归属下拉；已有历史数据不受影响。

---

### 6.1 任务依赖图

```mermaid
graph TD
    T01["T01 策略内核 + 接口契约<br/>dto.py / store/__init__.py<br/>P0"] --> T02["T02 双后端越权校验 + 归属必填<br/>json_backend / db_backend<br/>P0 · 安全核心"]
    T02 --> T03["T03 路由与模板<br/>app.py / sale_drafts.html / sale_draft_form.html<br/>P0"]
    T02 --> T04["T04 加固清理 + 双模式 QA<br/>config.py / .env.example / _qa_*<br/>P0"]
    T03 --> T04
    T01 -.可并行.-> T05["T05 业务员账号 CRUD<br/>models / store / app / templates<br/>P1 可选"]
```

---

## 7. 共享知识（跨文件约定，工程师必读）

### 7.1 `staff_id` 三态语义（全系统统一）

| 取值 | 含义 | 业务员可见/可操作 | 老板 |
|---|---|---|---|
| 有效 `int` | 归属该业务员（业绩 + 可见域 + 操作权） | 仅 `== 自己` 可见可操作 | 全可见可操作 |
| `None` | **未分配**（仅历史遗留） | **不可见、不可操作** | 可见，标「未分配」，可指派 |
| 悬空 `int`（业务员已被物理删除，陷阱 P5） | 归属丢失 | 谁都匹配不上 → 业务员不可见 | 可见，建议标红并可改派 |

### 7.2 判等与 NULL（P0-6 生死线）

- Python 侧统一 `d.get("staff_id") == sid`，且**必须保证 `sid` 非 None**（delivery 会话缺 `staff_id` 一律踢回登录）。
- SQL 侧**禁止**用 `WHERE staff_id = :sid` 做权限判定（`NULL = x` 恒 false，与 Python `None == None` 为 True 语义相反）。统一「取行 → 转 Python → 调 `can_actor_touch_draft`」。
- 新增任何草稿相关查询时，同一条规则只允许存在于 `store/dto.py` 一处。

### 7.3 分层红线

1. **store 层只返回普通 dict**，绝不返回 ORM 实体（db 侧出口一律 `sale_draft_to_dict`）。
2. **一切校验下沉 store**；路由只做「取 session 身份 + 透传 + 渲染」，模板隐藏按钮只是体验，不构成安全边界。
3. **门面 `store/__init__.py` 不写业务 if**，只声明签名与分发。
4. `session["staff_id"]` **唯一写入点**是 `admin_login` 的 delivery 分支（`app.py` L286-289）；任何 query/form/header 都不得改写它（P0-5）。
5. `initiator_name / confirmed_by / rejected_by` **只用于展示**，严禁参与权限判定（可伪造、可重名）。

### 7.4 错误与提示

- 权限拒绝 → 返回 `False`，路由统一回显 `store.dto.DRAFT_DENY_MSG`，**不区分**「不存在 / 已处理 / 不属于你」，避免存在性泄漏。
- 业务校验失败 → `raise BizError(msg, 400)`，路由回显 `e.message`（库存不足、必须指定业务员等）。
- 拒绝分支必须**零副作用**：json 后端不得 `save_*`，db 后端不得 `flush` 变更。

### 7.5 UI 约定

沿用 `static/style.css`：酒红 `#7A1F2B` / 金箔 `#C9A24B` / 米白 `#FAF7F2`；草稿页继续 `extends base.html` + topbar；分组标题沿用现有 `h2 font-size:14px`；状态徽标复用 `.badge-pending/.badge-done/.badge-out/.badge-low`；**不引入 bottom-nav**。

---

## 8. 风险与回归清单

| 风险 | 说明 | 缓解 |
|---|---|---|
| R1 旧调用被安全默认打死 | `actor_role=None → False`，未更新的脚本会静默失败 | T04 强制更新 `_qa_saledraft_test.py`；全库 `grep -n "sale_draft("` 逐一核对（当前调用点：`app.py` 4 处、`_qa_saledraft_test.py` 7 处） |
| R2 历史草稿全部 `staff_id=None` | 上线后业务员端「历史」可能瞬间空掉，被误报为 bug | 上线前由老板在「未分配」分组批量指派；发布说明中提前告知 |
| R3 json 后端读-改-写无锁 | 并发确认可能重复写账面 | 既有 `status != pending` 前置拦截已覆盖主路径；本次不扩大范围（DB 模式有 `FOR UPDATE`） |
| R4 `reject` json 侧原为「循环内即改」 | 加 guard 时若仍在循环里改，可能先改后拒 | T02 明确要求改成「先命中取出 → 判定 → 再改 → 再 save」 |
| R5 P1 `active` 老库不迁移 | `wine_shop.db` 已存在，`create_all` 不会补列 → db 模式启动即崩 | T05 必须带 `ALTER TABLE`；且 `active` 给 `NOT NULL DEFAULT 1` |

---

## 9. 待明确事项（需老板拍板）

| # | 问题 | 影响 | 我的建议 |
|---|---|---|---|
| Q1 | PRD Q3：老板发起草稿「未指定业务员」是否真有**店内自营**场景？ | 直接决定 P0-3「必填」是否成立 | 若确有，**不要**用 `None` 表示自营（与历史未分配混淆），应建一个虚拟业务员「店内自营」占一个真实 `staff_id`，规则零特例 |
| Q2 | `reject` 是否同时补「角色对等」（不能驳回自己发起的，撤回请走 cancel）？ | 现状任何角色可驳回任何 pending，属既有行为 | 建议补，但**会改变现有行为**，本设计默认**不改**，请拍板；若拍板补，加在 T02 的 `reject` 第 3 步 |
| Q3 | 老板确认业务员草稿时，能否顺手改归属业务员？ | 影响确认页交互与 `confirm` 签名 | 建议**不做**，走「先指派再确认」两步，保持 confirm 单一职责 |
| Q4 | 历史 `staff_id=None` 且**已 confirmed** 的草稿，老板指派时要不要回填对应 `orders/sales` 的 `staff_id`（业绩追溯）？ | 影响报表历史数据 | 建议本迭代 `assign` **只允许 pending**；已确认的走既有 `/admin/assign` 订单改派（`assign_order` 已能回填流水） |
| Q5 | P1 业务员停用后，其名下 pending 草稿如何处置？ | 可能出现「无人能确认」的僵尸草稿 | 建议：停用不影响历史，pending 草稿自动出现在老板「未分配」视图供改派 |
| Q6 | 未知身份（`actor_role=None`）一律拒绝，是否接受？ | 会打死任何未更新的内部脚本 | 建议接受（安全默认），代价由 T04 一次性消化 |
| Q7 | `draft.staff_id` 指向已删除业务员（悬空 id）时，确认是否放行？ | 与 orders 现状一致性 | 建议放行（与既有 `orders.staff_id` 悬空行为一致），老板端标红提示改派 |
