# 酒类销售系统 · 云服务器部署手册（路线 B）

> 面向「买了一台云服务器，想把这套系统挂到公网让同事/客户用」的场景。
> 全程命令可直接复制粘贴，遇到 `★` 标记的地方按自己的实际情况替换。
>
> 本机开发**完全不受影响**，见文末第 11 节。

---

## 0. 先看结论：这套架构长什么样

```
公网用户 ──HTTPS/443──▶ nginx（反向代理，云服务器上）
                            │  proxy_pass
                            ▼
                     gunicorn 127.0.0.1:5000（只监听回环，外网碰不到）
                            │
                            ▼
                     app.py（Flask）──▶ data.json / wine_shop.db（或 MySQL）
```

关键点：
- **5000 端口绝不对外开放**，一切流量必须经 nginx，便于统一做 HTTPS、限流、日志。
- **gunicorn 单 worker（`-w 1`）**：JSON / SQLite 后端是进程内加锁，多 worker 会写冲突丢数据。日后切到 MySQL 才可以调大。
- **所有密钥走环境变量**，源码里一个真实密钥都不留。

---

## 1. 买机器

| 项 | 推荐 |
|---|---|
| 厂商 | 腾讯云轻量应用服务器 / 阿里云轻量应用服务器 |
| 配置 | 2 核 2G，40G 系统盘，3-5Mbps 带宽 |
| 价格 | 约 60~100 元/年（新用户首年特价） |
| 系统镜像 | **Ubuntu 22.04 LTS 或 24.04 LTS**（本手册以此为准） |
| 地域 | 选离用户最近的（华南/华东/华北） |

买完记下：**公网 IP**、**root 密码**（或配好 SSH 密钥）。

登录服务器：

```bash
ssh root@★你的公网IP
# 或用普通用户： ssh ubuntu@★你的公网IP
```

> 建议：不要一直用 root 跑业务。创建普通用户并加 sudo：
> ```bash
> adduser wine && usermod -aG sudo wine && su - wine
> ```

---

## 2. 装 Python 环境

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip git nginx

python3 --version          # Ubuntu 24.04 自带 3.12，22.04 自带 3.10，都能跑
```

> 本项目在 Python **3.13.14** 上验证通过；3.10+ 均可正常运行，无需强行升级到 3.13。
> 若确实想要 3.13，可加 deadsnakes 源：
> ```bash
> sudo add-apt-repository -y ppa:deadsnakes/ppa && sudo apt update
> sudo apt install -y python3.13 python3.13-venv
> ```

---

## 3. 传代码上服务器

### 方式 A：git（推荐，后续更新一条 `git pull` 搞定）

```bash
cd ~
git clone ★你的仓库地址 wine
cd wine
```

### 方式 B：scp 直传（无仓库时用，在**本机 Windows** 上执行）

```powershell
scp -r "C:\Users\LENOVO\Desktop\python学习\酒价查询" ★用户名@★你的公网IP:~/wine
```

> **数据文件先别急着传。** 建议第一次只传代码结构，跑通了再单独导数据（见第 10 节）。
> 需要排除数据时用：
> ```bash
> rsync -av --exclude='*.json' --exclude='*.db*' --exclude='__pycache__' \
>       --exclude='_mariadb' --exclude='_bak' --exclude='_qa_backup' \
>       ./ ★用户名@★你的公网IP:~/wine/
> ```
> 注意 `.env.example` 是模板，可以传；`.env`（含真实密钥）**永远不要进仓库**。

### 建虚拟环境并装依赖

```bash
cd ~/wine
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# 验证关键包
python -c "import flask, sqlalchemy, pymysql, gunicorn; print('依赖 OK')"
```

---

## 4. 配置环境变量（密钥注入）

**先生成一个强 SECRET_KEY：**

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
# 输出类似： kQ7x...（48 字节随机串），复制备用
```

**方式 A：写 `.env` 文件（配合 start.sh 自动加载）**

```bash
cd ~/wine
cp .env.example .env
nano .env
```

把关键几项改成真实值（**下方全是占位示例，不是真实密钥**）：

```ini
ADMIN_PASS=★换成你的强管理密码（≥12位，大小写+数字+符号）
SECRET_KEY=★粘贴上一步生成的随机长串
KIMI_KEY=★你的 Kimi API Key，没有就留空（AI 助手自动显示「未配置」）

STORAGE_MODE=json
DATABASE_URL=sqlite:///wine_shop.db
```

锁死权限，防止同机其他用户偷看：

```bash
chmod 600 .env
```

**方式 B：直接 export（临时会话有效，适合手工调试）**

```bash
export ADMIN_PASS='★你的强密码'
export SECRET_KEY='★随机长串'
export KIMI_KEY='★你的key'
```

> ⚠️ **绝对不要**把真实密钥写进 `config.py`、`start.sh` 或任何进仓库的文件。
> 历史上 `config.py` 里硬编码过一个真实 Kimi key，现已清空为 `""`；那个 key 请去 Moonshot 控制台**吊销重发**。

---

## 5. 启动服务

### 先手工跑一次，确认能起来

```bash
cd ~/wine
source venv/bin/activate
chmod +x start.sh
./start.sh
```

预期输出：

```
[信息] 检测到 .env，正在加载环境变量
[安全守卫] ADMIN_PASS / SECRET_KEY 校验通过，允许以生产模式启动。
[就绪] 安全校验通过，正在启动 gunicorn ...
[INFO] Starting gunicorn ...
[INFO] Listening at: http://127.0.0.1:5000
```

如果看到红色 `[启动中止]`，说明密码/密钥还是弱值，回第 4 步改。这是**故意拦你的**，别绕过。

另开一个终端验证：

```bash
curl -I http://127.0.0.1:5000/     # 应返回 200 或 302
```

按 `Ctrl+C` 停掉，进入下一步做常驻。

### 常驻方式 A：nohup（最简，重启机器会丢）

```bash
cd ~/wine && source venv/bin/activate
nohup ./start.sh > app.log 2>&1 &

tail -f app.log      # 看日志
pkill -f gunicorn    # 停服务
```

### 常驻方式 B：systemd（推荐，开机自启 + 崩溃自动重拉）

```bash
sudo nano /etc/systemd/system/winesys.service
```

粘贴（★ 处按实际路径/用户名改）：

```ini
[Unit]
Description=Wine Shop Flask App (gunicorn)
After=network.target

[Service]
Type=simple
User=★wine
Group=★wine
WorkingDirectory=/home/★wine/wine

# 让 systemd 用 venv 里的 python/gunicorn
Environment="PATH=/home/★wine/wine/venv/bin:/usr/local/bin:/usr/bin:/bin"

# 密钥两种给法，二选一：
#   ① 复用 .env（推荐，start.sh 会自己 source）—— 什么都不用加
#   ② 交给 systemd 管（此时可不建 .env）：
# Environment="ADMIN_PASS=★强密码"
# Environment="SECRET_KEY=★随机长串"
# Environment="KIMI_KEY=★你的key"
# 或者： EnvironmentFile=/home/★wine/wine/.env

ExecStart=/home/★wine/wine/start.sh

Restart=always
RestartSec=5
StandardOutput=append:/home/★wine/wine/app.log
StandardError=append:/home/★wine/wine/app.log

[Install]
WantedBy=multi-user.target
```

启用：

```bash
sudo systemctl daemon-reload
sudo systemctl enable winesys      # 开机自启
sudo systemctl start winesys
sudo systemctl status winesys      # 看是否 active (running)
journalctl -u winesys -f           # 实时日志
```

常用运维命令：

```bash
sudo systemctl restart winesys     # 改完代码后重启
sudo systemctl stop winesys        # 停
```

---

## 6. 配 nginx 反向代理

```bash
cd ~/wine
sudo cp nginx-site.conf /etc/nginx/sites-available/winesys

# ★ 改 server_name 为你的域名或公网 IP
sudo nano /etc/nginx/sites-available/winesys

sudo ln -s /etc/nginx/sites-available/winesys /etc/nginx/sites-enabled/winesys
sudo rm -f /etc/nginx/sites-enabled/default    # 去掉 nginx 默认欢迎页

sudo nginx -t                                  # 语法自检，必须显示 syntax is ok
sudo systemctl reload nginx
```

现在浏览器访问 `http://★你的公网IP` 应该能看到商城首页了。

> 静态资源想让 nginx 直接托管（性能更好）：编辑该文件，放开 `location /static/` 那段注释，
> 并把 `alias` 改成 `/home/★wine/wine/static/`（**末尾斜杠不能少**），然后 `nginx -t && systemctl reload nginx`。
> 不放开也完全能跑，Flask 自带静态服务兜底。

---

## 7. 上 HTTPS（有域名才行）

先把域名 A 记录解析到服务器公网 IP，等解析生效（`ping 你的域名` 能出 IP）后：

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d ★你的域名
```

按提示填邮箱、同意条款，选择 `2`（自动把 HTTP 跳转到 HTTPS）。

certbot 会**自动**：申请免费证书 → 改写 `nginx-site.conf` 追加 443 块 → 加 80→443 跳转。**无需手改配置。**

验证自动续期：

```bash
sudo certbot renew --dry-run
```

> 没有域名只有 IP：Let's Encrypt 不给纯 IP 签证书，先跑 HTTP，买了域名再回来执行本节。

---

## 8. 防火墙：只开该开的端口

```bash
sudo ufw allow 22/tcp      # SSH，务必先放行，否则会把自己关在门外
sudo ufw allow 80/tcp      # HTTP
sudo ufw allow 443/tcp     # HTTPS
sudo ufw --force enable
sudo ufw status verbose
```

**5000 端口不要放行。** gunicorn 已绑定 `127.0.0.1`，本身就不接受外网连接，防火墙是第二道锁。

> 云厂商控制台还有一层「安全组 / 防火墙规则」，同样只放行 22 / 80 / 443。两层都要配。

验证 5000 确实不通（在本机 Windows 执行）：

```powershell
curl http://★你的公网IP:5000     # 应超时或拒绝连接，这才是对的
```

---

## 9. 安全 checklist（上线前逐条打勾）

- [ ] `FLASK_DEBUG=0`（`start.sh` 已强制 export，别手动改成 1）
- [ ] `ADMIN_PASS` 已改为强密码（≥12 位，非 `888888`）
- [ ] `SECRET_KEY` 已改为随机长串（非 `dev-secret-change-me`）
- [ ] `config.py` 里 `KIMI_KEY` 默认值为 `""`，源码无任何真实密钥
- [ ] 历史泄漏的 Kimi key 已在 Moonshot 控制台**吊销**
- [ ] `.env` 权限为 600，且**未**提交进 git（检查 `.gitignore`）
- [ ] 已配 HTTPS（有域名的话），HTTP 自动跳转 443
- [ ] 防火墙只开 22/80/443，5000 不对外
- [ ] SSH 建议禁用密码登录改用密钥：`/etc/ssh/sshd_config` 设 `PasswordAuthentication no`
- [ ] 已设置定期备份（见下）

### 定期备份

```bash
# 手动备份一次
cd ~/wine && tar czf ~/backup-$(date +%F).tar.gz *.json wine_shop.db

# 每天凌晨 3 点自动备份，保留最近 14 天
crontab -e
```

加一行：

```cron
0 3 * * * cd /home/★wine/wine && tar czf /home/★wine/backups/bak-$(date +\%F).tar.gz *.json wine_shop.db && find /home/★wine/backups -name 'bak-*.tar.gz' -mtime +14 -delete
```

（先 `mkdir -p ~/backups`）

---

## 10. 数据迁移：把本地数据搬上去

### 方案 A：继续用 JSON / SQLite（最简单，推荐先这样）

在**本机 Windows** 执行：

```powershell
cd "C:\Users\LENOVO\Desktop\python学习\酒价查询"
scp data.json customers.json orders.json sales.json returns.json staff.json messages.json ★用户名@★你的公网IP:~/wine/
scp wine_shop.db ★用户名@★你的公网IP:~/wine/
```

传完在服务器上重启服务：

```bash
sudo systemctl restart winesys
```

> **传数据前先停服务**（`sudo systemctl stop winesys`），避免写到一半被覆盖。

### 方案 B：切到云上 MySQL（数据量大 / 要多端访问时）

业务代码**零改动**，只需改一个环境变量：

```ini
# .env 里
STORAGE_MODE=db
DATABASE_URL=mysql+pymysql://★用户:★密码@★主机:3306/wine_shop?charset=utf8mb4
```

密码含特殊字符时要 URL 转义（`config.py` 里走 DB_* 分项配置会自动 `quote_plus`，直接给 `DATABASE_URL` 则需自己转义）。

然后跑一次已有的迁移脚本把 JSON 数据灌进库：

```bash
source venv/bin/activate
python migrate_to_db.py
python migrate_add_inventory.py
```

---

## 11. 本机开发 vs 云上生产：有什么不一样

| 维度 | 本机开发（Windows） | 云服务器生产（Linux） |
|---|---|---|
| 启动方式 | `python app.py` | `./start.sh`（gunicorn） |
| WSGI 服务器 | Flask 自带开发服务器 | gunicorn，单 worker |
| 监听地址 | `0.0.0.0:5000` 直连 | `127.0.0.1:5000` + nginx 反代 |
| `DEPLOY_GUARD` | **不设置** → 守卫静默跳过 | `start.sh` 强制 `=1` → 弱口令直接拒启动 |
| `ADMIN_PASS` | 默认 `888888` 照常可用 | 必须强密码，否则起不来 |
| `SECRET_KEY` | 默认 `dev-secret-change-me` 照常可用 | 必须随机长串，否则起不来 |
| `KIMI_KEY` | 不设 → AI 助手显示「未配置」，其余功能正常 | 同左，配了才有 AI |
| HTTPS | 无 | certbot 免费证书 |

**核心保证：本次部署改造对本机开发零影响。**

- `python app.py` 不带 `DEPLOY_GUARD`，守卫函数直接 `return True`，行为与改造前完全一致。
- pytest / QA 脚本走 `import app`，压根到不了 `if __name__ == "__main__"` 分支，测试零回归。
- 唯一可感知的变化：`KIMI_KEY` 默认值从硬编码真 key 变成 `""`，AI 助手会提示「未配置」——想本地用 AI，`set KIMI_KEY=sk-xxx` 即可。

---

## 12. 常见问题排查

| 现象 | 排查 |
|---|---|
| `./start.sh` 报红 `[启动中止]` | 密码/密钥仍是弱值，回第 4 步。这是设计行为，不是 bug |
| `502 Bad Gateway` | gunicorn 没起来。`sudo systemctl status winesys` + `tail -50 app.log` |
| `nginx -t` 报错 | 看错误行号，多半是 `server_name` 没替换或少了分号 |
| 页面能开但样式全丢 | 放开了 `location /static/` 但 `alias` 路径写错或缺末尾斜杠 |
| AI 助手说「未配置」 | 正常。设 `KIMI_KEY` 后 `sudo systemctl restart winesys` |
| 改了代码不生效 | `sudo systemctl restart winesys`（gunicorn 生产模式不热重载） |
| `Permission denied` 起不来 | `chmod +x start.sh`；检查 systemd 里 `User=` 与目录属主一致 |
| 数据莫名回滚 | 检查是不是把 gunicorn 调成了多 worker。JSON/SQLite 后端必须 `-w 1` |
