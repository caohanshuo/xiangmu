# -*- coding: utf-8 -*-
"""
JSON → 关系库 迁移脚本（幂等，可重跑）。

把 7 个 JSON 文件（data/sales/orders/returns/staff/customers/messages）导入关系库。
复用 ``store.db_backend`` 的 save_* 函数 —— 与线上 app 走**同一条写入代码路径**，
因此迁移结果与运行期行为完全一致，且天然幂等（按主键/下标 upsert，不重号、不丢数据）。

映射与序号分配（设计文档要求）
--------------------------------
* ``data.json`` 的下标 = ``wines.sort_index``；导入后建立 ``wine_index → wines.id``
  映射，回填 ``order_items.wine_id`` / ``sales.wine_id``（兼容列 wine_index 始终保留）。
* ``order_id`` / ``return_id`` 经 ``id_seq`` 分配，从 0 起（next_seq 返回当前值再自增），
  save_orders / save_returns 收尾会把水位 bump 到 max(id)+1，后续 B 组事务 API 不撞车。

幂等性
------
* 默认：每张表「仅当为空」才从 JSON 导入；已存在数据的表一律跳过，
  因此重复执行不会覆盖 / 清空 app 运行期产生的数据。
* ``--reset``：先清空全部业务表并把 id_seq 归零，再全量重导（开发 / 演示用）。

用法
----
    python migrate_to_db.py            # 首跑迁移（建表 + 导入 + 分配序号）
    python migrate_to_db.py --reset    # 清空后重迁

连接串来自 config.DATABASE_URL（默认本地 wine_shop.db）。切真 MySQL 只改这一个环境变量。
"""
import os
import sys
import json
import argparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import config
from store import db_backend


def _read_json(name, default=None):
    """读取项目根目录下的 JSON 文件，不存在或为空返回 default。

    Args:
        name: 文件名（如 ``"data.json"``）。
        default: 缺省值（默认空列表）。

    Returns:
        list | dict: 解析结果。
    """
    path = os.path.join(BASE_DIR, name)
    if not os.path.exists(path):
        return default if default is not None else []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if data is not None else (default if default is not None else [])


def _migrate_if_empty(loader, saver, json_name, label):
    """表为空才从 JSON 导入，避免覆盖 / 清空线上数据（幂等核心）。

    Args:
        loader: 读表函数（返回列表，len 即行数）。
        saver: 写表函数（upsert，自带 id_seq 同步）。
        json_name: 源 JSON 文件名。
        label: 日志用的中文标签。

    Returns:
        int: 导入后的行数。
    """
    if len(loader()) == 0:
        saver(_read_json(json_name))
        print(u"  [导入] %s ← %s" % (label, json_name))
    else:
        print(u"  [跳过] %s 已存在数据" % label)
    return len(loader())


def migrate(reset=False):
    """执行迁移。

    Args:
        reset: True 表示先清空全部业务表再全量重导。
    """
    print(u"存储模式: db (URL=%s)" % config.DATABASE_URL)
    if reset:
        print(u"[reset] 清空全部业务表并将 id_seq 归零 …")
        db_backend.reset_all()

    db_backend.ensure_schema()

    # 顺序：先父表（wines/staff/customers）再子表（orders/sales/returns/messages），
    # orders/sales 内部会按 wines.sort_index 回填 wine_id。
    n_wines = _migrate_if_empty(db_backend.load_data, db_backend.save_data, "data.json", u"酒品")
    _migrate_if_empty(db_backend.load_staff, db_backend.save_staff, "staff.json", u"业务员")
    _migrate_if_empty(db_backend.load_customers, db_backend.save_customers, "customers.json", u"客户")
    _migrate_if_empty(db_backend.load_orders, db_backend.save_orders, "orders.json", u"订单")
    _migrate_if_empty(db_backend.load_sales, db_backend.save_sales, "sales.json", u"销售流水")
    _migrate_if_empty(db_backend.load_returns, db_backend.save_returns, "returns.json", u"退换货")
    _migrate_if_empty(db_backend.load_messages, db_backend.save_messages, "messages.json", u"留言")

    print(u"迁移完成：wines=%d" % n_wines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=u"酒行通系统 JSON→关系库迁移")
    parser.add_argument("--reset", action="store_true", help=u"清空全部业务数据后重迁")
    args = parser.parse_args()
    migrate(reset=args.reset)
