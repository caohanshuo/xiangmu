# -*- coding: utf-8 -*-
"""SQLAlchemy 声明式 ORM 模型（10 张业务表 + 1 张序号表）。

严格对齐 ``docs/system_design.md`` §3.3 的 DDL。几个必须记住的点：

* ``desc`` 是 MySQL 保留字 → Python 属性名 ``desc_``，列名仍是 ``desc``。
* ``type`` 与内置函数重名 → Python 属性名 ``type_``，列名仍是 ``type``。
* ``RETURNS`` 是 MySQL 保留字 → 退换货表名为 ``order_returns``。
* ``orders.staff_id`` / ``sales.staff_id`` / ``messages.staff_id`` **不建外键**，
  因为后台「删除业务员」是物理删除，订单必须保留悬空 id（设计文档陷阱 P5）。
* 业务可见序号（order_id / return_id / customers.id / staff.id / messages.id /
  wines.sort_index）**不用 AUTO_INCREMENT**，由 ``id_seq`` 表分配 —— 因为
  order_id / return_id 从 0 起（陷阱 P2）。
* 建表 DDL 的唯一真相来源是 ``Base.metadata.create_all()``，
  它会自动生成适配 sqlite / mysql 的语句；``schema.sql`` 仅作人工参考。
"""
from sqlalchemy import (BigInteger, Boolean, Column, DateTime, ForeignKey, Index,
                        Integer, String, Text, UniqueConstraint, func)
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()

#: MySQL 建表选项：InnoDB + utf8mb4 + 大小写不敏感排序规则。
#: ``utf8mb4_unicode_ci`` 让 UNIQUE KEY 天然复刻 app.py 里 ``username.lower()`` 的比较语义。
#: SQLite 会忽略这些 ``mysql_*`` 前缀参数。
MYSQL_TABLE_ARGS = {
    "mysql_engine": "InnoDB",
    "mysql_charset": "utf8mb4",
    "mysql_collate": "utf8mb4_unicode_ci",
}

#: 自增代理键类型：MySQL 用 BIGINT，SQLite 必须退化为 INTEGER 才能成为 rowid 别名（可自增）。
BIG_PK = BigInteger().with_variant(Integer(), "sqlite")

#: 超长文本（img 可能是很长的 data URI）。
LONG_TEXT = Text().with_variant(MEDIUMTEXT(), "mysql")


class IdSeq(Base):
    """业务序号分配表：复刻 ``max(x)+1`` 语义，支持从 0 起且并发不重号。"""

    __tablename__ = "id_seq"
    __table_args__ = (MYSQL_TABLE_ARGS,)

    seq_name = Column(String(32), primary_key=True,
                      comment="order_id|return_id|customer_id|staff_id|message_id|wine_sort")
    next_val = Column(BigInteger, nullable=False, default=0, comment="下一个可用值")


class Wine(Base):
    """酒品（← data.json）。``sort_index`` 就是原来的列表下标 ``wine_index``。"""

    __tablename__ = "wines"
    __table_args__ = (
        UniqueConstraint("sort_index", name="uk_wines_sort"),
        Index("idx_wines_deleted", "deleted"),
        MYSQL_TABLE_ARGS,
    )

    id = Column(Integer, primary_key=True, autoincrement=True,
                comment="稳定主键，替代 wine_index 作为外键目标")
    sort_index = Column(Integer, nullable=False,
                        comment="兼容列：原 data.json 列表下标(wine_index)，URL/模板仍用它")
    name = Column(String(128), nullable=False, default="")
    price = Column(Integer, nullable=False, default=0, comment="瓶价(元,整数)")
    box_price = Column(Integer, nullable=False, default=0, comment="箱价，0=不支持整箱")
    box_qty = Column(Integer, nullable=False, default=1, comment="每箱瓶数")
    stock = Column(Integer, nullable=False, default=0, comment="库存(瓶)")
    cost_price = Column(Integer, nullable=False, default=0,
                        comment="单瓶成本(元,整数)，老板手动维护；销售时快照进 sales.cost_unit")
    safety_stock = Column(Integer, nullable=False, default=0,
                          comment="安全库存(瓶)，0 表示不设预警线")
    abv = Column(String(32), nullable=False, default="")
    aroma = Column(String(32), nullable=False, default="")
    category = Column(String(32), nullable=False, default="",
                     comment="品类（白酒/红酒/…），由后台品类管理系统维护；空=未分类")
    origin = Column(String(64), nullable=False, default="")
    volume = Column(String(32), nullable=False, default="")
    desc_ = Column("desc", String(512), nullable=False, default="",
                   comment="desc 为 MySQL 保留字，裸 SQL 必须反引号")
    color = Column(String(16), nullable=False, default="#3b82f6")
    img = Column(LONG_TEXT, nullable=True,
                 comment="data:image/svg+xml,… 可能极长；NULL 表示『键不存在』")
    deleted = Column(Boolean, nullable=False, default=False, comment="软下架")
    created_at = Column(DateTime, nullable=True, server_default=func.now())
    updated_at = Column(DateTime, nullable=True, server_default=func.now(), onupdate=func.now())


class Category(Base):
    """酒水品类（← categories.json / categories 表）。

    老板可在后台「品类管理」页自由增删。酒品通过 ``wines.category`` 存品类**名称**
    （与下单/流水快照同思路：存名称而非外键，删品类不会让历史数据悬空或丢失）。
    """

    __tablename__ = "categories"
    __table_args__ = (MYSQL_TABLE_ARGS,)

    id = Column(Integer, primary_key=True, autoincrement=True,
                comment="品类 id（JSON 模式用 max+1 自分配）")
    name = Column(String(32), nullable=False, default="",
                  comment="品类名称；重名防护在 store 层用 Python 判等实现（双后端一致）")


class Staff(Base):
    """业务员（← staff.json）。username / pw_hash 必须可空：后台新增业务员不写这两列。"""

    __tablename__ = "staff"
    __table_args__ = (
        UniqueConstraint("username", name="uk_staff_username"),
        MYSQL_TABLE_ARGS,
    )

    id = Column(Integer, primary_key=True, autoincrement=False,
                comment="沿用 staff.json 的 id，由 id_seq 分配")
    name = Column(String(64), nullable=False, default="")
    phone = Column(String(32), nullable=False, default="")
    area = Column(String(64), nullable=False, default="", comment="负责片区")
    username = Column(String(64), nullable=True, comment="后台新增业务员不写此字段，必须可空")
    pw_hash = Column(String(255), nullable=True, comment="werkzeug scrypt，实测 162 字符")
    created_at = Column(DateTime, nullable=True, server_default=func.now())


class Customer(Base):
    """客户主体（← customers.json）。"""

    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint("username", name="uk_customers_username"),
        Index("idx_customers_phone", "phone"),
        MYSQL_TABLE_ARGS,
    )

    id = Column(Integer, primary_key=True, autoincrement=False)
    username = Column(String(64), nullable=False)
    pw_hash = Column(String(255), nullable=False, default="")
    name = Column(String(64), nullable=False, default="")
    phone = Column(String(32), nullable=False, default="")
    district = Column(String(64), nullable=False, default="")
    created_at_raw = Column(String(32), nullable=False, default="",
                            comment='原文 "%Y-%m-%d %H:%M"，DTO 优先回吐')
    created_at = Column(DateTime, nullable=True, comment="解析值，供排序/索引")

    addresses = relationship(
        "CustomerAddress", back_populates="customer",
        cascade="all, delete-orphan", order_by="CustomerAddress.sort_no",
        lazy="selectin")


class CustomerAddress(Base):
    """客户收货地址（← customers.json → addresses[]，嵌套数组关系化）。"""

    __tablename__ = "customer_addresses"
    __table_args__ = (
        UniqueConstraint("customer_id", "local_id", name="uk_addr_cust_local"),
        Index("idx_addr_default", "customer_id", "is_default"),
        MYSQL_TABLE_ARGS,
    )

    id = Column(BIG_PK, primary_key=True, autoincrement=True, comment="全局代理键")
    customer_id = Column(Integer,
                         ForeignKey("customers.id", ondelete="CASCADE", onupdate="CASCADE"),
                         nullable=False)
    local_id = Column(Integer, nullable=False,
                      comment="客户内序号 = 原 addresses[].id；orders.address_id 引用它")
    name = Column(String(64), nullable=False, default="")
    phone = Column(String(32), nullable=False, default="")
    district = Column(String(64), nullable=False, default="")
    detail = Column(String(255), nullable=False, default="")
    tag = Column(String(16), nullable=False, default="家")
    is_default = Column(Boolean, nullable=False, default=False)
    sort_no = Column(Integer, nullable=False, default=0, comment="保持原数组顺序")

    customer = relationship("Customer", back_populates="addresses")


class Order(Base):
    """订单主体（← orders.json）。"""

    __tablename__ = "orders"
    __table_args__ = (
        Index("idx_orders_customer", "customer_id"),
        Index("idx_orders_staff_status", "staff_id", "status"),
        Index("idx_orders_status", "status"),
        Index("idx_orders_phone", "phone"),
        MYSQL_TABLE_ARGS,
    )

    order_id = Column(BigInteger, primary_key=True, autoincrement=False,
                      comment="沿用 orders.json 的 order_id，从 0 起，由 id_seq 分配")
    customer_id = Column(Integer,
                         ForeignKey("customers.id", ondelete="SET NULL", onupdate="CASCADE"),
                         nullable=True, comment="NULL = 历史游客单")
    customer = Column(String(64), nullable=False, default="", comment="收货人姓名快照")
    phone = Column(String(32), nullable=False, default="")
    address = Column(String(255), nullable=False, default="")
    district = Column(String(64), nullable=False, default="")
    address_id = Column(Integer, nullable=True,
                        comment="引用 customer_addresses.local_id，不建 FK")
    remark = Column(String(255), nullable=False, default="")
    total = Column(Integer, nullable=False, default=0)
    bottles = Column(Integer, nullable=False, default=0)
    pay_method = Column(String(16), nullable=False, default="货到付款")
    pay_status = Column(String(16), nullable=False, default="未结清")
    status = Column(String(16), nullable=False, default="待处理")
    staff_id = Column(Integer, nullable=True, comment="不建 FK：员工可被物理删除（陷阱 P5）")
    has_return = Column(Boolean, nullable=False, default=False)
    date_raw = Column(String(32), nullable=False, default="",
                      comment='原文 "%Y-%m-%d %H:%M"，DTO 优先回吐')
    order_date = Column(DateTime, nullable=True)

    items = relationship(
        "OrderItem", back_populates="order",
        cascade="all, delete-orphan", order_by="OrderItem.line_no",
        lazy="selectin")


class OrderItem(Base):
    """订单行（← orders.json → items[]，嵌套数组关系化）。"""

    __tablename__ = "order_items"
    __table_args__ = (
        UniqueConstraint("order_id", "line_no", name="uk_item_order_line"),
        Index("idx_item_wine", "wine_id"),
        MYSQL_TABLE_ARGS,
    )

    id = Column(BIG_PK, primary_key=True, autoincrement=True)
    order_id = Column(BigInteger,
                      ForeignKey("orders.order_id", ondelete="CASCADE", onupdate="CASCADE"),
                      nullable=False)
    line_no = Column(Integer, nullable=False, default=0, comment="保持 items 数组原顺序")
    wine_id = Column(Integer,
                     ForeignKey("wines.id", ondelete="SET NULL", onupdate="CASCADE"),
                     nullable=True, comment="由 wine_index 回填；酒品被硬删则置 NULL")
    wine_index = Column(Integer, nullable=False, default=0,
                        comment="兼容列：DTO 直接回吐，与 wines.sort_index 一致")
    wine_name = Column(String(128), nullable=False, default="", comment="下单时名称快照")
    mode = Column(String(8), nullable=False, default="瓶", comment="瓶|箱")
    qty = Column(Integer, nullable=False, default=0)
    unit_price = Column(Integer, nullable=False, default=0)
    bottles = Column(Integer, nullable=False, default=0)
    subtotal = Column(Integer, nullable=False, default=0)

    order = relationship("Order", back_populates="items")


class Sale(Base):
    """销售流水（← sales.json）。quantity / total 可为负（退货冲减）。"""

    __tablename__ = "sales"
    __table_args__ = (
        Index("idx_sales_order", "order_id"),
        Index("idx_sales_wine", "wine_id"),
        Index("idx_sales_staff", "staff_id"),
        Index("idx_sales_date", "sale_date"),
        MYSQL_TABLE_ARGS,
    )

    id = Column(BIG_PK, primary_key=True, autoincrement=True, comment="新增主键（原 JSON 无主键）")
    wine_id = Column(Integer,
                     ForeignKey("wines.id", ondelete="SET NULL", onupdate="CASCADE"),
                     nullable=True, comment="由 wine_index 回填")
    wine_index = Column(Integer, nullable=False, default=0, comment="兼容列，DTO 直接回吐")
    quantity = Column(Integer, nullable=False, default=0, comment="可为负 = 退货冲减")
    total = Column(Integer, nullable=False, default=0, comment="可为负")
    cost_unit = Column(Integer, nullable=True,
                       comment="单瓶成本快照；NULL = 成本待补（⛔ 绝不能用 0 兜底）")
    cost_total = Column(Integer, nullable=True,
                        comment="cost_unit × quantity(瓶)，退货为负；NULL = 成本待补")
    staff_id = Column(Integer, nullable=True, comment="不建 FK（陷阱 P5）")
    order_id = Column(BigInteger,
                      ForeignKey("orders.order_id", ondelete="SET NULL", onupdate="CASCADE"),
                      nullable=True, comment="NULL = 后台手工登记的线下销售")
    type_ = Column("type", String(16), nullable=True, comment="仅 '退货冲减' 或 NULL")
    date_raw = Column(String(32), nullable=False, default="")
    sale_date = Column(DateTime, nullable=True)


class SaleDraft(Base):
    """线下登记销售草稿（双端确认中间态）。

    未确认草稿**不扣库存、不写销售流水、不进报表**，与正式 ``sales`` 严格隔离。
    仅当对方角色确认后，才由 ``confirm_sale_draft`` 把草稿转化为正式销售
    （扣库存 + 写 sales + 写 orders + 关联/新建客户）。
    """

    __tablename__ = "sale_drafts"
    __table_args__ = (MYSQL_TABLE_ARGS,)

    id = Column(Integer, primary_key=True, autoincrement=True,
               comment="草稿 id，由 id_seq(sale_draft_id) 分配")
    wine_index = Column(Integer, nullable=False, default=0, comment="酒品列表下标")
    wine_name = Column(String(128), nullable=False, default="", comment="登记时酒品名快照")
    qty = Column(Integer, nullable=False, default=0, comment="销售瓶数")
    customer_name = Column(String(64), nullable=False, default="")
    customer_phone = Column(String(32), nullable=False, default="")
    customer_district = Column(String(64), nullable=False, default="")
    customer_address = Column(String(255), nullable=False, default="")
    customer_remark = Column(String(255), nullable=False, default="")
    staff_id = Column(Integer, nullable=True, comment="经手业务员(业绩归属)，不建 FK")
    initiator_role = Column(String(16), nullable=False, default="admin",
                            comment="发起方角色：admin(老板) | delivery(业务员)")
    initiator_name = Column(String(64), nullable=False, default="", comment="发起方展示名")
    status = Column(String(16), nullable=False, default="pending",
                   comment="pending(待确认)|confirmed(已确认)|rejected(已驳回)|cancelled(已撤回)")
    created_at_raw = Column(String(32), nullable=False, default="")
    created_at = Column(DateTime, nullable=True)
    confirmed_by = Column(String(64), nullable=True)
    confirmed_at_raw = Column(String(32), nullable=True)
    confirmed_at = Column(DateTime, nullable=True)
    rejected_by = Column(String(64), nullable=True)
    rejected_reason = Column(String(255), nullable=True)
    rejected_at_raw = Column(String(32), nullable=True)
    rejected_at = Column(DateTime, nullable=True)
    customer_id = Column(Integer, nullable=True, comment="确认时关联/新建的客户 id")
    order_id = Column(BigInteger, nullable=True, comment="确认时生成的客户订单号")


class InventoryLog(Base):
    """库存变动流水（审计账本）。

    每一次 ``wines.stock`` 的变动都必须在**同一个事务**里追加一条本表记录，
    且 ``qty_change`` 恒等于 ``stock_after - stock_before``（实测差值，
    不是入参数量）—— 只有这样，「初始库存 + Σ qty_change == 当前库存」
    这条审计链才永远闭合。

    ⚠️ ``order_id`` / ``draft_id`` / ``return_id`` / ``staff_id`` **一律不建外键**，
    与 ``Sale`` 的做法有意不同：``Sale`` 是账面凭证，可以随订单一起被 SET NULL；
    而本表是**审计记录**，其价值恰恰在于「事后仍能说清当时挂在哪张单上」。
    若建 FK + ON DELETE SET NULL，主表被清理时审计链会被数据库悄悄抹掉。
    ``wine_id`` 是唯一的例外（保留 SET NULL），因为它只是给 DB 侧做关联查询用，
    DTO **不回吐** 该键，业务层认的永远是 ``wine_index``。
    """

    __tablename__ = "inventory_logs"
    __table_args__ = (
        Index("idx_invlog_wine", "wine_index"),
        Index("idx_invlog_type", "change_type"),
        Index("idx_invlog_date", "date_raw"),
        MYSQL_TABLE_ARGS,
    )

    id = Column(BigInteger, primary_key=True, autoincrement=False,
                comment="JSON 用 max(id)+1，DB 用 id_seq('inventory_log_id')，均从 1 起")
    wine_id = Column(Integer,
                     ForeignKey("wines.id", ondelete="SET NULL", onupdate="CASCADE"),
                     nullable=True, comment="由 wine_index 回填；DTO 不回吐")
    wine_index = Column(Integer, nullable=False, default=0,
                        comment="兼容列：列表下标，业务层唯一认的 key")
    wine_name = Column(String(128), nullable=False, default="",
                       comment="变动时名称快照（酒品改名后流水不失真）")
    change_type = Column(String(24), nullable=False, default="",
                         comment="见 dto.CHANGE_TYPES 枚举（双端唯一真相源）")
    qty_change = Column(Integer, nullable=False, default=0,
                        comment="有符号，恒等于 stock_after - stock_before")
    stock_before = Column(Integer, nullable=False, default=0)
    stock_after = Column(Integer, nullable=False, default=0)
    order_id = Column(BigInteger, nullable=True, comment="弱引用，不建 FK（审计链）")
    draft_id = Column(Integer, nullable=True, comment="弱引用，不建 FK（审计链）")
    return_id = Column(BigInteger, nullable=True, comment="弱引用，不建 FK（审计链）")
    staff_id = Column(Integer, nullable=True, comment="弱引用，不建 FK（陷阱 P5）")
    operator_role = Column(String(16), nullable=False, default="admin",
                           comment="admin | delivery | customer | system")
    operator_name = Column(String(64), nullable=False, default="", comment="展示名快照")
    reason = Column(String(255), nullable=False, default="", comment="自由文本")
    unit_cost = Column(Integer, nullable=True,
                       comment="仅 purchase_in 使用：入库进价留档，⛔ 永不回写 wines.cost_price")
    warehouse = Column(String(32), nullable=False, default="默认仓",
                       comment="多仓预留，本期恒为「默认仓」")
    date_raw = Column(String(32), nullable=False, default="",
                      comment='原文 "%Y-%m-%d %H:%M"，DTO 优先回吐')
    log_date = Column(DateTime, nullable=True, comment="解析值，供排序/索引")


class OrderReturn(Base):
    """退换货单（← returns.json）。表名不能叫 returns：RETURNS 是 MySQL 保留字。"""

    __tablename__ = "order_returns"
    __table_args__ = (
        Index("idx_ret_order", "order_id"),
        Index("idx_ret_status", "status"),
        MYSQL_TABLE_ARGS,
    )

    return_id = Column(BigInteger, primary_key=True, autoincrement=False,
                       comment="沿用 returns.json 的 return_id，从 0 起，由 id_seq 分配")
    order_id = Column(BigInteger,
                      ForeignKey("orders.order_id", ondelete="CASCADE", onupdate="CASCADE"),
                      nullable=False)
    type_ = Column("type", String(8), nullable=False, default="退货", comment="退货|换货")
    reason = Column(String(255), nullable=False, default="")
    bottles = Column(Integer, nullable=False, default=0)
    amount = Column(Integer, nullable=False, default=0)
    status = Column(String(16), nullable=False, default="待处理", comment="待处理|已完成")
    date_raw = Column(String(32), nullable=False, default="")
    return_date = Column(DateTime, nullable=True)


class Message(Base):
    """客户留言（← messages.json）。"""

    __tablename__ = "messages"
    __table_args__ = (
        Index("idx_msg_customer", "customer_id"),
        Index("idx_msg_staff", "staff_id"),
        Index("idx_msg_status", "status"),
        MYSQL_TABLE_ARGS,
    )

    id = Column(Integer, primary_key=True, autoincrement=False, comment="由 id_seq 分配，从 1 起")
    customer_id = Column(Integer,
                         ForeignKey("customers.id", ondelete="SET NULL", onupdate="CASCADE"),
                         nullable=True)
    customer_name = Column(String(64), nullable=False, default="")
    customer_phone = Column(String(32), nullable=False, default="")
    staff_id = Column(Integer, nullable=True, comment="不建 FK（陷阱 P5）")
    staff_name = Column(String(64), nullable=False, default="")
    staff_area = Column(String(64), nullable=False, default="")
    content = Column(Text, nullable=False)
    reply = Column(Text, nullable=True, comment='DTO 回吐时 NULL→""')
    status = Column(String(16), nullable=False, default="待回复", comment="待回复|已回复")
    date_raw = Column(String(32), nullable=False, default="")
    msg_date = Column(DateTime, nullable=True)


#: 迁移 / 清库脚本按此顺序删表数据（子表在前，父表在后）。
TRUNCATE_ORDER = [
    "inventory_logs",
    "order_items", "sales", "order_returns", "sale_drafts", "messages",
    "customer_addresses", "orders", "customers", "staff", "wines",
    "categories", "id_seq",
]

#: 所有业务模型，供校验脚本遍历。
ALL_MODELS = [Wine, Category, Staff, Customer, CustomerAddress, Order, OrderItem,
              Sale, OrderReturn, SaleDraft, Message, InventoryLog, IdSeq]
