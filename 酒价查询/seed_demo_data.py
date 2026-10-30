# -*- coding: utf-8 -*-
"""演示数据播种脚本：50 个客户 + 随机订单，同时灌入 JSON 与关系库两套存储。

设计原则（与主理人约定的硬约束一一对应）
----------------------------------------
1. **只走 store 层真实业务 API**：客户用 ``add_customer`` / ``add_address``，
   订单用 B 组事务 API ``create_order``（它负责分配 order_id、写 order_items、
   写销售流水、扣减库存），生命周期推进用 ``assign_order`` / ``set_order_status``
   / ``settle_order``。**没有一行代码直接拼 JSON dict 塞文件**。
2. **一份计划，两处落地**：固定随机种子 ``RANDOM_SEED`` 生成一份「客户 + 订单」
   计划（含**同一个 pw_hash**），再分别喂给 ``store.json_backend`` 与
   ``store.db_backend``。因此两库数据一致，密码清单只需导出一份。
   （注意：``store`` 门面会按 ``config.STORAGE_MODE`` 缓存后端，所以这里
   **绕开门面直接 import 两个后端模块**，保证两边都真正写入。）
3. **不破坏现有数据**：所有写入都是「先 load 再改再 save」的追加语义，
   zhangsan / lishifu / wangshufu / 既有订单原样保留。新账号用 ``cust0001``
   ~ ``cust0050`` 前缀，与历史 ``user01-10`` 不撞名。
4. **绝不超卖**：下单前按计划所需瓶数**先补货**（这是真实业务里的进货动作），
   补货后每支酒的库存 = 原库存 + 计划需求 + 安全余量，因此
   ``create_order`` 的库存校验永远通过，且「下单总量 == 库存减少量」可验证。
5. **重跑安全**：按用户名判存在，已存在的 ``cust*`` 账号整条跳过（客户 + 订单），
   不会堆积重复数据；没有新客户要建时也不会重复补货。
6. **不起 HTTP 服务**：全程在进程内调用 store 层，跑完无残留进程。

用法
----
    python seed_demo_data.py              # 双库都灌（默认）
    python seed_demo_data.py --mode json  # 只灌 JSON
    python seed_demo_data.py --mode db    # 只灌 SQLite
"""
import argparse
import io
import os
import random
import sys
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from werkzeug.security import generate_password_hash

import config
from store import json_backend
from store.dto import DT_FMT

# ===========================================================================
# 常量
# ===========================================================================

#: 固定随机种子：保证「客户资料 + 订单明细 + 生命周期」在两个后端完全一致。
RANDOM_SEED = 20260802

#: 演示客户数量。
CUST_COUNT = 50

#: 演示客户用户名前缀（判重跳过、统计口径都以它为准）。
CUST_PREFIX = "cust"

#: 补货安全余量：下单跑完后每支酒至少还剩这么多瓶，避免后台显示 0 库存。
STOCK_BUFFER = 30

#: 随机密码字符表（去掉 0/O/1/l/I 等易混字符）与长度。
PW_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
PW_LEN = 8

#: 密码清单导出路径。
ACCOUNTS_FILE = os.path.join(BASE_DIR, "_seed_accounts.txt")

#: SQLite 主库文件（用于清理孤儿 -wal / -shm）。
SQLITE_FILE = os.path.join(BASE_DIR, "wine_shop.db")

#: 订单日期回溯天数池：加权偏向近期，保证「今日 / 本周 / 本月」三个口径都有数。
DAYS_POOL = ([0] * 6 + [1] * 5 + [2] * 4 + [3] * 3 + [4] * 3 + [5] * 3 + [6] * 3
             + list(range(7, 45)))

#: 订单生命周期分布：约一半推进到「已派单 + 已配送 + 已结清」的完整闭环。
STAGE_POOL = (["settled"] * 50 + ["delivered"] * 20 + ["assigned"] * 15
              + ["pending"] * 15)

SURNAMES = [u"王", u"李", u"张", u"刘", u"陈", u"杨", u"赵", u"黄", u"周", u"吴",
            u"徐", u"孙", u"胡", u"朱", u"高", u"林", u"何", u"郭", u"马", u"罗",
            u"梁", u"宋", u"郑", u"谢", u"韩", u"唐", u"冯", u"于", u"董", u"萧"]

GIVEN_NAMES = [u"建国", u"志强", u"晓明", u"文君", u"淑芬", u"雅静", u"俊杰", u"美玲",
               u"伟东", u"丽华", u"国庆", u"秀英", u"halo", u"天佑", u"梓涵", u"若曦",
               u"浩然", u"欣怡", u"子轩", u"雨薇", u"泽宇", u"佳颖", u"睿哲", u"思远",
               u"嘉豪", u"婉婷", u"宇航", u"心怡", u"博文", u"诗涵"]

#: 片区 → 收货地址池（两个片区分别对应李师傅 / 王师傅，保证业务员业绩两边都有数）。
DISTRICT_ADDRESSES = {
    u"浦东新区": [
        u"张江高科技园区博云路2号", u"陆家嘴环路1000号恒生银行大厦", u"金桥路1398号金台大厦",
        u"世纪大道1500号东方大厦", u"锦绣路2777号联洋广场", u"杨高南路799号莱茵大厦",
        u"浦电路370号金桥国际商业广场", u"东方路989号中达广场", u"芳甸路1155号嘉里城",
        u"民生路1199弄证大五道口广场", u"丁香路1289号世纪汇广场", u"张杨路500号时代广场",
        u"崂山路565号昌邑大厦", u"云山路1058号联洋年华", u"高科西路2058号新梅广场",
    ],
    u"黄浦区": [
        u"南京东路300号悦荟广场", u"淮海中路999号环贸iapm", u"西藏中路168号来福士广场",
        u"中山东一路18号外滩源", u"人民大道200号市政大厦", u"福州路465号浦汇大厦",
        u"延安东路222号外滩中心", u"金陵东路368号金陵大厦", u"复兴中路1199号国泰公寓",
        u"陆家浜路1000号金外滩国际广场", u"河南中路99号新汇金", u"广东路689号海通证券大厦",
        u"打浦路1号海华花园", u"制造局路833号绿地中心", u"局门路436号8号桥",
    ],
}

#: 收货地址标签池。
ADDRESS_TAGS = [u"家", u"公司", u"公司", u"家", u"其它"]

#: 订单备注池（含空串，模拟真实填写率）。
REMARKS = [u"", u"", u"", u"工作日送，到楼下电话", u"请放前台", u"周末白天送货",
           u"需要开发票，抬头联系我", u"轻拿轻放，玻璃瓶", u"晚上7点后送",
           u"送货前先电话确认", u"帮忙搬到3楼，谢谢"]


# ===========================================================================
# 工具函数
# ===========================================================================

def _fmt(dt):
    """把 datetime 格式化成系统统一的日期原文。

    Args:
        dt: datetime 实例。

    Returns:
        str: ``"%Y-%m-%d %H:%M"`` 格式字符串。
    """
    return dt.strftime(DT_FMT)


def _gen_password(rnd):
    """生成一个随机明文密码（长度 ``PW_LEN``，满足 app 的「至少 6 位」校验）。

    Args:
        rnd: random.Random 实例。

    Returns:
        str: 明文密码。
    """
    return "".join(rnd.choice(PW_ALPHABET) for _ in range(PW_LEN))


def _bottles_of(wine, mode, qty):
    """按售卖形态换算实际瓶数。

    Args:
        wine: 酒品 dict（需含 box_qty）。
        mode: ``"瓶"`` 或 ``"箱"``。
        qty: 件数。

    Returns:
        int: 折算后的瓶数。
    """
    if mode == u"箱":
        return int(wine.get("box_qty", 1) or 1) * int(qty)
    return int(qty)


def _cleanup_orphan_wal():
    """清理孤儿 WAL / SHM 文件（主库不存在时它们是上次异常退出的残留）。

    Returns:
        list[str]: 被删除的文件名列表。
    """
    removed = []
    if os.path.exists(SQLITE_FILE):
        return removed
    for suffix in ("-wal", "-shm"):
        path = SQLITE_FILE + suffix
        if os.path.exists(path):
            os.remove(path)
            removed.append(os.path.basename(path))
    return removed


# ===========================================================================
# 计划生成（后端无关，靠固定随机种子保证两库一致）
# ===========================================================================

def build_plan(wines):
    """生成 50 个客户及其订单的完整计划。

    计划里同时固化了 **pw_hash**（``generate_password_hash`` 每次加不同盐，
    必须只生成一次再喂给两个后端，否则两库密码哈希不同）。

    Args:
        wines: 基线酒品列表（用于取 box_qty 折算瓶数、限定 wine_index 范围）。

    Returns:
        list[dict]: 每个元素形如::

            {"username", "password", "pw_hash", "name", "phone", "district",
             "address": {...}, "created_at": str,
             "orders": [{"items": [...], "remark", "date", "stage",
                         "bottles_by_index": {idx: bottles}}]}
    """
    rnd = random.Random(RANDOM_SEED)
    now = datetime.now()
    districts = list(DISTRICT_ADDRESSES.keys())
    wine_count = len(wines)
    people = []

    for seq in range(1, CUST_COUNT + 1):
        district = districts[(seq - 1) % len(districts)]
        name = rnd.choice(SURNAMES) + rnd.choice(GIVEN_NAMES)
        phone = "137%08d" % (20260000 + seq)
        password = _gen_password(rnd)
        address = {
            "name": name,
            "phone": phone,
            "district": district,
            "detail": rnd.choice(DISTRICT_ADDRESSES[district]),
            "tag": rnd.choice(ADDRESS_TAGS),
        }

        # 70% 的客户下 1 单，30% 下 2 单 —— 制造「回头客」，让老板端客单价有层次
        order_count = 1 if rnd.random() < 0.7 else 2
        orders = []
        for _ in range(order_count):
            pick_count = rnd.randint(1, min(3, wine_count))
            picked = rnd.sample(range(wine_count), pick_count)
            items = []
            bottles_by_index = {}
            for idx in sorted(picked):
                if rnd.random() < 0.15 and int(wines[idx].get("box_price", 0) or 0) > 0:
                    mode, qty = u"箱", 1
                else:
                    mode, qty = u"瓶", rnd.randint(1, 5)
                items.append({"index": idx, "qty": qty, "mode": mode})
                bottles_by_index[idx] = (bottles_by_index.get(idx, 0)
                                         + _bottles_of(wines[idx], mode, qty))
            days_ago = rnd.choice(DAYS_POOL)
            if days_ago == 0:
                when = now - timedelta(minutes=rnd.randint(5, 300))
            else:
                when = (now - timedelta(days=days_ago)).replace(
                    hour=rnd.randint(9, 20), minute=rnd.randint(0, 59),
                    second=0, microsecond=0)
            orders.append({
                "items": items,
                "bottles_by_index": bottles_by_index,
                "remark": rnd.choice(REMARKS),
                "date": _fmt(when),
                "stage": rnd.choice(STAGE_POOL),
            })

        orders.sort(key=lambda o: o["date"])
        first_order = datetime.strptime(orders[0]["date"], DT_FMT)
        created_at = first_order - timedelta(days=rnd.randint(1, 30),
                                             minutes=rnd.randint(0, 600))

        people.append({
            "username": "%s%04d" % (CUST_PREFIX, seq),
            "password": password,
            "pw_hash": generate_password_hash(password),
            "name": name,
            "phone": phone,
            "district": district,
            "address": address,
            "created_at": _fmt(created_at),
            "orders": orders,
        })

    return people


# ===========================================================================
# 后端准备
# ===========================================================================

def bootstrap_db():
    """确保关系库可用：建表 + 表为空时从 7 个 JSON 文件导入基线数据。

    直接复用 ``migrate_to_db.migrate()``（它内部走的就是 ``db_backend.save_*``，
    与运行期同一条写入代码路径，且「仅当表为空才导入」天然幂等）。

    Returns:
        module: ``store.db_backend`` 模块对象。
    """
    removed = _cleanup_orphan_wal()
    if removed:
        print(u"  [清理] 主库缺失，删除孤儿文件: %s" % u"、".join(removed))

    import migrate_to_db
    from store import db_backend

    db_backend.ensure_schema()
    migrate_to_db.migrate(reset=False)
    return db_backend


def restock(backend, required):
    """按计划需求补货（真实业务里的进货动作，杜绝下单时库存不足）。

    Args:
        backend: 后端模块（``json_backend`` 或 ``db_backend``）。
        required: ``{wine_index: 需求瓶数}``。

    Returns:
        list[int]: 补货后每支酒的库存，下标即 wine_index。
    """
    wines = backend.load_data()
    for idx, wine in enumerate(wines):
        wine["stock"] = int(wine.get("stock", 0) or 0) + int(required.get(idx, 0)) + STOCK_BUFFER
    backend.save_data(wines)
    return [int(w.get("stock", 0) or 0) for w in backend.load_data()]


def staff_area_map(backend):
    """构造「片区 → 业务员 id」映射，用于派单。

    Args:
        backend: 后端模块。

    Returns:
        tuple[dict, list]: ``({area: staff_id}, [staff_id, ...])``；
        后者用于片区没匹配上时兜底轮询。
    """
    staff = backend.load_staff()
    by_area = {}
    for row in staff:
        area = row.get("area") or ""
        if area and area not in by_area:
            by_area[area] = int(row["id"])
    return by_area, [int(s["id"]) for s in staff]


# ===========================================================================
# 播种主流程（单个后端）
# ===========================================================================

def seed_backend(label, backend, plan):
    """把计划落地到指定后端。

    步骤：判重筛选 → 补货 → 建客户/地址 → ``create_order`` 下单 →
    生命周期推进（派单 / 配送 / 收款）→ 回填日期。

    Args:
        label: 后端标签（日志用，``"JSON"`` / ``"DB"``）。
        backend: 后端模块。
        plan: :func:`build_plan` 的返回值。

    Returns:
        dict: 本次播种的统计结果。
    """
    print(u"\n=== [%s] 开始播种 ===" % label)

    existing = {str(c.get("username", "")).lower() for c in backend.load_customers()}
    pending = [p for p in plan if p["username"].lower() not in existing]
    skipped = len(plan) - len(pending)
    if skipped:
        print(u"  [跳过] %d 个 %s* 账号已存在（重跑保护）" % (skipped, CUST_PREFIX))
    if not pending:
        print(u"  [完成] 无新增客户，跳过补货与下单")
        return _collect_stats(label, backend, [], [], None, None, 0)

    # --- 1. 补货：先算清所有待建订单要吃掉多少瓶 ---
    required = {}
    for person in pending:
        for order in person["orders"]:
            for idx, bottles in order["bottles_by_index"].items():
                required[idx] = required.get(idx, 0) + bottles
    stock_before = restock(backend, required)
    print(u"  [补货] 计划需求 %d 瓶（+安全余量 %d/支），补货后库存: %s"
          % (sum(required.values()), STOCK_BUFFER, stock_before))

    # --- 2. 建客户 + 默认收货地址 ---
    by_area, all_staff = staff_area_map(backend)
    created_cids = []
    created_orders = []
    for person in pending:
        cid = backend.add_customer(person["username"], person["pw_hash"],
                                   person["name"], person["phone"], person["district"])
        if cid is None:
            raise RuntimeError(u"[%s] 客户 %s 创建失败（用户名重复）" % (label, person["username"]))
        addr = backend.add_address(cid, person["address"])
        if addr is None:
            raise RuntimeError(u"[%s] 客户 %s 地址创建失败" % (label, person["username"]))
        created_cids.append(cid)

        # --- 3. 真实下单：create_order 负责分配单号 / 写明细 / 写流水 / 扣库存 ---
        for order in person["orders"]:
            info = {
                "customer": person["name"],
                "phone": person["phone"],
                "address": person["address"]["detail"],
                "district": person["district"],
                "address_id": addr["id"],
                "remark": order["remark"],
            }
            result = backend.create_order(cid, info, order["items"])
            created_orders.append({
                "order_id": result["order_id"],
                "plan": order,
                "district": person["district"],
                "total": result["total"],
                "bottles": result["bottles"],
            })
    print(u"  [下单] 新建客户 %d 个，订单 %d 单" % (len(created_cids), len(created_orders)))

    # --- 4. 生命周期推进：派单 → 配送 → 收款（全部走 B 组事务 API）---
    stage_count = {"pending": 0, "assigned": 0, "delivered": 0, "settled": 0}
    for row in created_orders:
        stage = row["plan"]["stage"]
        stage_count[stage] = stage_count.get(stage, 0) + 1
        if stage == "pending":
            continue
        sid = by_area.get(row["district"])
        if sid is None and all_staff:
            sid = all_staff[row["order_id"] % len(all_staff)]
        if sid is None:
            continue
        backend.assign_order(row["order_id"], sid)
        row["staff_id"] = sid
        if stage in ("delivered", "settled"):
            backend.set_order_status(row["order_id"], u"已配送", require_status=u"待处理")
        if stage == "settled":
            backend.settle_order(row["order_id"], sid)
    print(u"  [流转] 待派单 %d / 已派单待配送 %d / 已配送未收款 %d / 已配送已收款 %d"
          % (stage_count["pending"], stage_count["assigned"],
             stage_count["delivered"], stage_count["settled"]))

    # --- 5. 回填日期：把订单 / 流水 / 客户注册时间摊到过去 45 天，让报表有曲线 ---
    date_by_oid = {row["order_id"]: row["plan"]["date"] for row in created_orders}
    orders = backend.load_orders()
    for order in orders:
        new_date = date_by_oid.get(order.get("order_id"))
        if new_date:
            order["date"] = new_date
    backend.save_orders(orders)

    sales = backend.load_sales()
    for sale in sales:
        new_date = date_by_oid.get(sale.get("order_id"))
        if new_date:
            sale["date"] = new_date
    backend.save_sales(sales)

    created_at_by_username = {p["username"].lower(): p["created_at"] for p in pending}
    customers = backend.load_customers()
    for customer in customers:
        new_date = created_at_by_username.get(str(customer.get("username", "")).lower())
        if new_date:
            customer["created_at"] = new_date
    backend.save_customers(customers)
    print(u"  [日期] 订单 / 流水 / 注册时间已摊到最近 45 天")

    stock_after = [int(w.get("stock", 0) or 0) for w in backend.load_data()]
    return _collect_stats(label, backend, created_cids, created_orders,
                          stock_before, stock_after, sum(required.values()))


def _collect_stats(label, backend, created_cids, created_orders,
                   stock_before, stock_after, required_bottles):
    """汇总一个后端的落库统计。

    Args:
        label: 后端标签。
        backend: 后端模块。
        created_cids: 本次新建的客户 id 列表。
        created_orders: 本次新建的订单信息列表。
        stock_before: 补货后 / 下单前的库存快照，可为 None。
        stock_after: 下单后的库存快照，可为 None。
        required_bottles: 计划下单总瓶数。

    Returns:
        dict: 统计字典。
    """
    customers = backend.load_customers()
    orders = backend.load_orders()
    sales = backend.load_sales()
    wines = backend.load_data()

    demo_customers = [c for c in customers
                      if str(c.get("username", "")).lower().startswith(CUST_PREFIX)]
    demo_cids = {int(c["id"]) for c in demo_customers}
    demo_orders = [o for o in orders if o.get("customer_id") in demo_cids]

    status_dist = {}
    pay_dist = {}
    assigned = 0
    for order in demo_orders:
        status_dist[order.get("status", "")] = status_dist.get(order.get("status", ""), 0) + 1
        pay_dist[order.get("pay_status", "")] = pay_dist.get(order.get("pay_status", ""), 0) + 1
        if order.get("staff_id") is not None:
            assigned += 1

    stock_delta = None
    if stock_before is not None and stock_after is not None:
        stock_delta = sum(stock_before) - sum(stock_after)

    return {
        "label": label,
        "created_customers": len(created_cids),
        "created_orders": len(created_orders),
        "total_customers": len(customers),
        "demo_customers": len(demo_customers),
        "total_orders": len(orders),
        "demo_orders": len(demo_orders),
        "assigned_orders": assigned,
        "status_dist": status_dist,
        "pay_dist": pay_dist,
        "sales_rows": len(sales),
        "sales_amount": sum(int(s.get("total", 0) or 0) for s in sales),
        "demo_amount": sum(int(o.get("total", 0) or 0) for o in demo_orders),
        "stock": [int(w.get("stock", 0) or 0) for w in wines],
        "stock_before": stock_before,
        "stock_after": stock_after,
        "stock_delta": stock_delta,
        "required_bottles": required_bottles,
        "order_ids": sorted(o.get("order_id") for o in demo_orders),
    }


# ===========================================================================
# 导出与报告
# ===========================================================================

def export_accounts(plan):
    """导出「用户名  密码」清单。

    Args:
        plan: :func:`build_plan` 的返回值。

    Returns:
        str: 清单文件绝对路径。
    """
    lines = []
    for person in plan:
        lines.append(u"%s    %s" % (person["username"].ljust(10), person["password"]))
    with io.open(ACCOUNTS_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(u"\n".join(lines) + u"\n")
    return ACCOUNTS_FILE


def print_report(stats_list):
    """打印结构化验收报告。

    Args:
        stats_list: 各后端的统计字典列表。

    Returns:
        bool: 全部一致性检查通过返回 True。
    """
    print(u"\n" + u"=" * 68)
    print(u"演示数据播种报告")
    print(u"=" * 68)

    ok = True
    for st in stats_list:
        print(u"\n【%s 后端】" % st["label"])
        print(u"  本次新建：客户 %d 个，订单 %d 单" % (st["created_customers"], st["created_orders"]))
        print(u"  库内合计：客户 %d 个（其中演示号 %d）、订单 %d 单（其中演示单 %d）、流水 %d 条"
              % (st["total_customers"], st["demo_customers"],
                 st["total_orders"], st["demo_orders"], st["sales_rows"]))
        print(u"  演示订单状态分布：%s"
              % u"，".join(u"%s=%d" % (k or u"(空)", v) for k, v in sorted(st["status_dist"].items())))
        print(u"  演示订单收款分布：%s"
              % u"，".join(u"%s=%d" % (k or u"(空)", v) for k, v in sorted(st["pay_dist"].items())))
        print(u"  已派单订单：%d 单" % st["assigned_orders"])
        print(u"  演示订单金额合计：%d 元；全库销售流水合计：%d 元"
              % (st["demo_amount"], st["sales_amount"]))
        print(u"  当前库存（按 wine_index）：%s" % st["stock"])
        if st["stock_delta"] is not None:
            match = (st["stock_delta"] == st["required_bottles"])
            ok = ok and match
            print(u"  库存自洽：下单总量 %d 瓶 vs 库存减少 %d 瓶 → %s"
                  % (st["required_bottles"], st["stock_delta"], u"一致 ✅" if match else u"不一致 ❌"))
        else:
            print(u"  库存自洽：本次无新增订单，跳过校验")

    if len(stats_list) == 2:
        a, b = stats_list
        print(u"\n【双库一致性对比】%s vs %s" % (a["label"], b["label"]))
        checks = [
            (u"客户总数", a["total_customers"], b["total_customers"]),
            (u"演示客户数", a["demo_customers"], b["demo_customers"]),
            (u"订单总数", a["total_orders"], b["total_orders"]),
            (u"演示订单数", a["demo_orders"], b["demo_orders"]),
            (u"销售流水条数", a["sales_rows"], b["sales_rows"]),
            (u"销售总额", a["sales_amount"], b["sales_amount"]),
            (u"演示订单金额", a["demo_amount"], b["demo_amount"]),
            (u"已派单订单数", a["assigned_orders"], b["assigned_orders"]),
        ]
        for title, left, right in checks:
            same = (left == right)
            ok = ok and same
            print(u"  %-12s %-10s | %-10s  %s"
                  % (title, left, right, u"一致 ✅" if same else u"不一致 ❌"))
        same_stock = (a["stock"] == b["stock"])
        ok = ok and same_stock
        print(u"  %-12s %-10s | %-10s  %s"
              % (u"库存快照", u"…", u"…", u"一致 ✅" if same_stock else u"不一致 ❌"))
        same_ids = (a["order_ids"] == b["order_ids"])
        ok = ok and same_ids
        print(u"  %-12s %-10s | %-10s  %s"
              % (u"演示订单号集合", len(a["order_ids"]), len(b["order_ids"]),
                 u"一致 ✅" if same_ids else u"不一致 ❌"))
        same_status = (a["status_dist"] == b["status_dist"])
        ok = ok and same_status
        print(u"  %-12s %-10s | %-10s  %s"
              % (u"状态分布", u"…", u"…", u"一致 ✅" if same_status else u"不一致 ❌"))

    print(u"\n密码清单：%s" % ACCOUNTS_FILE)
    print(u"\nIS_PASS: %s" % (u"YES" if ok else u"NO"))
    print(u"=" * 68)
    return ok


# ===========================================================================
# 入口
# ===========================================================================

def main():
    """脚本入口。

    Returns:
        int: 0 表示全部检查通过，1 表示存在不一致。
    """
    parser = argparse.ArgumentParser(description=u"酒行通系统演示数据播种")
    parser.add_argument("--mode", choices=["both", "json", "db"], default="both",
                        help=u"灌入目标：both=双库（默认）/ json / db")
    args = parser.parse_args()

    print(u"项目目录：%s" % BASE_DIR)
    print(u"关系库连接串：%s" % config.DATABASE_URL)
    print(u"随机种子：%d，计划客户数：%d" % (RANDOM_SEED, CUST_COUNT))

    baseline_wines = json_backend.load_data()
    if not baseline_wines:
        print(u"[致命] data.json 没有酒品，无法下单。请先初始化商品。")
        return 1
    print(u"基线酒品 %d 支，当前库存 %s"
          % (len(baseline_wines), [int(w.get("stock", 0) or 0) for w in baseline_wines]))

    plan = build_plan(baseline_wines)
    planned_orders = sum(len(p["orders"]) for p in plan)
    planned_bottles = sum(sum(o["bottles_by_index"].values())
                          for p in plan for o in p["orders"])
    print(u"计划生成：客户 %d 个，订单 %d 单，合计 %d 瓶"
          % (len(plan), planned_orders, planned_bottles))

    # ★ 顺序很重要：关系库必须在 JSON 被播种**之前**完成基线导入，
    #   否则 migrate_to_db 会把「已经播种过的 JSON」整体复制进库，
    #   DB 侧就不是走 create_order 真实下单产生的数据了。
    db_backend = bootstrap_db() if args.mode in ("both", "db") else None

    stats_list = []
    if args.mode in ("both", "json"):
        stats_list.append(seed_backend(u"JSON", json_backend, plan))
    if db_backend is not None:
        stats_list.append(seed_backend(u"DB", db_backend, plan))

    export_accounts(plan)
    ok = print_report(stats_list)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
