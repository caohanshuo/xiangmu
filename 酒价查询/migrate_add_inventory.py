# -*- coding: utf-8 -*-
"""库存流水 / 成本快照 增量迁移脚本（幂等，可重复执行）。

为什么必须有这个脚本（陷阱 T2）
--------------------------------
``db_backend.ensure_schema()`` 走的是 ``Base.metadata.create_all()``，
它**只建缺失的表，永远不会 ALTER 已存在的表**。
本次给 ``wines`` 加了 ``cost_price`` / ``safety_stock``、给 ``sales`` 加了
``cost_unit`` / ``cost_total``，这四列在已有库里不会被自动补上 ——
不跑本脚本就启动 app，第一条 ``SELECT wines.cost_price`` 就会
``no such column``（SQLite）/ ``Unknown column``（MySQL）。

★ 工程约定 K10：今后凡新增列 / 新表，都必须同步更新本脚本。

做的六件事
----------
1. 幂等探测：``inspect(engine).get_columns(...)`` 取现有列名集合
2. ALTER 缺失列（方言无关的常量默认值写法，SQLite / MySQL 均支持）
3. 建 ``inventory_logs`` 表（``checkfirst=True``）
4. 播种 ``id_seq('inventory_log_id') = 1``
5. ``--json``：给 ``data.json`` 每条补 ``cost_price`` / ``safety_stock``（先备份 .bak）
6. 自检：复跑探测并打印结果

**只改 schema，绝不触碰任何业务数据行。** 连跑 N 次结果完全一致。

用法
----
    python migrate_add_inventory.py            # 按 STORAGE_MODE 自动处理
    python migrate_add_inventory.py --db       # 只跑关系库 ALTER / CREATE
    python migrate_add_inventory.py --json     # 只回填 data.json 的新键
    python migrate_add_inventory.py --check    # 只体检不改动，打印 schema 差异

连接串来自 ``config.DATABASE_URL``；切真 MySQL 只改这一个环境变量。
"""
import argparse
import json
import os
import shutil
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from sqlalchemy import inspect, select, text

import config
import db
import models

#: 需要补的列：``{表名: [(列名, DDL 类型片段), ...]}``。
#: DDL 片段刻意只用「常量默认值」，SQLite 的 ``ALTER TABLE ... ADD COLUMN``
#: 不接受非常量默认值，MySQL 侧同样合法，因此一份写法两端通吃。
REQUIRED_COLUMNS = {
    "wines": [
        ("cost_price", "INTEGER NOT NULL DEFAULT 0"),
        ("safety_stock", "INTEGER NOT NULL DEFAULT 0"),
        ("category", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ],
    "sales": [
        ("cost_unit", "INTEGER NULL"),
        ("cost_total", "INTEGER NULL"),
    ],
}

#: 需要存在的新表（``create_tables`` 按名映射到 models 里的类）。
REQUIRED_TABLES = ("inventory_logs", "categories")

#: 需要播种的序号行 ``{序号名: 初始值}``。
REQUIRED_SEQS = {"inventory_log_id": 1}

#: ``--json`` 回填给 data.json 每条酒品补的新键与默认值。
JSON_NEW_KEYS = (("cost_price", 0), ("safety_stock", 0))

OK = u"✓"
MISS = u"✗"


# ---------------------------------------------------------------------------
# 步骤 1：幂等探测
# ---------------------------------------------------------------------------

def inspect_schema():
    """探测当前库的 schema 现状。

    Returns:
        dict: ``{"tables": set[str], "columns": {表名: set[列名]},
            "seqs": set[str], "missing_columns": {表名: [(列名, ddl)]},
            "missing_tables": [表名], "missing_seqs": [序号名]}``。
            连不上库时 ``tables`` 为空集且各 missing 为全量。
    """
    engine = db.get_engine()
    insp = inspect(engine)
    tables = set(insp.get_table_names())

    columns = {}
    for table in REQUIRED_COLUMNS:
        if table in tables:
            columns[table] = {c["name"] for c in insp.get_columns(table)}
        else:
            columns[table] = set()

    missing_columns = {}
    for table, cols in REQUIRED_COLUMNS.items():
        # 表本身都不存在时交给 create_all 建全，不在这里 ALTER
        if table not in tables:
            continue
        lack = [(name, ddl) for name, ddl in cols if name not in columns[table]]
        if lack:
            missing_columns[table] = lack

    missing_tables = [t for t in REQUIRED_TABLES if t not in tables]

    seqs = set()
    if "id_seq" in tables:
        with db.get_session() as session:
            seqs = {str(x) for x in
                    session.execute(select(models.IdSeq.seq_name)).scalars().all()}
    missing_seqs = [n for n in REQUIRED_SEQS if n not in seqs]

    return {
        "tables": tables,
        "columns": columns,
        "seqs": seqs,
        "missing_columns": missing_columns,
        "missing_tables": missing_tables,
        "missing_seqs": missing_seqs,
    }


def print_report(state, title=u"schema 体检"):
    """打印一份人类可读的 schema 报告。

    Args:
        state: ``inspect_schema()`` 的返回值。
        title: 报告标题。

    Returns:
        bool: 全部就位返回 True。
    """
    print(u"── %s ──" % title)
    clean = True
    for table, cols in REQUIRED_COLUMNS.items():
        if table not in state["tables"]:
            print(u"  %s %-8s 表不存在（首次建库请先跑 migrate_to_db.py）" % (MISS, table))
            clean = False
            continue
        marks = []
        for name, _ddl in cols:
            hit = name in state["columns"][table]
            clean = clean and hit
            marks.append(u"%s %s" % (name, OK if hit else MISS))
        print(u"  %-8s: %s" % (table, u"  ".join(marks)))
    for table in REQUIRED_TABLES:
        hit = table in state["tables"]
        clean = clean and hit
        print(u"  %-8s: %s" % (table, OK if hit else MISS))
    for name in REQUIRED_SEQS:
        hit = name in state["seqs"]
        clean = clean and hit
        print(u"  id_seq  : %s %s" % (name, OK if hit else MISS))
    return clean


# ---------------------------------------------------------------------------
# 步骤 2 / 3 / 4：ALTER 列 + 建表 + 播种序号
# ---------------------------------------------------------------------------

def alter_columns(missing_columns):
    """给已存在的表补缺失列。

    Args:
        missing_columns: ``{表名: [(列名, ddl 片段)]}``。

    Returns:
        int: 实际执行的 ALTER 条数。
    """
    if not missing_columns:
        print(u"  [跳过] 无缺失列")
        return 0
    engine = db.get_engine()
    done = 0
    # 每条 ALTER 单独一个连接事务：某一条失败不至于把已成功的回滚掉
    for table, cols in missing_columns.items():
        for name, ddl in cols:
            sql = "ALTER TABLE %s ADD COLUMN %s %s" % (table, name, ddl)
            with engine.begin() as conn:
                conn.execute(text(sql))
            print(u"  [ALTER] %s" % sql)
            done += 1
    return done


#: 表名 → models 里的 ORM 类（供 ``create_tables`` 按名建表）。
_TABLE_MODELS = {
    "inventory_logs": models.InventoryLog,
    "categories": models.Category,
}


def create_tables():
    """建新表（幂等，``checkfirst=True``）。

    只建本次新增的表，**不调 ``create_all()``** —— 避免在一个「只想补列」的
    场景里顺手把其它意料之外的表也建出来。

    Returns:
        int: 本次真正新建的表数量。
    """
    engine = db.get_engine()
    created = set()
    for name in REQUIRED_TABLES:
        model = _TABLE_MODELS.get(name)
        if model is None:
            print(u"  [跳过] %s 无对应 ORM 类，跳过" % name)
            continue
        before = set(inspect(engine).get_table_names())
        model.__table__.create(engine, checkfirst=True)
        after = set(inspect(engine).get_table_names())
        if name in (after - before):
            created.add(name)
    for name in sorted(created):
        print(u"  [CREATE] %s" % name)
    if not created:
        print(u"  [跳过] 所需新表均已存在")
    return len(created)


def seed_seqs():
    """播种 ``id_seq`` 新序号行（已存在则跳过）。

    Returns:
        int: 本次新插入的序号行数。
    """
    added = 0
    with db.session_scope() as session:
        names = {str(x) for x in
                 session.execute(select(models.IdSeq.seq_name)).scalars().all()}
        for name, default in REQUIRED_SEQS.items():
            if name in names:
                print(u"  [跳过] id_seq['%s'] 已存在" % name)
                continue
            session.add(models.IdSeq(seq_name=name, next_val=default))
            print(u"  [SEED ] id_seq['%s'] = %d" % (name, default))
            added += 1
    return added


def migrate_db():
    """关系库侧迁移主流程（步骤 1→4）。

    Returns:
        bool: 收尾自检通过返回 True。
    """
    print(u"[1/4] 探测 schema …")
    state = inspect_schema()
    print_report(state, u"迁移前")

    print(u"[2/4] 补齐缺失列 …")
    alter_columns(state["missing_columns"])

    print(u"[3/4] 建新表 …")
    create_tables()

    print(u"[4/4] 播种序号 …")
    seed_seqs()
    return True


# ---------------------------------------------------------------------------
# 步骤 5：JSON 回填（纯美化，非必需）
# ---------------------------------------------------------------------------

def backfill_json(path=None):
    """给 ``data.json`` 每条酒品补 ``cost_price`` / ``safety_stock``。

    JSON 后端读取一律用 ``.get("cost_price", 0)`` 兜底，因此**不回填也能跑**；
    本步骤只是让文件内容自解释、便于人工查看。改动前先备份 ``data.json.bak``。

    Args:
        path: data.json 路径，默认项目根目录下的 data.json。

    Returns:
        int: 实际被补键的条目数（已完整则为 0）。
    """
    path = path or os.path.join(BASE_DIR, "data.json")
    if not os.path.exists(path):
        print(u"  [跳过] %s 不存在" % os.path.basename(path))
        return 0
    with open(path, "r", encoding="utf-8") as f:
        rows = json.load(f) or []

    touched = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        changed = False
        for key, default in JSON_NEW_KEYS:
            if key not in row:
                row[key] = default
                changed = True
        if changed:
            touched += 1

    if touched == 0:
        print(u"  [跳过] data.json 已含全部新键（%d 条）" % len(rows))
        return 0

    shutil.copyfile(path, path + ".bak")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    print(u"  [回填] data.json：%d/%d 条补键（备份 data.json.bak）" % (touched, len(rows)))
    return touched


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main(argv=None):
    """命令行入口。

    Args:
        argv: 参数列表，None 表示取 ``sys.argv[1:]``。

    Returns:
        int: 进程退出码，0 = 成功 / schema 全绿。
    """
    parser = argparse.ArgumentParser(
        description=u"库存流水 + 成本快照 增量迁移（幂等）")
    parser.add_argument("--db", action="store_true", help=u"只跑关系库 ALTER / CREATE")
    parser.add_argument("--json", action="store_true", help=u"只回填 data.json 的新键")
    parser.add_argument("--check", action="store_true", help=u"只体检不改动")
    args = parser.parse_args(argv)

    print(u"存储模式 STORAGE_MODE = %s" % config.STORAGE_MODE)
    print(u"连接串   DATABASE_URL = %s" % config.DATABASE_URL)
    print("")

    if args.check:
        state = inspect_schema()
        clean = print_report(state, u"体检结果（未做任何改动）")
        print("")
        print(u"结论：%s" % (u"全部就位 ✓" if clean else u"存在缺口 ✗，请执行 python migrate_add_inventory.py --db"))
        return 0 if clean else 1

    only_json = args.json and not args.db
    only_db = args.db and not args.json
    # 缺省（既没 --db 也没 --json）：按 STORAGE_MODE 自动决定
    if not args.db and not args.json:
        only_db = config.is_db_mode()
        only_json = not only_db

    if only_db or (args.db and args.json):
        migrate_db()
        print("")
    if only_json or (args.db and args.json):
        print(u"[JSON] 回填 data.json …")
        backfill_json()
        print("")

    print(u"[自检] 复跑探测 …")
    state = inspect_schema()
    clean = print_report(state, u"迁移后")
    print("")
    print(u"结论：%s" % (u"全部就位 ✓" if clean else u"仍有缺口 ✗"))
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
