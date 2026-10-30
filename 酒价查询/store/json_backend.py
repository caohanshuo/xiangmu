# -*- coding: utf-8 -*-
"""JSON 文件后端：原 ``app.py`` L9-109 的读写实现原样搬迁。

**一行业务逻辑都没改**，包括 ``load_orders()`` 的历史兼容补全循环。
它同时承担三个角色：

* ``STORAGE_MODE=json`` 时的生产实现（回退方案）；
* 迁移脚本 ``json_to_mysql.py`` 读取源数据的唯一入口（保证补全逻辑只有一份）；
* 并发对照实验里「会丢数据」的那一边。

B 组细粒度事务 API 在这里是**读-改-写的等价实现**：功能完整，但**不保证并发安全**
（与迁移前现状完全一致）。

库存流水的一致性策略（JSON 模式为「诚实降级」，不做假原子）
------------------------------------------------------------
JSON 后端没有事务，因此「改库存」与「写流水」无法原子化。本模块不假装能做到，
而是用一条**固定写盘顺序**把风险降到可自愈的一侧::

    业务实体(orders / returns / sale_drafts) → sales.json
        → inventory_logs.json → data.json（库存永远最后落盘）

* 若在中途崩溃，产生的偏差是「**有流水记录但库存未变更**」——
  这种偏差可以被盘点（``stocktake``）发现并修正。
* 反之若先落库存后写流水，得到的是「库存变了但没流水」的**静默丢失**，无从察觉。

此外每个 B 组 API 内部都把 ``load_*`` 全部前置、``save_*`` 全部后置，
中间不穿插任何 IO，把不一致窗口压到最小。

⚠️ **原子性只有 DB 模式提供**（``db_backend`` 把库存变更与流水写入圈在
同一个 ``_txn(write=True)`` 里，同 commit / 同 rollback）。
"""
import json
import os
from datetime import datetime

from werkzeug.security import generate_password_hash

from .dto import (CHANGE_TYPES, DEFAULT_WAREHOUSE, DT_FMT, BizError,
                  assert_draft_staff_id, can_actor_touch_draft, cost_total_of,
                  inventory_date_bounds, merge_wine_fields, new_inventory_log,
                  origin_cost_unit, snapshot_cost_unit, stock_status)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DATA_FILE = os.path.join(BASE_DIR, "data.json")
SALES_FILE = os.path.join(BASE_DIR, "sales.json")
ORDERS_FILE = os.path.join(BASE_DIR, "orders.json")
STAFF_FILE = os.path.join(BASE_DIR, "staff.json")
RETURNS_FILE = os.path.join(BASE_DIR, "returns.json")
CUSTOMERS_FILE = os.path.join(BASE_DIR, "customers.json")
MESSAGES_FILE = os.path.join(BASE_DIR, "messages.json")
SALE_DRAFTS_FILE = os.path.join(BASE_DIR, "sale_drafts.json")
INVENTORY_LOGS_FILE = os.path.join(BASE_DIR, "inventory_logs.json")
CATEGORIES_FILE = os.path.join(BASE_DIR, "categories.json")

#: 首次运行（categories.json 缺失）植入的默认品类。
DEFAULT_CATEGORIES = ["白酒", "红酒", "啤酒", "洋酒", "黄酒", "其他"]


def set_base_dir(path):
    """把全部 JSON 文件重定向到别的目录（**仅供并发对照实验 / QA 使用**）。

    Args:
        path: 目标目录的绝对路径。
    """
    global BASE_DIR, DATA_FILE, SALES_FILE, ORDERS_FILE, STAFF_FILE
    global RETURNS_FILE, CUSTOMERS_FILE, MESSAGES_FILE, SALE_DRAFTS_FILE
    global INVENTORY_LOGS_FILE, CATEGORIES_FILE
    BASE_DIR = path
    DATA_FILE = os.path.join(path, "data.json")
    SALES_FILE = os.path.join(path, "sales.json")
    ORDERS_FILE = os.path.join(path, "orders.json")
    STAFF_FILE = os.path.join(path, "staff.json")
    RETURNS_FILE = os.path.join(path, "returns.json")
    CUSTOMERS_FILE = os.path.join(path, "customers.json")
    MESSAGES_FILE = os.path.join(path, "messages.json")
    SALE_DRAFTS_FILE = os.path.join(path, "sale_drafts.json")
    INVENTORY_LOGS_FILE = os.path.join(path, "inventory_logs.json")
    CATEGORIES_FILE = os.path.join(path, "categories.json")


# ===========================================================================
# A 组｜兼容门面（与原 app.py 同名同签名同返回形状）
# ===========================================================================

def load_data():
    """读取酒品列表。

    Returns:
        list[dict]: 列表下标即 ``wine_index``。
    """
    if not os.path.exists(DATA_FILE):
        return []
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_data(data):
    """整表写回酒品列表。

    Args:
        data: 酒品字典列表。
    """
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_sales():
    """读取销售流水。

    Returns:
        list[dict]: 按写入顺序。
    """
    if not os.path.exists(SALES_FILE):
        return []
    with open(SALES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_sales(data):
    """整表写回销售流水。

    Args:
        data: 流水字典列表。
    """
    with open(SALES_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_orders():
    """读取订单列表（含历史兼容补全，逻辑与迁移前逐行一致）。

    Returns:
        list[dict]: 订单字典列表。
    """
    if not os.path.exists(ORDERS_FILE):
        return []
    with open(ORDERS_FILE, "r", encoding="utf-8") as f:
        orders = json.load(f)
    return normalize_orders(orders)


def normalize_orders(orders):
    """历史兼容补全：原 ``app.py:43-64`` 的循环，一行未改。

    Args:
        orders: 原始订单列表。

    Returns:
        list[dict]: 补全后的订单列表（就地修改并返回同一对象）。
    """
    for i, o in enumerate(orders):
        if "order_id" not in o:
            o["order_id"] = i
        # 兼容旧单：补全新字段
        if "items" not in o:
            o["items"] = [{
                "wine_index": o.get("wine_index", 0),
                "wine_name": o.get("wine_name", ""),
                "mode": "瓶",
                "qty": o.get("quantity", 1),
                "unit_price": int(o.get("total", 0) / max(o.get("quantity", 1), 1)),
                "bottles": o.get("quantity", 1),
                "subtotal": o.get("total", 0)
            }]
        if "bottles" not in o:
            o["bottles"] = sum(it.get("bottles", it.get("qty", 0)) for it in o["items"])
        if "remark" not in o:
            o["remark"] = ""
        if "pay_method" not in o:
            o["pay_method"] = "货到付款"
        if "pay_status" not in o:
            o["pay_status"] = "未结清"
    return orders


def save_orders(data):
    """整表写回订单列表。

    Args:
        data: 订单字典列表。
    """
    with open(ORDERS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_returns():
    """读取退换货单列表。

    Returns:
        list[dict]: 退换货单字典列表。
    """
    if not os.path.exists(RETURNS_FILE):
        return []
    with open(RETURNS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_returns(data):
    """整表写回退换货单列表。

    Args:
        data: 退换货单字典列表。
    """
    with open(RETURNS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_staff():
    """读取业务员列表。

    Returns:
        list[dict]: 业务员字典列表。
    """
    if not os.path.exists(STAFF_FILE):
        return []
    with open(STAFF_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_staff(data):
    """整表写回业务员列表。

    Args:
        data: 业务员字典列表。
    """
    with open(STAFF_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_customers():
    """读取客户列表。

    Returns:
        list[dict]: 客户字典列表（含嵌套 addresses[]）。
    """
    if not os.path.exists(CUSTOMERS_FILE):
        return []
    with open(CUSTOMERS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_customers(data):
    """整表写回客户列表。

    Args:
        data: 客户字典列表。
    """
    with open(CUSTOMERS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_messages():
    """读取客户留言列表。

    Returns:
        list[dict]: 留言字典列表。
    """
    if not os.path.exists(MESSAGES_FILE):
        return []
    with open(MESSAGES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_messages(data):
    """整表写回客户留言列表。

    Args:
        data: 留言字典列表。
    """
    with open(MESSAGES_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_sale_drafts():
    """读取线下登记草稿列表。

    Returns:
        list[dict]: 草稿字典列表（按 id 升序）。
    """
    if not os.path.exists(SALE_DRAFTS_FILE):
        return []
    with open(SALE_DRAFTS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_sale_drafts(data):
    """整表写回线下登记草稿列表。

    Args:
        data: 草稿字典列表。
    """
    with open(SALE_DRAFTS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ===========================================================================
def load_inventory_logs():
    """读取库存变动流水。

    文件不存在时返回空列表（首次运行无需预建 ``inventory_logs.json``）。

    Returns:
        list[dict]: 按写入顺序（= ``id`` 升序）的流水字典列表。
    """
    if not os.path.exists(INVENTORY_LOGS_FILE):
        return []
    with open(INVENTORY_LOGS_FILE, "r", encoding="utf-8") as f:
        return json.load(f) or []


def save_inventory_logs(data):
    """整表写回库存变动流水。

    Args:
        data: 流水字典列表。
    """
    with open(INVENTORY_LOGS_FILE, "w", encoding="utf-8") as f:
        json.dump(data or [], f, ensure_ascii=False, indent=2)


# ===========================================================================
# B 组｜细粒度业务 API（JSON 模式下退化为读-改-写，不保证并发安全）
# ===========================================================================

def _now():
    """当前时间原文。

    Returns:
        str: ``"%Y-%m-%d %H:%M"`` 格式字符串。
    """
    return datetime.now().strftime(DT_FMT)


# ---------------------------------------------------------------------------
# 库存流水 helper（**纯内存操作，不做任何 IO**）
# ---------------------------------------------------------------------------
#
# 之所以刻意不在 helper 里写盘：一个 B 组 API 可能连写多条流水（例如多行订单），
# 每条都落一次盘既慢又会放大「写到一半崩溃」的窗口。
# 调用方负责在函数收尾按固定顺序 save_sales() → save_inventory_logs() → save_data()。

def _next_log_id(logs):
    """算下一个流水 id（JSON 侧的 ``max(id)+1`` 分配器，从 1 起）。

    Args:
        logs: 现有流水列表。

    Returns:
        int: 新流水 id。
    """
    return max([int(l.get("id", 0) or 0) for l in (logs or [])], default=0) + 1


def _append_inventory_log(logs, wine_index, wine_name, change_type,
                          stock_before, stock_after, date, **kw):
    """往内存中的流水列表追加一条（不写盘）。

    ``qty_change`` 由 ``dto.new_inventory_log`` 用 ``stock_after - stock_before``
    算出，调用方**不需要也不允许**自己传数量（K4）。

    Args:
        logs: 现有流水列表（就地 append）。
        wine_index: 酒品列表下标。
        wine_name: 变动时的酒品名快照。
        change_type: 见 ``dto.CHANGE_TYPES``。
        stock_before: 变动前库存。
        stock_after: 变动后库存。
        date: 变动时间原文。
        **kw: ``order_id`` / ``draft_id`` / ``return_id`` / ``staff_id`` /
            ``operator_role`` / ``operator_name`` / ``reason`` / ``unit_cost`` /
            ``warehouse``，语义见 ``dto.new_inventory_log``。

    Returns:
        dict: 新追加的流水字典。
    """
    log = new_inventory_log(
        _next_log_id(logs), wine_index, wine_name, change_type,
        stock_before, stock_after, date, **kw)
    logs.append(log)
    return log


def _wine_cost_unit(wine):
    """取酒品当下的单瓶成本（销售时的成本快照来源）。

    ⚠️ 判定统一委托给 ``dto.snapshot_cost_unit``：进价未维护（<=0）返回 **None**
    而不是 0，避免「没填进价的酒」被静默算成 100% 毛利（K7 / §1.6）。

    Args:
        wine: 酒品 dict。

    Returns:
        int | None: 单瓶成本快照；未维护返回 None（= 成本待补）。
    """
    return snapshot_cost_unit((wine or {}).get("cost_price", 0))


def create_order(customer_id, info, raw_items):
    """创建订单：校验 → 落单 → 写流水 → 扣库存。

    逻辑与 ``app.py::order_create``（L250-327）逐行等价。

    Args:
        customer_id: 下单客户 id，可为 None（历史游客单）。
        info: 收货信息 dict，键 customer/phone/address/district/address_id/remark。
        raw_items: 前端购物车列表，元素形如 ``{"index": 0, "qty": 1, "mode": "瓶"}``。

    Returns:
        dict: ``{"order_id", "items", "total", "bottles"}``。

    Raises:
        BizError: 任何一条服务端校验不通过。
    """
    wines = load_data()
    if not raw_items:
        raise BizError("购物车为空", 400)

    order_items = []
    total = 0
    bottles = 0
    for it in raw_items:
        try:
            idx = int(it["index"])
            qty = int(it["qty"])
            mode = it.get("mode", "瓶")
        except (KeyError, ValueError, TypeError):
            raise BizError("订单数据异常", 400)
        if idx < 0 or idx >= len(wines):
            raise BizError("商品不存在", 400)
        if qty <= 0:
            raise BizError("数量必须大于 0", 400)
        w = wines[idx]
        if w.get("deleted"):
            raise BizError("【%s】已下架" % w["name"], 400)
        if mode == "箱":
            unit = w.get("box_price", 0)
            per = w.get("box_qty", 1)
            if unit <= 0:
                raise BizError("【%s】不支持整箱购买" % w["name"], 400)
        else:
            unit = w["price"]
            per = 1
        need = per * qty
        if need > w["stock"]:
            raise BizError("【%s】库存不足，仅剩 %d 瓶" % (w["name"], w["stock"]), 400)
        subtotal = unit * qty
        order_items.append({
            "wine_index": idx, "wine_name": w["name"], "mode": mode,
            "qty": qty, "unit_price": unit, "bottles": need, "subtotal": subtotal
        })
        total += subtotal
        bottles += need

    orders = load_orders()
    new_id = max([o.get("order_id", 0) for o in orders], default=-1) + 1
    now = _now()
    orders.append({
        "order_id": new_id,
        "items": order_items,
        "total": total,
        "bottles": bottles,
        "customer": info.get("customer", ""),
        "phone": info.get("phone", ""),
        "address": info.get("address", ""),
        "district": info.get("district", ""),
        "address_id": info.get("address_id"),
        "remark": info.get("remark", ""),
        "pay_method": "货到付款",
        "pay_status": "未结清",
        "status": "待处理",
        "staff_id": None,
        "customer_id": customer_id,
        "date": now
    })
    save_orders(orders)

    sales = load_sales()
    for it in order_items:
        # ★ T3：成本一律按【瓶】算。bottles = box_qty × qty，
        #   ⛔ 绝不能用 unit_price（整箱时是箱价）或 qty（整箱时是箱数）。
        cost_unit = _wine_cost_unit(wines[it["wine_index"]])
        sales.append({
            "wine_index": it["wine_index"],
            "quantity": it["bottles"],
            "total": it["subtotal"],
            "cost_unit": cost_unit,
            "cost_total": cost_total_of(cost_unit, it["bottles"]),
            "date": now,
            "staff_id": None,
            "order_id": new_id
        })
    save_sales(sales)

    logs = load_inventory_logs()
    for it in order_items:
        row = wines[it["wine_index"]]
        stock_before = int(row.get("stock", 0) or 0)
        row["stock"] = max(0, stock_before - it["bottles"])
        _append_inventory_log(
            logs, it["wine_index"], row.get("name", ""), "order_out",
            stock_before, int(row["stock"]), now,
            order_id=new_id, staff_id=None,
            operator_role="system", operator_name="商城自助下单",
            reason="客户下单")
    # 写盘顺序：sales → inventory_logs → data（库存永远最后）
    save_inventory_logs(logs)
    save_data(wines)
    return {"order_id": new_id, "items": order_items, "total": total, "bottles": bottles}


def register_offline_sale(index, qty, staff_id, operator_role="admin", operator_name="老板"):
    """后台手工登记线下销售（``app.py::admin_sell``）。

    Args:
        index: wine_index。
        qty: 销售瓶数。
        staff_id: 业务员 id，可为 None。
        operator_role: 操作者角色，默认 ``"admin"``（向后兼容，旧调用不用改）。
        operator_name: 操作者展示名，默认 ``"老板"``。

    Returns:
        bool: 成功 True；索引越界 False。
    """
    wines = load_data()
    if index < 0 or index >= len(wines):
        return False
    row = wines[index]
    qty = int(qty)
    now = _now()
    cost_unit = _wine_cost_unit(row)

    sales = load_sales()
    sales.append({
        "wine_index": index,
        "quantity": qty,
        "total": qty * int(row["price"]),
        "cost_unit": cost_unit,
        "cost_total": cost_total_of(cost_unit, qty),
        "date": now,
        "staff_id": staff_id,
        "order_id": None
    })
    save_sales(sales)

    logs = load_inventory_logs()
    stock_before = int(row.get("stock", 0) or 0)
    row["stock"] = max(0, stock_before - qty)
    _append_inventory_log(
        logs, index, row.get("name", ""), "offline_sale_out",
        stock_before, int(row["stock"]), now,
        staff_id=staff_id, operator_role=operator_role, operator_name=operator_name,
        reason="后台登记线下销售")
    save_inventory_logs(logs)
    save_data(wines)
    return True


def _active_staff_ids():
    """当前在册业务员 id 集合（归属校验的白名单）。

    Returns:
        set[int]: staff.json 里全部业务员 id。
    """
    return {int(s["id"]) for s in load_staff() if s.get("id") is not None}


def create_sale_draft(wine_index, qty, customer_info, staff_id, initiator_role, initiator_name):
    """创建线下登记销售草稿（**不扣库存、不写销售流水、不进报表**）。

    双端确认流程的发起动作：业务员或老板任意一方登记，由**对方角色**确认后才生效。

    Args:
        wine_index: 酒品列表下标。
        qty: 销售瓶数（>0）。
        customer_info: 客户基础信息 dict（name/phone/district/address/remark）。
        staff_id: 经手业务员 id（业绩归属），**必填且必须在册**。
        initiator_role: "admin"(老板) | "delivery"(业务员)。
        initiator_name: 发起方展示名（"老板" 或业务员姓名）。

    Returns:
        dict: 新建的草稿（含分配到的 id）。

    Raises:
        BizError: 酒品不存在 / 已下架 / 数量非法 / 库存不足 /
            未指定经手业务员 / 经手业务员不在册。
    """
    wines = load_data()
    if wine_index < 0 or wine_index >= len(wines):
        raise BizError("商品不存在", 400)
    qty = int(qty)
    if qty <= 0:
        raise BizError("数量必须大于 0", 400)
    w = wines[wine_index]
    if w.get("deleted"):
        raise BizError("【%s】已下架" % w["name"], 400)
    if qty > int(w.get("stock", 0)):
        raise BizError("【%s】库存不足，仅剩 %d 瓶" % (w["name"], int(w.get("stock", 0))), 400)
    # 归属必填：落库前卡死，杜绝「无主草稿」（业务员碰不到、只能老板改派）
    staff_id = assert_draft_staff_id(staff_id, _active_staff_ids())
    drafts = load_sale_drafts()
    new_id = max([d.get("id", 0) for d in drafts], default=0) + 1
    now = _now()
    draft = {
        "id": new_id,
        "wine_index": wine_index,
        "wine_name": w["name"],
        "qty": qty,
        "customer_name": (customer_info or {}).get("customer_name", ""),
        "customer_phone": (customer_info or {}).get("customer_phone", ""),
        "customer_district": (customer_info or {}).get("customer_district", ""),
        "customer_address": (customer_info or {}).get("customer_address", ""),
        "customer_remark": (customer_info or {}).get("customer_remark", ""),
        "staff_id": staff_id,
        "initiator_role": initiator_role,
        "initiator_name": initiator_name,
        "status": "pending",
        "created_at": now,
        "confirmed_by": None,
        "confirmed_at": None,
        "rejected_by": None,
        "rejected_reason": None,
        "rejected_at": None,
        "customer_id": None,
        "order_id": None,
    }
    drafts.append(draft)
    save_sale_drafts(drafts)
    return draft


def confirm_sale_draft(draft_id, actor_role, actor_name, actor_staff_id=None):
    """确认草稿 → 转化为正式销售（对方角色才能确认，双端控制 + 归属校验）。

    确认后才**扣库存 + 写销售流水 + 写客户订单 + 关联/新建客户**。草稿期数据与
    正式数据严格隔离，确认前不影响任何账面。

    判定顺序与 db 后端逐条一致：取行 → 状态 → 角色对等 → 归属 → 业务校验 → 生效。

    Args:
        draft_id: 草稿 id。
        actor_role: 操作方角色（"admin" | "delivery"），必须与发起方角色不同。
        actor_name: 操作方展示名。
        actor_staff_id: 操作方业务员 id（delivery 必传；admin 传 None）。

    Returns:
        dict | False: 成功返回 ``{"order_id", "customer_id", "customer_created",
            "temp_password"}``；草稿不存在 / 已处理 / 角色不匹配 / 越权返回 False
            （零副作用）。

    Raises:
        BizError: 确认过程中库存不足等。
    """
    drafts = load_sale_drafts()
    draft = next((d for d in drafts if d.get("id") == draft_id), None)
    if draft is None or draft.get("status") != "pending":
        return False
    # 双端控制：确认方必须与发起方角色不同
    if draft.get("initiator_role") == actor_role:
        return False
    # 归属校验：业务员只能碰归属自己的草稿；未分配草稿业务员一律不可碰
    if not can_actor_touch_draft(draft.get("staff_id"), actor_role, actor_staff_id):
        return False

    wines = load_data()
    idx = int(draft["wine_index"])
    if idx < 0 or idx >= len(wines):
        return False
    w = wines[idx]
    qty = int(draft["qty"])
    if qty > int(w.get("stock", 0)):
        raise BizError("【%s】库存不足，仅剩 %d 瓶" % (w["name"], int(w.get("stock", 0))), 400)

    # 关联 / 新建客户（按手机号匹配）
    phone = draft.get("customer_phone", "").strip()
    name = draft.get("customer_name", "").strip() or "门店客户"
    district = draft.get("customer_district", "").strip()
    customers = load_customers()
    existing = next((c for c in customers if c.get("phone") == phone and phone), None)
    customer_created = False
    temp_password = ""
    if existing:
        cid = existing["id"]
    else:
        temp_password = (phone[-6:] if len(phone) >= 6 else (phone or "123456"))
        cid = add_customer(
            username=phone,
            pw_hash=generate_password_hash(temp_password),
            name=name,
            phone=phone,
            district=district,
        )
        customer_created = True
        if cid is None:  # 极端：手机号被占用为用户名但 phone 字段不同，直接查回
            existing = next((c for c in load_customers() if c.get("phone") == phone), None)
            cid = existing["id"] if existing else None

    now = _now()
    total = qty * int(w["price"])
    # ★ 成本快照（P0-6）：取确认当下的 cost_price，此后不随酒品调价而变动。
    #   草稿只支持按瓶登记，故 qty 就是瓶数，T3 天然成立。
    cost_unit = _wine_cost_unit(w)
    cost_total = cost_total_of(cost_unit, qty)
    # 写客户订单（客户「我的订单」可见，状态为已完成/已结清，不进配送流水线）
    orders = load_orders()
    new_oid = max([o.get("order_id", 0) for o in orders], default=-1) + 1
    orders.append({
        "order_id": new_oid,
        "items": [{
            "wine_index": idx, "wine_name": w["name"], "mode": "瓶",
            "qty": qty, "unit_price": int(w["price"]), "bottles": qty, "subtotal": total,
        }],
        "total": total,
        "bottles": qty,
        "customer": name,
        "phone": phone,
        "address": draft.get("customer_address", ""),
        "district": district,
        "address_id": None,
        "remark": draft.get("customer_remark", ""),
        "pay_method": "货到付款",
        "pay_status": "已结清",
        "status": "已完成",
        "staff_id": draft.get("staff_id"),
        "customer_id": cid,
        "date": now,
    })
    save_orders(orders)

    # 写销售流水（进报表）
    sales = load_sales()
    sales.append({
        "wine_index": idx,
        "quantity": qty,
        "total": total,
        "cost_unit": cost_unit,
        "cost_total": cost_total,
        "date": now,
        "staff_id": draft.get("staff_id"),
        "order_id": new_oid,
    })
    save_sales(sales)

    # 扣库存 + 记流水（P0-2：确认才是唯一生效点，草稿期一律不碰）
    logs = load_inventory_logs()
    stock_before = int(wines[idx].get("stock", 0) or 0)
    wines[idx]["stock"] = max(0, stock_before - qty)
    _append_inventory_log(
        logs, idx, wines[idx].get("name", ""), "draft_confirm_out",
        stock_before, int(wines[idx]["stock"]), now,
        order_id=new_oid, draft_id=draft.get("id"), staff_id=draft.get("staff_id"),
        operator_role=actor_role, operator_name=actor_name,
        reason="登记草稿确认")
    save_inventory_logs(logs)
    save_data(wines)

    # 标记草稿已确认
    for d in drafts:
        if d["id"] == draft_id:
            d["status"] = "confirmed"
            d["confirmed_by"] = actor_name
            d["confirmed_at"] = now
            d["customer_id"] = cid
            d["order_id"] = new_oid
            break
    save_sale_drafts(drafts)

    return {
        "order_id": new_oid,
        "customer_id": cid,
        "customer_created": customer_created,
        "temp_password": temp_password,
    }


def reject_sale_draft(draft_id, actor_name, reason, actor_role=None, actor_staff_id=None):
    """驳回草稿（仅 pending 可驳回，无账面影响）。

    ★ 原实现「循环里命中即改」，加归属校验后必须拆成
    「先取出 → 判 guard → 再改 → 再 save」，否则会在拒绝分支留下脏写。
    角色对等不校验（任意一方都可驳回 pending），只加 actor 维度归属 guard。

    Args:
        draft_id: 草稿 id。
        actor_name: 驳回方展示名。
        reason: 驳回原因。
        actor_role: 操作方角色；None（未知身份）一律拒绝。
        actor_staff_id: 操作方业务员 id（delivery 必传）。

    Returns:
        bool: 命中并驳回返回 True；不存在 / 已处理 / 越权返回 False。
    """
    drafts = load_sale_drafts()
    draft = next((d for d in drafts if d.get("id") == draft_id), None)
    if draft is None or draft.get("status") != "pending":
        return False
    if not can_actor_touch_draft(draft.get("staff_id"), actor_role, actor_staff_id):
        return False
    draft["status"] = "rejected"
    draft["rejected_by"] = actor_name
    draft["rejected_reason"] = reason
    draft["rejected_at"] = _now()
    save_sale_drafts(drafts)
    return True


def cancel_sale_draft(draft_id, actor_role, actor_staff_id=None):
    """发起方撤回自己的草稿（仅 pending、角色匹配 + 归属校验，无账面影响）。

    Args:
        draft_id: 草稿 id。
        actor_role: 请求撤回的角色，必须与草稿发起方角色一致。
        actor_staff_id: 操作方业务员 id（delivery 必传）。

    Returns:
        bool: 命中并撤回返回 True；否则 False。
    """
    drafts = load_sale_drafts()
    draft = next((d for d in drafts if d.get("id") == draft_id), None)
    if draft is None or draft.get("status") != "pending":
        return False
    if draft.get("initiator_role") != actor_role:
        return False
    if not can_actor_touch_draft(draft.get("staff_id"), actor_role, actor_staff_id):
        return False
    draft["status"] = "cancelled"
    draft["rejected_by"] = draft.get("initiator_name", "")
    draft["rejected_reason"] = "发起方撤回"
    draft["rejected_at"] = _now()
    save_sale_drafts(drafts)
    return True


def assign_sale_draft(draft_id, staff_id, actor_role):
    """老板给 pending 草稿指定 / 改派经手业务员（历史未分配数据的唯一出口）。

    Args:
        draft_id: 草稿 id。
        staff_id: 目标业务员 id，必填且必须在册。
        actor_role: 操作方角色；仅 "admin" 放行。

    Returns:
        bool: 成功 True；非 admin / 不存在 / 非 pending 返回 False。

    Raises:
        BizError: staff_id 缺失或不在册。
    """
    if actor_role != "admin":
        return False
    drafts = load_sale_drafts()
    draft = next((d for d in drafts if d.get("id") == draft_id), None)
    if draft is None or draft.get("status") != "pending":
        return False
    draft["staff_id"] = assert_draft_staff_id(staff_id, _active_staff_ids())
    save_sale_drafts(drafts)
    return True


def assign_order(oid, sid):
    """分配/改派业务员，并按 order_id 全量回填销售流水的 staff_id。

    Args:
        oid: 订单号。
        sid: 业务员 id，可为 None。

    Returns:
        bool: 订单存在并已更新返回 True。
    """
    orders = load_orders()
    hit = False
    for o in orders:
        if o.get("order_id") == oid:
            o["staff_id"] = sid
            hit = True
            break
    save_orders(orders)
    sales = load_sales()
    for s in sales:
        if s.get("order_id") == oid:
            s["staff_id"] = sid
    save_sales(sales)
    return hit


def set_order_status(oid, status, require_staff_id=None, require_status=None):
    """更新订单状态（带可选的前置条件）。

    Args:
        oid: 订单号。
        status: 目标状态。
        require_staff_id: 若给出，仅当订单属于该业务员才更新。
        require_status: 若给出，仅当订单当前状态匹配才更新。

    Returns:
        bool: 实际发生更新返回 True。
    """
    orders = load_orders()
    hit = False
    for o in orders:
        if o.get("order_id") != oid:
            continue
        if require_status is not None and o.get("status") != require_status:
            break
        if require_staff_id is not None and o.get("staff_id") != require_staff_id:
            break
        o["status"] = status
        hit = True
        break
    save_orders(orders)
    return hit


def settle_order(oid, sid):
    """业务员确认货到付款收款（幂等：已结清再点不重复记账）。

    Args:
        oid: 订单号。
        sid: 业务员 id。

    Returns:
        bool: 本次真正把订单改为已结清返回 True。
    """
    orders = load_orders()
    hit = False
    for o in orders:
        if (o.get("order_id") == oid and o.get("staff_id") == sid
                and o["status"] == "已配送" and o.get("pay_status") != "已结清"):
            o["pay_status"] = "已结清"
            hit = True
            break
    save_orders(orders)
    return hit


def create_return(oid, rtype, reason):
    """创建退换货单并把订单标记为 has_return。

    Args:
        oid: 订单号。
        rtype: "退货" 或 "换货"。
        reason: 原因文本。

    Returns:
        int | None: 新退货单号；订单不存在返回 None。
    """
    orders = load_orders()
    order = next((o for o in orders if o.get("order_id") == oid), None)
    if not order:
        return None
    returns = load_returns()
    new_id = max([r.get("return_id", 0) for r in returns], default=-1) + 1
    returns.append({
        "return_id": new_id,
        "order_id": oid,
        "type": rtype,
        "reason": reason,
        "bottles": order.get("bottles", 0),
        "amount": order.get("total", 0),
        "status": "待处理",
        "date": _now()
    })
    save_returns(returns)
    order["has_return"] = True
    save_orders(orders)
    return new_id


def complete_return(rid, operator_role="admin", operator_name="老板"):
    """完成退换货：退货回补库存 + 负数冲减营收 + 记 ``return_in`` 流水；换货只改状态。

    逻辑与 ``app.py::admin_return_complete``（L847-879）逐行等价，含幂等闸门。

    Args:
        rid: 退货单号。
        operator_role: 操作者角色，默认 ``"admin"``（向后兼容，旧调用不用改）。
        operator_name: 操作者展示名，默认 ``"老板"``。

    Returns:
        bool: 本次真正完成返回 True；不存在或已完成返回 False。
    """
    returns = load_returns()
    r = next((x for x in returns if x.get("return_id") == rid), None)
    if not r or r["status"] == "已完成":
        return False
    r["status"] = "已完成"
    if r["type"] == "退货":
        orders = load_orders()
        order = next((o for o in orders if o.get("order_id") == r["order_id"]), None)
        if order:
            wines = load_data()
            sales = load_sales()
            logs = load_inventory_logs()
            now = _now()
            oid = order.get("order_id")

            order["status"] = "已退货"
            save_orders(orders)

            for it in order.get("items", []):
                idx = it["wine_index"]
                back = it.get("bottles", it.get("qty", 0))
                # 成本按瓶反查原单快照；查不到则整条流水归入「成本待补」
                cost_unit = origin_cost_unit(sales, oid, idx)
                cost_total = None if cost_unit is None else -(cost_unit * back)
                sales.append({
                    "wine_index": idx,
                    "quantity": -it.get("bottles", 0),
                    "total": -it.get("subtotal", 0),
                    "cost_unit": cost_unit,
                    "cost_total": cost_total,
                    "date": now,
                    "staff_id": order.get("staff_id"),
                    "order_id": oid,
                    "type": "退货冲减"
                })
                if 0 <= idx < len(wines):
                    row = wines[idx]
                    stock_before = int(row.get("stock", 0) or 0)
                    row["stock"] = stock_before + back
                    _append_inventory_log(
                        logs, idx, row.get("name", ""), "return_in",
                        stock_before, int(row["stock"]), now,
                        order_id=oid, return_id=rid, staff_id=order.get("staff_id"),
                        operator_role=operator_role, operator_name=operator_name,
                        reason="退货回补")
            # 写盘顺序：实体 → sales → inventory_logs → data（库存永远最后）
            save_sales(sales)
            save_inventory_logs(logs)
            save_data(wines)
    save_returns(returns)
    return True


def toggle_wine(index):
    """上/下架切换。

    Args:
        index: wine_index。

    Returns:
        bool: 索引合法返回 True。
    """
    wines = load_data()
    if 0 <= index < len(wines):
        wines[index]["deleted"] = not wines[index].get("deleted", False)
        save_data(wines)
        return True
    return False


def add_wine(fields):
    """新增酒品（追加到列表末尾）。

    ⚠️ 新增酒品的**初始库存不记流水**（U4）：那是「建账」不是「变动」，
    记进流水反而会让「初始库存 + Σ qty_change == 当前库存」这条审计恒等式失衡。

    Args:
        fields: 酒品字段 dict，可含 ``img``。

    Returns:
        int: 新酒品的 wine_index。
    """
    wines = load_data()
    row = dict(fields)
    img = row.pop("img", "")
    wines.append(row)
    if img:
        wines[-1]["img"] = img
    save_data(wines)
    return len(wines) - 1


def update_wine(index, fields, operator_role=None, operator_name=None):
    """更新酒品（**merge 语义** + 库存差异留痕）。

    ★ 语义变更说明（T1 解药）：旧实现是「整条替换」，配合 ``admin_edit`` 用字面量
    重建 dict 的写法，会把 ``deleted`` 一并抹掉 —— 编辑一个已下架的酒品会让它
    悄悄重新上架。现改为 merge：``fields`` 里**没有的键沿用旧值**，
    因此路由只要「不把 ``deleted`` 放进 form」，下架状态就天然保住。

    ``img`` 沿用既有特例：``fields`` 里没有 ``img`` 或为空串时保留旧图。

    Args:
        index: wine_index。
        fields: 本次**实际提交**的字段 dict（未提交的键必须不在其中）。
        operator_role: 操作者角色；与 ``operator_name`` 一起用于库存差异留痕，
            为 None 时按 ``"admin"`` / ``"老板"`` 兜底。
        operator_name: 操作者展示名。

    Returns:
        bool: 索引合法返回 True。
    """
    wines = load_data()
    if index < 0 or index >= len(wines):
        return False
    current = wines[index]
    stock_before = int(current.get("stock", 0) or 0)

    form = dict(fields or {})
    img = form.pop("img", "")
    merged = merge_wine_fields(current, form)
    if img:
        merged["img"] = img
    wines[index] = merged
    stock_after = int(merged.get("stock", 0) or 0)

    if stock_after != stock_before:
        # P0-9：后台编辑直改库存也必须留痕，否则审计链断裂
        logs = load_inventory_logs()
        _append_inventory_log(
            logs, index, merged.get("name", ""), "edit_adjust",
            stock_before, stock_after, _now(),
            operator_role=operator_role or "admin",
            operator_name=operator_name or "老板",
            reason="后台编辑修改库存")
        save_inventory_logs(logs)
    save_data(wines)
    return True


# ---------------------------------------------------------------------------
# 库存查询 / 盘点 / 入库（新增 API）
# ---------------------------------------------------------------------------

def list_inventory_logs(wine_index=None, change_type=None,
                        date_from=None, date_to=None, limit=None):
    """按条件查询库存变动流水。

    Args:
        wine_index: 精确匹配的酒品下标；None 不过滤。
        change_type: 精确匹配的变动类型；非法值返回 ``[]``（不报错）。
        date_from: 起始日 ``"YYYY-MM-DD"``，闭区间。
        date_to: 结束日 ``"YYYY-MM-DD"``，闭区间。
        limit: 最多返回条数；None 或 <=0 表示不限。

    Returns:
        list[dict]: 按 ``date DESC, id DESC`` 排序后再截断的流水列表。
    """
    rows = load_inventory_logs()
    if change_type is not None and change_type != "":
        if change_type not in CHANGE_TYPES:
            return []
        rows = [r for r in rows if r.get("change_type") == change_type]
    if wine_index is not None and wine_index != "":
        idx = int(wine_index)
        rows = [r for r in rows if int(r.get("wine_index", -1)) == idx]
    lo, hi = inventory_date_bounds(date_from, date_to)
    if lo:
        rows = [r for r in rows if str(r.get("date", "")) >= lo]
    if hi:
        rows = [r for r in rows if str(r.get("date", "")) <= hi]
    # date_raw 定长且高位在前 → 字典序即时间序，与 db 侧 SQL ORDER BY 完全等价
    rows.sort(key=lambda r: (str(r.get("date", "")), int(r.get("id", 0) or 0)),
              reverse=True)
    if limit is not None and int(limit) > 0:
        rows = rows[:int(limit)]
    return rows


def _stock_change_result(index, wine, stock_before, stock_after, log_id):
    """拼装 ``stocktake`` / ``stock_in`` 的统一返回值。

    Args:
        index: wine_index。
        wine: 酒品 dict。
        stock_before: 变动前库存。
        stock_after: 变动后库存。
        log_id: 新流水 id；未写流水时为 None。

    Returns:
        dict: 见 §3.4「统一返回契约」。
    """
    return {
        "wine_index": int(index),
        "wine_name": (wine or {}).get("name", ""),
        "stock_before": int(stock_before),
        "stock_after": int(stock_after),
        "qty_change": int(stock_after) - int(stock_before),
        "changed": log_id is not None,
        "log_id": log_id,
    }


def stocktake(wine_index, actual, reason="", operator_role="admin", operator_name="老板"):
    """库存盘点：把库存直接改成实盘数，并记 ``stocktake`` 流水。

    ⛔ **全程不碰 ``sales``**：盘点是库存事实修正，不是销售行为，
    不影响营收、不影响毛利（P0-3）。

    Args:
        wine_index: 酒品下标。
        actual: 实盘数量（瓶），必须是 >= 0 的整数。
        reason: 盘点备注。
        operator_role: 操作者角色。
        operator_name: 操作者展示名。

    Returns:
        dict | False: 见 §3.4 统一返回契约；酒品不存在返回 False（零副作用）。
            盘平（``actual == 现库存``）时返回 ``changed=False`` 且**不写流水**（U3）。

    Raises:
        BizError: ``actual`` 非整数或小于 0。
    """
    wines = load_data()
    try:
        index = int(wine_index)
    except (TypeError, ValueError):
        return False
    if index < 0 or index >= len(wines):
        return False
    try:
        actual = int(actual)
    except (TypeError, ValueError):
        raise BizError("盘点数量必须是不小于 0 的整数", 400)
    if actual < 0:
        raise BizError("盘点数量必须是不小于 0 的整数", 400)

    row = wines[index]
    stock_before = int(row.get("stock", 0) or 0)
    if actual == stock_before:
        # 盘平不写流水：避免零差异记录淹没审计视图（U3）
        return _stock_change_result(index, row, stock_before, stock_before, None)

    row["stock"] = actual
    logs = load_inventory_logs()
    log = _append_inventory_log(
        logs, index, row.get("name", ""), "stocktake",
        stock_before, actual, _now(),
        operator_role=operator_role, operator_name=operator_name,
        reason=reason or "库存盘点")
    save_inventory_logs(logs)
    save_data(wines)
    return _stock_change_result(index, row, stock_before, actual, log["id"])


def stock_in(wine_index, qty, unit_cost=None, reason="",
             operator_role="admin", operator_name="老板"):
    """手动入库：库存 ``+qty``，并记 ``purchase_in`` 流水。

    ⛔ **``unit_cost`` 只写进流水留档（Q6），绝不回写 ``wine["cost_price"]``**。
    进价是一次采购的事实，成本价是老板的核算口径，两者必须解耦；
    自动回写会让历史成本被最近一次进价悄悄改写。

    Args:
        wine_index: 酒品下标。
        qty: 入库数量（瓶），必须 > 0。
        unit_cost: 本次进价（元/瓶），可为 None（未填）或 0。
        reason: 入库备注。
        operator_role: 操作者角色。
        operator_name: 操作者展示名。

    Returns:
        dict | False: 见 §3.4 统一返回契约；酒品不存在返回 False（零副作用）。

    Raises:
        BizError: ``qty <= 0`` 或 ``unit_cost < 0``。
    """
    wines = load_data()
    try:
        index = int(wine_index)
    except (TypeError, ValueError):
        return False
    if index < 0 or index >= len(wines):
        return False
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        raise BizError("入库数量必须大于 0", 400)
    if qty <= 0:
        raise BizError("入库数量必须大于 0", 400)
    if unit_cost is not None and unit_cost != "":
        try:
            unit_cost = int(unit_cost)
        except (TypeError, ValueError):
            raise BizError("入库进价不能为负", 400)
        if unit_cost < 0:
            raise BizError("入库进价不能为负", 400)
    else:
        unit_cost = None

    row = wines[index]
    stock_before = int(row.get("stock", 0) or 0)
    stock_after = stock_before + qty
    row["stock"] = stock_after
    logs = load_inventory_logs()
    log = _append_inventory_log(
        logs, index, row.get("name", ""), "purchase_in",
        stock_before, stock_after, _now(),
        operator_role=operator_role, operator_name=operator_name,
        reason=reason or "手动入库", unit_cost=unit_cost,
        warehouse=DEFAULT_WAREHOUSE)
    save_inventory_logs(logs)
    save_data(wines)
    return _stock_change_result(index, row, stock_before, stock_after, log["id"])


def stock_out(wine_index, qty, reason="",
              operator_role="admin", operator_name="老板"):
    """老板手动出库：库存 ``-qty``，并记 ``manual_out`` 流水。

    ⛔ **全程不碰 ``sales``**：手动出库是报损 / 内部领用 / 调拨这类非销售出库，
    不影响营收、不影响毛利（与盘点、入库同一口径）。

    Args:
        wine_index: 酒品下标。
        qty: 出库数量（瓶），必须 > 0。
        reason: 出库备注（报损 / 领用 / 调拨 等）。
        operator_role: 操作者角色。
        operator_name: 操作者展示名（默认「老板」）。

    Returns:
        dict | False: 见 §3.4 统一返回契约；酒品不存在返回 False（零副作用）。

    Raises:
        BizError: ``qty <= 0`` 或出库数量超过当前库存。
    """
    wines = load_data()
    try:
        index = int(wine_index)
    except (TypeError, ValueError):
        return False
    if index < 0 or index >= len(wines):
        return False
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        raise BizError("出库数量必须大于 0", 400)
    if qty <= 0:
        raise BizError("出库数量必须大于 0", 400)

    row = wines[index]
    stock_before = int(row.get("stock", 0) or 0)
    if stock_before < qty:
        raise BizError("出库数量超过当前库存（当前 %d 瓶）" % stock_before, 400)
    stock_after = stock_before - qty
    row["stock"] = stock_after
    logs = load_inventory_logs()
    log = _append_inventory_log(
        logs, index, row.get("name", ""), "manual_out",
        stock_before, stock_after, _now(),
        operator_role=operator_role, operator_name=operator_name,
        reason=reason or "手动出库")
    save_inventory_logs(logs)
    save_data(wines)
    return _stock_change_result(index, row, stock_before, stock_after, log["id"])


def low_stock_wines():
    """列出低于安全库存的在售酒品（「缺货」∪「预警」）。

    已下架（``deleted``）的酒品不计入 —— 它们本来就不卖，提醒补货没有意义。

    Returns:
        list[dict]: ``[{"wine_index", "name", "stock", "safety_stock",
            "cost_price", "status"}]``，缺货在前，其次按库存升序。
    """
    rows = []
    for i, w in enumerate(load_data()):
        if w.get("deleted"):
            continue
        stock = int(w.get("stock", 0) or 0)
        safety = int(w.get("safety_stock", 0) or 0)
        status = stock_status(stock, safety)
        if status == "正常":
            continue
        rows.append({
            "wine_index": i,
            "name": w.get("name", ""),
            "stock": stock,
            "safety_stock": safety,
            "cost_price": int(w.get("cost_price", 0) or 0),
            "status": status,
        })
    rows.sort(key=lambda r: (0 if r["status"] == "缺货" else 1, r["stock"]))
    return rows


def add_customer(username, pw_hash, name, phone, district):
    """注册客户（应用层查重，并发下可能重号 —— 与迁移前一致）。

    Args:
        username: 登录名。
        pw_hash: 密码哈希。
        name: 姓名。
        phone: 手机号。
        district: 片区。

    Returns:
        int | None: 新客户 id；用户名重复返回 None。
    """
    customers = load_customers()
    if any(x["username"].lower() == username.lower() for x in customers):
        return None
    nid = max((c["id"] for c in customers), default=0) + 1
    customers.append({
        "id": nid,
        "username": username,
        "pw_hash": pw_hash,
        "name": name,
        "phone": phone,
        "district": district,
        "addresses": [],
        "created_at": _now()
    })
    save_customers(customers)
    return nid


def _find_customer(customers, cid):
    """在列表中定位客户。

    Args:
        customers: 客户列表。
        cid: 客户 id。

    Returns:
        dict | None: 命中的客户记录。
    """
    return next((x for x in customers if x["id"] == cid), None)


def add_address(cid, fields):
    """新增收货地址（第一个地址自动设为默认）。

    Args:
        cid: 客户 id。
        fields: 地址字段 dict（name/phone/district/detail/tag）。

    Returns:
        dict | None: 新地址；客户不存在返回 None。
    """
    customers = load_customers()
    rec = _find_customer(customers, cid)
    if rec is None:
        return None
    addrs = rec.setdefault("addresses", [])
    new_addr = {
        "id": max([a["id"] for a in addrs], default=0) + 1,
        "name": fields.get("name", ""),
        "phone": fields.get("phone", ""),
        "district": fields.get("district", ""),
        "detail": fields.get("detail", ""),
        "tag": fields.get("tag", "家"),
        "is_default": len(addrs) == 0
    }
    addrs.append(new_addr)
    if not rec.get("district") and addrs:
        rec["district"] = addrs[0]["district"]
    save_customers(customers)
    return new_addr


def update_address(cid, aid, fields):
    """编辑收货地址。

    Args:
        cid: 客户 id。
        aid: 地址内部序号。
        fields: 新字段 dict。

    Returns:
        bool: 命中并更新返回 True。
    """
    customers = load_customers()
    rec = _find_customer(customers, cid)
    if rec is None:
        return False
    hit = False
    for a in rec.get("addresses", []):
        if a["id"] == aid:
            a["name"] = fields.get("name", "")
            a["phone"] = fields.get("phone", "")
            a["district"] = fields.get("district", "")
            a["detail"] = fields.get("detail", "")
            a["tag"] = fields.get("tag", "家")
            hit = True
            break
    save_customers(customers)
    return hit


def delete_address(cid, aid):
    """删除收货地址（删掉默认地址后把第一个提为默认）。

    Args:
        cid: 客户 id。
        aid: 地址内部序号。

    Returns:
        bool: 客户存在返回 True。
    """
    customers = load_customers()
    rec = _find_customer(customers, cid)
    if rec is None:
        return False
    before = rec.get("addresses", [])
    rec["addresses"] = [a for a in before if a["id"] != aid]
    if rec["addresses"] and not any(a.get("is_default") for a in rec["addresses"]):
        rec["addresses"][0]["is_default"] = True
    save_customers(customers)
    return True


def set_default_address(cid, aid):
    """设置默认收货地址。

    Args:
        cid: 客户 id。
        aid: 地址内部序号。

    Returns:
        bool: 客户存在返回 True。
    """
    customers = load_customers()
    rec = _find_customer(customers, cid)
    if rec is None:
        return False
    for a in rec.get("addresses", []):
        a["is_default"] = (a["id"] == aid)
    save_customers(customers)
    return True


def add_staff(name, phone, area):
    """新增业务员（不写 username / pw_hash —— 与后台现状一致）。

    Args:
        name: 姓名。
        phone: 手机号。
        area: 负责片区。

    Returns:
        int: 新业务员 id。
    """
    staff = load_staff()
    nid = max((s["id"] for s in staff), default=0) + 1
    staff.append({"id": nid, "name": name, "phone": phone, "area": area})
    save_staff(staff)
    return nid


def update_staff(sid, name, phone, area):
    """编辑业务员。

    Args:
        sid: 业务员 id。
        name: 姓名。
        phone: 手机号。
        area: 负责片区。

    Returns:
        bool: 命中返回 True。
    """
    staff = load_staff()
    s = next((x for x in staff if x["id"] == sid), None)
    if not s:
        return False
    s["name"] = name
    s["phone"] = phone
    s["area"] = area
    save_staff(staff)
    return True


def delete_staff(sid):
    """物理删除业务员（订单里的 staff_id 变成悬空 id —— 既有行为）。

    Args:
        sid: 业务员 id。

    Returns:
        bool: 恒为 True。
    """
    staff = load_staff()
    staff[:] = [s for s in staff if s["id"] != sid]
    save_staff(staff)
    return True


def add_message(customer, staff, content):
    """客户留言（按片区路由到业务员）。

    Args:
        customer: 客户 dict（需含 id/name/phone）。
        staff: 业务员 dict（需含 id/name/area）。
        content: 留言正文。

    Returns:
        int: 新留言 id。
    """
    messages = load_messages()
    nid = max([m.get("id", 0) for m in messages], default=0) + 1
    messages.append({
        "id": nid,
        "customer_id": customer["id"],
        "customer_name": customer["name"],
        "customer_phone": customer.get("phone", ""),
        "staff_id": staff["id"],
        "staff_name": staff["name"],
        "staff_area": staff["area"],
        "content": content,
        "reply": "",
        "status": "待回复",
        "date": _now()
    })
    save_messages(messages)
    return nid


def reply_message(mid, reply):
    """回复客户留言。

    Args:
        mid: 留言 id。
        reply: 回复正文（空串视为不回复）。

    Returns:
        bool: 命中并回复返回 True。
    """
    messages = load_messages()
    hit = False
    for m in messages:
        if m.get("id") == mid and reply:
            m["reply"] = reply
            m["status"] = "已回复"
            hit = True
            break
    save_messages(messages)
    return hit


# ===========================================================================
# 品类管理（← categories.json）
# ===========================================================================

def load_categories():
    """读取品类列表。

    Returns:
        list[dict]: ``[{"id": int, "name": str}]``，文件缺失时返回 ``[]``。
    """
    if not os.path.exists(CATEGORIES_FILE):
        return []
    with open(CATEGORIES_FILE, "r", encoding="utf-8") as f:
        return json.load(f) or []


def save_categories(cats):
    """整表写回品类列表。

    Args:
        cats: 品类字典列表。
    """
    with open(CATEGORIES_FILE, "w", encoding="utf-8") as f:
        json.dump(cats, f, ensure_ascii=False, indent=2)


def add_category(name):
    """新增品类（重名防护 + 自分配 id）。

    Args:
        name: 品类名称（自动 strip）。

    Returns:
        int | None: 新品类 id；名称为空或已存在返回 None。
    """
    name = (name or "").strip()
    if not name:
        return None
    cats = load_categories()
    if any(c.get("name") == name for c in cats):
        return None
    nid = max((int(c.get("id", 0)) for c in cats), default=0) + 1
    cats.append({"id": nid, "name": name})
    save_categories(cats)
    return nid


def delete_category(cat_id):
    """删除品类（按 id）。

    Args:
        cat_id: 品类 id。

    Returns:
        bool: 命中并删除返回 True；不存在返回 False。
    """
    cats = load_categories()
    new = [c for c in cats if int(c.get("id", -1)) != int(cat_id)]
    if len(new) == len(cats):
        return False
    save_categories(new)
    return True


# ===========================================================================
# 种子数据
# ===========================================================================

def ensure_seed(seed_wines, seed_staff):
    """首跑植入种子数据（判文件是否存在，复刻原 ``init_data`` / ``init_staff``）。

    Args:
        seed_wines: 6 支示例酒的字典列表。
        seed_staff: 2 名示例业务员的字典列表（pw_hash 已生成）。
    """
    if not os.path.exists(DATA_FILE):
        save_data(seed_wines)
    if not os.path.exists(STAFF_FILE):
        save_staff(seed_staff)
    # 品类：categories.json 缺失时植入默认品类（与 db 后端 ensure_seed 口径一致）
    if not os.path.exists(CATEGORIES_FILE):
        save_categories([{"id": i + 1, "name": n}
                         for i, n in enumerate(DEFAULT_CATEGORIES)])
