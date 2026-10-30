# -*- coding: utf-8 -*-
"""DTO 契约层：ORM 行 ↔ 普通 dict 的双向转换。

★ 本次迁移最容易翻车的地方，铁律有三条：

1. **只返回游离的普通 dict，绝不返回 ORM 实体。**
   app.py 的路由会往返回值里塞临时字段（``home`` 注 ``img``、``detail`` 注 ``sold_7d``、
   ``admin_staff`` 注 ``total/done/sales_amt``、``admin_returns`` 注 ``customer/items_txt``）
   且不保存。如果返回 ORM 实体，这些赋值会被 SQLAlchemy 自动 flush 写库 → 报错或脏数据。

2. **``img`` 是唯一用 ``in`` 判存在性的键**（app.py:180 / :190 ``if "img" not in w``）。
   DB 为 NULL 时 **必须不输出该键**，否则 ``make_svg()`` 不再执行，首页图片全丢。
   其余可缺失键（deleted / has_return / type / username …）都通过 ``.get()`` 或 Jinja
   属性访问，显式输出 ``None/False`` 与「键不存在」行为等价，可以总是输出。

3. **日期双写**：``date_raw`` 存原文字符串（报表靠字符串前缀/字典序比较），
   ``xxx_date`` 存解析后的 DATETIME 供索引排序。读取时**优先回吐 date_raw**。
"""
from datetime import datetime

#: 全局唯一的日期格式常量，禁止在其它文件硬编码。
DT_FMT = "%Y-%m-%d %H:%M"

#: 仓库名。本期不做多仓，所有库存流水恒为「默认仓」，字段仅作后续多仓预留。
DEFAULT_WAREHOUSE = "默认仓"

#: 库存变动类型枚举（双端唯一真相源，json / db 后端与路由一律引用本常量）。
CHANGE_TYPES = (
    "order_out",          # 客户下单扣减        （负）
    "draft_confirm_out",  # 登记草稿确认扣减    （负）
    "offline_sale_out",   # 线下销售扣减(遗留)  （负）
    "manual_out",         # 老板手动出库(报损/领用/调拨)（负）
    "return_in",          # 退货回补            （正）
    "purchase_in",        # 手动入库            （正）
    "stocktake",          # 盘点调整            （正/负）
    "edit_adjust",        # 后台编辑直改库存    （正/负）
)

#: 出库类（qty_change 恒为负）的子集，供报表/校验使用。
OUT_TYPES = ("order_out", "draft_confirm_out", "offline_sale_out", "manual_out")

#: 变动类型 → 中文展示名（模板与筛选下拉共用）。
CHANGE_TYPE_LABELS = {
    "order_out": "订单出库",
    "draft_confirm_out": "登记确认出库",
    "offline_sale_out": "线下销售出库",
    "manual_out": "手动出库",
    "return_in": "退货入库",
    "purchase_in": "采购入库",
    "stocktake": "盘点调整",
    "edit_adjust": "编辑调整",
}


class BizError(Exception):
    """业务校验失败（库存不足 / 已下架 / 参数非法 …）。

    Attributes:
        message: 面向用户的原文文案，必须与迁移前 app.py 的返回文案逐字一致。
        status: 建议的 HTTP 状态码。
    """

    def __init__(self, message, status=400):
        super(BizError, self).__init__(message)
        self.message = message
        self.status = status


# ---------------------------------------------------------------------------
# 登记草稿归属策略内核（纯函数，禁止 import 任何 IO / ORM）
# ---------------------------------------------------------------------------
#
# ★ 为什么把判定抽成纯函数：
#   json 后端在 Python 里比 ``draft.staff_id == actor_staff_id``（None == None → True，
#   会把「未分配草稿」误判为「属于我」）；db 后端若写成 SQL
#   ``WHERE staff_id = :actor``（NULL = 1 恒 false，未分配草稿永远查不到）。
#   两边语义天然漂移。统一改由本函数在 Python 侧裁决，双后端只做「取行 → 调函数」，
#   行为必然等价。
#
#: 归属校验不通过时统一回显的文案。
#: 刻意与「已处理」合并成一句，不区分「草稿不存在 / 不属于你 / 已处理」——
#: 避免通过文案差异探测出他人草稿的存在性。
DRAFT_DENY_MSG = "该登记无法由当前账号操作（可能已处理，或不属于你）"


def can_actor_touch_draft(draft_staff_id, actor_role, actor_staff_id):
    """判定某操作者是否有权处置该登记草稿（确认 / 驳回 / 撤回通用）。

    Args:
        draft_staff_id: 草稿的业绩归属业务员 id，可为 None（历史未分配数据）。
        actor_role: 操作者角色，"admin" | "delivery" | 其它（含 None）。
        actor_staff_id: 操作者业务员 id；admin 传 None 即可。

    Returns:
        bool: True 放行。老板全量放行；业务员仅能碰归属为自己的草稿；
            未分配草稿（draft_staff_id 为 None）业务员一律不可碰；
            未知身份（actor_role 既非 admin 也非 delivery，含 None）一律拒绝。
    """
    if actor_role == "admin":
        return True
    if actor_role != "delivery":
        return False
    if draft_staff_id is None or actor_staff_id is None:
        return False
    try:
        return int(draft_staff_id) == int(actor_staff_id)
    except (TypeError, ValueError):
        return False


def assert_draft_staff_id(staff_id, valid_staff_ids):
    """校验「经手业务员」必填且有效，返回规范化后的 int。

    登记草稿一旦缺归属，后续任何业务员都碰不了它（只能由老板分配），
    因此归属必须在**落库前**卡死。

    Args:
        staff_id: 待校验的业务员 id，允许是 int / 数字字符串 / None / ""。
        valid_staff_ids: 当前在册业务员 id 集合（int 集合）。

    Returns:
        int: 规范化后的业务员 id。

    Raises:
        BizError: 未指定（None / 空串）→ "必须指定经手业务员"；
            非数字或不在册 → "经手业务员不存在或已停用"。
    """
    if staff_id is None or (isinstance(staff_id, str) and not staff_id.strip()):
        raise BizError("必须指定经手业务员", 400)
    try:
        sid = int(staff_id)
    except (TypeError, ValueError):
        raise BizError("经手业务员不存在或已停用", 400)
    valid = set()
    for v in (valid_staff_ids or ()):
        try:
            valid.add(int(v))
        except (TypeError, ValueError):
            continue
    if sid not in valid:
        raise BizError("经手业务员不存在或已停用", 400)
    return sid


def is_unassigned_draft(draft_staff_id):
    """判断草稿是否为「未分配」（历史遗留数据，只有老板能处置或改派）。

    Args:
        draft_staff_id: 草稿的 staff_id。

    Returns:
        bool: staff_id 为 None 时 True。
    """
    return draft_staff_id is None


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def parse_dt(s):
    """把 ``"%Y-%m-%d %H:%M"`` 原文解析成 datetime。

    Args:
        s: 日期字符串，可能是脏数据或 None。

    Returns:
        datetime | None: 解析失败返回 None（原文仍保存在 date_raw 列，无损）。
    """
    if not s:
        return None
    txt = str(s).strip()
    for fmt in (DT_FMT, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(txt, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(txt)
    except ValueError:
        return None


def fmt_dt(dt):
    """把 datetime 格式化回原文。

    Args:
        dt: datetime 或 None。

    Returns:
        str: 格式化结果，None 时返回空串。
    """
    return dt.strftime(DT_FMT) if dt else ""


def _int(v, default=0):
    """安全转 int。

    Args:
        v: 任意值。
        default: 转换失败时的回退值。

    Returns:
        int: 转换结果。
    """
    if v is None or v == "":
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return default


def _opt_int(v):
    """安全转「int 或 None」（用于可空外键 staff_id / customer_id / order_id / address_id）。

    Args:
        v: 任意值。

    Returns:
        int | None: 空值返回 None。
    """
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _str(v, default=""):
    """安全转 str（NULL → 默认值）。

    Args:
        v: 任意值。
        default: 空值时的回退。

    Returns:
        str: 转换结果。
    """
    if v is None:
        return default
    return v if isinstance(v, str) else str(v)


def _date_out(date_raw, dt):
    """日期出参：优先原文，其次格式化 DATETIME。

    Args:
        date_raw: 原文列。
        dt: 类型化列。

    Returns:
        str: 回吐给业务层的日期字符串。
    """
    if date_raw:
        return date_raw
    return fmt_dt(dt)


# ---------------------------------------------------------------------------
# Wine
# ---------------------------------------------------------------------------

def wine_to_dict(w):
    """酒品 ORM → dict。

    ⚠️ ``img`` 特例：DB 为 NULL 时**不输出该键**，让 app.py 的
    ``if "img" not in w: w["img"] = make_svg(...)`` 继续生效。

    Args:
        w: models.Wine 实例。

    Returns:
        dict: 与 data.json 逐键同形的游离字典。
    """
    d = {
        "name": _str(w.name),
        "price": _int(w.price),
        "box_price": _int(w.box_price),
        "box_qty": _int(w.box_qty, 1),
        "stock": _int(w.stock),
        "cost_price": _int(w.cost_price),
        "safety_stock": _int(w.safety_stock),
        "abv": _str(w.abv),
        "aroma": _str(w.aroma),
        "category": _str(w.category),
        "origin": _str(w.origin),
        "volume": _str(w.volume),
        "desc": _str(w.desc_),
        "color": _str(w.color, "#3b82f6"),
        "deleted": bool(w.deleted),
    }
    if w.img is not None and w.img != "":
        d["img"] = w.img
    return d


def apply_wine(w, r):
    """dict → 酒品 ORM（就地赋值）。

    Args:
        w: models.Wine 实例。
        r: 源字典。
    """
    w.name = _str(r.get("name"))
    w.price = _int(r.get("price"))
    w.box_price = _int(r.get("box_price"))
    box_qty = r.get("box_qty", 1)
    w.box_qty = _int(box_qty, 1) if box_qty is not None else 1
    w.stock = _int(r.get("stock"))
    w.cost_price = _int(r.get("cost_price"))
    w.safety_stock = _int(r.get("safety_stock"))
    w.abv = _str(r.get("abv"))
    w.aroma = _str(r.get("aroma"))
    w.category = _str(r.get("category"))
    w.origin = _str(r.get("origin"))
    w.volume = _str(r.get("volume"))
    w.desc_ = _str(r.get("desc"))
    w.color = _str(r.get("color"), "#3b82f6") or "#3b82f6"
    w.deleted = bool(r.get("deleted", False))
    # 「键不存在」与「空串」都映射为 NULL，读回时便不输出 img 键（存在性特例）
    img = r.get("img")
    w.img = img if img else None


# ---------------------------------------------------------------------------
# Staff
# ---------------------------------------------------------------------------

def staff_to_dict(s):
    """业务员 ORM → dict。

    ``username`` NULL → None（复刻 ``s.get("username")`` 的 falsy 判断）；
    ``pw_hash`` NULL → ``""``（复刻 ``s.get("pw_hash", "")`` 的默认值，
    避免 ``check_password_hash(None, ...)`` 抛 AttributeError）。

    Args:
        s: models.Staff 实例。

    Returns:
        dict: 与 staff.json 同形的游离字典。
    """
    return {
        "id": _int(s.id),
        "name": _str(s.name),
        "phone": _str(s.phone),
        "area": _str(s.area),
        "username": s.username if s.username else None,
        "pw_hash": _str(s.pw_hash),
    }


def apply_staff(s, r):
    """dict → 业务员 ORM（就地赋值）。

    Args:
        s: models.Staff 实例。
        r: 源字典。
    """
    s.id = _int(r.get("id"))
    s.name = _str(r.get("name"))
    s.phone = _str(r.get("phone"))
    s.area = _str(r.get("area"))
    uname = r.get("username")
    s.username = uname if uname else None
    pw = r.get("pw_hash")
    s.pw_hash = pw if pw else None


# ---------------------------------------------------------------------------
# Customer / CustomerAddress
# ---------------------------------------------------------------------------

def address_to_dict(a):
    """收货地址 ORM → dict（``id`` 回吐的是客户内序号 ``local_id``）。

    Args:
        a: models.CustomerAddress 实例。

    Returns:
        dict: 与 customers.json → addresses[] 同形的游离字典。
    """
    return {
        "id": _int(a.local_id),
        "name": _str(a.name),
        "phone": _str(a.phone),
        "district": _str(a.district),
        "detail": _str(a.detail),
        "tag": _str(a.tag, "家"),
        "is_default": bool(a.is_default),
    }


def apply_address(a, r, sort_no):
    """dict → 收货地址 ORM（就地赋值）。

    Args:
        a: models.CustomerAddress 实例。
        r: 源字典。
        sort_no: 在数组中的位置，用于保持原顺序。
    """
    a.local_id = _int(r.get("id"), sort_no + 1)
    a.name = _str(r.get("name"))
    a.phone = _str(r.get("phone"))
    a.district = _str(r.get("district"))
    a.detail = _str(r.get("detail"))
    a.tag = _str(r.get("tag"), "家") or "家"
    a.is_default = bool(r.get("is_default", False))
    a.sort_no = sort_no


def customer_to_dict(c):
    """客户 ORM → dict（含 addresses 子数组）。

    Args:
        c: models.Customer 实例。

    Returns:
        dict: 与 customers.json 同形的游离字典。
    """
    return {
        "id": _int(c.id),
        "username": _str(c.username),
        "pw_hash": _str(c.pw_hash),
        "name": _str(c.name),
        "phone": _str(c.phone),
        "district": _str(c.district),
        "addresses": [address_to_dict(a) for a in c.addresses],
        "created_at": _date_out(c.created_at_raw, c.created_at),
    }


def apply_customer(c, r):
    """dict → 客户 ORM（不含 addresses，子表由后端单独同步）。

    Args:
        c: models.Customer 实例。
        r: 源字典。
    """
    c.id = _int(r.get("id"))
    c.username = _str(r.get("username"))
    c.pw_hash = _str(r.get("pw_hash"))
    c.name = _str(r.get("name"))
    c.phone = _str(r.get("phone"))
    c.district = _str(r.get("district"))
    raw = _str(r.get("created_at"))
    c.created_at_raw = raw
    c.created_at = parse_dt(raw)


# ---------------------------------------------------------------------------
# Order / OrderItem
# ---------------------------------------------------------------------------

def item_to_dict(it):
    """订单行 ORM → dict。

    Args:
        it: models.OrderItem 实例。

    Returns:
        dict: 与 orders.json → items[] 同形的游离字典。
    """
    return {
        "wine_index": _int(it.wine_index),
        "wine_name": _str(it.wine_name),
        "mode": _str(it.mode, "瓶"),
        "qty": _int(it.qty),
        "unit_price": _int(it.unit_price),
        "bottles": _int(it.bottles),
        "subtotal": _int(it.subtotal),
    }


def apply_item(it, r, line_no, idx2id=None):
    """dict → 订单行 ORM（就地赋值，顺带回填 wine_id）。

    Args:
        it: models.OrderItem 实例。
        r: 源字典。
        line_no: 在 items 数组中的位置。
        idx2id: ``{sort_index: wines.id}`` 映射；越界时 wine_id 置 None。
    """
    idx = _int(r.get("wine_index"))
    it.line_no = line_no
    it.wine_index = idx
    it.wine_id = (idx2id or {}).get(idx)
    it.wine_name = _str(r.get("wine_name"))
    it.mode = _str(r.get("mode"), "瓶") or "瓶"
    it.qty = _int(r.get("qty"))
    it.unit_price = _int(r.get("unit_price"))
    it.bottles = _int(r.get("bottles"))
    it.subtotal = _int(r.get("subtotal"))


def order_to_dict(o):
    """订单 ORM → dict（含 items 子数组）。

    Args:
        o: models.Order 实例。

    Returns:
        dict: 与 orders.json 同形的游离字典（已含历史兼容补全后的全部键）。
    """
    return {
        "order_id": _int(o.order_id),
        "items": [item_to_dict(it) for it in o.items],
        "total": _int(o.total),
        "bottles": _int(o.bottles),
        "customer": _str(o.customer),
        "phone": _str(o.phone),
        "address": _str(o.address),
        "district": _str(o.district),
        "address_id": _opt_int(o.address_id),
        "remark": _str(o.remark),
        "pay_method": _str(o.pay_method, "货到付款"),
        "pay_status": _str(o.pay_status, "未结清"),
        "status": _str(o.status, "待处理"),
        "staff_id": _opt_int(o.staff_id),
        "customer_id": _opt_int(o.customer_id),
        "date": _date_out(o.date_raw, o.order_date),
        "has_return": bool(o.has_return),
    }


def apply_order(o, r):
    """dict → 订单 ORM（不含 items，子表由后端单独同步）。

    Args:
        o: models.Order 实例。
        r: 源字典。
    """
    o.order_id = _int(r.get("order_id"))
    o.total = _int(r.get("total"))
    o.bottles = _int(r.get("bottles"))
    o.customer = _str(r.get("customer"))
    o.phone = _str(r.get("phone"))
    o.address = _str(r.get("address"))
    o.district = _str(r.get("district"))
    o.address_id = _opt_int(r.get("address_id"))
    o.remark = _str(r.get("remark"))
    o.pay_method = _str(r.get("pay_method"), "货到付款") or "货到付款"
    o.pay_status = _str(r.get("pay_status"), "未结清") or "未结清"
    o.status = _str(r.get("status"), "待处理") or "待处理"
    o.staff_id = _opt_int(r.get("staff_id"))
    o.customer_id = _opt_int(r.get("customer_id"))
    o.has_return = bool(r.get("has_return", False))
    raw = _str(r.get("date"))
    o.date_raw = raw
    o.order_date = parse_dt(raw)


# ---------------------------------------------------------------------------
# Sale
# ---------------------------------------------------------------------------

def sale_to_dict(s):
    """销售流水 ORM → dict。

    Args:
        s: models.Sale 实例。

    Returns:
        dict: 与 sales.json 同形的游离字典（``type`` 总是输出，值为 "退货冲减" 或 None）。
    """
    return {
        "wine_index": _int(s.wine_index),
        "quantity": _int(s.quantity),
        "total": _int(s.total),
        "cost_unit": _opt_int(s.cost_unit),
        "cost_total": _opt_int(s.cost_total),
        "date": _date_out(s.date_raw, s.sale_date),
        "staff_id": _opt_int(s.staff_id),
        "order_id": _opt_int(s.order_id),
        "type": s.type_ if s.type_ else None,
    }


def apply_sale(s, r, idx2id=None):
    """dict → 销售流水 ORM（就地赋值，顺带回填 wine_id）。

    Args:
        s: models.Sale 实例。
        r: 源字典。
        idx2id: ``{sort_index: wines.id}`` 映射。
    """
    idx = _int(r.get("wine_index"))
    s.wine_index = idx
    s.wine_id = (idx2id or {}).get(idx)
    s.quantity = _int(r.get("quantity"))
    s.total = _int(r.get("total"))
    # ⛔ 必须 _opt_int：缺失成本是 None（成本待补），用 0 会让毛利率虚高到 100%
    s.cost_unit = _opt_int(r.get("cost_unit"))
    s.cost_total = _opt_int(r.get("cost_total"))
    s.staff_id = _opt_int(r.get("staff_id"))
    s.order_id = _opt_int(r.get("order_id"))
    t = r.get("type")
    s.type_ = t if t else None
    raw = _str(r.get("date"))
    s.date_raw = raw
    s.sale_date = parse_dt(raw)


# ---------------------------------------------------------------------------
# 库存 / 成本 纯函数内核（禁止 import 任何 IO / ORM，双后端 + 路由 + QA 共用）
# ---------------------------------------------------------------------------
#
# ★ 与 ``can_actor_touch_draft`` 同一个教训：凡是「json 后端在 Python 里算一遍、
#   db 后端在 SQL 里算一遍」的判定，两份实现必然漂移。所以库存状态、成本裁决、
#   日期边界、字段合并这四件事，全部抽成纯函数，双端只做「取数 → 调函数」。

def stock_status(stock, safety_stock):
    """库存健康度判定（P0-1）。

    Args:
        stock: 当前库存（瓶）。
        safety_stock: 安全库存（瓶），0 表示不设预警线。

    Returns:
        str: ``"缺货"`` | ``"预警"`` | ``"正常"``。
            ``deleted``（已下架）由调用方另行判定，本函数不管。
    """
    s = _int(stock)
    ss = _int(safety_stock)
    if s <= 0:
        return "缺货"
    if s <= ss:            # ss=0 时永远不会命中，等价于「未设预警线」
        return "预警"
    return "正常"


def sale_cost(sale):
    """裁决一条销售流水的成本（P0-11 / Q9 唯一真相源）。

    优先取已落库的 ``cost_total``（退货冲减为负）；没有则用
    ``cost_unit × quantity``（``quantity`` 恒为**瓶数**，见 K2）。

    Args:
        sale: 销售流水 dict。

    Returns:
        int | None: 成本（可为负）；``None`` 表示【成本待补】。
            ⛔ 调用方必须把 ``None`` 单列成「待补桶」，严禁当 0 参与毛利计算 ——
            那会让毛利率虚高到 100%。
    """
    ct = sale.get("cost_total")
    if ct is not None:
        return _int(ct)
    cu = sale.get("cost_unit")
    if cu is not None:
        return _int(cu) * _int(sale.get("quantity"))
    return None


def origin_cost_unit(sales, order_id, wine_index):
    """反查原单的成本快照（退货冲减专用，双端共用同一口径 §1.5）。

    在同 ``order_id`` + 同 ``wine_index`` 的**正向**流水（``quantity > 0``）里，
    取第一条 ``cost_unit is not None`` 的值。

    ⛔ **查不到时返回 None，绝不兜底取当前 ``cost_price``**。
    若原单本就没有成本快照（149 条历史流水正是如此），退货冲减也不该凭空造一个成本。
    这样「原单」与「退货冲减」会一起落进「成本待补」桶被排除在毛利之外，
    不会出现「退货冲减了成本但原单没算成本」导致的负毛利假象。

    ★ 之所以放在 dto 而不是各自后端：json 侧遍历列表、db 侧遍历查询结果，
    只要判定逻辑各写一遍就一定漂移（``can_actor_touch_draft`` 的教训）。
    两端统一为「取数 → 调本函数」。

    Args:
        sales: 销售流水 dict 列表（db 侧传该订单的 ``sale_to_dict`` 结果即可，
            预先按 ``order_id`` 过滤不影响结论）。
        order_id: 原订单号。
        wine_index: 酒品下标。

    Returns:
        int | None: 原单单瓶成本；查不到返回 None。
    """
    for s in sales or []:
        if s.get("order_id") != order_id:
            continue
        if _int(s.get("wine_index"), -1) != _int(wine_index, -1):
            continue
        if _int(s.get("quantity")) <= 0:
            continue
        cu = s.get("cost_unit")
        if cu is not None:
            return _int(cu)
    return None


def snapshot_cost_unit(cost_price):
    """把酒品当下的进价裁决成销售流水的成本快照（K7 唯一真相源）。

    ⚠️ **``cost_price <= 0`` 一律视为「未维护」并返回 ``None``，绝不落成 0**。

    设计文档 §4 曾写 ``cost_unit = int(wine.cost_price or 0)``，但那与 §1.6 / K7
    「⛔ 严禁把缺失成本当 0（会让毛利率虚高到 100%）」直接冲突：
    ``wines.cost_price`` 是 ``NOT NULL DEFAULT 0``，**没维护进价与进价真是 0 元
    在数据上完全同形**。若快照成 0，一款没填进价的酒每卖一瓶都会被算成
    「成本 0、毛利 100%」，而且是**静默**的 —— 老板看到的毛利报表直接是假的，
    比缺数据危险得多。白酒不存在 0 元成本，因此把 0 解释成「未维护」既安全又符合直觉。

    落进 ``None`` 后，这些流水会和 149 条历史无快照流水一起进「成本待补」桶，
    在报表顶部被显式披露并排除出毛利，老板能立刻知道该去补进价。

    Args:
        cost_price: 酒品当前进价（元/瓶）。

    Returns:
        int | None: 成本快照；未维护（<=0）返回 ``None``。
    """
    c = _int(cost_price)
    return c if c > 0 else None


def cost_total_of(cost_unit, bottles):
    """``cost_unit × 瓶数``，对 ``None`` 安全（成本待补时整体为 None）。

    ★ 抽成纯函数是因为双端共有 6 个调用点，任何一处漏写 None 判断都会在
    「卖一款没维护进价的酒」时抛 TypeError，而那条路径平时根本跑不到。

    Args:
        cost_unit: 单瓶成本快照，可为 None。
        bottles: 瓶数（退货为负）。

    Returns:
        int | None: 成本合计；``cost_unit`` 为 None 时返回 None。
    """
    if cost_unit is None:
        return None
    return _int(cost_unit) * _int(bottles)


def merge_wine_fields(current, form):
    """把表单提交的字段合并进现存酒品（``update_wine`` 的 merge 语义，T1 解药）。

    ⚠️ 调用契约（最容易写错的一处）：``form`` 里**只能放本次表单确实提交了的键**。
    ⛔ 禁止 ``form = {..., "deleted": request.form.get("deleted")}`` 这种
    「不存在就给 None」的写法 —— 那等于把 ``deleted`` 显式改成 None，
    T1（编辑已下架酒品后自动上架）会换个姿势复活。
    ``img`` 沿用既有特例：表单为空串时不放进 ``form``，从而保留旧图。

    Args:
        current: 现存酒品 dict（``wine_to_dict`` 输出或 data.json 原条目），可为 None。
        form: 本次实际提交的字段 dict，可为 None。

    Returns:
        dict: 合并后的完整字段 dict（``form`` 覆盖 ``current``，``current`` 兜底）。
    """
    merged = dict(current or {})
    merged.update(form or {})
    return merged


def inventory_date_bounds(date_from, date_to):
    """把 ``YYYY-MM-DD`` 日期筛选换算成 ``date_raw`` 的字符串闭区间。

    ``date_raw`` 格式恒为 ``DT_FMT``（``"%Y-%m-%d %H:%M"``），定长且高位在前，
    因此**字典序 == 时间序**，可直接用字符串比较，json 侧（Python ``<=``）
    与 db 侧（SQL ``>=`` / ``<=``）结论必然一致。

    Args:
        date_from: 起始日 ``"YYYY-MM-DD"``，可为 None / 空串。
        date_to: 结束日 ``"YYYY-MM-DD"``，可为 None / 空串。

    Returns:
        tuple[str | None, str | None]: ``(lo, hi)``；
            ``lo = "YYYY-MM-DD 00:00"``，``hi = "YYYY-MM-DD 23:59"``（含首尾整天）。
    """
    lo = _str(date_from).strip()
    hi = _str(date_to).strip()
    return (lo + " 00:00" if lo else None,
            hi + " 23:59" if hi else None)


# ---------------------------------------------------------------------------
# InventoryLog（库存变动流水 · 审计账本）
# ---------------------------------------------------------------------------

def inventory_log_to_dict(l):
    """库存流水 ORM → dict。

    ⛔ **不回吐 ``wine_id``**：它只是 DB 侧的关联键，业务层唯一认的是
    ``wine_index``。回吐了会让 json / db 两端的 dict 键不一致，
    双端等价性断言（E9）直接失败。

    Args:
        l: models.InventoryLog 实例。

    Returns:
        dict: 与 inventory_logs.json 逐键同形的游离字典。
    """
    return {
        "id": _int(l.id),
        "wine_index": _int(l.wine_index),
        "wine_name": _str(l.wine_name),
        "change_type": _str(l.change_type),
        "qty_change": _int(l.qty_change),
        "stock_before": _int(l.stock_before),
        "stock_after": _int(l.stock_after),
        "order_id": _opt_int(l.order_id),
        "draft_id": _opt_int(l.draft_id),
        "return_id": _opt_int(l.return_id),
        "staff_id": _opt_int(l.staff_id),
        "operator_role": _str(l.operator_role, "admin"),
        "operator_name": _str(l.operator_name),
        "reason": _str(l.reason),
        "unit_cost": _opt_int(l.unit_cost),
        "warehouse": _str(l.warehouse, DEFAULT_WAREHOUSE) or DEFAULT_WAREHOUSE,
        "date": _date_out(l.date_raw, l.log_date),
    }


def apply_inventory_log(l, r, idx2id=None):
    """dict → 库存流水 ORM（就地赋值，顺带回填 ``wine_id``）。

    Args:
        l: models.InventoryLog 实例。
        r: 源字典。
        idx2id: ``{sort_index: wines.id}`` 映射，缺省则 ``wine_id`` 置 None。
    """
    idx = _int(r.get("wine_index"))
    l.id = _int(r.get("id"))
    l.wine_index = idx
    l.wine_id = (idx2id or {}).get(idx)
    l.wine_name = _str(r.get("wine_name"))
    l.change_type = _str(r.get("change_type"))
    l.qty_change = _int(r.get("qty_change"))
    l.stock_before = _int(r.get("stock_before"))
    l.stock_after = _int(r.get("stock_after"))
    # 审计弱引用：这四个 id 一律不建 FK，主表被清理时流水仍保留原始指向
    l.order_id = _opt_int(r.get("order_id"))
    l.draft_id = _opt_int(r.get("draft_id"))
    l.return_id = _opt_int(r.get("return_id"))
    l.staff_id = _opt_int(r.get("staff_id"))
    l.operator_role = _str(r.get("operator_role"), "admin") or "admin"
    l.operator_name = _str(r.get("operator_name"))
    l.reason = _str(r.get("reason"))
    # 仅 purchase_in 有值；⛔ 永不回写 wines.cost_price
    l.unit_cost = _opt_int(r.get("unit_cost"))
    l.warehouse = _str(r.get("warehouse"), DEFAULT_WAREHOUSE) or DEFAULT_WAREHOUSE
    raw = _str(r.get("date"))
    l.date_raw = raw
    l.log_date = parse_dt(raw)


def new_inventory_log(log_id, wine_index, wine_name, change_type,
                      stock_before, stock_after, date,
                      order_id=None, draft_id=None, return_id=None, staff_id=None,
                      operator_role="admin", operator_name="", reason="",
                      unit_cost=None, warehouse=DEFAULT_WAREHOUSE):
    """构造一条库存流水 dict（**双后端唯一的构造入口**）。

    ★ K4 在这里被强制执行：``qty_change`` 由 ``stock_after - stock_before``
    算出，**绝不接受调用方传入的数量**。原因是扣库存处普遍写了
    ``max(0, stock - qty)`` 兜底，一旦触发下限，入参 qty 与实际变动量就不相等，
    审计链「初始库存 + Σ qty_change == 当前库存」立刻断裂。

    Args:
        log_id: 流水 id（json 用 max+1，db 用 id_seq）。
        wine_index: 酒品列表下标。
        wine_name: 变动时的酒品名快照。
        change_type: 见 ``CHANGE_TYPES``。
        stock_before: 变动前库存。
        stock_after: 变动后库存。
        date: 变动时间原文（``DT_FMT``）。
        order_id: 关联订单号，可为 None。
        draft_id: 关联草稿 id，可为 None。
        return_id: 关联退货单号，可为 None。
        staff_id: 业绩归属业务员 id，可为 None。
        operator_role: ``admin`` / ``delivery`` / ``customer`` / ``system``。
        operator_name: 操作者展示名。
        reason: 自由文本备注。
        unit_cost: 仅 ``purchase_in`` 使用的入库进价留档。
        warehouse: 仓库名，本期恒为 ``DEFAULT_WAREHOUSE``。

    Returns:
        dict: 与 ``inventory_log_to_dict`` 逐键同形的流水字典。
    """
    before = _int(stock_before)
    after = _int(stock_after)
    return {
        "id": _int(log_id),
        "wine_index": _int(wine_index),
        "wine_name": _str(wine_name),
        "change_type": _str(change_type),
        "qty_change": after - before,          # ★ K4：恒为实测差值
        "stock_before": before,
        "stock_after": after,
        "order_id": _opt_int(order_id),
        "draft_id": _opt_int(draft_id),
        "return_id": _opt_int(return_id),
        "staff_id": _opt_int(staff_id),
        "operator_role": _str(operator_role, "admin") or "admin",
        "operator_name": _str(operator_name),
        "reason": _str(reason),
        "unit_cost": _opt_int(unit_cost),
        "warehouse": _str(warehouse, DEFAULT_WAREHOUSE) or DEFAULT_WAREHOUSE,
        "date": _str(date),
    }


# ---------------------------------------------------------------------------
# SaleDraft（线下登记销售草稿）
# ---------------------------------------------------------------------------

def sale_draft_to_dict(d):
    """登记草稿 ORM → dict。

    Args:
        d: models.SaleDraft 实例。

    Returns:
        dict: 与 sale_drafts.json 同形的游离字典。
    """
    return {
        "id": _int(d.id),
        "wine_index": _int(d.wine_index),
        "wine_name": _str(d.wine_name),
        "qty": _int(d.qty),
        "customer_name": _str(d.customer_name),
        "customer_phone": _str(d.customer_phone),
        "customer_district": _str(d.customer_district),
        "customer_address": _str(d.customer_address),
        "customer_remark": _str(d.customer_remark),
        "staff_id": _opt_int(d.staff_id),
        "initiator_role": _str(d.initiator_role, "admin"),
        "initiator_name": _str(d.initiator_name),
        "status": _str(d.status, "pending"),
        "created_at": _date_out(d.created_at_raw, d.created_at),
        "confirmed_by": _str(d.confirmed_by) if d.confirmed_by else None,
        "confirmed_at": _date_out(d.confirmed_at_raw, d.confirmed_at) if d.confirmed_at_raw else None,
        "rejected_by": _str(d.rejected_by) if d.rejected_by else None,
        "rejected_reason": _str(d.rejected_reason) if d.rejected_reason else None,
        "rejected_at": _date_out(d.rejected_at_raw, d.rejected_at) if d.rejected_at_raw else None,
        "customer_id": _opt_int(d.customer_id),
        "order_id": _opt_int(d.order_id),
    }


def apply_sale_draft(d, r):
    """dict → 登记草稿 ORM（就地赋值）。

    Args:
        d: models.SaleDraft 实例。
        r: 源字典。
    """
    d.wine_index = _int(r.get("wine_index"))
    d.wine_name = _str(r.get("wine_name"))
    d.qty = _int(r.get("qty"))
    d.customer_name = _str(r.get("customer_name"))
    d.customer_phone = _str(r.get("customer_phone"))
    d.customer_district = _str(r.get("customer_district"))
    d.customer_address = _str(r.get("customer_address"))
    d.customer_remark = _str(r.get("customer_remark"))
    d.staff_id = _opt_int(r.get("staff_id"))
    d.initiator_role = _str(r.get("initiator_role"), "admin") or "admin"
    d.initiator_name = _str(r.get("initiator_name"))
    d.status = _str(r.get("status"), "pending") or "pending"
    d.created_at_raw = _str(r.get("created_at"))
    d.created_at = parse_dt(r.get("created_at"))
    d.confirmed_by = _str(r.get("confirmed_by")) or None
    d.confirmed_at_raw = _str(r.get("confirmed_at")) or None
    d.confirmed_at = parse_dt(r.get("confirmed_at"))
    d.rejected_by = _str(r.get("rejected_by")) or None
    d.rejected_reason = _str(r.get("rejected_reason")) or None
    d.rejected_at_raw = _str(r.get("rejected_at")) or None
    d.rejected_at = parse_dt(r.get("rejected_at"))
    d.customer_id = _opt_int(r.get("customer_id"))
    d.order_id = _opt_int(r.get("order_id"))


# ---------------------------------------------------------------------------
# OrderReturn
# ---------------------------------------------------------------------------

def return_to_dict(r):
    """退换货单 ORM → dict。

    Args:
        r: models.OrderReturn 实例。

    Returns:
        dict: 与 returns.json 同形的游离字典。
    """
    return {
        "return_id": _int(r.return_id),
        "order_id": _int(r.order_id),
        "type": _str(r.type_, "退货"),
        "reason": _str(r.reason),
        "bottles": _int(r.bottles),
        "amount": _int(r.amount),
        "status": _str(r.status, "待处理"),
        "date": _date_out(r.date_raw, r.return_date),
    }


def apply_return(ret, r):
    """dict → 退换货单 ORM（就地赋值）。

    Args:
        ret: models.OrderReturn 实例。
        r: 源字典。
    """
    ret.return_id = _int(r.get("return_id"))
    ret.order_id = _int(r.get("order_id"))
    ret.type_ = _str(r.get("type"), "退货") or "退货"
    ret.reason = _str(r.get("reason"))
    ret.bottles = _int(r.get("bottles"))
    ret.amount = _int(r.get("amount"))
    ret.status = _str(r.get("status"), "待处理") or "待处理"
    raw = _str(r.get("date"))
    ret.date_raw = raw
    ret.return_date = parse_dt(raw)


# ---------------------------------------------------------------------------
# Message
# ---------------------------------------------------------------------------

def message_to_dict(m):
    """客户留言 ORM → dict。

    Args:
        m: models.Message 实例。

    Returns:
        dict: 与 messages.json 同形的游离字典（``reply`` NULL → ""）。
    """
    return {
        "id": _int(m.id),
        "customer_id": _opt_int(m.customer_id),
        "customer_name": _str(m.customer_name),
        "customer_phone": _str(m.customer_phone),
        "staff_id": _opt_int(m.staff_id),
        "staff_name": _str(m.staff_name),
        "staff_area": _str(m.staff_area),
        "content": _str(m.content),
        "reply": _str(m.reply),
        "status": _str(m.status, "待回复"),
        "date": _date_out(m.date_raw, m.msg_date),
    }


def apply_message(m, r):
    """dict → 客户留言 ORM（就地赋值）。

    Args:
        m: models.Message 实例。
        r: 源字典。
    """
    m.id = _int(r.get("id"))
    m.customer_id = _opt_int(r.get("customer_id"))
    m.customer_name = _str(r.get("customer_name"))
    m.customer_phone = _str(r.get("customer_phone"))
    m.staff_id = _opt_int(r.get("staff_id"))
    m.staff_name = _str(r.get("staff_name"))
    m.staff_area = _str(r.get("staff_area"))
    m.content = _str(r.get("content"))
    m.reply = _str(r.get("reply"))
    m.status = _str(r.get("status"), "待回复") or "待回复"
    raw = _str(r.get("date"))
    m.date_raw = raw
    m.msg_date = parse_dt(raw)


# ---------------------------------------------------------------------------
# wine_index ↔ wine_id 映射器
# ---------------------------------------------------------------------------

class WineIndexMapper(object):
    """``wine_index``（列表下标）与 ``wines.id``（稳定主键）的双向映射。

    ⚠️ 与设计文档的一处**有意偏差**：设计原稿是「进程内 dict 缓存 + invalidate()」。
    但本系统会同时跑商城与后台**两个进程**共享一个库，跨进程无法感知对方的
    invalidate，缓存必然出现陈旧。``wines`` 表只有个位数行，每个事务重新加载
    的成本可忽略，因此这里改为**每个事务开头 reload 一次**，彻底消除陈旧风险。
    """

    def __init__(self):
        self._idx2id = {}
        self._id2idx = {}

    def reload(self, session):
        """在当前事务内重新加载映射。

        Args:
            session: 活动会话。

        Returns:
            WineIndexMapper: 自身，便于链式调用。
        """
        import models
        from sqlalchemy import select
        rows = session.execute(select(models.Wine.id, models.Wine.sort_index)).all()
        self._idx2id = {int(sort_index): int(wid) for wid, sort_index in rows}
        self._id2idx = {int(wid): int(sort_index) for wid, sort_index in rows}
        return self

    def invalidate(self):
        """清空映射（写 wines 表之后调用）。"""
        self._idx2id = {}
        self._id2idx = {}

    def index_to_id(self, idx):
        """列表下标 → 稳定主键。

        Args:
            idx: wine_index。

        Returns:
            int | None: 越界返回 None。
        """
        return self._idx2id.get(_int(idx, -1))

    def id_to_index(self, wid):
        """稳定主键 → 列表下标。

        Args:
            wid: wines.id。

        Returns:
            int | None: 找不到返回 None。
        """
        return self._id2idx.get(_int(wid, -1))

    @property
    def idx2id(self):
        """``{sort_index: id}`` 只读视图。

        Returns:
            dict: 映射字典。
        """
        return self._idx2id


def load_index_map(session):
    """便捷函数：直接拿 ``{sort_index: wines.id}``。

    Args:
        session: 活动会话。

    Returns:
        dict: 映射字典。
    """
    return WineIndexMapper().reload(session).idx2id
