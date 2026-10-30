# 配置：敏感信息从环境变量读取，未设置时使用默认值。
# 生产环境请通过环境变量注入，切勿把真实密钥提交到代码仓库。
import os
from urllib.parse import quote_plus

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Multi-store registry.  Owner credentials live in a small central database;
# each store gets a physically separate business database.
OWNER_DATABASE = os.environ.get("OWNER_DATABASE", os.path.join(BASE_DIR, "owners.db"))
TENANT_DATABASE_DIR = os.environ.get("TENANT_DATABASE_DIR", os.path.join(BASE_DIR, "tenants"))
DEFAULT_STORE_DATABASE = os.environ.get("DEFAULT_STORE_DATABASE", os.path.join(BASE_DIR, "wine_shop.db"))
DEFAULT_OWNER_USERNAME = os.environ.get("DEFAULT_OWNER_USERNAME", "owner")
DEFAULT_TENANT_SLUG = os.environ.get("DEFAULT_TENANT_SLUG", "main")
DEFAULT_SHOP_NAME = os.environ.get("DEFAULT_SHOP_NAME", "臻选酒铺")

# 演示商品只能由本地演示环境显式开启。真实门店默认从空商品库开始，
# 避免每个老板和客户都看到同一批固定酒品。
LOAD_DEMO_DATA = os.environ.get("LOAD_DEMO_DATA", "0").strip() == "1"

ADMIN_PASS = os.environ.get("ADMIN_PASS", "888888")
# 注：业务员「共享口令」常量已随「一人一账号」改造彻底移除（P0-7）。
# 业务员身份只能由 admin_login 的 delivery 分支按 username + pw_hash 逐人认证，
# 任何形态的公共口令都不得再回归。
# ⚠️ 安全：Kimi API Key 默认值必须保持空串。
# 历史版本曾把真实 key 明文写在这里（已吊销并清除），任何人不得再写回源码。
# 未配置时 AI 助手自动降级为「未配置」提示，不影响其余功能。
KIMI_KEY = os.environ.get("KIMI_KEY", "")
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-change-me")

# ===========================================================================
# 存储层配置（JSON → 关系数据库 迁移）
# ===========================================================================

#: 存储模式。"json" = 读写 7 个 JSON 文件（迁移前行为）；"db"/"mysql" = 读写关系库。
STORAGE_MODE = os.environ.get("STORAGE_MODE", "json").strip().lower()

#: 连库失败时是否自动降级回 JSON 后端。生产建议 0（fail-fast）。
STORAGE_FALLBACK = os.environ.get("STORAGE_FALLBACK", "0").strip() == "1"

#: 数据库分项配置（仅当 DB_BACKEND=mysql 且未显式给 DATABASE_URL 时用于拼装连接串）
DB_BACKEND = os.environ.get("DB_BACKEND", "sqlite").strip().lower()
DB_HOST = os.environ.get("DB_HOST", "127.0.0.1")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_USER = os.environ.get("DB_USER", "wine")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "")
DB_NAME = os.environ.get("DB_NAME", "wine_shop")
DB_CHARSET = "utf8mb4"

#: 本地零服务端验证用的 SQLite 文件（绝对路径，保证商城/后台/QA 三个进程指向同一份数据）
DEFAULT_SQLITE_URL = "sqlite:///" + os.path.join(BASE_DIR, "wine_shop.db").replace("\\", "/")

#: 真 MySQL / MariaDB 连接串（密码含特殊字符必须 quote_plus 转义）
MYSQL_URL = "mysql+pymysql://%s:%s@%s:%d/%s?charset=%s" % (
    DB_USER, quote_plus(DB_PASSWORD), DB_HOST, DB_PORT, DB_NAME, DB_CHARSET)

#: 最终连接串。环境变量 DATABASE_URL 优先级最高。
#: ★ 切到真 MySQL 只需要改这一个环境变量，业务代码零改动。
DATABASE_URL = os.environ.get("DATABASE_URL") or (
    MYSQL_URL if DB_BACKEND in ("mysql", "mariadb") else DEFAULT_SQLITE_URL)

#: 连接池参数
DB_POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", "5"))
DB_MAX_OVERFLOW = int(os.environ.get("DB_MAX_OVERFLOW", "10"))
DB_POOL_RECYCLE = int(os.environ.get("DB_POOL_RECYCLE", "3600"))

#: 打印 SQL（排查 N+1 用）
SQL_ECHO = os.environ.get("SQL_ECHO", "0").strip() == "1"

#: 被视为「关系数据库模式」的取值集合（兼容 design 里的 "mysql" 与主理人指定的 "db"）
DB_MODE_ALIASES = ("db", "mysql", "mariadb", "sql", "sqlite")


def is_db_mode(mode=None):
    """判断给定（或当前）存储模式是否为关系数据库模式。

    Args:
        mode: 待判断的模式字符串；None 表示使用全局 STORAGE_MODE。

    Returns:
        bool: True 表示走 SQLAlchemy 后端，False 表示走 JSON 文件后端。
    """
    m = (mode if mode is not None else STORAGE_MODE)
    return str(m).strip().lower() in DB_MODE_ALIASES


# ===========================================================================
# 生产环境安全守卫
# ===========================================================================

#: 明令禁止在生产环境使用的 ADMIN_PASS 取值。
#: 开发默认值仅为本机首次运行提供便利，生产环境必须显式覆盖。
WEAK_ADMIN_PASSWORDS = ("", "888888")

#: 明令禁止在生产环境使用的 SECRET_KEY 取值（空值 + 开发占位串）
WEAK_SECRET_KEYS = ("", "dev-secret-change-me")


def assert_production_safe():
    """生产部署前的弱口令 / 默认密钥体检，不通过直接拒绝启动。

    仅当环境变量 ``DEPLOY_GUARD=1`` 时才真正执行检查，因此：

    * 云服务器由 ``start.sh`` 显式 ``export DEPLOY_GUARD=1``  → 强制体检；
    * 本机开发 ``python app.py``（不带该变量）                → 直接跳过，开发如常；
    * pytest / QA 脚本 ``import app``                         → 走不到调用点，零影响。

    Returns:
        bool: True 表示已通过检查（或因未开启守卫而跳过）。

    Raises:
        RuntimeError: 守卫开启且 ADMIN_PASS 或 SECRET_KEY 命中弱值时抛出。
    """
    if os.environ.get("DEPLOY_GUARD") != "1":
        # 守卫未开启（本机开发 / 测试），静默放行，绝不干扰既有流程
        return True

    problems = []
    if ADMIN_PASS in WEAK_ADMIN_PASSWORDS:
        problems.append("ADMIN_PASS 不得为空或使用默认密码 888888")
    elif len(ADMIN_PASS) < 10:
        problems.append("ADMIN_PASS 长度至少 10 位")
    if SECRET_KEY in WEAK_SECRET_KEYS:
        problems.append("SECRET_KEY 为空或仍是开发默认值 dev-secret-change-me")
    if not is_db_mode():
        problems.append("生产环境必须设置 STORAGE_MODE=db，禁止使用 JSON 文件存储")

    if problems:
        raise RuntimeError(
            "生产环境禁止弱密码/默认密钥，请通过环境变量设置 ADMIN_PASS 与 SECRET_KEY"
            "（具体问题：" + "；".join(problems) + "）"
        )

    print("[安全守卫] ADMIN_PASS / SECRET_KEY 校验通过，允许以生产模式启动。")
    return True
