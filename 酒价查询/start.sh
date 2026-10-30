#!/usr/bin/env bash
# ===========================================================================
# 酒类销售系统 · 云服务器生产启动脚本（Linux / bash）
#
# 用法：
#     chmod +x start.sh && ./start.sh
#
# 前置条件：
#     1) 已建好虚拟环境并激活：  python3 -m venv venv && source venv/bin/activate
#     2) 已装依赖：              pip install -r requirements.txt
#     3) 已注入敏感环境变量（见下方「敏感变量」段落），本脚本绝不硬编码任何密钥。
#
# 后台常驻两种方式（任选其一，详见 DEPLOY.md 第 5 步）：
#     nohup ./start.sh > app.log 2>&1 &     # 简易
#     systemctl start winesys                # 推荐（开机自启 + 崩溃自动重拉）
# ===========================================================================

# -e 命令失败立即退出 / -u 引用未定义变量报错 / -o pipefail 管道中任一环失败即失败
set -euo pipefail

# 切到脚本所在目录，保证相对路径（data.json / wine_shop.db / templates）都能找到
cd "$(dirname "${BASH_SOURCE[0]}")"

# 若同目录存在虚拟环境，则自动激活，确保 gunicorn / python 指向 venv 内版本
# （避免直接拉起本脚本时 PATH 里找不到 gunicorn 而启动失败）
if [[ -f "venv/bin/activate" ]]; then
    # shellcheck disable=SC1091
    source venv/bin/activate
fi

# --- 终端配色（仅用于把错误刷成红色，便于一眼发现）--------------------------
RED=$'\033[31m'
GREEN=$'\033[32m'
YELLOW=$'\033[33m'
RESET=$'\033[0m'

die() {
    echo "${RED}[启动中止] $*${RESET}" >&2
    exit 1
}

# ===========================================================================
# 敏感变量：请在 systemd 单元的 Environment=、或 shell 里 export、或 .env 注入。
# 本脚本只给「示例占位」，绝不写真实值，绝不把密钥提交进代码仓库。
#
#   export ADMIN_PASS='你的强管理密码'            # 至少 12 位，大小写+数字+符号
#   export SECRET_KEY='随机长串'                  # 生成： python3 -c "import secrets;print(secrets.token_urlsafe(48))"
#   export KIMI_KEY='sk-xxxxxxxx'                 # 不配则 AI 助手自动降级为「未配置」提示
#   export STORAGE_MODE='json'                    # 或 db
#   export DATABASE_URL='sqlite:///wine_shop.db'  # 或 mysql+pymysql://user:pass@host:3306/wine_shop?charset=utf8mb4
# ===========================================================================

# 若同目录存在 .env，则自动加载（每行 KEY=VALUE，# 开头为注释）
if [[ -f ".env" ]]; then
    echo "${YELLOW}[信息] 检测到 .env，正在加载环境变量${RESET}"
    set -a                      # 之后所有赋值自动 export
    # shellcheck disable=SC1091
    source ./.env
    set +a
fi

# ---------------------------------------------------------------------------
# 安全守卫 ①：拒绝弱口令 / 默认密钥裸奔上公网
# ---------------------------------------------------------------------------
# 用 ":-" 取值避免 set -u 在变量未定义时直接报错，从而能给出可读的中文提示
if [[ -z "${ADMIN_PASS:-}" ]]; then
    die "未设置 ADMIN_PASS。请先执行： export ADMIN_PASS='你的强管理密码'"
fi
if [[ -z "${SECRET_KEY:-}" ]]; then
    die "未设置 SECRET_KEY。生成： python3 -c \"import secrets;print(secrets.token_urlsafe(48))\""
fi
if [[ "${SECRET_KEY}" == "dev-secret-change-me" ]]; then
    die "SECRET_KEY 仍是开发默认值，会导致 session 可被伪造，必须更换为随机长串。"
fi
if [[ "${STORAGE_MODE:-}" != "db" && "${STORAGE_MODE:-}" != "mysql" && "${STORAGE_MODE:-}" != "mariadb" && "${STORAGE_MODE:-}" != "sqlite" ]]; then
    die "生产环境禁止 JSON 存储。请设置 STORAGE_MODE=db 并配置 DATABASE_URL。"
fi

# ---------------------------------------------------------------------------
# 安全守卫 ②：强制关闭调试器（Werkzeug debug 控制台 = 远程代码执行漏洞）
# ---------------------------------------------------------------------------
export FLASK_DEBUG=0

# ---------------------------------------------------------------------------
# 安全守卫 ③：打开 config.assert_production_safe() 的生产校验开关
# （Python 侧再兜一层，防止有人绕过本脚本直接 gunicorn 起服务）
# ---------------------------------------------------------------------------
export DEPLOY_GUARD=1

# 启动前让 Python 侧守卫先跑一遍，不通过就别浪费时间起 gunicorn
python3 -c "import config; config.assert_production_safe()" \
    || die "config.assert_production_safe() 校验未通过，见上方报错。"

echo "${GREEN}[就绪] 安全校验通过，正在启动 gunicorn ...${RESET}"

# ---------------------------------------------------------------------------
# 启动 gunicorn
#   -w 1              单 worker：SQLite / JSON 文件后端是进程内加锁，
#                     多 worker 会造成写锁冲突与丢更新。切到 MySQL 后可调大。
#   -b 127.0.0.1:5000 只监听回环地址，外部一律经 nginx 反代，杜绝 5000 端口裸奔。
#   app:app           app.py 里的全局 Flask 实例，无需额外 wsgi.py。
#   exec              让 gunicorn 顶替当前 shell 进程，使 systemd 能正确管理信号。
# ---------------------------------------------------------------------------
exec "$(dirname "${BASH_SOURCE[0]}")/venv/bin/gunicorn" \
    -w 1 \
    -b 127.0.0.1:5000 \
    --timeout 60 \
    --access-logfile - \
    --error-logfile - \
    app:app
