# -*- coding: utf-8 -*-
"""store 门面：按 ``config.STORAGE_MODE`` 把数据访问分发到 JSON 后端或关系库后端。

app.py 只认这一层，因此「切库」对业务代码是完全透明的::

    STORAGE_MODE=json                       → store.json_backend（读写 7 个 JSON 文件）
    STORAGE_MODE=db  DATABASE_URL=sqlite:…  → store.db_backend（本地零服务端验证）
    STORAGE_MODE=db  DATABASE_URL=mysql+…   → store.db_backend（生产真库，代码零改动）

两组 API
--------
* **A 组·兼容门面**：``load_data/save_data``、``load_orders/save_orders`` …
  与迁移前 app.py 顶部的 14 个函数同名同签名同返回形状，返回**普通 dict**。
  路由层可以继续「整表读 → 改内存 → 整表写」，一行都不用改。
* **B 组·事务 API**：``create_order``、``complete_return`` … 单事务 + 行锁，
  是并发安全的推荐写法。DB 模式下由 ``db_backend`` 提供真锁，
  JSON 模式下退化成读-改-写（与迁移前现状一致）。

DB 模式下的事务边界由 :func:`init_app` 挂到 Flask 上：
**一个 HTTP 请求 = 一个事务**，这样即便路由仍是「load 完再 save」的读-改-写，
两次调用也被圈在同一个事务、同一把锁里，不会丢更新。
"""
import config

from . import json_backend
from .dto import (CHANGE_TYPE_LABELS, CHANGE_TYPES, DRAFT_DENY_MSG, DT_FMT,
                  OUT_TYPES, BizError, assert_draft_staff_id,
                  can_actor_touch_draft, cost_total_of, inventory_date_bounds,
                  is_unassigned_draft, sale_cost, snapshot_cost_unit,
                  stock_status)

__all__ = [
    "BizError", "DT_FMT", "DRAFT_DENY_MSG", "can_actor_touch_draft",
    "assert_draft_staff_id", "is_unassigned_draft",
    # 库存 / 成本纯函数内核（路由与模板直接用，避免各处再写一遍判定）
    "CHANGE_TYPES", "OUT_TYPES", "CHANGE_TYPE_LABELS", "stock_status", "sale_cost",
    "inventory_date_bounds", "snapshot_cost_unit", "cost_total_of",
    "backend_name", "init_app", "ensure_schema", "provision_empty_store",
    "set_base_dir", "normalize_orders", "ensure_seed",
    "load_data", "save_data", "load_wines", "save_wines",
    "load_sales", "save_sales", "load_orders", "save_orders",
    "load_returns", "save_returns", "load_staff", "save_staff",
    "load_customers", "save_customers", "load_messages", "save_messages",
    "load_sale_drafts", "save_sale_drafts",
    "load_inventory_logs", "save_inventory_logs",
    "load_categories", "add_category", "delete_category",
    "create_order", "register_offline_sale", "assign_order", "set_order_status",
    "create_sale_draft", "confirm_sale_draft", "reject_sale_draft", "cancel_sale_draft",
    "assign_sale_draft",
    "settle_order", "create_return", "complete_return", "toggle_wine",
    "add_wine", "update_wine", "add_customer", "add_address", "update_address",
    "delete_address", "set_default_address", "add_staff", "update_staff",
    "delete_staff", "add_message", "reply_message",
    "list_inventory_logs", "stocktake", "stock_in", "stock_out", "low_stock_wines",
]

#: 惰性加载的关系库后端（只有 DB 模式才 import，JSON 模式不需要装 SQLAlchemy）。
_db_backend = None

#: 连库失败且允许降级时置 True，之后一律走 JSON 后端，不再反复重试。
_fell_back = False


def _backend():
    """取当前生效的后端模块。

    Returns:
        module: ``db_backend`` 或 ``json_backend``。

    Raises:
        Exception: DB 模式初始化失败且 ``STORAGE_FALLBACK=0`` 时向上抛（fail-fast）。
    """
    global _db_backend, _fell_back
    if not config.is_db_mode() or _fell_back:
        return json_backend
    if _db_backend is None:
        try:
            from . import db_backend
            db_backend.ensure_schema()
            _db_backend = db_backend
        except Exception:
            if not config.STORAGE_FALLBACK:
                raise
            _fell_back = True
            return json_backend
    return _db_backend


def backend_name():
    """当前后端名，供启动日志 / 健康检查打印。

    Returns:
        str: ``"json"`` 或 ``"db:<方言>"``。
    """
    backend = _backend()
    if backend is json_backend:
        return "json"
    import db
    return "db:%s" % db.dialect_name()


def ensure_schema():
    """建表 / 初始化序号行（JSON 模式为空操作）。"""
    backend = _backend()
    if backend is not json_backend:
        backend.ensure_schema()


def provision_empty_store():
    """Create a clean business database without reusing an outer request session."""
    backend = _backend()
    if backend is json_backend:
        raise RuntimeError("Independent stores require database storage mode")
    return backend.provision_empty_store()


def init_app(app):
    """给 Flask 应用挂上事务边界：一个请求 = 一个事务（JSON 模式为空操作）。

    幂等：重复调用只会挂一次钩子，避免 before_request/teardown_request
    被登记多次导致一个请求开多个事务、teardown 多次提交。

    Args:
        app: Flask 应用实例。
    """
    if getattr(app, "_store_initialized", False):
        return
    backend = _backend()
    if backend is json_backend:
        app._store_initialized = True
        return

    @app.before_request
    def _store_begin_request():
        """请求开始：开事务。"""
        backend.begin_request()

    @app.teardown_request
    def _store_end_request(exc):
        """请求结束：无异常提交，有异常回滚。

        Args:
            exc: Flask 传入的未捕获异常，None 表示正常结束。
        """
        backend.end_request(commit=(exc is None))

    app._store_initialized = True


def set_base_dir(path):
    """把 7 个 JSON 文件重定向到别的目录（仅 JSON 后端有意义）。

    Args:
        path: 目标目录的绝对路径。
    """
    return _backend().set_base_dir(path)


def normalize_orders(orders):
    """历史兼容补全（纯函数，两个后端共用同一份实现）。

    Args:
        orders: 原始订单列表。

    Returns:
        list[dict]: 补全后的订单列表。
    """
    return json_backend.normalize_orders(orders)


# ===========================================================================
# A 组｜兼容门面
# ===========================================================================

def load_data():
    """读取酒品列表。

    Returns:
        list[dict]: 列表下标即 ``wine_index``。
    """
    return _backend().load_data()


def save_data(data):
    """整表写回酒品列表。

    Args:
        data: 酒品字典列表。
    """
    return _backend().save_data(data)


def load_wines():
    """``load_data`` 的语义化别名。

    Returns:
        list[dict]: 酒品字典列表。
    """
    return _backend().load_data()


def save_wines(data):
    """``save_data`` 的语义化别名。

    Args:
        data: 酒品字典列表。
    """
    return _backend().save_data(data)


def load_sales():
    """读取销售流水。

    Returns:
        list[dict]: 流水字典列表。
    """
    return _backend().load_sales()


def save_sales(data):
    """整表写回销售流水。

    Args:
        data: 流水字典列表。
    """
    return _backend().save_sales(data)


def load_orders():
    """读取订单列表（含历史兼容补全）。

    Returns:
        list[dict]: 订单字典列表。
    """
    return _backend().load_orders()


def save_orders(data):
    """整表写回订单列表。

    Args:
        data: 订单字典列表。
    """
    return _backend().save_orders(data)


def load_returns():
    """读取退换货单列表。

    Returns:
        list[dict]: 退换货单字典列表。
    """
    return _backend().load_returns()


def save_returns(data):
    """整表写回退换货单列表。

    Args:
        data: 退换货单字典列表。
    """
    return _backend().save_returns(data)


def load_staff():
    """读取业务员列表。

    Returns:
        list[dict]: 业务员字典列表。
    """
    return _backend().load_staff()


def save_staff(data):
    """整表写回业务员列表。

    Args:
        data: 业务员字典列表。
    """
    return _backend().save_staff(data)


def load_customers():
    """读取客户列表。

    Returns:
        list[dict]: 客户字典列表（含嵌套 addresses[]）。
    """
    return _backend().load_customers()


def save_customers(data):
    """整表写回客户列表。

    Args:
        data: 客户字典列表。
    """
    return _backend().save_customers(data)


def load_messages():
    """读取客户留言列表。

    Returns:
        list[dict]: 留言字典列表。
    """
    return _backend().load_messages()


def save_messages(data):
    """整表写回客户留言列表。

    Args:
        data: 留言字典列表。
    """
    return _backend().save_messages(data)


def load_sale_drafts():
    """读取线下登记草稿列表。

    Returns:
        list[dict]: 草稿字典列表。
    """
    return _backend().load_sale_drafts()


def save_sale_drafts(data):
    """整表写回线下登记草稿列表。

    Args:
        data: 草稿字典列表。
    """
    return _backend().save_sale_drafts(data)


def load_inventory_logs():
    """读取库存变动流水。

    Returns:
        list[dict]: 流水字典列表（按 ``id`` 升序 = 写入顺序）。
    """
    return _backend().load_inventory_logs()


def save_inventory_logs(data):
    """整表写回库存变动流水。

    Args:
        data: 流水字典列表。
    """
    return _backend().save_inventory_logs(data)


def load_categories():
    """读取品类列表（← categories.json / categories 表）。

    Returns:
        list[dict]: ``[{"id": int, "name": str}]``。
    """
    return _backend().load_categories()


def add_category(name):
    """新增品类（重名防护，双后端一致）。

    Args:
        name: 品类名称。

    Returns:
        int | None: 新品类 id；空名或重名返回 None。
    """
    return _backend().add_category(name)


def delete_category(cat_id):
    """删除品类（按 id）。

    Args:
        cat_id: 品类 id。

    Returns:
        bool: 命中并删除返回 True。
    """
    return _backend().delete_category(cat_id)


def ensure_seed(seed_wines, seed_staff):
    """首跑植入种子数据。

    Args:
        seed_wines: 示例酒品列表。
        seed_staff: 示例业务员列表（pw_hash 已生成）。
    """
    return _backend().ensure_seed(seed_wines, seed_staff)


# ===========================================================================
# B 组｜细粒度事务 API（DB 模式下单事务 + 行锁，推荐的写入姿势）
# ===========================================================================

def create_order(customer_id, info, raw_items):
    """创建订单：校验 → 落单 → 写流水 → 扣库存。

    Args:
        customer_id: 下单客户 id，可为 None。
        info: 收货信息 dict。
        raw_items: 前端购物车列表。

    Returns:
        dict: ``{"order_id", "items", "total", "bottles"}``。

    Raises:
        BizError: 服务端校验不通过。
    """
    return _backend().create_order(customer_id, info, raw_items)


def register_offline_sale(index, qty, staff_id, operator_role="admin", operator_name="老板"):
    """后台手工登记线下销售（写销售流水 + 扣库存 + 记 ``offline_sale_out`` 流水）。

    Args:
        index: wine_index。
        qty: 销售瓶数。
        staff_id: 业务员 id，可为 None。
        operator_role: 操作者角色，默认 ``"admin"``。
        operator_name: 操作者展示名，默认 ``"老板"``。

    Returns:
        bool: 成功 True。
    """
    return _backend().register_offline_sale(index, qty, staff_id, operator_role, operator_name)


def create_sale_draft(wine_index, qty, customer_info, staff_id, initiator_role, initiator_name):
    """创建线下登记销售草稿（不扣库存、不写销售流水、不进报表）。

    Args:
        wine_index: 酒品列表下标。
        qty: 销售瓶数（>0）。
        customer_info: 客户基础信息 dict。
        staff_id: 经手业务员 id，**必填且必须在册**；缺失或非法一律抛 BizError
            （草稿一旦无归属，后续业务员全都碰不到，只能由老板改派，故落库前卡死）。
        initiator_role: "admin" | "delivery"。
        initiator_name: 发起方展示名。

    Returns:
        dict: 新建的草稿。

    Raises:
        BizError: 校验不通过（含 "必须指定经手业务员" / "经手业务员不存在或已停用"）。
    """
    return _backend().create_sale_draft(wine_index, qty, customer_info, staff_id, initiator_role, initiator_name)


def confirm_sale_draft(draft_id, actor_role, actor_name, actor_staff_id=None):
    """确认草稿 → 转化为正式销售（对方角色才能确认 + 归属校验）。

    Args:
        draft_id: 草稿 id。
        actor_role: 操作方角色（"admin" | "delivery"），须与发起方不同。
        actor_name: 操作方展示名。
        actor_staff_id: 操作方业务员 id（delivery 必传，admin 传 None）。

    Returns:
        dict | False: 成功返回结果 dict；不存在 / 已处理 / 角色不匹配 / 越权
            一律返回 False（零副作用，不区分原因以免泄漏存在性）。
    """
    return _backend().confirm_sale_draft(draft_id, actor_role, actor_name, actor_staff_id)


def reject_sale_draft(draft_id, actor_name, reason, actor_role=None, actor_staff_id=None):
    """驳回草稿（仅 pending 可驳回，无账面影响）。

    Args:
        draft_id: 草稿 id。
        actor_name: 驳回方展示名。
        reason: 驳回原因。
        actor_role: 操作方角色（"admin" | "delivery"）；None 视为未知身份 → 拒绝。
        actor_staff_id: 操作方业务员 id（delivery 必传）。

    Returns:
        bool: 命中并驳回返回 True；不存在 / 已处理 / 越权返回 False。
    """
    return _backend().reject_sale_draft(draft_id, actor_name, reason, actor_role, actor_staff_id)


def cancel_sale_draft(draft_id, actor_role, actor_staff_id=None):
    """发起方撤回自己的草稿（仅 pending、角色匹配 + 归属校验）。

    Args:
        draft_id: 草稿 id。
        actor_role: 请求撤回的角色，须与草稿发起方一致。
        actor_staff_id: 操作方业务员 id（delivery 必传）。

    Returns:
        bool: 命中并撤回返回 True；否则 False。
    """
    return _backend().cancel_sale_draft(draft_id, actor_role, actor_staff_id)


def assign_sale_draft(draft_id, staff_id, actor_role):
    """老板给未分配 / 需改派的 pending 草稿指定经手业务员。

    Args:
        draft_id: 草稿 id。
        staff_id: 目标业务员 id，必填且必须在册。
        actor_role: 操作方角色；仅 "admin" 可用，其余一律 False。

    Returns:
        bool: 成功 True；非 admin / 草稿不存在 / 非 pending 返回 False。

    Raises:
        BizError: staff_id 缺失或不在册。
    """
    return _backend().assign_sale_draft(draft_id, staff_id, actor_role)


def assign_order(oid, sid):
    """分配 / 改派业务员并回填流水业绩。

    Args:
        oid: 订单号。
        sid: 业务员 id，可为 None。

    Returns:
        bool: 订单存在并已更新返回 True。
    """
    return _backend().assign_order(oid, sid)


def set_order_status(oid, status, require_staff_id=None, require_status=None):
    """更新订单状态（带可选前置条件）。

    Args:
        oid: 订单号。
        status: 目标状态。
        require_staff_id: 若给出，仅当订单属于该业务员才更新。
        require_status: 若给出，仅当订单当前状态匹配才更新。

    Returns:
        bool: 实际发生更新返回 True。
    """
    return _backend().set_order_status(oid, status, require_staff_id, require_status)


def settle_order(oid, sid):
    """业务员确认货到付款收款（幂等）。

    Args:
        oid: 订单号。
        sid: 业务员 id。

    Returns:
        bool: 本次真正结清返回 True。
    """
    return _backend().settle_order(oid, sid)


def create_return(oid, rtype, reason):
    """创建退换货单。

    Args:
        oid: 订单号。
        rtype: "退货" 或 "换货"。
        reason: 原因文本。

    Returns:
        int | None: 新退货单号。
    """
    return _backend().create_return(oid, rtype, reason)


def complete_return(rid, operator_role="admin", operator_name="老板"):
    """完成退换货（退货回补库存 + 负数冲减营收 + 记 ``return_in`` 流水，含幂等闸门）。

    Args:
        rid: 退货单号。
        operator_role: 操作者角色，默认 ``"admin"``。
        operator_name: 操作者展示名，默认 ``"老板"``。

    Returns:
        bool: 本次真正完成返回 True。
    """
    return _backend().complete_return(rid, operator_role, operator_name)


def toggle_wine(index):
    """上 / 下架切换。

    Args:
        index: wine_index。

    Returns:
        bool: 索引合法返回 True。
    """
    return _backend().toggle_wine(index)


def add_wine(fields):
    """新增酒品。

    Args:
        fields: 酒品字段 dict。

    Returns:
        int: 新酒品的 wine_index。
    """
    return _backend().add_wine(fields)


def update_wine(index, fields, operator_role=None, operator_name=None):
    """更新酒品（**merge 语义**：``fields`` 里没有的键沿用旧值）+ 库存差异留痕。

    ⚠️ 调用契约：``fields`` 里**只能放本次表单确实提交了的键**。
    ⛔ 禁止「不存在就给 None」的写法（例如把 ``deleted`` 也塞进去），
    否则 T1（编辑已下架酒品后自动上架）会复活。

    Args:
        index: wine_index。
        fields: 本次实际提交的字段 dict。
        operator_role: 操作者角色，用于库存差异留痕。
        operator_name: 操作者展示名。

    Returns:
        bool: 索引合法返回 True。
    """
    return _backend().update_wine(index, fields, operator_role, operator_name)


def add_customer(username, pw_hash, name, phone, district):
    """注册客户。

    Args:
        username: 登录名。
        pw_hash: 密码哈希。
        name: 姓名。
        phone: 手机号。
        district: 片区。

    Returns:
        int | None: 新客户 id；用户名重复返回 None。
    """
    return _backend().add_customer(username, pw_hash, name, phone, district)


def add_address(cid, fields):
    """新增收货地址。

    Args:
        cid: 客户 id。
        fields: 地址字段 dict。

    Returns:
        dict | None: 新地址。
    """
    return _backend().add_address(cid, fields)


def update_address(cid, aid, fields):
    """编辑收货地址。

    Args:
        cid: 客户 id。
        aid: 地址内部序号。
        fields: 新字段 dict。

    Returns:
        bool: 命中并更新返回 True。
    """
    return _backend().update_address(cid, aid, fields)


def delete_address(cid, aid):
    """删除收货地址。

    Args:
        cid: 客户 id。
        aid: 地址内部序号。

    Returns:
        bool: 客户存在返回 True。
    """
    return _backend().delete_address(cid, aid)


def set_default_address(cid, aid):
    """设置默认收货地址。

    Args:
        cid: 客户 id。
        aid: 地址内部序号。

    Returns:
        bool: 客户存在返回 True。
    """
    return _backend().set_default_address(cid, aid)


def add_staff(name, phone, area):
    """新增业务员。

    Args:
        name: 姓名。
        phone: 手机号。
        area: 负责片区。

    Returns:
        int: 新业务员 id。
    """
    return _backend().add_staff(name, phone, area)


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
    return _backend().update_staff(sid, name, phone, area)


def delete_staff(sid):
    """物理删除业务员。

    Args:
        sid: 业务员 id。

    Returns:
        bool: 恒为 True。
    """
    return _backend().delete_staff(sid)


def add_message(customer, staff, content):
    """客户留言。

    Args:
        customer: 客户 dict。
        staff: 业务员 dict。
        content: 留言正文。

    Returns:
        int: 新留言 id。
    """
    return _backend().add_message(customer, staff, content)


def reply_message(mid, reply):
    """回复客户留言。

    Args:
        mid: 留言 id。
        reply: 回复正文。

    Returns:
        bool: 命中并回复返回 True。
    """
    return _backend().reply_message(mid, reply)


# ===========================================================================
# C 组｜库存查询 / 盘点 / 入库
# ===========================================================================

def list_inventory_logs(wine_index=None, change_type=None,
                        date_from=None, date_to=None, limit=None):
    """按条件查询库存变动流水。

    Args:
        wine_index: 精确匹配的酒品下标；None / 空串不过滤。
        change_type: 精确匹配的变动类型；非法值返回 ``[]``。
        date_from: 起始日 ``"YYYY-MM-DD"``，闭区间。
        date_to: 结束日 ``"YYYY-MM-DD"``，闭区间。
        limit: 最多返回条数；None 或 <=0 表示不限。

    Returns:
        list[dict]: 按 ``date DESC, id DESC`` 排序后再截断的流水列表。
    """
    return _backend().list_inventory_logs(wine_index, change_type, date_from, date_to, limit)


def stocktake(wine_index, actual, reason="", operator_role="admin", operator_name="老板"):
    """库存盘点：库存改成实盘数并记 ``stocktake`` 流水（⛔ 不碰 sales，不影响毛利）。

    Args:
        wine_index: 酒品下标。
        actual: 实盘数量（瓶），>= 0。
        reason: 盘点备注。
        operator_role: 操作者角色。
        operator_name: 操作者展示名。

    Returns:
        dict | False: 统一返回契约；酒品不存在返回 False。
            盘平时 ``changed=False`` 且不写流水。

    Raises:
        BizError: ``actual`` 非法。
    """
    return _backend().stocktake(wine_index, actual, reason, operator_role, operator_name)


def stock_in(wine_index, qty, unit_cost=None, reason="",
             operator_role="admin", operator_name="老板"):
    """手动入库：库存 ``+qty`` 并记 ``purchase_in`` 流水。

    ⛔ ``unit_cost`` 只留档进流水，绝不回写酒品的 ``cost_price``。

    Args:
        wine_index: 酒品下标。
        qty: 入库数量（瓶），> 0。
        unit_cost: 本次进价（元/瓶），可为 None。
        reason: 入库备注。
        operator_role: 操作者角色。
        operator_name: 操作者展示名。

    Returns:
        dict | False: 统一返回契约；酒品不存在返回 False。

    Raises:
        BizError: ``qty <= 0`` 或 ``unit_cost < 0``。
    """
    return _backend().stock_in(wine_index, qty, unit_cost, reason, operator_role, operator_name)


def stock_out(wine_index, qty, reason="",
              operator_role="admin", operator_name="老板"):
    """老板手动出库：库存 ``-qty`` 并记 ``manual_out`` 流水（⛔ 不碰 sales，不影响毛利）。

    Args:
        wine_index: 酒品下标。
        qty: 出库数量（瓶），> 0。
        reason: 出库备注（报损 / 领用 / 调拨 等）。
        operator_role: 操作者角色，默认 ``"admin"``。
        operator_name: 操作者展示名，默认 ``"老板"``。

    Returns:
        dict | False: 统一返回契约；酒品不存在返回 False。

    Raises:
        BizError: ``qty <= 0`` 或出库数量超过当前库存。
    """
    return _backend().stock_out(wine_index, qty, reason, operator_role, operator_name)


def low_stock_wines():
    """列出低于安全库存的在售酒品（「缺货」∪「预警」，已下架不计）。

    Returns:
        list[dict]: ``[{"wine_index", "name", "stock", "safety_stock",
            "cost_price", "status"}]``，缺货在前，其次按库存升序。
    """
    return _backend().low_stock_wines()
