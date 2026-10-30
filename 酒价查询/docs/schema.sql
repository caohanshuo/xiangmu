-- ============================================================================
-- 酒类销售系统 · 存储迁移 DDL（JSON 文件 → MySQL / MariaDB）
-- 架构师：高见远（Gao）  ·  设计文档：docs/system_design.md  §3.3
-- 适用：MariaDB 11.x LTS / MySQL 8.0+（统一 utf8mb4 / utf8mb4_unicode_ci）
-- 执行：mysql -u root -p < schema.sql
--       或  mysql -h 127.0.0.1 -P 3306 -u root -p wine_shop < schema.sql
-- 说明：本文件为纯 DDL + id_seq 初始化，不含业务数据。
--       数据迁移由 json_to_mysql.py 负责（见 §5.T03）。
-- ============================================================================

SET NAMES utf8mb4;
SET FOREIGN_KEY_CHECKS = 0;

-- ---------------------------------------------------------------------------
-- 0. 建库（排序规则 utf8mb4_unicode_ci = 大小写不敏感，复刻 username.lower()）
-- ---------------------------------------------------------------------------
CREATE DATABASE IF NOT EXISTS wine_shop
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE wine_shop;

-- ---------------------------------------------------------------------------
-- 1. id_seq —— 业务可见序号分配器（复刻 max(x)+1，支持从 0 起）
--    不使用 AUTO_INCREMENT：order_id / return_id 历史从 0 起，AUTO_INCREMENT 做不到
--    分配协议（事务内行锁）：
--      SELECT next_val FROM id_seq WHERE seq_name = :name FOR UPDATE;
--      UPDATE id_seq SET next_val = next_val + 1 WHERE seq_name = :name;
-- ---------------------------------------------------------------------------
CREATE TABLE id_seq (
  seq_name VARCHAR(32) NOT NULL COMMENT 'wine_sort|order_id|return_id|customer_id|staff_id|message_id',
  next_val BIGINT      NOT NULL COMMENT '下一个可用值',
  PRIMARY KEY (seq_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 空库初始值；迁移脚本会按 MAX(已有业务 id)+1 覆盖（见 json_to_mysql.py）
INSERT INTO id_seq (seq_name, next_val) VALUES
  ('wine_sort',   0),
  ('order_id',    0),
  ('return_id',   0),
  ('customer_id', 1),
  ('staff_id',    1),
  ('message_id',  1);

-- ---------------------------------------------------------------------------
-- 2. wines —— ← data.json
--    id         : 新引入稳定主键，替代 wine_index 作为外键目标
--    sort_index : 兼容列，即原 data.json 列表下标（wine_index），1:1 无损
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 3. staff —— ← staff.json
--    username / pw_hash 可空：后台新增业务员(app.py:1059)不写此字段
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 4. customers —— ← customers.json 主体
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 5. customer_addresses —— ← customers.json → addresses[]（嵌套数组关系化，非 JSON 列）
--    local_id 分配：按客户维度 MAX(local_id)+1，须在持有该 customer 行锁的事务内计算
-- ---------------------------------------------------------------------------
CREATE TABLE customer_addresses (
  id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '新增全局代理键',
  customer_id INT UNSIGNED NOT NULL,
  local_id    INT UNSIGNED NOT NULL COMMENT '客户内序号 = 原 addresses[].id；orders.address_id 引用它',
  name        VARCHAR(64)  NOT NULL DEFAULT '',
  phone       VARCHAR(32)  NOT NULL DEFAULT '',
  district    VARCHAR(64)  NOT NULL DEFAULT '',
  detail      VARCHAR(255) NOT NULL DEFAULT '',
  tag         VARCHAR(16)  NOT NULL DEFAULT '家',
  is_original TINYINT(1)   NOT NULL DEFAULT 0,
  sort_no     INT          NOT NULL DEFAULT 0 COMMENT '保持原数组顺序，DTO 按此升序输出',
  PRIMARY KEY (id),
  UNIQUE KEY uk_addr_cust_local (customer_id, local_id),
  KEY idx_addr_original (customer_id, is_original),
  CONSTRAINT fk_addr_customer FOREIGN KEY (customer_id)
    REFERENCES customers(id) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------------------
-- 6. orders —— ← orders.json 主体
--    staff_id 不建 FK：员工被物理删除后订单需保留原 id（陷阱 P5）
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 7. order_items —— ← orders.json → items[]（嵌套数组关系化）
--    同时存 wine_id(关系锚点) 与 wine_index(兼容回吐)，二者由 store 层保证同步
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 8. sales —— ← sales.json
--    quantity / total 可为负 = 退货冲减；order_id NULL = 后台手工线下销售
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 9. order_returns —— ← returns.json
--    ⚠️ 不能命名为 returns：RETURNS 是 MySQL / MariaDB 保留字
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 10. messages —— ← messages.json
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 恢复外键检查
-- ---------------------------------------------------------------------------
SET FOREIGN_KEY_CHECKS = 1;

-- ============================================================================
-- 校验清单（可选，迁移前/后人工核对）：
--   1. SHOW TABLES;  -- 应看到 10 张表：id_seq + 9 张业务表
--   2. SELECT seq_name, next_val FROM id_seq;  -- 6 行
--   3. 字符集：SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME
--        FROM information_schema.SCHEMATA WHERE SCHEMA_NAME='wine_shop';
--        -- 应为 utf8mb4 / utf8mb4_unicode_ci
-- ============================================================================
