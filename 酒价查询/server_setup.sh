#!/usr/bin/env bash
# ===========================================================================
# 酒类销售系统 · 一键部署脚本（在云服务器上运行，不是本机）
#
# 用法：
#   1) 把整个项目目录传到服务器 /home/ubuntu/wine
#   2) cd /home/ubuntu/wine
#   3) chmod +x server_setup.sh
#   4) bash server_setup.sh
#
# 脚本会交互式问你：强密码 / SECRET_KEY / KIMI_KEY / 域名 / 邮箱
# 然后自动完成：装系统依赖 → 建 venv → 装 Python 依赖 → 写 .env
#              → 配 nginx 反代 → 后台起 gunicorn → 可选免费 HTTPS
# ===========================================================================

set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

RESET=$'\033[0m'; RED=$'\033[31m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'
die() { echo "${RED}[中止] $*${RESET}" >&2; exit 1; }

# ---------- 输入：环境变量优先，无则交互（支持远程非交互部署）----------
# 远程部署时由 deploy_remote.py 通过环境变量注入，本地手跑仍可交互
if [[ -z "${ADMIN_PASS:-}" ]]; then
  set +e
  read -r -p "① 管理后台强密码(≥12位, 别用 888888): " ADMIN_PASS
  read -r -p "② SECRET_KEY(留空=自动生成随机长串): " SECRET_KEY
  read -r -p "③ KIMI_KEY(留空=AI助手降级不崩, 直接回车): " KIMI_KEY
  read -r -p "④ 域名(无则直接回车, 用公网IP走HTTP): " DOMAIN
  read -r -p "⑤ 邮箱(配HTTPS证书用, 无域名可回车): " EMAIL
  set -e
fi

[[ -z "${ADMIN_PASS:-}" ]] && die "密码不能为空"
[[ "${ADMIN_PASS}" == "888888" ]] && die "不能用默认弱口令 888888"
[[ -z "${SECRET_KEY:-}" ]] && SECRET_KEY=$(python3 -c "import secrets;print(secrets.token_urlsafe(48))")
SERVER_NAME="${DOMAIN:-_}"
: "${DOMAIN:=}"; : "${EMAIL:=}"   # 非交互模式(set -u)下保证变量已定义，避免后文引用报 unbound

# ---------- sudo 包装：远程部署时通过 SUDO_PASS 自动输密码，避免交互卡死 ----------
if [[ -n "${SUDO_PASS:-}" ]]; then
  sudo() { echo "${SUDO_PASS}" | command sudo -S "$@"; }
fi

# ---------- 1. 系统依赖 ----------
echo "${GREEN}[1/6] 安装系统依赖 (python/nginx/certbot)...${RESET}"
sudo apt update
sudo apt install -y python3 python3-venv python3-pip git nginx certbot python3-certbot-nginx

# ---------- 2. Python 虚拟环境 + 依赖 ----------
echo "${GREEN}[2/6] 创建 venv 并安装 Python 依赖...${RESET}"
([ -d venv ] || python3 -m venv venv)   # 已存在则复用，保证脚本可重复执行
# shellcheck disable=SC1091
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# ---------- 3. 写 .env（敏感变量，不进代码库）----------
echo "${GREEN}[3/6] 写入 .env 环境变量...${RESET}"
cat > .env <<EOF
ADMIN_PASS=${ADMIN_PASS}
SECRET_KEY=${SECRET_KEY}
KIMI_KEY=${KIMI_KEY}
DEPLOY_GUARD=1
FLASK_DEBUG=0
EOF
chmod 600 .env

# ---------- 4. nginx 反向代理 ----------
echo "${GREEN}[4/6] 配置 nginx 反向代理...${RESET}"
sudo cp nginx-site.conf /etc/nginx/sites-available/winesys
sudo python3 -c "p='/etc/nginx/sites-available/winesys'; s=open(p,encoding='utf-8').read(); s=s.replace('你的域名或公网IP', '${SERVER_NAME}'); open(p,'w',encoding='utf-8').write(s)"
sudo ln -sf /etc/nginx/sites-available/winesys /etc/nginx/sites-enabled/winesys
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl reload nginx

# ---------- 5. 启动服务（后台常驻）----------
echo "${GREEN}[5/6] 启动 gunicorn 服务...${RESET}"
chmod +x start.sh
pkill -f gunicorn 2>/dev/null || true; sleep 1   # 先清掉旧进程(无则忽略)，避免端口冲突
setsid nohup ./start.sh > app.log 2>&1 < /dev/null &
sleep 8
CODE=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5000/ || echo 000)
if [[ "$CODE" == "200" ]]; then
  echo "${GREEN}服务自检通过 (HTTP $CODE)${RESET}"
else
  echo "${YELLOW}警告: 本地自检返回 $CODE，运行 tail -f app.log 排查${RESET}"
fi

# ---------- 6. HTTPS（有域名才做）----------
if [[ -n "${DOMAIN}" ]]; then
  echo "${GREEN}[6/6] 申请免费 HTTPS 证书...${RESET}"
  if [[ -n "${EMAIL}" ]]; then
    sudo certbot --nginx -d "${DOMAIN}" --non-interactive --agree-tos -m "${EMAIL}" || \
      echo "${YELLOW}certbot 失败，手动: sudo certbot --nginx -d ${DOMAIN}${RESET}"
  else
    echo "${YELLOW}未填邮箱，跳过 HTTPS。配好域名解析后手动: sudo certbot --nginx -d ${DOMAIN}${RESET}"
  fi
else
  echo "${YELLOW}[6/6] 未提供域名，暂跑 HTTP。买域名后重跑或手动 certbot。${RESET}"
fi

# ---------- 完成 ----------
PUBLIC_IP=$(curl -s ifconfig.me || true)
echo ""
echo "${GREEN}========== 部署完成 ==========${RESET}"
echo "本机访问:   http://127.0.0.1:5000"
echo "公网访问:   http://${DOMAIN:-${PUBLIC_IP}}"
echo "后台登录:   密码 = 你刚输入的强密码"
echo "查看日志:   tail -f app.log"
echo "重启服务:   pkill -f gunicorn; setsid nohup ./start.sh > app.log 2>&1 < /dev/null &"
echo "${YELLOW}注: 当前用 nohup 后台跑，服务器重启后不会自动起。需要开机自启跟我说，我给你 systemd 单元。${RESET}"
