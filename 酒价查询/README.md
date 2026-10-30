# 酒行通（酒价查询）

Flask 酒类销售系统，包含客户商城、老板管理后台和业务员配送端。支持按门店隔离的 SQLite 数据库。

## 本地运行

建议 Python 3.13，在本目录创建并激活虚拟环境后安装依赖：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:STORAGE_MODE = "db"
$env:SECRET_KEY = python -c "import secrets; print(secrets.token_urlsafe(48))"
$env:ADMIN_PASS = "replace-with-a-strong-local-password"
python app.py
```

Windows 安装依赖时，请跳过仅用于 Linux 生产环境的 gunicorn。具体监听端口见 app.py。

本仓库只包含源码、页面资源、测试及设计文档，不包含原电脑的数据库、客户、订单、账号、会话、私钥或环境配置。首次运行请创建自己的门店及数据；演示数据须显式启用。

## 目录

- app.py、config.py、models.py、db.py、tenants.py：应用和数据库配置
- store/：存储后端
- templates/、static/：页面模板和静态资源
- tests/：回归测试
- ops/：发布、备份和验证脚本；部分脚本含本机路径或服务器地址，使用前请调整
- docs/：设计文档、流程图和数据库结构

生产运行必须通过环境变量设置强 ADMIN_PASS 和随机 SECRET_KEY，按需设置 KIMI_KEY。部署说明见 [DEPLOY.md](DEPLOY.md)。迁移、演示数据及运维脚本可能修改数据，使用前请核对目标环境。
