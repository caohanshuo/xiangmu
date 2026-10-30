# -*- coding: utf-8 -*-
"""关系数据库后端：与 ``json_backend`` **同名、同签名、同返回值形态** 的实现。

铁律（违反任何一条都会翻车）
----------------------------
1. **绝不把 ORM 实体返回出去**。app.py 的路由会往返回值里塞临时字段
   （``home`` 注 ``img``、``detail`` 注 ``sold_7d``、``admin_staff`` 注 ``total``、
   ``admin_returns`` 注 ``customer/items_txt``）且不保存。若返回 ORM 实体，
   这些赋值会被 SQLAlchemy 自动 flush 写库 → 报错或脏数据。
   本模块所有出参一律经 ``dto.*_to_dict()`` 转成游离普通 dict。
2. **数据库无关**。方言差异全部封在 ``db.py``：SQLite 用 ``BEGIN IMMEDIATE``
   拿写锁，MySQL 用 ``SELECT ... FOR UPDATE`` 拿行锁，本模块只管调用。
3. **A 组整表写必须同步 id_seq 水位**。路由自己用 ``max(id)+1`` 算的新号绕过了
   分配器，``save_*`` 收尾调 ``db.bump_seq()`` 把水位抬上去，
   保证 B 组事务 API 之后分配的号不会撞车。

事务边界
--------
* **请求作用域**（``begin_request`` / ``end_request``，由 ``store.init_app`` 挂到
  Flask 的 before/teardown 钩子）：**一个 HTTP 请求 = 一个事务**。
  这是本次迁移能在「路由零改动」前提下根治丢更新的关键 —— app.py 的写路由
  全都是 ``load_xxx() → 改内存 → save_xxx()`` 的读-改-写，只有把 load 和 save
  圈进同一个事务、并在事务开头拿到互斥锁，两个并发请求才不会互相覆盖。
  锁的实现是 ``id_seq`` 里一行 ``_lock_global`` 的行锁（MySQL 侧 FOR UPDATE，
  SQLite 侧由 BEGIN IMMEDIATE 兜底），跨进程有效（商城/后台是两个进程）。
* **自治作用域**（不在请求里，例如迁移脚本、后台任务）：每次调用自成一个事务。

已知取舍：请求作用域会把整个请求串行化。本系统是单店铺量级（几十行数据、
个位数并发），换来的是「路由一行不改 + 零丢更新」，这笔买卖划算。
"""
import threading
from contextlib import contextmanager
from datetime import datetime

from sqlalchemy import func, select
from werkzeug.security import generate_password_hash

import config
import db
import models

from .dto import (CHANGE_TYPES, DEFAULT_WAREHOUSE, DT_FMT, BizError,
                  apply_address, apply_customer, apply_inventory_log,
                  apply_item, apply_message, apply_order, apply_return,
                  apply_sale, apply_sale_draft, apply_staff, apply_wine,
                  assert_draft_staff_id, can_actor_touch_draft, cost_total_of,
                  customer_to_dict, inventory_date_bounds,
                  inventory_log_to_dict, load_index_map, merge_wine_fields,
                  message_to_dict, new_inventory_log, order_to_dict,
                  origin_cost_unit, return_to_dict, sale_draft_to_dict,
                  sale_to_dict, snapshot_cost_unit, staff_to_dict,
                  stock_status, wine_to_dict)

#: ``id_seq`` 表里充当「全局互斥锁」的那一行的主键。
#: 它只被 SELECT ... FOR UPDATE，不参与序号分配，因此 next_val 永远是 0。
GLOBAL_LOCK = "_lock_global"

#: 线程本地的请求作用域（Flask 每个请求一个线程）。
_local = threading.local()


# ===========================================================================
# 事务边界
# ===========================================================================

def begin_request():
    """进入请求作用域：本线程后续所有读写共用一个事务。

    幂等：若上一个请求异常退出留下了残留会话，先回滚清理再开新的。
    """
    stale = getattr(_local, "session", None)
    if stale is not None:
        end_request(commit=False)
    _local.session = db.get_session()
    _local.locked = False


def end_request(commit=True):
    """退出请求作用域：提交或回滚，并总是关闭会话。

    Args:
        commit: True 提交，False 回滚。

    Raises:
        Exception: 提交失败时回滚后原样抛出（fail-fast，绝不静默吞掉写丢失）。
    """
    session = getattr(_local, "session", None)
    _local.session = None
    _local.locked = False
    if session is None:
        return
    try:
        if commit:
            session.commit()
        else:
            session.rollback()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def in_request_scope():
    """当前线程是否处于请求作用域。

    Returns:
        bool: True 表示读写会挂在同一个事务上。
    """
    return getattr(_local, "session", None) is not None


def _lock_global(session):
    """拿全局互斥锁（同一事务内只拿一次）。

    MySQL：``SELECT ... FOR UPDATE`` 真行锁；
    SQLite：``with_for_update()`` 被方言忽略，但这条 SELECT 会触发
    ``db.py`` 注册的 ``BEGIN IMMEDIATE``，等价地拿到写锁。

    Args:
        session: 活动会话。
    """
    if session is getattr(_local, "session", None) and getattr(_local, "locked", False):
        return
    row = session.execute(
        select(models.IdSeq).where(models.IdSeq.seq_name == GLOBAL_LOCK).with_for_update()
    ).scalar_one_or_none()
    if row is None:
        session.add(models.IdSeq(seq_name=GLOBAL_LOCK, next_val=0))
        session.flush()
    if session is getattr(_local, "session", None):
        _local.locked = True


@contextmanager
def _txn(write=False):
    """统一的事务上下文。

    在请求作用域内复用同一个会话且**不提交**（由 ``end_request`` 统一提交），
    并且无论读写都先拿全局锁 —— 因为路由的读-改-写跨了 load/save 两次调用，
    只锁写的那一半没有意义。

    在请求作用域外每次调用自成一个事务：读不加锁，写加锁。

    Args:
        write: 是否为写操作（仅影响自治作用域是否加锁）。

    Yields:
        Session: 可用的会话。
    """
    session = getattr(_local, "session", None)
    if session is not None:
        _lock_global(session)
        yield session
        return

    session = db.get_session()
    try:
        if write:
            _lock_global(session)
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def ensure_schema():
    """建表（幂等）并确保全局锁行、序号行存在。

    进程启动、迁移脚本、测试脚本都可以随便调，不会重复建表。
    """
    db.create_all()
    with _txn(write=False) as session:
        names = set(session.execute(select(models.IdSeq.seq_name)).scalars().all())
        if GLOBAL_LOCK not in names:
            session.add(models.IdSeq(seq_name=GLOBAL_LOCK, next_val=0))
        for name, default in db.SEQ_DEFAULTS.items():
            if name not in names:
                session.add(models.IdSeq(seq_name=name, next_val=default))
        session.flush()


def provision_empty_store():
    """Provision one tenant DB in a standalone transaction.

    This intentionally bypasses ``_txn`` because owner registration itself is
    an HTTP request and therefore already has a session for another store.
    """
    db.create_all()
    with db.session_scope() as session:
        names = set(session.execute(select(models.IdSeq.seq_name)).scalars().all())
        if GLOBAL_LOCK not in names:
            session.add(models.IdSeq(seq_name=GLOBAL_LOCK, next_val=0))
        for name, default in db.SEQ_DEFAULTS.items():
            if name not in names:
                session.add(models.IdSeq(seq_name=name, next_val=default))
        category_count = session.execute(
            select(func.count()).select_from(models.Category)).scalar()
        if not category_count:
            for index, name in enumerate(DEFAULT_CATEGORIES, 1):
                session.add(models.Category(id=index, name=name))
        session.flush()


def reset_all():
    """清空全部业务数据（迁移脚本 ``--reset`` 用，序号水位一并归零）。"""
    ensure_schema()
    with _txn(write=True) as session:
        for table in models.TRUNCATE_ORDER:
            if table == "id_seq":
                continue
            session.execute(models.Base.metadata.tables[table].delete())
        for name, default in db.SEQ_DEFAULTS.items():
            db.reset_seq(session, name, default)
        session.flush()


def set_base_dir(path):
    """JSON 后端专用接口，DB 模式下是空操作（保持门面签名一致）。

    Args:
        path: 被忽略。
    """
    return None


def _now():
    """当前时间原文。

    Returns:
        str: ``"%Y-%m-%d %H:%M"``。
    """
    return datetime.now().strftime(DT_FMT)


# ===========================================================================
# A 组｜兼容门面 —— 整表读 / 整表写（与原 app.py 同名同签名同返回形状）
# ===========================================================================

def load_data():
    """读取酒品列表（按 ``sort_index`` 升序，下标即 ``wine_index``）。

    Returns:
        list[dict]: 与 data.json 逐键同形的游离字典列表。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.Wine).order_by(models.Wine.sort_index)).scalars().all()
        return [wine_to_dict(w) for w in rows]


def save_data(data):
    """整表写回酒品列表：按列表下标（= ``sort_index``）对齐 upsert，多余行删除。

    ``wines.id`` 是订单行 / 流水的外键目标，因此**绝不重建行**，
    只在原行上就地更新，保证历史引用不断。

    Args:
        data: 酒品字典列表。
    """
    rows = data or []
    with _txn(write=True) as session:
        existing = {int(w.sort_index): w
                    for w in session.execute(select(models.Wine)).scalars().all()}
        for i, record in enumerate(rows):
            wine = existing.pop(i, None)
            if wine is None:
                wine = models.Wine()
                session.add(wine)
            apply_wine(wine, record)
            wine.sort_index = i
        for wine in existing.values():
            session.delete(wine)
        session.flush()
        db.bump_seq(session, "wine_sort", len(rows))


def load_sales():
    """读取销售流水（按写入顺序 = 主键升序）。

    Returns:
        list[dict]: 与 sales.json 同形的游离字典列表。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.Sale).order_by(models.Sale.id)).scalars().all()
        return [sale_to_dict(s) for s in rows]


def save_sales(data):
    """整表写回销售流水：按序位对齐 upsert（流水无业务主键，只增不改序）。

    Args:
        data: 流水字典列表。
    """
    rows = data or []
    with _txn(write=True) as session:
        existing = session.execute(
            select(models.Sale).order_by(models.Sale.id)).scalars().all()
        idx2id = load_index_map(session)
        if len(existing) > len(rows):
            for sale in existing[len(rows):]:
                session.delete(sale)
            session.flush()
            existing = existing[:len(rows)]
        for i, record in enumerate(rows):
            sale = existing[i] if i < len(existing) else None
            if sale is None:
                sale = models.Sale()
                session.add(sale)
            apply_sale(sale, record, idx2id)
        session.flush()


def normalize_orders(orders):
    """历史兼容补全（DB 模式下 DTO 已保证键齐全，这里保持接口一致原样返回）。

    Args:
        orders: 订单字典列表。

    Returns:
        list[dict]: 同一个对象。
    """
    return orders


def load_orders():
    """读取订单列表（按 ``order_id`` 升序 = 原 JSON 的追加顺序）。

    Returns:
        list[dict]: 与 orders.json 同形、且已含全部兼容字段的游离字典列表。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.Order).order_by(models.Order.order_id)).scalars().all()
        return [order_to_dict(o) for o in rows]


def _sync_items(session, order, items, idx2id):
    """把订单行数组同步到子表（按序位对齐，多删少补）。

    Args:
        session: 活动会话。
        order: models.Order 实例。
        items: items 字典列表。
        idx2id: ``{sort_index: wines.id}`` 映射。
    """
    rows = items or []
    current = list(order.items)
    if len(current) > len(rows):
        for extra in current[len(rows):]:
            order.items.remove(extra)
        # 先落删除：否则缩表时 (order_id, line_no) 唯一键会在同一次 flush 里撞车
        session.flush()
        current = current[:len(rows)]
    for i, record in enumerate(rows):
        item = current[i] if i < len(current) else None
        if item is None:
            item = models.OrderItem()
            order.items.append(item)
        apply_item(item, record, i, idx2id)


def save_orders(data):
    """整表写回订单列表：按 ``order_id`` upsert，多余单删除，同步 id_seq 水位。

    Args:
        data: 订单字典列表。
    """
    rows = data or []
    with _txn(write=True) as session:
        existing = {int(o.order_id): o
                    for o in session.execute(select(models.Order)).scalars().all()}
        idx2id = load_index_map(session)
        max_id = -1
        for record in rows:
            oid = int(record.get("order_id", 0) or 0)
            order = existing.pop(oid, None)
            if order is None:
                order = models.Order()
                session.add(order)
            apply_order(order, record)
            order.order_id = oid
            _sync_items(session, order, record.get("items", []), idx2id)
            max_id = max(max_id, oid)
        for order in existing.values():
            session.delete(order)
        session.flush()
        db.bump_seq(session, "order_id", max_id + 1)


def load_returns():
    """读取退换货单列表（按 ``return_id`` 升序）。

    Returns:
        list[dict]: 与 returns.json 同形的游离字典列表。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.OrderReturn).order_by(models.OrderReturn.return_id)).scalars().all()
        return [return_to_dict(r) for r in rows]


def save_returns(data):
    """整表写回退换货单列表：按 ``return_id`` upsert，同步 id_seq 水位。

    Args:
        data: 退换货单字典列表。
    """
    rows = data or []
    with _txn(write=True) as session:
        existing = {int(r.return_id): r
                    for r in session.execute(select(models.OrderReturn)).scalars().all()}
        max_id = -1
        for record in rows:
            rid = int(record.get("return_id", 0) or 0)
            ret = existing.pop(rid, None)
            if ret is None:
                ret = models.OrderReturn()
                session.add(ret)
            apply_return(ret, record)
            ret.return_id = rid
            max_id = max(max_id, rid)
        for ret in existing.values():
            session.delete(ret)
        session.flush()
        db.bump_seq(session, "return_id", max_id + 1)


def load_staff():
    """读取业务员列表（按 id 升序）。

    Returns:
        list[dict]: 与 staff.json 同形的游离字典列表。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.Staff).order_by(models.Staff.id)).scalars().all()
        return [staff_to_dict(s) for s in rows]


def save_staff(data):
    """整表写回业务员列表：按 id upsert，多余行**物理删除**（既有行为，陷阱 P5）。

    Args:
        data: 业务员字典列表。
    """
    rows = data or []
    with _txn(write=True) as session:
        existing = {int(s.id): s
                    for s in session.execute(select(models.Staff)).scalars().all()}
        keep = []
        max_id = 0
        for record in rows:
            sid = int(record.get("id", 0) or 0)
            staff = existing.pop(sid, None)
            if staff is None:
                staff = models.Staff()
                keep.append((staff, record))
            else:
                apply_staff(staff, record)
            max_id = max(max_id, sid)
        # 先删后插：老行被删、新行复用同一个 username 时不会撞唯一键
        for staff in existing.values():
            session.delete(staff)
        session.flush()
        for staff, record in keep:
            apply_staff(staff, record)
            session.add(staff)
        session.flush()
        db.bump_seq(session, "staff_id", max_id + 1)


def _sync_addresses(session, customer, addresses):
    """把收货地址数组同步到子表（按 ``local_id`` 对齐，保持原数组顺序）。

    Args:
        session: 活动会话。
        customer: models.Customer 实例。
        addresses: 地址字典列表。
    """
    rows = addresses or []
    current = {int(a.local_id): a for a in customer.addresses}
    wanted = []
    for i, record in enumerate(rows):
        local_id = int(record.get("id", i + 1) or (i + 1))
        addr = current.pop(local_id, None)
        if addr is None:
            addr = models.CustomerAddress()
            customer.addresses.append(addr)
        apply_address(addr, record, i)
        addr.local_id = local_id
        wanted.append(addr)
    for addr in current.values():
        customer.addresses.remove(addr)
    session.flush()


def load_customers():
    """读取客户列表（按 id 升序，含嵌套 addresses[]）。

    Returns:
        list[dict]: 与 customers.json 同形的游离字典列表。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.Customer).order_by(models.Customer.id)).scalars().all()
        return [customer_to_dict(c) for c in rows]


def save_customers(data):
    """整表写回客户列表：按 id upsert，地址子表按 ``local_id`` 同步。

    Args:
        data: 客户字典列表。
    """
    rows = data or []
    with _txn(write=True) as session:
        existing = {int(c.id): c
                    for c in session.execute(select(models.Customer)).scalars().all()}
        pending = []
        max_id = 0
        for record in rows:
            cid = int(record.get("id", 0) or 0)
            customer = existing.pop(cid, None)
            if customer is None:
                customer = models.Customer()
                session.add(customer)
            apply_customer(customer, record)
            customer.id = cid
            pending.append((customer, record.get("addresses", [])))
            max_id = max(max_id, cid)
        for customer in existing.values():
            session.delete(customer)
        session.flush()
        for customer, addresses in pending:
            _sync_addresses(session, customer, addresses)
        session.flush()
        db.bump_seq(session, "customer_id", max_id + 1)


def load_messages():
    """读取客户留言列表（按 id 升序）。

    Returns:
        list[dict]: 与 messages.json 同形的游离字典列表。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.Message).order_by(models.Message.id)).scalars().all()
        return [message_to_dict(m) for m in rows]


def save_messages(data):
    """整表写回客户留言列表：按 id upsert，同步 id_seq 水位。

    Args:
        data: 留言字典列表。
    """
    rows = data or []
    with _txn(write=True) as session:
        existing = {int(m.id): m
                    for m in session.execute(select(models.Message)).scalars().all()}
        max_id = 0
        for record in rows:
            mid = int(record.get("id", 0) or 0)
            message = existing.pop(mid, None)
            if message is None:
                message = models.Message()
                session.add(message)
            apply_message(message, record)
            message.id = mid
            max_id = max(max_id, mid)
        for message in existing.values():
            session.delete(message)
        session.flush()
        db.bump_seq(session, "message_id", max_id + 1)


def load_sale_drafts():
    """读取线下登记草稿列表（按 id 升序）。

    Returns:
        list[dict]: 与 sale_drafts.json 同形的游离字典列表。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.SaleDraft).order_by(models.SaleDraft.id)).scalars().all()
        return [sale_draft_to_dict(d) for d in rows]


def save_sale_drafts(data):
    """整表写回线下登记草稿列表：按 id upsert，多余行删除，同步 id_seq 水位。

    Args:
        data: 草稿字典列表。
    """
    rows = data or []
    with _txn(write=True) as session:
        existing = {int(d.id): d
                    for d in session.execute(select(models.SaleDraft)).scalars().all()}
        max_id = 0
        for record in rows:
            did = int(record.get("id", 0) or 0)
            draft = existing.pop(did, None)
            if draft is None:
                draft = models.SaleDraft()
                session.add(draft)
            apply_sale_draft(draft, record)
            draft.id = did
            max_id = max(max_id, did)
        for draft in existing.values():
            session.delete(draft)
        session.flush()
        db.bump_seq(session, "sale_draft_id", max_id + 1)


def load_inventory_logs():
    """读取库存变动流水（按 ``id`` 升序 = 写入顺序）。

    Returns:
        list[dict]: 与 inventory_logs.json 逐键同形的游离字典列表
            （⛔ 不含 ``wine_id``，见 ``dto.inventory_log_to_dict``）。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.InventoryLog).order_by(models.InventoryLog.id)).scalars().all()
        return [inventory_log_to_dict(l) for l in rows]


def save_inventory_logs(data):
    """整表写回库存变动流水：按 ``id`` upsert，多余行删除，同步 id_seq 水位。

    ``inventory_logs.id`` 是 ``autoincrement=False`` 的显式主键（与 json 侧的
    ``max(id)+1`` 分配器对齐），所以这里必须自己把号写进去；收尾 ``bump_seq``
    把水位抬到 ``max(id)+1``，避免之后 B 组 API 分配出撞车的号。

    Args:
        data: 流水字典列表。
    """
    rows = data or []
    with _txn(write=True) as session:
        existing = {int(l.id): l
                    for l in session.execute(select(models.InventoryLog)).scalars().all()}
        idx2id = load_index_map(session)
        max_id = 0
        for record in rows:
            lid = int(record.get("id", 0) or 0)
            if lid <= 0:
                # 兜底：外部喂进来的裸字典没带号，就地补一个，绝不让 0 号撞主键
                lid = db.next_seq(session, "inventory_log_id")
            log = existing.pop(lid, None)
            if log is None:
                log = models.InventoryLog()
                session.add(log)
            apply_inventory_log(log, record, idx2id)
            log.id = lid
            max_id = max(max_id, lid)
        for log in existing.values():
            session.delete(log)
        session.flush()
        db.bump_seq(session, "inventory_log_id", max_id + 1)


# ===========================================================================
# B 组｜细粒度业务 API —— 单事务 + 行锁，天然并发安全
# ===========================================================================

def _wines_for_update(session):
    """加锁读取全部酒品（下单 / 退货回补库存的临界区入口）。

    Args:
        session: 活动会话。

    Returns:
        list[models.Wine]: 按 ``sort_index`` 升序、已加行锁的酒品行。
    """
    return session.execute(
        select(models.Wine).order_by(models.Wine.sort_index).with_for_update()
    ).scalars().all()


# ---------------------------------------------------------------------------
# 库存流水 helper（**只 add + flush，绝不 commit**）
# ---------------------------------------------------------------------------
#
# ★ K3：库存变更与流水必须同事务。helper 里一旦出现 commit，就会把调用方尚未
#   完成的半截写入提前落库 —— 后续任何一步抛异常，回滚只能回掉「commit 之后」
#   的部分，库存和流水就此对不上。所以这里只 flush（拿到自增 / 让约束提前报错），
#   提交权永远留给 ``_txn`` / ``end_request``。

def _add_inventory_log(session, wine, change_type, stock_before, stock_after,
                       date, **kw):
    """在当前事务内追加一条库存流水。

    ``qty_change`` 由 ``dto.new_inventory_log`` 用 ``stock_after - stock_before``
    算出，调用方**不需要也不允许**自己传数量（K4）。

    Args:
        session: 当前写事务的会话。
        wine: models.Wine 实例（已在本事务内加锁读出）。
        change_type: 见 ``dto.CHANGE_TYPES``。
        stock_before: 变动前库存。
        stock_after: 变动后库存。
        date: 变动时间原文（``DT_FMT``）。
        **kw: ``order_id`` / ``draft_id`` / ``return_id`` / ``staff_id`` /
            ``operator_role`` / ``operator_name`` / ``reason`` / ``unit_cost`` /
            ``warehouse``，语义见 ``dto.new_inventory_log``。

    Returns:
        dict: 新流水的游离字典（与 json 侧 ``_append_inventory_log`` 同形）。
    """
    idx = int(wine.sort_index)
    record = new_inventory_log(
        db.next_seq(session, "inventory_log_id"), idx, wine.name, change_type,
        stock_before, stock_after, date, **kw)
    row = models.InventoryLog()
    apply_inventory_log(row, record, {idx: int(wine.id)})
    session.add(row)
    session.flush()
    return record


def _wine_cost_unit(wine):
    """取酒品当下的单瓶成本（销售时的成本快照来源）。

    ⚠️ 判定统一委托给 ``dto.snapshot_cost_unit``：进价未维护（<=0）返回 **None**
    而不是 0，避免「没填进价的酒」被静默算成 100% 毛利（K7 / §1.6）。
    与 json 后端共用同一个纯函数，双端不可能漂移。

    Args:
        wine: models.Wine 实例。

    Returns:
        int | None: 单瓶成本快照；未维护返回 None（= 成本待补）。
    """
    return snapshot_cost_unit(getattr(wine, "cost_price", 0))


def _stock_change_result(index, wine_name, stock_before, stock_after, log_id):
    """拼装 ``stocktake`` / ``stock_in`` 的统一返回值（§3.4）。

    Args:
        index: wine_index。
        wine_name: 酒品名。
        stock_before: 变动前库存。
        stock_after: 变动后库存。
        log_id: 新流水 id；未写流水时为 None。

    Returns:
        dict: 与 json 后端逐键同形的结果字典。
    """
    return {
        "wine_index": int(index),
        "wine_name": wine_name or "",
        "stock_before": int(stock_before),
        "stock_after": int(stock_after),
        "qty_change": int(stock_after) - int(stock_before),
        "changed": log_id is not None,
        "log_id": log_id,
    }


def create_order(customer_id, info, raw_items):
    """创建订单：校验 → 落单 → 写流水 → 扣库存（单事务 + 行锁）。

    与 ``json_backend.create_order`` 行为逐条等价，差别只在并发安全：
    这里 ``SELECT ... FOR UPDATE`` 锁住酒品行，``id_seq`` 分配订单号，
    因此并发下不会超卖、不会重号、不会丢单。

    Args:
        customer_id: 下单客户 id，可为 None。
        info: 收货信息 dict（customer/phone/address/district/address_id/remark）。
        raw_items: 前端购物车列表，元素形如 ``{"index": 0, "qty": 1, "mode": "瓶"}``。

    Returns:
        dict: ``{"order_id", "items", "total", "bottles"}``。

    Raises:
        BizError: 任何一条服务端校验不通过。
    """
    if not raw_items:
        raise BizError("购物车为空", 400)
    with _txn(write=True) as session:
        wines = _wines_for_update(session)
        by_index = {int(w.sort_index): w for w in wines}
        count = len(wines)

        order_items = []
        total = 0
        bottles = 0
        for raw in raw_items:
            try:
                idx = int(raw["index"])
                qty = int(raw["qty"])
                mode = raw.get("mode", "瓶")
            except (KeyError, ValueError, TypeError):
                raise BizError("订单数据异常", 400)
            if idx < 0 or idx >= count:
                raise BizError("商品不存在", 400)
            wine = by_index.get(idx)
            if wine is None:
                raise BizError("商品不存在", 400)
            if qty <= 0:
                raise BizError("数量必须大于 0", 400)
            if wine.deleted:
                raise BizError("【%s】已下架" % wine.name, 400)
            if mode == "箱":
                unit = int(wine.box_price or 0)
                per = int(wine.box_qty or 1)
                if unit <= 0:
                    raise BizError("【%s】不支持整箱购买" % wine.name, 400)
            else:
                unit = int(wine.price or 0)
                per = 1
            need = per * qty
            if need > int(wine.stock or 0):
                raise BizError("【%s】库存不足，仅剩 %d 瓶" % (wine.name, int(wine.stock or 0)), 400)
            subtotal = unit * qty
            order_items.append({
                "wine_index": idx, "wine_name": wine.name, "mode": mode,
                "qty": qty, "unit_price": unit, "bottles": need, "subtotal": subtotal
            })
            total += subtotal
            bottles += need

        new_id = db.next_seq(session, "order_id")
        now = _now()
        idx2id = {int(w.sort_index): int(w.id) for w in wines}

        order = models.Order()
        apply_order(order, {
            "order_id": new_id,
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
            "has_return": False,
            "date": now,
        })
        session.add(order)
        for i, item in enumerate(order_items):
            row = models.OrderItem()
            apply_item(row, item, i, idx2id)
            order.items.append(row)

        for item in order_items:
            # ★ T3：成本一律按【瓶】算。bottles = box_qty × qty，
            #   ⛔ 绝不能用 unit_price（整箱时是箱价）或 qty（整箱时是箱数）。
            cost_unit = _wine_cost_unit(by_index[item["wine_index"]])
            sale = models.Sale()
            apply_sale(sale, {
                "wine_index": item["wine_index"],
                "quantity": item["bottles"],
                "total": item["subtotal"],
                "cost_unit": cost_unit,
                "cost_total": cost_total_of(cost_unit, item["bottles"]),
                "date": now,
                "staff_id": None,
                "order_id": new_id,
            }, idx2id)
            session.add(sale)

        for item in order_items:
            wine = by_index[item["wine_index"]]
            stock_before = int(wine.stock or 0)
            wine.stock = max(0, stock_before - item["bottles"])
            _add_inventory_log(
                session, wine, "order_out", stock_before, int(wine.stock), now,
                order_id=new_id, staff_id=None,
                operator_role="system", operator_name="商城自助下单",
                reason="客户下单")
        session.flush()

    return {"order_id": new_id, "items": order_items, "total": total, "bottles": bottles}


def register_offline_sale(index, qty, staff_id, operator_role="admin", operator_name="老板"):
    """后台手工登记线下销售（单事务 + 行锁）。

    Args:
        index: wine_index。
        qty: 销售瓶数。
        staff_id: 业务员 id，可为 None。
        operator_role: 操作者角色，默认 ``"admin"``（向后兼容，旧调用不用改）。
        operator_name: 操作者展示名，默认 ``"老板"``。

    Returns:
        bool: 成功 True；索引越界 False（False 分支零 add/flush 副作用，K5）。
    """
    with _txn(write=True) as session:
        wines = _wines_for_update(session)
        by_index = {int(w.sort_index): w for w in wines}
        wine = by_index.get(int(index))
        if wine is None:
            return False
        idx2id = {int(w.sort_index): int(w.id) for w in wines}
        qty = int(qty)
        now = _now()
        cost_unit = _wine_cost_unit(wine)
        sale = models.Sale()
        apply_sale(sale, {
            "wine_index": int(index),
            "quantity": qty,
            "total": qty * int(wine.price or 0),
            "cost_unit": cost_unit,
            "cost_total": cost_total_of(cost_unit, qty),
            "date": now,
            "staff_id": staff_id,
            "order_id": None,
        }, idx2id)
        session.add(sale)
        stock_before = int(wine.stock or 0)
        wine.stock = max(0, stock_before - qty)
        _add_inventory_log(
            session, wine, "offline_sale_out", stock_before, int(wine.stock), now,
            staff_id=staff_id, operator_role=operator_role, operator_name=operator_name,
            reason="后台登记线下销售")
        session.flush()
        return True


def _active_staff_ids(session):
    """当前在册业务员 id 集合（归属校验的白名单）。

    显式吃外部 session：本函数总在写事务内部被调用，另开会话会在 SQLite
    ``BEGIN IMMEDIATE`` 下自锁。

    Args:
        session: 当前事务会话。

    Returns:
        set[int]: staff 表全部 id。
    """
    return {int(x) for x in session.execute(select(models.Staff.id)).scalars().all()}


def create_sale_draft(wine_index, qty, customer_info, staff_id, initiator_role, initiator_name):
    """创建线下登记销售草稿（**不扣库存、不写销售流水、不进报表**）。

    双端确认流程的发起动作：业务员或老板任意一方登记，由**对方角色**确认后才生效。

    Args:
        wine_index: 酒品列表下标。
        qty: 销售瓶数（>0）。
        customer_info: 客户基础信息 dict（name/phone/district/address/remark）。
        staff_id: 经手业务员 id（业绩归属），**必填且必须在册**。
        initiator_role: "admin"(老板) | "delivery"(业务员)。
        initiator_name: 发起方展示名。

    Returns:
        dict: 新建的草稿（含分配到的 id）。

    Raises:
        BizError: 酒品不存在 / 已下架 / 数量非法 / 库存不足 /
            未指定经手业务员 / 经手业务员不在册。
    """
    with _txn(write=True) as session:
        wines = _wines_for_update(session)
        by_index = {int(w.sort_index): w for w in wines}
        wine = by_index.get(int(wine_index))
        if wine is None:
            raise BizError("商品不存在", 400)
        qty = int(qty)
        if qty <= 0:
            raise BizError("数量必须大于 0", 400)
        if wine.deleted:
            raise BizError("【%s】已下架" % wine.name, 400)
        if qty > int(wine.stock or 0):
            raise BizError("【%s】库存不足，仅剩 %d 瓶" % (wine.name, int(wine.stock or 0)), 400)
        # 归属必填：与 json 后端同一顺序（库存校验之后、落库之前）
        staff_id = assert_draft_staff_id(staff_id, _active_staff_ids(session))
        new_id = db.next_seq(session, "sale_draft_id")
        now = _now()
        info = customer_info or {}
        draft = models.SaleDraft()
        apply_sale_draft(draft, {
            "id": new_id,
            "wine_index": int(wine_index),
            "wine_name": wine.name,
            "qty": qty,
            "customer_name": info.get("customer_name", ""),
            "customer_phone": info.get("customer_phone", ""),
            "customer_district": info.get("customer_district", ""),
            "customer_address": info.get("customer_address", ""),
            "customer_remark": info.get("customer_remark", ""),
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
        })
        session.add(draft)
        session.flush()
        return sale_draft_to_dict(draft)


def confirm_sale_draft(draft_id, actor_role, actor_name, actor_staff_id=None):
    """确认草稿 → 转化为正式销售（对方角色才能确认，双端控制 + 归属校验）。

    确认后才**扣库存 + 写销售流水 + 写客户订单 + 关联/新建客户**。

    ★ 归属判定**只能**用 ``can_actor_touch_draft`` 在 Python 侧做，
    绝不能写成 ``.where(SaleDraft.staff_id == actor_staff_id)`` ——
    SQL 里 ``NULL = 1`` 恒 false 而 Python 里 ``None == None`` 为 true，
    两种写法会让 json / db 两端对「未分配草稿」的结论相反。

    Args:
        draft_id: 草稿 id。
        actor_role: 操作方角色（"admin" | "delivery"），必须与发起方角色不同。
        actor_name: 操作方展示名。
        actor_staff_id: 操作方业务员 id（delivery 必传；admin 传 None）。

    Returns:
        dict | False: 成功返回 ``{"order_id", "customer_id", "customer_created",
            "temp_password"}``；草稿不存在 / 已处理 / 角色不匹配 / 越权返回 False
            （False 分支零 add/flush 副作用）。

    Raises:
        BizError: 确认过程中库存不足等。
    """
    with _txn(write=True) as session:
        draft = session.execute(
            select(models.SaleDraft)
            .where(models.SaleDraft.id == int(draft_id)).with_for_update()
        ).scalar_one_or_none()
        if draft is None or draft.status != "pending":
            return False
        if draft.initiator_role == actor_role:
            return False
        if not can_actor_touch_draft(draft.staff_id, actor_role, actor_staff_id):
            return False

        wines = _wines_for_update(session)
        by_index = {int(w.sort_index): w for w in wines}
        idx = int(draft.wine_index)
        wine = by_index.get(idx)
        if wine is None:
            return False
        qty = int(draft.qty)
        if qty > int(wine.stock or 0):
            raise BizError("【%s】库存不足，仅剩 %d 瓶" % (wine.name, int(wine.stock or 0)), 400)

        phone = (draft.customer_phone or "").strip()
        name = (draft.customer_name or "").strip() or "门店客户"
        district = (draft.customer_district or "").strip()

        cid = None
        customer_created = False
        temp_password = ""
        if phone:
            exist = session.execute(
                select(models.Customer).where(models.Customer.phone == phone)
            ).scalars().first()
            if exist is not None:
                cid = int(exist.id)
        if cid is None:
            temp_password = (phone[-6:] if len(phone) >= 6 else (phone or "123456"))
            cid = add_customer(
                username=phone,
                pw_hash=generate_password_hash(temp_password),
                name=name,
                phone=phone,
                district=district,
            )
            customer_created = True

        now = _now()
        total = qty * int(wine.price or 0)
        # ★ 成本快照（P0-6）：取确认当下的 cost_price，此后不随酒品调价而变动。
        #   草稿只支持按瓶登记，故 qty 就是瓶数，T3 天然成立。
        cost_unit = _wine_cost_unit(wine)
        cost_total = cost_total_of(cost_unit, qty)
        idx2id = {int(w.sort_index): int(w.id) for w in wines}
        new_oid = db.next_seq(session, "order_id")

        order = models.Order()
        apply_order(order, {
            "order_id": new_oid,
            "total": total,
            "bottles": qty,
            "customer": name,
            "phone": phone,
            "address": draft.customer_address or "",
            "district": district,
            "address_id": None,
            "remark": draft.customer_remark or "",
            "pay_method": "货到付款",
            "pay_status": "已结清",
            "status": "已完成",
            "staff_id": draft.staff_id,
            "customer_id": cid,
            "has_return": False,
            "date": now,
        })
        session.add(order)
        item = models.OrderItem()
        apply_item(item, {
            "wine_index": idx, "wine_name": wine.name, "mode": "瓶",
            "qty": qty, "unit_price": int(wine.price or 0),
            "bottles": qty, "subtotal": total,
        }, 0, idx2id)
        order.items.append(item)

        sale = models.Sale()
        apply_sale(sale, {
            "wine_index": idx,
            "quantity": qty,
            "total": total,
            "cost_unit": cost_unit,
            "cost_total": cost_total,
            "date": now,
            "staff_id": draft.staff_id,
            "order_id": new_oid,
        }, idx2id)
        session.add(sale)

        # 扣库存 + 记流水（P0-2：确认才是唯一生效点，草稿期一律不碰）
        stock_before = int(wine.stock or 0)
        wine.stock = max(0, stock_before - qty)
        _add_inventory_log(
            session, wine, "draft_confirm_out", stock_before, int(wine.stock), now,
            order_id=new_oid, draft_id=int(draft.id), staff_id=draft.staff_id,
            operator_role=actor_role, operator_name=actor_name,
            reason="登记草稿确认")

        draft.status = "confirmed"
        draft.confirmed_by = actor_name
        draft.confirmed_at_raw = now
        draft.confirmed_at = None
        draft.customer_id = cid
        draft.order_id = new_oid
        session.flush()

        return {
            "order_id": new_oid,
            "customer_id": cid,
            "customer_created": customer_created,
            "temp_password": temp_password,
        }


def reject_sale_draft(draft_id, actor_name, reason, actor_role=None, actor_staff_id=None):
    """驳回草稿（仅 pending 可驳回，无账面影响）。

    角色对等不校验（任意一方都可驳回 pending），只加 actor 维度归属 guard，
    与 json 后端逐条一致。

    Args:
        draft_id: 草稿 id。
        actor_name: 驳回方展示名。
        reason: 驳回原因。
        actor_role: 操作方角色；None（未知身份）一律拒绝。
        actor_staff_id: 操作方业务员 id（delivery 必传）。

    Returns:
        bool: 命中并驳回返回 True；不存在 / 已处理 / 越权返回 False。
    """
    with _txn(write=True) as session:
        draft = session.execute(
            select(models.SaleDraft)
            .where(models.SaleDraft.id == int(draft_id)).with_for_update()
        ).scalar_one_or_none()
        if draft is None or draft.status != "pending":
            return False
        if not can_actor_touch_draft(draft.staff_id, actor_role, actor_staff_id):
            return False
        draft.status = "rejected"
        draft.rejected_by = actor_name
        draft.rejected_reason = reason
        draft.rejected_at_raw = _now()
        draft.rejected_at = None
        session.flush()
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
    with _txn(write=True) as session:
        draft = session.execute(
            select(models.SaleDraft)
            .where(models.SaleDraft.id == int(draft_id)).with_for_update()
        ).scalar_one_or_none()
        if draft is None or draft.status != "pending":
            return False
        if draft.initiator_role != actor_role:
            return False
        if not can_actor_touch_draft(draft.staff_id, actor_role, actor_staff_id):
            return False
        draft.status = "cancelled"
        draft.rejected_by = draft.initiator_name or ""
        draft.rejected_reason = "发起方撤回"
        draft.rejected_at_raw = _now()
        draft.rejected_at = None
        session.flush()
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
    with _txn(write=True) as session:
        draft = session.execute(
            select(models.SaleDraft)
            .where(models.SaleDraft.id == int(draft_id)).with_for_update()
        ).scalar_one_or_none()
        if draft is None or draft.status != "pending":
            return False
        draft.staff_id = assert_draft_staff_id(staff_id, _active_staff_ids(session))
        session.flush()
        return True


def assign_order(oid, sid):
    """分配 / 改派业务员，并按 ``order_id`` 全量回填流水的 ``staff_id``。

    Args:
        oid: 订单号。
        sid: 业务员 id，可为 None。

    Returns:
        bool: 订单存在并已更新返回 True。
    """
    with _txn(write=True) as session:
        order = session.execute(
            select(models.Order).where(models.Order.order_id == int(oid)).with_for_update()
        ).scalar_one_or_none()
        hit = order is not None
        if hit:
            order.staff_id = None if sid is None else int(sid)
        sales = session.execute(
            select(models.Sale).where(models.Sale.order_id == int(oid)).with_for_update()
        ).scalars().all()
        for sale in sales:
            sale.staff_id = None if sid is None else int(sid)
        session.flush()
        return hit


def set_order_status(oid, status, require_staff_id=None, require_status=None):
    """更新订单状态（带可选前置条件，单事务 + 行锁）。

    Args:
        oid: 订单号。
        status: 目标状态。
        require_staff_id: 若给出，仅当订单属于该业务员才更新。
        require_status: 若给出，仅当订单当前状态匹配才更新。

    Returns:
        bool: 实际发生更新返回 True。
    """
    with _txn(write=True) as session:
        order = session.execute(
            select(models.Order).where(models.Order.order_id == int(oid)).with_for_update()
        ).scalar_one_or_none()
        if order is None:
            return False
        if require_status is not None and order.status != require_status:
            return False
        if require_staff_id is not None and order.staff_id != require_staff_id:
            return False
        order.status = status
        session.flush()
        return True


def settle_order(oid, sid):
    """业务员确认货到付款收款（幂等：已结清再点不重复记账）。

    Args:
        oid: 订单号。
        sid: 业务员 id。

    Returns:
        bool: 本次真正把订单改为已结清返回 True。
    """
    with _txn(write=True) as session:
        order = session.execute(
            select(models.Order).where(models.Order.order_id == int(oid)).with_for_update()
        ).scalar_one_or_none()
        if order is None:
            return False
        if order.staff_id != sid or order.status != "已配送" or order.pay_status == "已结清":
            return False
        order.pay_status = "已结清"
        session.flush()
        return True


def create_return(oid, rtype, reason):
    """创建退换货单并把订单标记为 ``has_return``（``return_id`` 由 id_seq 分配）。

    Args:
        oid: 订单号。
        rtype: "退货" 或 "换货"。
        reason: 原因文本。

    Returns:
        int | None: 新退货单号；订单不存在返回 None。
    """
    with _txn(write=True) as session:
        order = session.execute(
            select(models.Order).where(models.Order.order_id == int(oid)).with_for_update()
        ).scalar_one_or_none()
        if order is None:
            return None
        new_id = db.next_seq(session, "return_id")
        ret = models.OrderReturn()
        apply_return(ret, {
            "return_id": new_id,
            "order_id": int(oid),
            "type": rtype,
            "reason": reason,
            "bottles": int(order.bottles or 0),
            "amount": int(order.total or 0),
            "status": "待处理",
            "date": _now(),
        })
        session.add(ret)
        order.has_return = True
        session.flush()
        return new_id


def complete_return(rid, operator_role="admin", operator_name="老板"):
    """完成退换货：退货回补库存 + 负数冲减营收 + 记 ``return_in`` 流水；换货只改状态。

    含幂等闸门（已完成的单再点一次返回 False，不会二次回补库存）。

    Args:
        rid: 退货单号。
        operator_role: 操作者角色，默认 ``"admin"``（向后兼容，旧调用不用改）。
        operator_name: 操作者展示名，默认 ``"老板"``。

    Returns:
        bool: 本次真正完成返回 True；不存在或已完成返回 False。
    """
    with _txn(write=True) as session:
        ret = session.execute(
            select(models.OrderReturn)
            .where(models.OrderReturn.return_id == int(rid)).with_for_update()
        ).scalar_one_or_none()
        if ret is None or ret.status == "已完成":
            return False
        ret.status = "已完成"
        if ret.type_ == "退货":
            order = session.execute(
                select(models.Order)
                .where(models.Order.order_id == int(ret.order_id)).with_for_update()
            ).scalar_one_or_none()
            if order is not None:
                wines = _wines_for_update(session)
                by_index = {int(w.sort_index): w for w in wines}
                idx2id = {int(w.sort_index): int(w.id) for w in wines}
                oid = int(order.order_id)
                items = [{
                    "wine_index": int(it.wine_index),
                    "bottles": int(it.bottles or 0),
                    "qty": int(it.qty or 0),
                    "subtotal": int(it.subtotal or 0),
                } for it in order.items]
                # 先把原单的正向流水快照下来：下面要往 sales 里追加负数行，
                # 必须在追加**之前**取，否则反查会读到自己刚写的冲减行。
                prior_sales = [sale_to_dict(s) for s in session.execute(
                    select(models.Sale).where(models.Sale.order_id == oid)
                    .order_by(models.Sale.id)).scalars().all()]
                order.status = "已退货"
                now = _now()
                for item in items:
                    idx = item["wine_index"]
                    back = item["bottles"] or item["qty"]
                    # 成本按瓶反查原单快照；查不到则整条流水归入「成本待补」（U5）
                    cost_unit = origin_cost_unit(prior_sales, oid, idx)
                    cost_total = None if cost_unit is None else -(cost_unit * back)
                    sale = models.Sale()
                    apply_sale(sale, {
                        "wine_index": idx,
                        "quantity": -item["bottles"],
                        "total": -item["subtotal"],
                        "cost_unit": cost_unit,
                        "cost_total": cost_total,
                        "date": now,
                        "staff_id": order.staff_id,
                        "order_id": oid,
                        "type": "退货冲减",
                    }, idx2id)
                    session.add(sale)
                    wine = by_index.get(idx)
                    if wine is not None:
                        stock_before = int(wine.stock or 0)
                        wine.stock = stock_before + back
                        _add_inventory_log(
                            session, wine, "return_in", stock_before, int(wine.stock), now,
                            order_id=oid, return_id=int(rid), staff_id=order.staff_id,
                            operator_role=operator_role, operator_name=operator_name,
                            reason="退货回补")
        session.flush()
        return True


def toggle_wine(index):
    """上 / 下架切换。

    Args:
        index: wine_index。

    Returns:
        bool: 索引合法返回 True。
    """
    with _txn(write=True) as session:
        wine = session.execute(
            select(models.Wine).where(models.Wine.sort_index == int(index)).with_for_update()
        ).scalar_one_or_none()
        if wine is None:
            return False
        wine.deleted = not bool(wine.deleted)
        session.flush()
        return True


def add_wine(fields):
    """新增酒品（追加到列表末尾，``sort_index`` = 当前最大值 + 1）。

    ⚠️ 新增酒品的**初始库存不记流水**（U4）：那是「建账」不是「变动」，
    记进流水反而会让「初始库存 + Σ qty_change == 当前库存」这条审计恒等式失衡。

    Args:
        fields: 酒品字段 dict，可含 ``img``。

    Returns:
        int: 新酒品的 wine_index。
    """
    with _txn(write=True) as session:
        max_idx = session.execute(select(func.max(models.Wine.sort_index))).scalar()
        new_index = 0 if max_idx is None else int(max_idx) + 1
        wine = models.Wine()
        apply_wine(wine, fields)
        wine.sort_index = new_index
        session.add(wine)
        session.flush()
        db.bump_seq(session, "wine_sort", new_index + 1)
        return new_index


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
    with _txn(write=True) as session:
        wine = session.execute(
            select(models.Wine).where(models.Wine.sort_index == int(index)).with_for_update()
        ).scalar_one_or_none()
        if wine is None:
            return False
        stock_before = int(wine.stock or 0)

        form = dict(fields or {})
        img = form.pop("img", "")
        merged = merge_wine_fields(wine_to_dict(wine), form)
        if img:
            merged["img"] = img
        apply_wine(wine, merged)
        wine.sort_index = int(index)
        stock_after = int(wine.stock or 0)

        if stock_after != stock_before:
            # P0-9：后台编辑直改库存也必须留痕，否则审计链断裂
            _add_inventory_log(
                session, wine, "edit_adjust", stock_before, stock_after, _now(),
                operator_role=operator_role or "admin",
                operator_name=operator_name or "老板",
                reason="后台编辑修改库存")
        session.flush()
        return True


# ---------------------------------------------------------------------------
# 库存查询 / 盘点 / 入库（新增 API）
# ---------------------------------------------------------------------------

def list_inventory_logs(wine_index=None, change_type=None,
                        date_from=None, date_to=None, limit=None):
    """按条件查询库存变动流水。

    日期筛选走 ``date_raw`` 的字符串比较：``DT_FMT`` 定长且高位在前，
    字典序 == 时间序，因此 SQL 侧与 json 侧（Python ``<=``）结论必然一致。

    Args:
        wine_index: 精确匹配的酒品下标；None / 空串不过滤。
        change_type: 精确匹配的变动类型；非法值返回 ``[]``（不报错）。
        date_from: 起始日 ``"YYYY-MM-DD"``，闭区间。
        date_to: 结束日 ``"YYYY-MM-DD"``，闭区间。
        limit: 最多返回条数；None 或 <=0 表示不限。

    Returns:
        list[dict]: 按 ``date DESC, id DESC`` 排序后再截断的流水列表。
    """
    if change_type is not None and change_type != "":
        if change_type not in CHANGE_TYPES:
            return []
    with _txn() as session:
        stmt = select(models.InventoryLog)
        if change_type is not None and change_type != "":
            stmt = stmt.where(models.InventoryLog.change_type == change_type)
        if wine_index is not None and wine_index != "":
            stmt = stmt.where(models.InventoryLog.wine_index == int(wine_index))
        lo, hi = inventory_date_bounds(date_from, date_to)
        if lo:
            stmt = stmt.where(models.InventoryLog.date_raw >= lo)
        if hi:
            stmt = stmt.where(models.InventoryLog.date_raw <= hi)
        stmt = stmt.order_by(models.InventoryLog.date_raw.desc(),
                             models.InventoryLog.id.desc())
        if limit is not None and int(limit) > 0:
            stmt = stmt.limit(int(limit))
        return [inventory_log_to_dict(l) for l in session.execute(stmt).scalars().all()]


def stocktake(wine_index, actual, reason="", operator_role="admin", operator_name="老板"):
    """库存盘点：把库存直接改成实盘数，并记 ``stocktake`` 流水（单事务 + 行锁）。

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
    try:
        index = int(wine_index)
    except (TypeError, ValueError):
        return False
    if index < 0:
        return False
    with _txn(write=True) as session:
        wine = session.execute(
            select(models.Wine).where(models.Wine.sort_index == index).with_for_update()
        ).scalar_one_or_none()
        if wine is None:
            return False
        try:
            actual = int(actual)
        except (TypeError, ValueError):
            raise BizError("盘点数量必须是不小于 0 的整数", 400)
        if actual < 0:
            raise BizError("盘点数量必须是不小于 0 的整数", 400)

        stock_before = int(wine.stock or 0)
        if actual == stock_before:
            # 盘平不写流水：避免零差异记录淹没审计视图（U3）
            return _stock_change_result(index, wine.name, stock_before, stock_before, None)

        wine.stock = actual
        log = _add_inventory_log(
            session, wine, "stocktake", stock_before, actual, _now(),
            operator_role=operator_role, operator_name=operator_name,
            reason=reason or "库存盘点")
        session.flush()
        return _stock_change_result(index, wine.name, stock_before, actual, log["id"])


def stock_in(wine_index, qty, unit_cost=None, reason="",
             operator_role="admin", operator_name="老板"):
    """手动入库：库存 ``+qty``，并记 ``purchase_in`` 流水（单事务 + 行锁）。

    ⛔ **``unit_cost`` 只写进流水留档（Q6），绝不回写 ``wine.cost_price``**。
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
    try:
        index = int(wine_index)
    except (TypeError, ValueError):
        return False
    if index < 0:
        return False
    with _txn(write=True) as session:
        wine = session.execute(
            select(models.Wine).where(models.Wine.sort_index == index).with_for_update()
        ).scalar_one_or_none()
        if wine is None:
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

        stock_before = int(wine.stock or 0)
        stock_after = stock_before + qty
        wine.stock = stock_after
        log = _add_inventory_log(
            session, wine, "purchase_in", stock_before, stock_after, _now(),
            operator_role=operator_role, operator_name=operator_name,
            reason=reason or "手动入库", unit_cost=unit_cost,
            warehouse=DEFAULT_WAREHOUSE)
        session.flush()
        return _stock_change_result(index, wine.name, stock_before, stock_after, log["id"])


def stock_out(wine_index, qty, reason="",
              operator_role="admin", operator_name="老板"):
    """老板手动出库：库存 ``-qty``，并记 ``manual_out`` 流水（单事务 + 行锁）。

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
    try:
        index = int(wine_index)
    except (TypeError, ValueError):
        return False
    if index < 0:
        return False
    with _txn(write=True) as session:
        wine = session.execute(
            select(models.Wine).where(models.Wine.sort_index == index).with_for_update()
        ).scalar_one_or_none()
        if wine is None:
            return False
        try:
            qty = int(qty)
        except (TypeError, ValueError):
            raise BizError("出库数量必须大于 0", 400)
        if qty <= 0:
            raise BizError("出库数量必须大于 0", 400)

        stock_before = int(wine.stock or 0)
        if stock_before < qty:
            raise BizError("出库数量超过当前库存（当前 %d 瓶）" % stock_before, 400)
        stock_after = stock_before - qty
        wine.stock = stock_after
        log = _add_inventory_log(
            session, wine, "manual_out", stock_before, stock_after, _now(),
            operator_role=operator_role, operator_name=operator_name,
            reason=reason or "手动出库")
        session.flush()
        return _stock_change_result(index, wine.name, stock_before, stock_after, log["id"])


def low_stock_wines():
    """列出低于安全库存的在售酒品（「缺货」∪「预警」）。

    已下架（``deleted``）的酒品不计入 —— 它们本来就不卖，提醒补货没有意义。

    Returns:
        list[dict]: ``[{"wine_index", "name", "stock", "safety_stock",
            "cost_price", "status"}]``，缺货在前，其次按库存升序。
    """
    with _txn() as session:
        wines = [(int(w.sort_index), wine_to_dict(w)) for w in session.execute(
            select(models.Wine).order_by(models.Wine.sort_index)).scalars().all()]
    rows = []
    for index, w in wines:
        if w.get("deleted"):
            continue
        stock = int(w.get("stock", 0) or 0)
        safety = int(w.get("safety_stock", 0) or 0)
        status = stock_status(stock, safety)
        if status == "正常":
            continue
        rows.append({
            "wine_index": index,
            "name": w.get("name", ""),
            "stock": stock,
            "safety_stock": safety,
            "cost_price": int(w.get("cost_price", 0) or 0),
            "status": status,
        })
    rows.sort(key=lambda r: (0 if r["status"] == "缺货" else 1, r["stock"]))
    return rows


def add_customer(username, pw_hash, name, phone, district):
    """注册客户（用户名查重走数据库，``id`` 由 id_seq 分配）。

    Args:
        username: 登录名。
        pw_hash: 密码哈希。
        name: 姓名。
        phone: 手机号。
        district: 片区。

    Returns:
        int | None: 新客户 id；用户名重复返回 None。
    """
    with _txn(write=True) as session:
        dup = session.execute(
            select(models.Customer.id)
            .where(func.lower(models.Customer.username) == str(username).lower())
        ).first()
        if dup is not None:
            return None
        new_id = db.next_seq(session, "customer_id")
        customer = models.Customer()
        apply_customer(customer, {
            "id": new_id,
            "username": username,
            "pw_hash": pw_hash,
            "name": name,
            "phone": phone,
            "district": district,
            "created_at": _now(),
        })
        session.add(customer)
        session.flush()
        return new_id


def _customer_for_update(session, cid):
    """加锁定位客户。

    Args:
        session: 活动会话。
        cid: 客户 id。

    Returns:
        models.Customer | None: 命中的客户行。
    """
    return session.execute(
        select(models.Customer).where(models.Customer.id == int(cid)).with_for_update()
    ).scalar_one_or_none()


def add_address(cid, fields):
    """新增收货地址（第一个地址自动设为默认）。

    Args:
        cid: 客户 id。
        fields: 地址字段 dict（name/phone/district/detail/tag）。

    Returns:
        dict | None: 新地址；客户不存在返回 None。
    """
    with _txn(write=True) as session:
        customer = _customer_for_update(session, cid)
        if customer is None:
            return None
        current = list(customer.addresses)
        local_id = max([int(a.local_id) for a in current], default=0) + 1
        addr = models.CustomerAddress()
        apply_address(addr, {
            "id": local_id,
            "name": fields.get("name", ""),
            "phone": fields.get("phone", ""),
            "district": fields.get("district", ""),
            "detail": fields.get("detail", ""),
            "tag": fields.get("tag", "家"),
            "is_default": len(current) == 0,
        }, len(current))
        customer.addresses.append(addr)
        if not customer.district:
            customer.district = customer.addresses[0].district
        session.flush()
        return {
            "id": local_id,
            "name": addr.name,
            "phone": addr.phone,
            "district": addr.district,
            "detail": addr.detail,
            "tag": addr.tag,
            "is_default": bool(addr.is_default),
        }


def update_address(cid, aid, fields):
    """编辑收货地址。

    Args:
        cid: 客户 id。
        aid: 地址内部序号。
        fields: 新字段 dict。

    Returns:
        bool: 命中并更新返回 True。
    """
    with _txn(write=True) as session:
        customer = _customer_for_update(session, cid)
        if customer is None:
            return False
        for addr in customer.addresses:
            if int(addr.local_id) == int(aid):
                addr.name = fields.get("name", "")
                addr.phone = fields.get("phone", "")
                addr.district = fields.get("district", "")
                addr.detail = fields.get("detail", "")
                addr.tag = fields.get("tag", "家") or "家"
                session.flush()
                return True
        return False


def delete_address(cid, aid):
    """删除收货地址（删掉默认地址后把第一个提为默认）。

    Args:
        cid: 客户 id。
        aid: 地址内部序号。

    Returns:
        bool: 客户存在返回 True。
    """
    with _txn(write=True) as session:
        customer = _customer_for_update(session, cid)
        if customer is None:
            return False
        for addr in list(customer.addresses):
            if int(addr.local_id) == int(aid):
                customer.addresses.remove(addr)
        session.flush()
        rest = list(customer.addresses)
        if rest and not any(bool(a.is_default) for a in rest):
            rest[0].is_default = True
        session.flush()
        return True


def set_default_address(cid, aid):
    """设置默认收货地址。

    Args:
        cid: 客户 id。
        aid: 地址内部序号。

    Returns:
        bool: 客户存在返回 True。
    """
    with _txn(write=True) as session:
        customer = _customer_for_update(session, cid)
        if customer is None:
            return False
        for addr in customer.addresses:
            addr.is_default = (int(addr.local_id) == int(aid))
        session.flush()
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
    with _txn(write=True) as session:
        new_id = db.next_seq(session, "staff_id")
        staff = models.Staff()
        apply_staff(staff, {"id": new_id, "name": name, "phone": phone, "area": area})
        session.add(staff)
        session.flush()
        return new_id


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
    with _txn(write=True) as session:
        staff = session.execute(
            select(models.Staff).where(models.Staff.id == int(sid)).with_for_update()
        ).scalar_one_or_none()
        if staff is None:
            return False
        staff.name = name
        staff.phone = phone
        staff.area = area
        session.flush()
        return True


def delete_staff(sid):
    """物理删除业务员（订单里的 staff_id 变成悬空 id —— 既有行为，陷阱 P5）。

    Args:
        sid: 业务员 id。

    Returns:
        bool: 恒为 True。
    """
    with _txn(write=True) as session:
        staff = session.execute(
            select(models.Staff).where(models.Staff.id == int(sid))
        ).scalar_one_or_none()
        if staff is not None:
            session.delete(staff)
        session.flush()
        return True


def add_message(customer, staff, content):
    """客户留言（按片区路由到业务员，``id`` 由 id_seq 分配）。

    Args:
        customer: 客户 dict（需含 id/name/phone）。
        staff: 业务员 dict（需含 id/name/area）。
        content: 留言正文。

    Returns:
        int: 新留言 id。
    """
    with _txn(write=True) as session:
        new_id = db.next_seq(session, "message_id")
        message = models.Message()
        apply_message(message, {
            "id": new_id,
            "customer_id": customer["id"],
            "customer_name": customer["name"],
            "customer_phone": customer.get("phone", ""),
            "staff_id": staff["id"],
            "staff_name": staff["name"],
            "staff_area": staff["area"],
            "content": content,
            "reply": "",
            "status": "待回复",
            "date": _now(),
        })
        session.add(message)
        session.flush()
        return new_id


def reply_message(mid, reply):
    """回复客户留言。

    Args:
        mid: 留言 id。
        reply: 回复正文（空串视为不回复）。

    Returns:
        bool: 命中并回复返回 True。
    """
    if not reply:
        return False
    with _txn(write=True) as session:
        message = session.execute(
            select(models.Message).where(models.Message.id == int(mid)).with_for_update()
        ).scalar_one_or_none()
        if message is None:
            return False
        message.reply = reply
        message.status = "已回复"
        session.flush()
        return True


# ===========================================================================
# 品类管理（← categories 表）
# ===========================================================================

#: 首次运行（categories 表为空）植入的默认品类，与 json 后端保持一致。
DEFAULT_CATEGORIES = ["白酒", "红酒", "啤酒", "洋酒", "黄酒", "其他"]


def load_categories():
    """读取品类列表。

    Returns:
        list[dict]: ``[{"id": int, "name": str}]``，空表返回 ``[]``。
    """
    with _txn() as session:
        rows = session.execute(
            select(models.Category.id, models.Category.name)
            .order_by(models.Category.id)).all()
        return [{"id": int(r[0]), "name": r[1]} for r in rows]


def add_category(name):
    """新增品类（重名防护）。

    Args:
        name: 品类名称（自动 strip）。

    Returns:
        int | None: 新品类 id；名称为空或已存在返回 None。
    """
    name = (name or "").strip()
    if not name:
        return None
    with _txn(write=True) as session:
        exists = session.execute(
            select(models.Category).where(models.Category.name == name)
        ).scalar_one_or_none()
        if exists is not None:
            return None
        cat = models.Category()
        cat.name = name
        session.add(cat)
        session.flush()
        return int(cat.id)


def delete_category(cat_id):
    """删除品类（按 id）。

    Args:
        cat_id: 品类 id。

    Returns:
        bool: 命中并删除返回 True；不存在返回 False。
    """
    with _txn(write=True) as session:
        cat = session.execute(
            select(models.Category).where(models.Category.id == int(cat_id))
        ).scalar_one_or_none()
        if cat is None:
            return False
        session.delete(cat)
        session.flush()
        return True


# ===========================================================================
# 种子数据
# ===========================================================================

def ensure_seed(seed_wines, seed_staff):
    """首跑植入种子数据（判**表是否为空**，等价于 JSON 后端判文件是否存在）。

    Args:
        seed_wines: 6 支示例酒的字典列表。
        seed_staff: 2 名示例业务员的字典列表（pw_hash 已生成）。
    """
    ensure_schema()
    with _txn(write=True) as session:
        wine_count = session.execute(select(func.count()).select_from(models.Wine)).scalar()
        if not wine_count:
            for i, record in enumerate(seed_wines or []):
                wine = models.Wine()
                apply_wine(wine, record)
                wine.sort_index = i
                session.add(wine)
            session.flush()
            db.bump_seq(session, "wine_sort", len(seed_wines or []))

        staff_count = session.execute(select(func.count()).select_from(models.Staff)).scalar()
        if not staff_count:
            max_id = 0
            for record in seed_staff or []:
                staff = models.Staff()
                apply_staff(staff, record)
                session.add(staff)
                max_id = max(max_id, int(record.get("id", 0) or 0))
            session.flush()
            db.bump_seq(session, "staff_id", max_id + 1)

        # 品类：与酒品/员工独立，表为空即补默认（已存在酒品的老库也能拿到默认品类）
        cat_count = session.execute(
            select(func.count()).select_from(models.Category)).scalar()
        if not cat_count:
            for i, name in enumerate(DEFAULT_CATEGORIES):
                session.add(models.Category(id=i + 1, name=name))
            session.flush()
