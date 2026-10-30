from flask import Flask, render_template, abort, request, redirect, jsonify, session, url_for, g
from werkzeug.security import generate_password_hash, check_password_hash
import requests, json, os, secrets, hmac, time
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode
import config
import db
import tenants
from pypinyin import lazy_pinyin

# ── 业务员账号/密码规则 ───────────────────────────────────────────────
# 账号 = 员工「姓氏拼音全拼」（如 李→li，王→wang）；初始密码 = 姓氏拼音 + "666"（如 li666）。
# 姓氏多音字易读错，这里对常见多音姓做读音修正，其余交给 pypinyin 默认读音。
_SURNAME_OVERRIDE = {
    "单": "shan", "解": "xie", "区": "ou", "仇": "qiu", "朴": "piao", "查": "zha",
    "曾": "zeng", "盛": "sheng", "应": "ying", "覃": "qin", "秘": "bi", "乜": "nie",
    "盖": "ge", "燕": "yan", "任": "ren", "华": "hua", "种": "chong", "乐": "yue",
    "句": "gou", "员": "yun", "缪": "miao", "逄": "pang", "莘": "shen", "令": "ling",
    "尉": "wei", "卜": "bu", "牟": "mou", "重": "chong", "仇": "qiu",
}

def _staff_surname_pinyin(name: str) -> str:
    """取姓名首字（姓）的拼音全拼小写；多音姓按 _SURNAME_OVERRIDE 修正。"""
    if not name:
        return ""
    ch = name[0]
    if ch in _SURNAME_OVERRIDE:
        return _SURNAME_OVERRIDE[ch]
    py = lazy_pinyin(ch)
    return (py[0].lower() if py else "")

def _gen_staff_account(name: str, taken):
    """按规则生成不冲突的登录账号与初始密码。taken 为已占用 username 列表。"""
    base = _staff_surname_pinyin(name) or "user"
    uname = base
    i = 2
    taken_lower = {str(t).lower() for t in taken if t}
    while uname.lower() in taken_lower:
        uname = f"{base}{i}"
        i += 1
    return uname, base + "666"

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "0") == "1",
)
import store
from store import *  # noqa: F401,F403 —— 14 个 load_/save_ 与事务 API 全部来自 store 门面
ADMIN_PASS = config.ADMIN_PASS
tenants.ensure_registry()


@app.before_request
def bind_store_database():
    """Bind every request to exactly one owner's physical business database."""
    slug = session.get("tenant_slug") or config.DEFAULT_TENANT_SLUG
    if request.endpoint == "admin_login" and request.method == "POST":
        role = request.form.get("pass_role", request.form.get("role"))
        if role == "delivery":
            slug = request.form.get("shop_slug", "").strip().lower() or slug
    owner = tenants.get_by_slug(slug)
    if owner is None:
        session.clear()
        owner = tenants.get_by_slug(config.DEFAULT_TENANT_SLUG)
    admin_id = session.get("admin")
    if admin_id and (not owner or int(owner["id"]) != int(admin_id)):
        # A privileged session must never be usable against another tenant,
        # even if a stale cookie or future route accidentally changes the slug.
        session.clear()
        owner = tenants.get_by_slug(config.DEFAULT_TENANT_SLUG)
    g.tenant_owner = owner
    g.tenant_db_token = db.set_request_database(tenants.database_url(owner))


@app.teardown_request
def release_store_database(_exc):
    token = getattr(g, "tenant_db_token", None)
    if token is not None:
        db.reset_request_database(token)


@app.context_processor
def tenant_template_context():
    owner = getattr(g, "tenant_owner", None) or {}
    return {"current_shop_name": owner.get("shop_name", config.DEFAULT_SHOP_NAME),
            "current_shop_slug": owner.get("slug", config.DEFAULT_TENANT_SLUG)}


def csrf_token():
    """Return the per-session token used by every state-changing request."""
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def csrf_guard():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
        expected = session.get("_csrf_token", "")
        if not expected or not hmac.compare_digest(str(supplied), str(expected)):
            abort(400, description="CSRF token missing or invalid")

# 数据访问层已统一收口到 store 门面（JSON / 关系库双模式，见 store/__init__.py）。
# 经由上方的 ``from store import *``，路由里调用的 load_/save_ 直接命中 store 同名函数，
# 因此本文件顶部不再保留 14 个直接读写 JSON 的实现 —— 路由代码零改动。

def make_svg(name, color):
    initial = name[0]
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200" viewBox="0 0 200 200">
  <defs><linearGradient id="g" x1="0%" y1="0%" x2="100%" y2="100%">
    <stop offset="0%" style="stop-color:{color};stop-opacity:0.8"/>
    <stop offset="100%" style="stop-color:{color};stop-opacity:1"/>
  </linearGradient></defs>
  <rect width="200" height="200" rx="20" fill="url(#g)"/>
  <text x="100" y="110" text-anchor="middle" font-size="80" font-weight="bold" fill="white" font-family="Microsoft YaHei">{initial}</text>
</svg>'''
    from urllib.parse import quote
    return "data:image/svg+xml," + quote(svg)

def norm_area(s):
    """标准化区域名：去掉 市/区/县/省 等后缀，便于模糊匹配"""
    if not s:
        return ""
    s = str(s).strip()
    for suffix in ["市", "区", "县", "省", "特别行政区"]:
        if s.endswith(suffix) and len(s) > 1:
            s = s[:-1]
    return s

def match_area(district, area):
    """区域模糊匹配：标准化后相等或互相包含（兼容「浦东新区」↔「浦东」等情况）"""
    d = norm_area(district); a = norm_area(area)
    if not d or not a:
        return False
    return d == a or d in a or a in d


def pick_delivery_staff(district):
    """Pick the least-loaded active delivery worker matching an order area."""
    candidates = [s for s in load_staff()
                  if s.get("pw_hash") and match_area(district, s.get("area", ""))]
    if not candidates:
        return None
    open_statuses = {"待处理", "已接单", "配送中"}
    loads = {s.get("id"): 0 for s in candidates}
    for order in load_orders():
        sid = order.get("staff_id")
        if sid in loads and order.get("status") in open_statuses:
            loads[sid] += 1
    return min(candidates, key=lambda s: (loads.get(s.get("id"), 0), s.get("id", 0)))

def _parse_addr_id(v):
    """把表单里的 address_id 安全地转成 int 或 None"""
    if not v:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None

def _seed_wines():
    """示例酒品（与迁移前 init_data 完全一致）。

    全部示例酒均为白酒，故统一预置 ``category="白酒"``，
    让首次安装后「品类分布」立刻有可读数据（而非一片「未分类」）。
    """
    base = [
        {"name":"飞天茅台 53°","price":1499,"box_price":8500,"box_qty":6,"stock":12,"abv":"53%vol","aroma":"酱香型","origin":"贵州仁怀","volume":"500ml","desc":"茅台镇特产，中国国家地理标志产品。","color":"#c0392b"},
        {"name":"五粮液 普五 52°","price":1099,"box_price":6200,"box_qty":6,"stock":8,"abv":"52%vol","aroma":"浓香型","origin":"四川宜宾","volume":"500ml","desc":"五粮液以五种粮食为原料，中国最高档白酒之一。","color":"#e67e22"},
        {"name":"剑南春 水晶剑 52°","price":468,"box_price":2600,"box_qty":6,"stock":20,"abv":"52%vol","aroma":"浓香型","origin":"四川绵竹","volume":"500ml","desc":"剑南春芳香浓郁、纯正典雅、甘爽净怡。","color":"#2980b9"},
        {"name":"国窖1573 52°","price":989,"box_price":5600,"box_qty":6,"stock":5,"abv":"52%vol","aroma":"浓香型","origin":"四川泸州","volume":"500ml","desc":"源自1573年国宝窖池群，窖香优雅。","color":"#8e44ad"},
        {"name":"梦之蓝M3 52°","price":578,"box_price":2200,"box_qty":4,"stock":15,"abv":"52%vol","aroma":"浓香型","origin":"江苏宿迁","volume":"500ml","desc":"绵柔型白酒代表，入口绵柔顺滑。","color":"#27ae60"},
        {"name":"青花20 53°","price":488,"box_price":2700,"box_qty":6,"stock":10,"abv":"53%vol","aroma":"清香型","origin":"山西杏花村","volume":"500ml","desc":"汾酒高端系列，清香纯正。","color":"#2c3e50"},
    ]
    for w in base:
        w["category"] = "白酒"
    return base

def _seed_staff():
    """示例业务员（与迁移前 init_staff 完全一致，密码哈希已生成）。"""
    return [
        {"id": 1, "name": "李师傅", "phone": "13800000001", "area": "浦东新区",
         "username": "lishifu", "pw_hash": generate_password_hash("li666")},
        {"id": 2, "name": "王师傅", "phone": "13800000002", "area": "黄浦区",
         "username": "wangshifu", "pw_hash": generate_password_hash("wang666")},
    ]

# 真实门店不自动植入固定酒品/配送员。只有显式设置
# LOAD_DEMO_DATA=1 的本地演示环境才加载样例；新老板创建后由自己上架商品。
if config.LOAD_DEMO_DATA:
    store.ensure_seed(_seed_wines(), _seed_staff())

@app.route("/")
def home():
    """Neutral platform landing: no store listed; buyer enters a store code."""
    return render_template("landing.html")


def _home_rows():
    # ★ T4：首页过滤掉了已下架酒品，若模板用 loop.index0 作 /wine/<idx> 链接，
    #   下架一款后其后所有酒品的详情页都会错位到别的酒。这里统一走 _wine_options，
    #   把「真实 wine_index」显式带给模板。
    rows = _wine_options(load_data())
    for r in rows:
        w = r["w"]
        if "img" not in w:
            w["img"] = make_svg(w["name"], w["color"])
    return rows


@app.route("/s/<slug>")
def select_store(slug):
    """Public share link that selects one physically isolated storefront."""
    owner = tenants.get_by_slug(slug)
    if not owner:
        abort(404)
    if session.get("tenant_slug") != owner["slug"]:
        # Switching storefronts must drop any prior cart/login of another shop.
        session.clear()
    session["tenant_slug"] = owner["slug"]
    # before_request already bound the default store for this request; rebind to
    # the chosen one so the rendered catalog matches the selected shopfront.
    g.tenant_owner = owner
    db.set_request_database(tenants.database_url(owner))
    return render_template("index.html", rows=_home_rows())

@app.route("/wine/<int:index>")
def detail(index):
    wines = load_data()
    if index < 0 or index >= len(wines):
        abort(404)
    w = wines[index]
    if "img" not in w:
        w["img"] = make_svg(w["name"], w["color"])
    sales = load_sales()
    # 统计近7天该酒卖出数量
    week_ago = datetime.now() - timedelta(days=7)
    recent = [s for s in sales if s["wine_index"] == index and datetime.fromisoformat(s["date"]) >= week_ago]
    w["sold_7d"] = sum(s["quantity"] for s in recent)
    w["sold_total"] = sum(s["quantity"] for s in sales if s["wine_index"] == index)
    return render_template("detail.html", w=w, idx=index)

KIMI_KEY = config.KIMI_KEY
def ai(prompt):
    # 未配置 API Key 时优雅降级：给出可读提示，不向外部发请求、不抛异常
    if not KIMI_KEY:
        return "AI 助手未配置：管理员需设置环境变量 KIMI_KEY 后方可使用。其余功能不受影响。"
    r = requests.post("https://api.moonshot.cn/v1/chat/completions", json={
        "model": "kimi-k3",
        "messages": [{"role": "user", "content": prompt}]
    }, headers={"Authorization": f"Bearer {KIMI_KEY}"}, timeout=30)
    data = r.json()
    if "choices" not in data:
        return f"API返回异常：{json.dumps(data, ensure_ascii=False)}"
    return data["choices"][0]["message"]["content"]

@app.route("/ask", methods=["POST"])
def ask():
    """Call the paid AI service through a small abuse-resistant gateway."""
    q = request.form.get("q", "").strip()
    if not q:
        return "请输入问题", 400
    if len(q) > 200:
        return "问题请控制在 200 字以内", 400

    # The AI provider is billed per request.  A session-level cooldown blocks
    # accidental double-clicks and ordinary crawlers while keeping the feature
    # frictionless for a real shopper.
    now_ts = time.time()
    last_ts = float(session.get("ai_last_at", 0) or 0)
    if now_ts - last_ts < 3:
        return "提问太快了，请稍后再试", 429
    session["ai_last_at"] = now_ts
    wines = load_data()
    data = json.dumps([{"name": w["name"], "price": w["price"], "stock": w["stock"], "desc": w["desc"]}
                       for w in wines if not w.get("deleted")], ensure_ascii=False)
    prompt = f"你是酒类销售助手。以下是本店酒品数据：{data}。客户问：{q}。请用中文简短回答。"
    try:
        return ai(prompt)
    except Exception:
        app.logger.exception("AI provider request failed")
        return "酒水助手暂时忙，请稍后再试", 502

# ====== 购物车与下单 ======
@app.route("/cart")
def cart():
    wines = load_data()
    visible_wines = [(i, w) for i, w in enumerate(wines) if not w.get("deleted")]
    # 只给前端需要的字段，且服务端价格为准
    wines_json = json.dumps([{
        "index": i, "name": w["name"], "price": w["price"],
        "box_price": w.get("box_price", 0), "box_qty": w.get("box_qty", 1),
        "stock": w["stock"], "img": w.get("img", ""), "color": w.get("color", "#7A1F2B")
    } for i, w in visible_wines], ensure_ascii=False)
    # 登录客户：传入全部已保存地址，供结算页直接选择
    cust_json = "null"
    c = current_customer()
    if c:
        cust_json = json.dumps({
            "id": c["id"], "name": c["name"], "phone": c.get("phone", ""),
            "addresses": c.get("addresses", [])
        }, ensure_ascii=False)
    recommendations = [{"idx": i, "w": w} for i, w in visible_wines if w.get("stock", 0) > 0][:4]
    return render_template("cart.html", wines_json=wines_json, cust_json=cust_json,
                           recommendations=recommendations)

@app.route("/order/create", methods=["POST"])
def order_create():
    # 未登录禁止下单：防止越权产生无主订单、刷库存、污染报表
    if not session.get("customer_id"):
        return "请先登录后再下单", 401
    try:
        items = json.loads(request.form.get("items", "[]"))
    except (ValueError, json.JSONDecodeError):
        return "订单数据异常", 400
    if not items:
        return "购物车为空", 400

    # ★ 收敛到 store.create_order：校验 / 落单 / 写销售流水 / 扣库存 / 记库存流水
    #   全在同一个事务里完成（DB 模式还带行锁）。路由自己再写一遍的老写法
    #   会漏掉成本快照与 order_out 流水，且并发下会超卖。
    info = {
        "customer": request.form["customer"],
        "phone": request.form["phone"],
        "address": request.form["address"],
        "district": request.form.get("district", ""),
        "address_id": _parse_addr_id(request.form.get("address_id")),
        "remark": request.form.get("remark", ""),
    }
    try:
        res = store.create_order(session.get("customer_id"), info, items)
    except BizError as e:
        return e.message, e.status
    assigned_staff = pick_delivery_staff(info.get("district", ""))
    if assigned_staff:
        # Assignment is deliberately a second transaction: the customer's
        # successful order must not be rolled back merely because dispatching
        # encounters a transient problem.
        try:
            store.assign_order(res["order_id"], assigned_staff["id"])
        except Exception:
            app.logger.exception("Automatic order assignment failed: order=%s", res["order_id"])
            assigned_staff = None
    return render_template("order_done.html", items=res["items"], total=res["total"],
        bottles=res["bottles"], customer=request.form["customer"],
        remark=request.form.get("remark", ""), assigned_staff=assigned_staff,
        order_id=res["order_id"])

# ====== 管理后台 ======
# ====== 统一登录 ======
@app.route("/login", methods=["GET", "POST"])
def login():
    """客户端（商城顾客）独立登录页"""
    error = ""
    if request.method == "GET":
        if session.get("customer_id"):
            return redirect("/customer")
        return render_template("login.html", error="")
    # POST 登录（仅限手机号登录）
    phone = request.form.get("phone", "").strip()
    pw = request.form.get("pass", "")
    customers = load_customers()
    c = next((x for x in customers if x.get("phone", "") == phone), None)
    if c and check_password_hash(c["pw_hash"], pw):
        session.pop("admin", None); session.pop("delivery", None)
        session["customer_id"] = c["id"]
        return redirect("/customer")
    error = "手机号或密码错误"
    return render_template("login.html", error=error)

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    """后台（老板 / 业务员）独立登录页"""
    tab = request.args.get("t", "admin")
    if tab not in ("admin", "delivery"):
        tab = "admin"
    error = ""
    if request.method == "GET":
        if session.get("admin"):
            return redirect("/admin")
        if session.get("delivery"):
            return redirect("/delivery/orders")
        return render_template("admin_login.html", tab=tab, error="")
    role = request.form.get("pass_role", request.form.get("role"))
    pw = request.form.get("pass", "")
    if role == "admin":
        username = request.form.get("username", "").strip()
        owner = tenants.authenticate(username, pw)
        if not owner:
            return render_template("admin_login.html", tab=tab,
                                   error="老板账号或密码错误，请重试")
        session.pop("customer_id", None); session.pop("delivery", None)
        session["admin"] = owner["id"]
        session["tenant_slug"] = owner["slug"]
        return redirect("/admin")
    elif role == "delivery":
        uname = request.form.get("username", "").strip()
        staff = load_staff()
        match = next((s for s in staff
                      if s.get("username") and s.get("pw_hash")
                      and s["username"].lower() == uname.lower()
                      and check_password_hash(s.get("pw_hash", ""), pw)), None)
        if match:
            session.pop("customer_id", None); session.pop("admin", None)
            session["delivery"] = True
            session["staff_id"] = match["id"]
            session["tenant_slug"] = g.tenant_owner["slug"]
            return redirect("/delivery/orders")
        error = "用户名或密码错误，请重试"
        return render_template("admin_login.html", tab=tab, error=error)
    error = "密码错误，请重试"
    return render_template("admin_login.html", tab=tab, error=error)


@app.route("/admin/register", methods=["GET", "POST"])
def owner_register():
    """Self-service owner registration with a separate physical database."""
    if session.get("admin"):
        return redirect("/admin")
    error = ""
    if request.method == "POST":
        password = request.form.get("pass", "")
        if password != request.form.get("confirm", ""):
            error = "两次输入的密码不一致"
        else:
            try:
                owner = tenants.register(
                    request.form.get("username", ""), password,
                    request.form.get("shop_name", ""), request.form.get("slug", ""))
            except ValueError as exc:
                error = str(exc)
            except Exception:
                app.logger.exception("Owner registration failed")
                error = "创建店铺失败，请稍后再试"
            else:
                session.clear()
                session["admin"] = owner["id"]
                session["tenant_slug"] = owner["slug"]
                return redirect("/admin")
    return render_template("owner_register.html", error=error)


@app.route("/admin/account", methods=["GET", "POST"])
def owner_account():
    if not session.get("admin"):
        return redirect("/admin/login")
    notice, error = "", ""
    if request.method == "POST":
        try:
            tenants.change_password(session["admin"], request.form.get("old_pass", ""),
                                    request.form.get("new_pass", ""))
            notice = "密码已更新，下次登录请使用新密码"
        except ValueError as exc:
            error = str(exc)
    return render_template("owner_account.html", owner=g.tenant_owner, notice=notice, error=error)

@app.route("/register", methods=["GET", "POST"])
def register():
    error = ""
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        pw = request.form.get("pass", "")
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        district = request.form.get("district", "").strip()
        customers = load_customers()
        if not username or not pw or not name or not phone:
            error = "请完整填写用户名、密码、姓名与手机号"
        elif len(pw) < 6:
            error = "密码至少 6 位"
        elif any(x["username"].lower() == username.lower() for x in customers):
            error = "该用户名已被注册"
        elif any(str(x.get("phone", "")).strip() == phone for x in customers):
            error = "该手机号已被注册"
        else:
            nid = max((c["id"] for c in customers), default=0) + 1
            customers.append({
                "id": nid,
                "username": username,
                "pw_hash": generate_password_hash(pw),
                "name": name,
                "phone": phone,
                "district": district,
                "addresses": [],
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M")
            })
            save_customers(customers)
            session.pop("admin", None); session.pop("delivery", None)
            session["customer_id"] = nid
            return redirect("/customer")
    return render_template("customer_register.html", error=error)

@app.route("/me")
def me():
    if session.get("customer_id"):
        return redirect("/customer")
    if session.get("admin"):
        return redirect("/admin/wines")
    if session.get("delivery"):
        return redirect("/delivery/orders")
    return redirect("/login")

@app.route("/logout")
def logout():
    was_staff = bool(session.get("admin") or session.get("delivery"))
    session.clear()
    return redirect("/admin/login" if was_staff else "/login")

# ====== 客户（会员）端 ======
def current_customer():
    cid = session.get("customer_id")
    if not cid:
        return None
    return next((c for c in load_customers() if c["id"] == cid), None)

def customer_guard():
    # 客户端页面：仅当已登录「客户」时放行。
    # 关键修复：即使浏览器带着 admin/delivery 的登录态（同一 cookie 串），
    # 也不能把客户从客户端页面拽去后台 —— 一律引导到客户登录页，
    # 由 /login 在登录时清理 admin/delivery 标记（见 app.py:239）。
    if current_customer():
        return None
    return redirect("/login")

@app.route("/customer")
def customer_center():
    g = customer_guard()
    if g: return g
    c = current_customer()
    orders = load_orders()
    my_ids = set()
    for o in orders:
        if o.get("customer_id") == c["id"]:
            my_ids.add(o.get("order_id"))
    staff = load_staff()
    my_staff = next((s for s in staff if s.get("pw_hash") and match_area(c.get("district", ""), s["area"])), None)
    return render_template("customer_center.html", c=c, order_count=len(my_ids),
                           addr_count=len(c.get("addresses", [])),
                           my_staff=my_staff)

@app.route("/customer/orders")
def customer_orders():
    g = customer_guard()
    if g: return g
    c = current_customer()
    orders = load_orders()
    my = []
    seen = set()
    for o in orders:
        if o.get("order_id") in seen:
            continue
        if o.get("customer_id") == c["id"]:
            seen.add(o.get("order_id"))
            my.append(o)
    my.reverse()
    return render_template("customer_orders.html", orders=my, c=c)

@app.route("/customer/addresses")
def customer_addresses():
    g = customer_guard()
    if g: return g
    c = current_customer()
    return render_template("customer_addresses.html", c=c, addresses=c.get("addresses", []))

@app.route("/customer/address/add", methods=["POST"])
def customer_address_add():
    g = customer_guard()
    if g: return g
    c = current_customer()
    customers = load_customers()
    rec = next((x for x in customers if x["id"] == c["id"]), None)
    addrs = rec.setdefault("addresses", [])
    is_default = len(addrs) == 0
    addrs.append({
        "id": max([a["id"] for a in addrs], default=0) + 1,
        "name": request.form.get("name", "").strip(),
        "phone": request.form.get("phone", "").strip(),
        "district": request.form.get("district", "").strip(),
        "detail": request.form.get("detail", "").strip(),
        "tag": request.form.get("tag", "家"),
        "is_default": is_default
    })
    # 若登记了地址且客户尚无片区，则同步默认地址的区到客户片区
    if not rec.get("district") and addrs:
        rec["district"] = addrs[0]["district"]
    save_customers(customers)
    return redirect("/customer/addresses")

@app.route("/customer/address/api/add", methods=["POST"])
def customer_address_api_add():
    """结算页内联新增地址：返回 JSON，不跳转，便于前端无刷新刷新地址簿。"""
    g = customer_guard()
    if g:
        return jsonify({"ok": False, "error": "请先登录"}), 401
    c = current_customer()
    customers = load_customers()
    rec = next((x for x in customers if x["id"] == c["id"]), None)
    name = request.form.get("name", "").strip()
    phone = request.form.get("phone", "").strip()
    district = request.form.get("district", "").strip()
    detail = request.form.get("detail", "").strip()
    tag = request.form.get("tag", "家").strip() or "家"
    if not name or not phone or not district or not detail:
        return jsonify({"ok": False, "error": "请完整填写收货人、电话、区域和详细地址"})
    addrs = rec.setdefault("addresses", [])
    new_addr = {
        "id": max([a["id"] for a in addrs], default=0) + 1,
        "name": name, "phone": phone, "district": district,
        "detail": detail, "tag": tag,
        "is_default": len(addrs) == 0
    }
    addrs.append(new_addr)
    # 若登记了地址且客户尚无片区，则同步默认地址的区到客户片区
    if not rec.get("district") and addrs:
        rec["district"] = addrs[0]["district"]
    save_customers(customers)
    return jsonify({"ok": True, "address": new_addr})

@app.route("/customer/address/<int:aid>/edit", methods=["POST"])
def customer_address_edit(aid):
    g = customer_guard()
    if g: return g
    c = current_customer()
    customers = load_customers()
    rec = next((x for x in customers if x["id"] == c["id"]), None)
    for a in rec.get("addresses", []):
        if a["id"] == aid:
            a["name"] = request.form.get("name", "").strip()
            a["phone"] = request.form.get("phone", "").strip()
            a["district"] = request.form.get("district", "").strip()
            a["detail"] = request.form.get("detail", "").strip()
            a["tag"] = request.form.get("tag", "家")
            break
    save_customers(customers)
    return redirect("/customer/addresses")

@app.route("/customer/address/<int:aid>/delete", methods=["POST"])
def customer_address_delete(aid):
    g = customer_guard()
    if g: return g
    c = current_customer()
    customers = load_customers()
    rec = next((x for x in customers if x["id"] == c["id"]), None)
    before = rec.get("addresses", [])
    rec["addresses"] = [a for a in before if a["id"] != aid]
    if rec["addresses"] and not any(a.get("is_default") for a in rec["addresses"]):
        rec["addresses"][0]["is_default"] = True
    save_customers(customers)
    return redirect("/customer/addresses")

@app.route("/customer/address/<int:aid>/default", methods=["POST"])
def customer_address_default(aid):
    g = customer_guard()
    if g: return g
    c = current_customer()
    customers = load_customers()
    rec = next((x for x in customers if x["id"] == c["id"]), None)
    for a in rec.get("addresses", []):
        a["is_default"] = (a["id"] == aid)
    save_customers(customers)
    return redirect("/customer/addresses")

@app.route("/customer/contact", methods=["GET", "POST"])
def customer_contact():
    g = customer_guard()
    if g: return g
    c = current_customer()
    staff = load_staff()
    my_staff = next((s for s in staff if s.get("pw_hash") and match_area(c.get("district", ""), s["area"])), None)
    if request.method == "POST":
        content = request.form.get("content", "").strip()
        if content:
            messages = load_messages()
            nid = max([m.get("id", 0) for m in messages], default=0) + 1
            messages.append({
                "id": nid,
                "customer_id": c["id"],
                "customer_name": c["name"],
                "customer_phone": c.get("phone", ""),
                "staff_id": my_staff["id"] if my_staff else None,
                "staff_name": my_staff["name"] if my_staff else "客服中心",
                "staff_area": my_staff["area"] if my_staff else (c.get("district") or "待补充"),
                "content": content,
                "reply": "",
                "status": "待回复" if my_staff else "待分派",
                "date": datetime.now().strftime("%Y-%m-%d %H:%M")
            })
            save_messages(messages)
        return redirect("/customer/contact")
    messages = load_messages()
    my_msgs = [m for m in messages if m.get("customer_id") == c["id"]]
    my_msgs.reverse()
    return render_template("customer_contact.html", c=c, my_staff=my_staff, messages=my_msgs)

@app.route("/admin")
def admin_dashboard():
    """老板工作台：KPI 总览 + 7 日趋势 + 快捷操作 + 最近订单 + 库存预警。

    市场主流商家后台（有赞 / 金蝶精斗云 / 智慧记）的登录落点都是「工作台」，
    而不是某个业务列表 —— 一屏看清今天要干什么：收钱、发货、补货。
    营收口径与 /admin/wines 完全一致：仅已收款订单（_is_revenue_sale）。
    """
    if not session.get("admin"):
        return redirect("/admin/login")
    wines = load_data()
    sales = load_sales()
    orders = load_orders()
    order_map = {o.get("order_id"): o for o in orders}
    rev_sales = [s for s in sales if _is_revenue_sale(s, order_map)]

    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    month_str = now.strftime("%Y-%m")

    today_revenue = sum(s["total"] for s in rev_sales if s["date"].startswith(today_str))
    month_revenue = sum(s["total"] for s in rev_sales if s["date"].startswith(month_str))
    today_order_count = sum(1 for o in orders if str(o.get("date", "")).startswith(today_str))
    pending_count = sum(1 for o in orders if o.get("status") in ("待处理", "已接单", "配送中"))
    receivable = _receivable_total(orders)
    unassigned_orders = [o for o in orders
                         if o.get("status") == "待处理" and not o.get("staff_id")]
    receivable_orders = [o for o in orders
                         if o.get("status") in ("已配送", "已完成")
                         and o.get("pay_status") != "已结清"]
    pending_returns = [r for r in load_returns() if r.get("status") == "待处理"]
    missing_cost_count = sum(1 for w in wines if not w.get("deleted") and not w.get("cost_price"))

    low = low_stock_wines()

    # 近 7 日营收趋势（含今天）
    dates, vals = [], []
    for i in range(6, -1, -1):
        d = now - timedelta(days=i)
        dates.append(d.strftime("%m/%d"))
        day_str = d.strftime("%Y-%m-%d")
        vals.append(sum(s["total"] for s in rev_sales if s["date"].startswith(day_str)))
    chart_max = max(vals) if any(v > 0 for v in vals) else 1

    recent_orders = sorted(orders, key=lambda o: str(o.get("date", "")), reverse=True)[:6]
    msg_pending = sum(1 for m in load_messages() if m.get("status") == "待回复")

    return render_template("admin_dashboard.html",
        today_revenue=today_revenue, month_revenue=month_revenue,
        today_order_count=today_order_count, pending_count=pending_count,
        receivable=receivable,
        unassigned_count=len(unassigned_orders),
        receivable_count=len(receivable_orders),
        pending_return_count=len(pending_returns),
        missing_cost_count=missing_cost_count,
        low=low[:6], low_count=len(low),
        chart_dates=dates, chart_vals=vals, chart_max=chart_max,
        recent_orders=recent_orders, msg_pending=msg_pending)

@app.route("/admin/wines")
def admin_wines():
    if not session.get("admin"):
        return redirect("/admin/login")
    wines = load_data()
    sales = load_sales()
    orders = load_orders()
    order_map = {o.get("order_id"): o for o in orders}
    rev_sales = [s for s in sales if _is_revenue_sale(s, order_map)]
    receivable = _receivable_total(orders)

    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    week_start = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
    month_str = now.strftime("%Y-%m")

    total_revenue = 0; total_bottles = 0
    today_revenue = 0; week_revenue = 0; month_revenue = 0
    wine_sales = [0] * len(wines)

    for s in rev_sales:
        d = s["date"]
        total_revenue += s["total"]
        total_bottles += s["quantity"]
        if d.startswith(today_str): today_revenue += s["total"]
        if d >= week_start: week_revenue += s["total"]
        if d.startswith(month_str): month_revenue += s["total"]
        if 0 <= s["wine_index"] < len(wines):
            wine_sales[s["wine_index"]] += s["total"]

    ranked = sorted([(i, wine_sales[i]) for i in range(len(wines)) if wine_sales[i] > 0],
                    key=lambda x: x[1], reverse=True)
    max_sale = ranked[0][1] if ranked else 1

    # 近30天每日销售额
    dates = []
    vals = []
    for i in range(29, -1, -1):
        day = (now - timedelta(days=i)).strftime("%m/%d")
        dates.append(day)
        day_str = (now - timedelta(days=i)).strftime("%Y-%m-%d")
        day_total = sum(s["total"] for s in rev_sales if s["date"].startswith(day_str))
        vals.append(day_total)
    max_day = max(vals) if any(v > 0 for v in vals) else 1

    # 待配送单数（模板顶部统计卡在用，原先没传 → 一直渲染成空白）
    pending_count = sum(1 for o in load_orders() if o.get("status") == "待处理")

    # ★ 行下标必须显式带出去：下面支持 ?filter=low 过滤，
    #   模板里再用 loop.index0 就会指向过滤后的位置 → 编辑 / 登记到错误的酒品（T4）。
    low = low_stock_wines()
    low_idx = {r["wine_index"] for r in low}
    rows = [{"idx": i, "w": w, "status": stock_status(w.get("stock", 0), w.get("safety_stock", 0))}
            for i, w in enumerate(wines)]
    wine_filter = request.args.get("filter", "")
    if wine_filter == "low":
        rows = [r for r in rows if r["idx"] in low_idx and not r["w"].get("deleted")]

    return render_template("admin_wines.html",
        wines=wines, rows=rows, sales_count=len(rev_sales),
        total_revenue=total_revenue, total_bottles=total_bottles,
        today_revenue=today_revenue, week_revenue=week_revenue, month_revenue=month_revenue,
        receivable=receivable,
        ranked=ranked, max_sale=max_sale, wine_sales=wine_sales,
        chart_dates=dates, chart_vals=vals, chart_max=max_day,
        pending_count=pending_count, low_count=len(low), wine_filter=wine_filter)

def _wine_form():
    """把「添加 / 编辑酒品」表单收敛成一个字段 dict。

    ⛔ **绝不放 ``deleted``**：``store.update_wine`` 是 merge 语义，
    表单里没有的键沿用旧值；一旦把 ``deleted`` 塞进来（哪怕值是 None），
    编辑一个已下架的酒品就会把它悄悄重新上架（T1）。
    ``img`` 为空串时同样不放进来，从而保留旧图。

    Returns:
        dict: 本次实际提交的字段。
    """
    fields = {
        "name": request.form["name"],
        "price": int(request.form["price"]),
        "box_price": int(request.form.get("box_price") or 0),
        "box_qty": int(request.form.get("box_qty") or 1),
        "stock": int(request.form["stock"]),
        "cost_price": int(request.form.get("cost_price") or 0),
        "safety_stock": int(request.form.get("safety_stock") or 0),
        "abv": request.form.get("abv", ""),
        "aroma": request.form.get("aroma", ""),
        "category": request.form.get("category", ""),
        "origin": request.form.get("origin", ""),
        "volume": request.form.get("volume", ""),
        "desc": request.form.get("desc", ""),
        "color": request.form.get("color", "#3b82f6"),
    }
    img = request.form.get("img", "").strip()
    if img:
        fields["img"] = img
    return fields


@app.route("/admin/wine/add", methods=["GET", "POST"])
def admin_add():
    if not session.get("admin"):
        return redirect("/admin/login")
    if request.method == "POST":
        # 新增酒品的初始库存属于「建账」，按 U4 不记库存流水
        store.add_wine(_wine_form())
        return redirect("/admin/wines")
    return render_template("admin_edit.html", wine=None,
                           categories=store.load_categories())

@app.route("/admin/wine/<int:index>/edit", methods=["GET", "POST"])
def admin_edit(index):
    if not session.get("admin"):
        return redirect("/admin/login")
    wines = load_data()
    if index < 0 or index >= len(wines):
        abort(404)
    if request.method == "POST":
        # merge 语义 + 库存差异自动记 edit_adjust 流水（P0-9）
        store.update_wine(index, _wine_form(), "admin", "老板")
        return redirect("/admin/wines")
    return render_template("admin_edit.html", wine=wines[index],
                           categories=store.load_categories())


# ====== 品类管理（后台可自由增删酒水品类） ======
@app.route("/admin/categories")
def admin_categories():
    if not session.get("admin"):
        return redirect("/admin/login")
    cats = store.load_categories()
    # 统计每类在售酒品数（用于删除保护提示 + 列表展示）
    wines = load_data()
    usage = {}
    for w in wines:
        if w.get("deleted"):
            continue
        c = (w.get("category") or "").strip() or "未分类"
        usage[c] = usage.get(c, 0) + 1
    rows = [{"id": c["id"], "name": c["name"],
             "count": usage.get(c["name"], 0)} for c in cats]
    return render_template("admin_categories.html",
                           categories=rows, usage=usage)


@app.route("/admin/category/add", methods=["POST"])
def admin_category_add():
    if not session.get("admin"):
        return redirect("/admin/login")
    name = (request.form.get("name") or "").strip()
    if not name:
        return redirect("/admin/categories?err=" + quote("品类名称不能为空"))
    nid = store.add_category(name)
    if nid is None:
        return redirect("/admin/categories?err=" + quote("已存在同名品类：%s" % name))
    return redirect("/admin/categories?msg=" + quote("已添加品类：%s" % name))


@app.route("/admin/category/delete", methods=["POST"])
def admin_category_delete():
    if not session.get("admin"):
        return redirect("/admin/login")
    try:
        cid = int(request.form.get("id"))
    except (TypeError, ValueError):
        return redirect("/admin/categories?err=" + quote("参数无效"))
    cats = store.load_categories()
    target = next((c for c in cats if int(c["id"]) == cid), None)
    if target is None:
        return redirect("/admin/categories?err=" + quote("品类不存在"))
    name = target["name"]
    # ★ 删除保护：该品类下还有在售酒品时拒绝删除，避免酒品变「幽灵分类」
    used = sum(1 for w in load_data()
               if not w.get("deleted")
               and ((w.get("category") or "").strip() or "未分类") == name)
    if used > 0:
        return redirect("/admin/categories?err=" +
                        quote("「%s」下还有 %d 款在售酒品，请先改类或下架后再删除" % (name, used)))
    store.delete_category(cid)
    return redirect("/admin/categories?msg=" + quote("已删除品类：%s" % name))

# ====== 线下登记销售（双端确认） ======
# 任意一方（老板 / 业务员）登记 → 由对方角色确认后才生效：
# 草稿期不扣库存、不写销售流水、不进报表；确认时才转化为正式销售
# （扣库存 + 写客户订单 + 写销售流水 + 关联/新建客户）。

def _sale_draft_role():
    """取当前用户在「双端确认」流程里的角色。

    Returns:
        str | None: "admin" / "delivery" / None（均未登录）。
    """
    if session.get("admin"):
        return "admin"
    if session.get("delivery"):
        return "delivery"
    return None


def _delivery_name():
    """当前登录业务员姓名（用于确认人展示）。"""
    sid = session.get("staff_id")
    if not sid:
        return "业务员"
    me = next((s for s in load_staff() if s["id"] == sid), None)
    return me["name"] if me else "业务员"


def _actor_staff_id():
    """当前操作者的业务员 id —— **唯一来源是会话**。

    绝不接受任何请求参数（query / form / json）覆盖，否则可冒充同事确认他人登记、
    篡改业绩归属。老板（admin）没有 staff_id，返回 None 由策略内核放行。

    Returns:
        int | None: delivery 会话返回 session["staff_id"]；其余一律 None。
    """
    if session.get("delivery"):
        return session.get("staff_id")
    return None


def _require_delivery_identity():
    """业务员会话必须带 staff_id，否则判为异常会话（如旧 cookie）并打回登录。

    Returns:
        Response | None: 需要拦截时返回 302，正常返回 None。
    """
    if session.get("delivery") and not session.get("staff_id"):
        session.clear()
        return redirect("/admin/login?t=delivery")
    return None


@app.route("/admin/wine/<int:index>/sell", methods=["GET", "POST"])
@app.route("/delivery/wine/<int:index>/sell", methods=["GET", "POST"])
def sale_draft_new(index):
    role = _sale_draft_role()
    if role is None:
        return redirect("/admin/login")
    guard = _require_delivery_identity()
    if guard:
        return guard
    wines = load_data()
    if index < 0 or index >= len(wines):
        abort(404)
    w = wines[index]
    back_url = "/admin/wines" if role == "admin" else "/delivery/sell"
    if request.method == "POST":
        qty = int(request.form["quantity"])
        info = {
            "customer_name": request.form.get("customer_name", "").strip(),
            "customer_phone": request.form.get("customer_phone", "").strip(),
            "customer_district": request.form.get("customer_district", "").strip(),
            "customer_address": request.form.get("customer_address", "").strip(),
            "customer_remark": request.form.get("customer_remark", "").strip(),
        }
        if role == "admin":
            # 老板必须显式指定经手业务员；留空则交给 store 抛 BizError 回显
            staff_id = request.form.get("staff_id", type=int)
            initiator_name = "老板"
        else:
            # ★ 业务员登记一律锁定自己：绝不从表单读取 staff_id，杜绝挂单到同事名下
            staff_id = session.get("staff_id")
            initiator_name = _delivery_name()
        try:
            store.create_sale_draft(index, qty, info, staff_id, role, initiator_name)
        except BizError as e:
            return render_template("admin_sale_draft_form.html" if role == "admin" else "sale_draft_form.html", w=w, idx=index, role=role,
                                   staff=(load_staff() if role == "admin" else []),
                                   back_url=back_url, error=e.message,
                                   sel_staff_id=staff_id)
        return redirect("/sale/drafts")
    return render_template("admin_sale_draft_form.html" if role == "admin" else "sale_draft_form.html", w=w, idx=index, role=role,
                           staff=(load_staff() if role == "admin" else []),
                           back_url=back_url, error=None, sel_staff_id=None)


@app.route("/delivery/sell")
def delivery_sell_list():
    if not session.get("delivery"):
        return redirect("/admin/login?t=delivery")
    # ★ T4：这里过滤掉了已下架酒品，模板若再用 loop.index0 拿到的是「过滤后序号」，
    #   业务员点「登记」就会打到另一款酒上。所以必须把真实下标显式带出去。
    return render_template("delivery_sell_list.html", rows=_wine_options(load_data()))


@app.route("/sale/drafts")
def sale_drafts():
    role = _sale_draft_role()
    if role is None:
        return redirect("/admin/login")
    guard = _require_delivery_identity()
    if guard:
        return guard
    my_sid = _actor_staff_id()
    drafts = load_sale_drafts()
    # ★ 视野隔离：业务员只看到归属自己的草稿（含未分配的一律不可见），老板看全量
    if role == "admin":
        visible = drafts[:]
        unassigned = [d for d in drafts
                      if d["status"] == "pending" and d.get("staff_id") is None]
    else:
        visible = [d for d in drafts
                   if d.get("staff_id") is not None and my_sid is not None
                   and int(d["staff_id"]) == int(my_sid)]
        unassigned = []
    pending_for_me = [d for d in visible
                      if d["status"] == "pending" and d["initiator_role"] != role
                      and d.get("staff_id") is not None]
    mine_pending = [d for d in visible
                    if d["status"] == "pending" and d["initiator_role"] == role
                    and d.get("staff_id") is not None]
    history = [d for d in visible if d["status"] != "pending"]
    history.sort(key=lambda d: d.get("id", 0), reverse=True)
    unassigned.sort(key=lambda d: d.get("id", 0), reverse=True)
    staff_map = {s["id"]: s["name"] for s in load_staff()}
    notice = request.args.get("notice", "")
    back = "/admin/wines" if role == "admin" else "/delivery/orders"
    return render_template("admin_sale_drafts.html" if role == "admin" else "sale_drafts.html", role=role, pending_for_me=pending_for_me,
                           mine_pending=mine_pending, history=history,
                           unassigned=unassigned, staff=load_staff(), staff_map=staff_map,
                           notice=notice, back=back)


@app.route("/sale/draft/<int:did>/confirm", methods=["POST"])
def sale_draft_confirm(did):
    role = _sale_draft_role()
    if role is None:
        return redirect("/admin/login")
    guard = _require_delivery_identity()
    if guard:
        return guard
    confirmer = "老板" if role == "admin" else _delivery_name()
    res = store.confirm_sale_draft(did, role, confirmer, _actor_staff_id())
    if res is False:
        return redirect("/sale/drafts?notice=" + quote(DRAFT_DENY_MSG))
    msg = "已确认，线下销售正式生效，已扣库存并计入报表"
    if res.get("customer_created"):
        msg += "；新建客户账号，临时登录密码为手机号后 6 位：%s" % res.get("temp_password")
    return redirect("/sale/drafts?notice=" + quote(msg))


@app.route("/sale/draft/<int:did>/reject", methods=["POST"])
def sale_draft_reject(did):
    role = _sale_draft_role()
    if role is None:
        return redirect("/admin/login")
    guard = _require_delivery_identity()
    if guard:
        return guard
    reason = request.args.get("reason", "") or "对方驳回"
    confirmer = "老板" if role == "admin" else _delivery_name()
    ok = store.reject_sale_draft(did, confirmer, reason, role, _actor_staff_id())
    note = "已驳回该登记" if ok else DRAFT_DENY_MSG
    return redirect("/sale/drafts?notice=" + quote(note))


@app.route("/sale/draft/<int:did>/cancel", methods=["POST"])
def sale_draft_cancel(did):
    role = _sale_draft_role()
    if role is None:
        return redirect("/admin/login")
    guard = _require_delivery_identity()
    if guard:
        return guard
    ok = store.cancel_sale_draft(did, role, _actor_staff_id())
    note = "已撤回该登记" if ok else DRAFT_DENY_MSG
    return redirect("/sale/drafts?notice=" + quote(note))


@app.route("/sale/draft/<int:did>/assign", methods=["POST"])
def sale_draft_assign(did):
    """老板给未分配 / 需改派的 pending 草稿指定经手业务员（仅 admin）。"""
    if not session.get("admin"):
        return redirect("/admin/login")
    staff_id = request.form.get("staff_id", type=int)
    try:
        ok = store.assign_sale_draft(did, staff_id, "admin")
    except BizError as e:
        return redirect("/sale/drafts?notice=" + quote(e.message))
    note = "已指定经手业务员" if ok else DRAFT_DENY_MSG
    return redirect("/sale/drafts?notice=" + quote(note))

@app.route("/admin/orders")
def admin_orders():
    if not session.get("admin"):
        return redirect("/admin/login")
    tab = request.args.get("t", "all")
    orders = load_orders()
    if tab == "pending":
        filtered = [o for o in orders if o["status"] in ("待处理", "已接单", "配送中")]
    elif tab == "done":
        filtered = [o for o in orders if o["status"] == "已配送"]
    elif tab == "unassigned":
        filtered = [o for o in orders if o.get("status") == "待处理" and not o.get("staff_id")]
    elif tab == "receivable":
        filtered = [o for o in orders if o.get("status") in ("已配送", "已完成")
                    and o.get("pay_status") != "已结清"]
    else:
        filtered = orders[:]
    pending_count = sum(1 for o in orders if o["status"] in ("待处理", "已接单", "配送中"))
    done_count = sum(1 for o in orders if o["status"] == "已配送")
    unassigned_count = sum(1 for o in orders if o.get("status") == "待处理" and not o.get("staff_id"))
    receivable_count = sum(1 for o in orders if o.get("status") in ("已配送", "已完成")
                           and o.get("pay_status") != "已结清")
    for fo in filtered:
        if "district" not in fo or not fo["district"]:
            fo["district"] = ""
        if "order_id" not in fo:
            fo["order_id"] = 0
    staff = load_staff()
    active_staff = [s for s in staff if s.get("pw_hash")]
    staff_map = {s["id"]: s["name"] for s in staff}
    filtered.reverse()
    return render_template("admin_orders.html", orders=filtered, tab=tab, total=len(orders),
        pending_count=pending_count, done_count=done_count, staff_map=staff_map, staff=staff,
        unassigned_count=unassigned_count, receivable_count=receivable_count,
        staff_json=json.dumps([{"id":s["id"],"name":s["name"],"area":s["area"]} for s in active_staff]))


@app.route("/admin/order/<int:oid>/settle", methods=["POST"])
def admin_order_settle(oid):
    """老板核销已送达订单的应收款。"""
    if not session.get("admin"):
        return redirect("/admin/login")
    orders = load_orders()
    hit = False
    for o in orders:
        if (o.get("order_id") == oid
                and o.get("status") in ("已配送", "已完成")
                and o.get("pay_status") != "已结清"):
            o["pay_status"] = "已结清"
            o["settled_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            o["settled_by"] = "老板"
            hit = True
            break
    if hit:
        save_orders(orders)
    return redirect("/admin/orders?t=receivable")

@app.route("/admin/order/<int:oid>/done", methods=["POST"])
def admin_order_done(oid):
    if not session.get("admin"):
        return redirect("/admin/login")
    orders = load_orders()
    order = next((o for o in orders if o.get("order_id") == oid), None)
    if not order or not order.get("staff_id"):
        return redirect("/admin/orders?t=unassigned")
    # 老板只在配送员已经开始配送后做应急代确认，
    # 不允许从“待处理”跳过接单/配送环节直接变成已送达。
    if not set_order_status(oid, "已配送", require_status="配送中"):
        return redirect("/admin/orders?t=pending")
    return redirect("/admin/orders")

# ====== 退换货 ======
@app.route("/admin/order/<int:oid>/return", methods=["GET", "POST"])
def admin_return_new(oid):
    if not session.get("admin"):
        return redirect("/admin/login")
    orders = load_orders()
    order = next((o for o in orders if o.get("order_id") == oid), None)
    if not order:
        abort(404)
    if request.method == "POST":
        rtype = request.form.get("type", "退货")
        reason = request.form.get("reason", "").strip()
        if order.get("has_return"):
            return "该订单已经存在退换货记录，不能重复创建", 409
        if rtype not in ("退货", "换货") or not reason:
            return "请填写有效的退换类型和原因", 400
        if create_return(oid, rtype, reason) is None:
            abort(404)
        return redirect("/admin/returns")
    return render_template("admin_return_new.html", o=order)

@app.route("/admin/returns")
def admin_returns():
    if not session.get("admin"):
        return redirect("/admin/login")
    returns = load_returns()
    orders = load_orders()
    order_map = {o.get("order_id"): o for o in orders}
    for r in returns:
        o = order_map.get(r["order_id"], {})
        r["customer"] = o.get("customer", "")
        r["phone"] = o.get("phone", "")
        r["items_txt"] = "、".join(f"{it['wine_name']}({it['mode']}×{it['qty']})" for it in o.get("items", []))
    returns.reverse()
    pending = sum(1 for r in returns if r["status"] == "待处理")
    return render_template("admin_returns.html", returns=returns, pending=pending)

@app.route("/admin/return/<int:rid>/complete", methods=["POST"])
def admin_return_complete(rid):
    if not session.get("admin"):
        return redirect("/admin/login")
    # ★ 收敛到 store.complete_return：回补库存 + 负数冲减营收 + 成本按原单反查 +
    #   记 return_in 流水，全部同事务完成，并自带「已完成」幂等闸门。
    #   退货才冲减；换货货换货、钱未退，由 store 内部按 type 分流。
    store.complete_return(rid, "admin", "老板")
    return redirect("/admin/returns")

# ====== 客户留言（老板/管理员查看与回复） ======
@app.route("/admin/messages", methods=["GET", "POST"])
def admin_messages():
    if not session.get("admin"):
        return redirect("/admin/login")
    if request.method == "POST":
        mid = request.form.get("mid", type=int)
        reply = request.form.get("reply", "").strip()
        messages = load_messages()
        for m in messages:
            if m.get("id") == mid and reply:
                m["reply"] = reply
                m["status"] = "已回复"
                break
        save_messages(messages)
        return redirect("/admin/messages")
    messages = load_messages()
    messages.reverse()
    pending = sum(1 for m in messages if m["status"] == "待回复")
    return render_template("admin_messages.html", messages=messages, pending=pending)


@app.route("/admin/message/<int:mid>/delete", methods=["POST"])
def admin_message_delete(mid):
    """Delete one message from the currently bound shop database."""
    if not session.get("admin"):
        return redirect("/admin/login")
    messages = load_messages()
    remaining = [m for m in messages if m.get("id") != mid]
    if len(remaining) == len(messages):
        abort(404)
    save_messages(remaining)
    return redirect("/admin/messages?notice=deleted")


@app.route("/admin/messages/clear-completed", methods=["POST"])
def admin_messages_clear_completed():
    """Remove replied messages while preserving every pending conversation."""
    if not session.get("admin"):
        return redirect("/admin/login")
    messages = load_messages()
    remaining = [m for m in messages if m.get("status") != "已回复"]
    removed = len(messages) - len(remaining)
    if removed:
        save_messages(remaining)
    return redirect(f"/admin/messages?notice=cleared&count={removed}")

# ====== 业务员端 ======
@app.route("/delivery", methods=["GET", "POST"])
def delivery_login():
    # 配送端并入后台独立登录页
    return redirect("/admin/login?t=delivery")

# 注意：已废弃 /delivery/select「选身份」入口（一人一账号改造）。
# 业务员身份唯一来源是 admin_login 的 delivery 分支：认证通过后写入 session["staff_id"]，
# 任何请求参数都不得再改写它，否则可冒充同事查看订单 / 代为收款。

@app.route("/delivery/orders")
def delivery_orders():
    if not session.get("delivery"):
        return redirect("/admin/login?t=delivery")
    sid = session.get("staff_id")
    if not sid:
        # 一人一账号下，delivery 会话必然带 staff_id；缺失属于异常会话（如旧 cookie），
        # 清空并要求重新登录，绝不提供任何「选身份」旁路。
        session.clear()
        return redirect("/admin/login?t=delivery")
    tab = request.args.get("t", "pending")
    orders = load_orders()
    staff = load_staff()
    staff_map = {s["id"]: s for s in staff}
    me = staff_map.get(sid)
    # 只显示分配给我的订单
    mine = [o for o in orders if o.get("staff_id") == sid]
    if tab == "done":
        filtered = [o for o in mine if o["status"] == "已配送"]
    else:
        filtered = [o for o in mine if o["status"] in ("待处理", "已接单", "配送中")]
    filtered.reverse()
    return render_template("delivery_orders.html", orders=filtered, tab=tab, staff_map=staff_map, me=me)

@app.route("/delivery/order/<int:oid>/done", methods=["POST"])
def delivery_done(oid):
    if not session.get("delivery"):
        return redirect("/admin/login?t=delivery")
    sid = session.get("staff_id")
    set_order_status(oid, "已配送", require_staff_id=sid, require_status="配送中")
    return redirect("/delivery/orders")


@app.route("/delivery/order/<int:oid>/status", methods=["POST"])
def delivery_status(oid):
    """业务员按顺序推进履约，禁止跳过接单直接声称送达。"""
    if not session.get("delivery"):
        return redirect("/admin/login?t=delivery")
    sid = session.get("staff_id")
    target = request.form.get("status", "")
    transitions = {"已接单": "待处理", "配送中": "已接单"}
    required = transitions.get(target)
    if required:
        set_order_status(oid, target, require_staff_id=sid, require_status=required)
    return redirect("/delivery/orders")

@app.route("/delivery/order/<int:oid>/settle", methods=["POST"])
def delivery_settle(oid):
    if not session.get("delivery"):
        return redirect("/admin/login?t=delivery")
    sid = session.get("staff_id")
    # 使用存储层的原子条件更新，避免整表读写覆盖其他配送员的操作。
    store.settle_order(oid, sid)
    return redirect("/delivery/orders?t=done")

@app.route("/admin/report")
def admin_report():
    if not session.get("admin"):
        return redirect("/admin/login")
    wines = load_data()
    sales = load_sales()
    orders = load_orders()
    order_map = {o.get("order_id"): o for o in orders}
    rev_sales = [s for s in sales if _is_revenue_sale(s, order_map)]
    receivable = _receivable_total(orders)

    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    week_start = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
    month_str = now.strftime("%Y-%m")

    total_revenue = 0
    total_bottles = 0
    today_revenue = 0
    week_revenue = 0
    month_revenue = 0

    wine_sales = [0] * len(wines)

    for s in rev_sales:
        d = s["date"]
        total_revenue += s["total"]
        total_bottles += s["quantity"]
        if d.startswith(today_str):
            today_revenue += s["total"]
        if d >= week_start:
            week_revenue += s["total"]
        if d.startswith(month_str):
            month_revenue += s["total"]
        if 0 <= s["wine_index"] < len(wines):
            wine_sales[s["wine_index"]] += s["total"]

    # 按销售额排序
    ranked = sorted([(wines[i]["name"], wine_sales[i], i) for i in range(len(wines)) if wine_sales[i] > 0],
                    key=lambda x: x[1], reverse=True)
    max_sale = ranked[0][1] if ranked else 1

    # 业务员销售排行
    staff = load_staff()
    staff_map = {s["id"]: s["name"] for s in staff}
    staff_sales = {}
    for x in rev_sales:
        sid = x.get("staff_id")
        if sid is not None:
            staff_sales[sid] = staff_sales.get(sid, 0) + x["total"]
    staff_ranked = sorted([(staff_map.get(sid, f"业务员#{sid}"), amt) for sid, amt in staff_sales.items()],
                          key=lambda x: x[1], reverse=True)
    max_staff_sale = staff_ranked[0][1] if staff_ranked else 1

    return render_template("admin_report.html",
        total_revenue=total_revenue, total_bottles=total_bottles,
        today_revenue=today_revenue, week_revenue=week_revenue, month_revenue=month_revenue,
        receivable=receivable,
        ranked=ranked, max_sale=max_sale, sales_count=len(rev_sales),
        staff_ranked=staff_ranked, max_staff_sale=max_staff_sale)


# ===========================================================================
# 库存台账 / 盘点 / 入库 / 毛利报表（P0-1 ~ P0-12）
#
# ⛔ K14：本组 4 个页面**只对老板开放**。业务员能看到进价就等于能看到毛利，
#    这在渠道生意里是红线；所以这里一律硬卡 session["admin"]，
#    不复用 `_sale_draft_role()` 那种「老板或业务员」的宽松判定。
# ===========================================================================

def _int_arg(name, default=None):
    """从 query / form 里取一个整数参数。

    ★ 空串与非法值都回落到 ``default``，但 ``"0"`` 必须原样解析成 ``0`` ——
    ``wine_index=0`` 是合法下标，用 `if not raw` 判空会把第一款酒过滤掉。

    Args:
        name: 参数名。
        default: 缺省值。

    Returns:
        int | None: 解析结果。
    """
    raw = (request.values.get(name) or "").strip()
    if raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _wine_options(wines):
    """构造「选择酒品」下拉框数据源（在售酒品）。

    ★ 必须显式带出真实下标 ``idx``（K13 / T4）：这里过滤掉了已下架酒品，
    模板若再用 ``loop.index0`` 就会指向过滤后的位置，盘点 / 入库直接打到别的酒上。

    Args:
        wines: 全量酒品列表。

    Returns:
        list[dict]: ``[{"idx", "name", "stock", "safety_stock", "status", "box_qty", "w"}]``；
            ``w`` 是原始酒品 dict，供模板取价格 / 香型等展示字段。
            ``box_qty`` 是每箱瓶数（无整箱装时退化为 1，便于前端按箱录入换算）。
    """
    opts = []
    for i, w in enumerate(wines):
        if w.get("deleted"):
            continue
        bq = int(w.get("box_qty", 1) or 1)
        if bq < 1:
            bq = 1
        opts.append({
            "idx": i,
            "name": w.get("name", ""),
            "stock": int(w.get("stock", 0) or 0),
            "safety_stock": int(w.get("safety_stock", 0) or 0),
            "status": stock_status(w.get("stock", 0), w.get("safety_stock", 0)),
            "box_qty": bq,
            "w": w,
        })
    return opts


#: 库存三态 → 展示层**色标 key**。
#: ★ 唯一来源是 ``store.stock_status()``：绝不在路由 / 模板里第二次手写
#:   ``stock <= safety_stock`` 这类阈值判断 —— 口径只要漂移一次，就会出现
#:   「健康度卡说 1 款预警、明细表却标成绿色」的自相矛盾，那张表老板就再也不信了。
#: ⛔ value 刻意用英文 key 而非中文状态词：它只用来选 CSS 类，不进人眼。
STOCK_LEVELS = {"缺货": "out", "预警": "warn", "正常": "safe"}

#: 明细表排序权重：越紧张越靠前（断货 → 低于安全线 → 高于安全线）。
#: ⛔ 未识别状态（``""``）刻意排在**最前**而非垫底：万一 stock_status 日后新增枚举
#:   而这里漏加映射，它会顶到表头被一眼看见，而不是无色无声地沉在表尾。
_STOCK_LEVEL_ORDER = {"": -1, "out": 0, "warn": 1, "safe": 2}


def _wine_stock_rows(wines):
    """构造「在售酒品库存明细表」数据源（库存页区块B）。

    ⛔ 只下发色标 key（``out`` / ``warn`` / ``safe``），**不下发中文状态词**：
    产品要求这张表「用颜色说话，不用话术下结论」（不出现充足 / 正常 / 预警 / 缺货）。
    row dict 里压根没有那个字段，模板也就无从渲染 —— 从物理上杜绝话术回潮，
    而不是靠一句注释提醒后人别写。

    ★ 在售口径（``deleted`` 为假）与 ``_stock_overview`` / ``low_stock_wines()``
    完全一致，三处数字天然对得上，不会出现「统计说 4 款、明细列 5 行」。

    Args:
        wines: ``load_data()`` 全量酒品（含已下架，本函数内部过滤）。

    Returns:
        list[dict]: ``[{"index", "name", "aroma", "stock", "safety_stock", "level"}]``。
            排序为「断货 → 低于安全线 → 安全」，同档内库存升序、再按酒名兜底，
            让老板一眼看到最该补货的酒；``index`` 是**真实下标**，可直接拼入库链接。
    """
    rows = []
    for i, w in enumerate(wines):
        if w.get("deleted"):
            continue                       # 在售口径：与区块A 统计、低库存看板一致
        stock = int(w.get("stock", 0) or 0)
        safety = int(w.get("safety_stock", 0) or 0)
        rows.append({
            # ★ 用 enumerate 的真实下标，不能让模板用 loop.index0：这里过滤掉了下架酒品
            "index": i,
            "name": w.get("name", ""),
            # 空香型归一为「未分类」，与香型分布表的分桶写法保持同一套规则
            "aroma": (w.get("aroma") or "").strip() or "未分类",
            "stock": stock,
            "safety_stock": safety,
            # ⛔ 未识别状态兜底成 ""（不着色），**绝不兜底成 "safe"**：
            #    把不认识的状态刷成绿色，等于替系统对老板说了句「这瓶酒没事」，
            #    而我们其实并不知道。不着色 = 不下结论，比乐观撒谎安全得多。
            "level": STOCK_LEVELS.get(stock_status(stock, safety), ""),
        })
    rows.sort(key=lambda r: (_STOCK_LEVEL_ORDER.get(r["level"], -1),
                             r["stock"], r["name"]))
    return rows


# ---------------------------------------------------------------------------
# 库存统计聚合内核（增量：数量统计 + 出入库管理）
#
# ★ 全部是纯函数，无副作用、不写库、可脱离 Flask 单测，风格与 `_profit_agg` 对齐。
# ★ 为什么聚合留在路由层而不下沉 store：
#   「入库类 / 出库类 / 调整类」是**展示层归并口径**，store 不认识也不该认识它；
#   下沉意味着 json / db 双后端各实现一遍 + 双端等价性断言加用例，为一个展示聚合
#   付出双倍实现与回归成本，收益为零。流水量级在千条内，Python 单遍 O(n) < 1ms。
#   逃生门：日后流水过万，只需换掉 `_inout_summary` 的实现，返回结构与模板契约不变。
# ---------------------------------------------------------------------------

#: 流水明细展示上限。⛔ 汇总恒吃全量，只有明细受此限制（截断提示据此判定）。
DETAIL_LIMIT = 300

#: 出入库三类归并表（展示层约定，**不新增 store 枚举**）。
#: 顺序即页面展示顺序；三组并集必须 == CHANGE_TYPES（见下方启动自检）。
INOUT_GROUPS = (
    {"key": "in", "label": "入库类", "icon": "⬆",
     "types": ("purchase_in", "return_in")},
    # ★ 出库类**直接引用 store.OUT_TYPES**，不复写字面量：store 改了这里自动跟随。
    {"key": "out", "label": "出库类", "icon": "⬇",
     "types": OUT_TYPES},
    {"key": "adj", "label": "调整类", "icon": "⚖",
     "types": ("stocktake", "edit_adjust")},
)

#: ``change_type → 归类 key``。由 INOUT_GROUPS **反查生成**，杜绝两处不一致。
TYPE_DIR = {t: g["key"] for g in INOUT_GROUPS for t in g["types"]}

#: mode 参数的合法值域（同样由 INOUT_GROUPS 派生，`""` 表示「全部」）。
INOUT_MODE_KEYS = tuple(g["key"] for g in INOUT_GROUPS)

#: 时间预设。``""``（自定义日期）刻意不在此表内。
PERIOD_PRESETS = (
    {"key": "7d", "label": "近7天", "days": 7},
    {"key": "30d", "label": "近30天", "days": 30},
    {"key": "month", "label": "本月", "days": None},
    {"key": "all", "label": "全部", "days": None},
)

# ★ 启动自检：若 store 日后新增了变动类型而 INOUT_GROUPS 漏加，该类型会在汇总表里
#   **静默消失**（老板看到的是一张少了一类的账）。宁可启动即炸，也不给静默失真。
assert set(TYPE_DIR) == set(CHANGE_TYPES), (
    "INOUT_GROUPS 与 store.CHANGE_TYPES 不一致，差集：%s"
    % (sorted(set(TYPE_DIR) ^ set(CHANGE_TYPES)),))


def _stock_overview(wines, low):
    """库存全局快照统计（概览卡 + 健康度 + 香型分布）。

    ⛔ 本函数算的是「当前时点的实际库存」，与时间筛选**无关**，
    故签名刻意**不收** ``date_from`` / ``date_to`` —— 从函数签名上物理杜绝
    「把全局快照按时间过滤」这种把快照算成期间量的误用。

    ⛔ 健康度**只从 ``low`` 计数**，绝不用 ``stock_status()`` 重算全量：
    重算看似等价，但只要 ``low_stock_wines()`` 的后端实现与 ``stock_status()``
    有任何细微差异（如 ``safety_stock`` 缺省处理），就会出现「健康度说预警 5 款、
    下面预警表列了 6 行」的自相矛盾。以 ``low`` 为唯一真相源，两处才恒等。

    ⛔ 库存价值只认进价 ``cost_price``，且唯一入口是 ``snapshot_cost_unit()``
    （``<=0`` 返回 None = 成本待补）。绝不用售价兜底、绝不把缺失成本当 0 ——
    那会让老板看到一个虚低却煞有介事的资金占用数字，假数据比没数据更危险。

    Args:
        wines: ``load_data()`` 全量酒品（含已下架，本函数内部过滤）。
        low: ``low_stock_wines()`` 结果，**仅**用于健康度计数。

    Returns:
        dict: ``{"wine_count", "total_bottles", "total_value",
            "pending_cost_count", "pending_cost_bottles",
            "health": {"out", "warn", "normal", "low_total"},
            "category_rows": [{"category", "wine_count", "bottles", "value", "pct"}]}``
    """
    wine_count = 0
    total_bottles = 0
    total_value = 0
    pending_cost_count = 0
    pending_cost_bottles = 0
    cat_map = {}

    for w in wines:
        if w.get("deleted"):
            continue                       # Q7：统计区只算在售，与 low_stock_wines 口径一致
        wine_count += 1
        stock = int(w.get("stock", 0) or 0)
        total_bottles += stock             # ★ 缺成本者瓶数照常计入，只是不计入价值

        cost_unit = snapshot_cost_unit(w.get("cost_price"))
        if cost_unit is None:
            pending_cost_count += 1
            pending_cost_bottles += stock
            value = 0
        else:
            value = cost_total_of(cost_unit, stock)
        total_value += value

        # ★ 按「品类」分桶（替代原香型分布）；空品类归「未分类」
        cat = (w.get("category") or "").strip() or "未分类"
        row = cat_map.get(cat)
        if row is None:
            # ★ 只收录确实存在在售酒品的品类；「未分类」桶不凭空造 0 行
            row = {"category": cat, "wine_count": 0, "bottles": 0,
                   "value": 0, "pct": 0.0}
            cat_map[cat] = row
        row["wine_count"] += 1
        row["bottles"] += stock
        row["value"] += value

    # 排序：瓶数降序；「未分类」恒置末位（无论瓶数多少），避免插在中间干扰阅读
    category_rows = sorted(cat_map.values(),
                           key=lambda r: (r["category"] == "未分类", -r["bottles"], r["category"]))
    if total_bottles > 0:                  # ★ 防除零：空库时 pct 全部保持 0.0
        for r in category_rows:
            r["pct"] = round(r["bottles"] * 100.0 / total_bottles, 1)

    out_cnt = 0
    warn_cnt = 0
    for r in low:
        if r.get("status") == "缺货":
            out_cnt += 1
        else:
            warn_cnt += 1

    return {
        "wine_count": wine_count,
        "total_bottles": total_bottles,
        "total_value": total_value,
        "pending_cost_count": pending_cost_count,
        "pending_cost_bottles": pending_cost_bottles,
        # ⛔ normal 不做 max(0, ...) 兜底：算出负数说明 low 里混进了下架酒品
        #    （store 层 bug），应当暴露而不是用兜底掩盖。
        "health": {"out": out_cnt, "warn": warn_cnt,
                   "normal": wine_count - out_cnt - warn_cnt,
                   "low_total": len(low)},
        "category_rows": category_rows,
    }


def _inout_summary(logs):
    """出入库汇总：按**每条记录 ``qty_change`` 的正负**拆 up / down，账恒平。

    ★ 关键设计：不按「类型归类决定方向」，而是每条记录按自己的符号入桶。
    假如库里出现一条 ``order_out`` 却 ``qty_change=+5`` 的脏记录，
    「按类型定方向 + abs()」的写法会把它算成出库 5 瓶，净变动却是 +5，
    **账直接不平且没人发现**；本写法会把它记进出库类的 up 桶，净变动依旧对得上，
    异常还能被看见。同时天然保证 ``stocktake`` 盘亏（负数）不可能被算成进货。

    Args:
        logs: 已完成全部筛选（酒品 / 类型 / 日期 / 分类）的**全量**流水列表。
            ⛔ 绝不可传入被 ``DETAIL_LIMIT`` 截断的明细列表 —— 超过 300 条后
            统计会静默少算，而页面上看不出任何异常。

    Returns:
        dict: ``{"groups", "in_count", "in_bottles", "out_count", "out_bottles",
            "adj_count", "adj_up_bottles", "adj_down_bottles", "adj_net",
            "net_change", "total_count"}``；``net_change`` 恒 == ``Σ qty_change``。
    """
    # ★ 预建全部 7 种类型的行（全 0），不用「遇到才建桶」：
    #   否则本期无记录的类型会整行消失，老板会以为那类业务没配置。
    groups = []
    row_by_type = {}
    for g in INOUT_GROUPS:
        rows = []
        for t in g["types"]:               # 组内行序固定 = 声明序，刷新不跳动
            row = {"type": t, "label": CHANGE_TYPE_LABELS.get(t, t), "dir": g["key"],
                   "count": 0, "up_count": 0, "up_bottles": 0,
                   "down_count": 0, "down_bottles": 0, "net": 0}
            rows.append(row)
            row_by_type[t] = row
        groups.append({"key": g["key"], "label": g["label"], "icon": g["icon"],
                       "rows": rows, "count": 0, "up_bottles": 0, "down_bottles": 0})
    group_by_key = {g["key"]: g for g in groups}

    net_check = 0        # 独立累加的 Σ qty_change，用于返回前的账平自检
    unknown_net = 0      # 未知类型（脏数据）的净额，不归组但必须进净变动
    total_count = 0

    for log in logs:
        total_count += 1
        try:
            qty = int(log.get("qty_change") or 0)
        except (TypeError, ValueError):
            qty = 0
        net_check += qty

        row = row_by_type.get(log.get("change_type"))
        if row is None:
            # 未知 change_type：计入 total_count 与 net_change，但不归入任何组。
            # 净变动必须含全部记录才能与流水对得上；同时不能凭空捏造一个归类。
            unknown_net += qty
            continue

        grp = group_by_key[row["dir"]]
        row["count"] += 1
        grp["count"] += 1
        row["net"] += qty
        if qty > 0:
            row["up_count"] += 1
            row["up_bottles"] += qty
            grp["up_bottles"] += qty
        elif qty < 0:
            row["down_count"] += 1
            row["down_bottles"] += -qty
            grp["down_bottles"] += -qty
        # qty == 0 只计笔数（理论上不存在，防御性保留，不影响账）

    in_g = group_by_key["in"]
    out_g = group_by_key["out"]
    adj_g = group_by_key["adj"]

    # ★ 账平自检：桶里累加出来的净额必须等于逐条相加的 Σ qty_change。
    #   这是「入库 − 出库 + 调整增 − 调整减 == 净变动」的机器化保障。
    bucket_net = sum(g["up_bottles"] - g["down_bottles"] for g in groups) + unknown_net
    assert bucket_net == net_check, (
        "出入库汇总账不平：桶净额 %d != Σqty_change %d" % (bucket_net, net_check))

    return {
        "groups": groups,
        "in_count": in_g["count"], "in_bottles": in_g["up_bottles"],
        "out_count": out_g["count"], "out_bottles": out_g["down_bottles"],
        "adj_count": adj_g["count"],
        "adj_up_bottles": adj_g["up_bottles"],
        "adj_down_bottles": adj_g["down_bottles"],
        "adj_net": adj_g["up_bottles"] - adj_g["down_bottles"],
        "net_change": net_check,
        "total_count": total_count,
    }


def _resolve_period(preset, date_from, date_to):
    """裁决「本期」的时间范围（默认近 30 天）。

    优先级（★ 顺序不可颠倒）：
      1) 用户显式填了 ``date_from`` 或 ``date_to`` → 完全尊重用户，preset 置空（自定义态）
      2) ``preset`` 命中预设 → 按预设算 from / to
      3) 两者皆空（首次进页面）→ 默认 ``"30d"``

    ★ 「近 N 天」取 ``今天-(N-1)``：含今天在内共 N 个自然日，语义自洽
    （``今天-N`` 实为 N+1 天）。

    ⚠️ 默认改成近 30 天后，「重置」回到的是近 30 天而非全部历史 —— 这不是 bug，
    是默认口径的必然结果；化解方式是区块C 标题恒明示 ``period_label``，
    且「全部」按钮常驻可见。

    Args:
        preset: 预设 key，见 PERIOD_PRESETS；非法或空则走兜底。
        date_from: 用户手填起始日 ``"YYYY-MM-DD"``，可空。
        date_to: 用户手填结束日 ``"YYYY-MM-DD"``，可空。

    Returns:
        tuple[str, str, str, str]: ``(date_from, date_to, preset, period_label)``。
    """
    d_from = (date_from or "").strip()
    d_to = (date_to or "").strip()
    key = (preset or "").strip()

    # ① 手填日期优先：用户的显式输入不该被任何预设覆盖
    if d_from or d_to:
        if d_from and d_to:
            label = "%s ~ %s" % (d_from, d_to)
        elif d_from:
            label = "%s 起" % d_from
        else:
            label = "截至 %s" % d_to
        return d_from, d_to, "", label

    # ②③ 预设命中则用预设，否则兜底近 30 天
    presets = {p["key"]: p for p in PERIOD_PRESETS}
    if key not in presets:
        key = "30d"

    today = datetime.now()
    if key == "all":
        return "", "", "all", "全部历史"
    if key == "month":
        return (today.replace(day=1).strftime("%Y-%m-%d"),
                today.strftime("%Y-%m-%d"), "month", "本月")

    days = presets[key]["days"]
    start = today - timedelta(days=days - 1)
    return (start.strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d"),
            key, "近 %d 天" % days)


def _build_qs_links(base_args, key, options, current=None, base_path="/admin/inventory"):
    """为按钮组生成「保留其它筛选、只改 ``key``」的 URL 列表（模板零字符串拼接）。

    ⚠️ 切换 ``preset`` 时**必须同时清空** ``date_from`` / ``date_to``：
    否则用户手填过日期再点「近7天」，旧日期还挂在 URL 上会与预设打架
    （``_resolve_period`` 的优先级① 会让旧日期直接吃掉预设）。
    切换 ``mode`` 则**必须保留**全部其它参数。

    Args:
        base_args: 当前有效筛选参数 dict（调用方需先剔除空值键）。
        key: 本组要覆写的参数名，如 ``"mode"`` / ``"preset"``。
        options: ``[{"key", "label", "icon"(可选)}]``，``key == ""`` 表示「不带该参数」。
        current: 选中态比对值；缺省取 ``base_args[key]``。
            ★ 非法 ``mode`` 时传入**原始值**，四个按钮就会全部不选中，
            用户一眼能看出参数没生效（回退「全部」却假装选中才是欺骗）。
        base_path: 目标路径。

    Returns:
        list[dict]: ``[{"key", "label", "icon", "url", "on"}]``。
    """
    cur = base_args.get(key, "") if current is None else current
    links = []
    for opt in options:
        val = opt.get("key", "")
        args = dict(base_args)
        if val:
            args[key] = val
        else:
            args.pop(key, None)
        if key == "preset":
            args.pop("date_from", None)
            args.pop("date_to", None)
        pairs = [(k, v) for k, v in args.items() if v not in (None, "")]
        qs = urlencode(pairs)
        links.append({
            "key": val,
            "label": opt.get("label", val),
            "icon": opt.get("icon", ""),
            "url": base_path + ("?" + qs if qs else ""),
            "on": cur == val,
        })
    return links


def _in_mode(change_type, mode):
    """判定一条流水是否属于分类 ``mode``（``""`` = 全部，恒 True）。

    ★ mode 是路由层的展示归并概念，store 不认识它，故只能在 Python 层后过滤。
    与 ``change_type`` 是 **AND（交集）** 语义：
    ``?change_type=purchase_in&mode=out`` 必须返回空列表，
    ⛔ 禁止任何「取其一 / 择优降级」的写法 —— 那会让两个筛选器互相吞掉，
    用户以为叠加了其实没有。

    Args:
        change_type: 流水的变动类型。
        mode: ``""`` / ``"in"`` / ``"out"`` / ``"adj"``。

    Returns:
        bool: 是否保留该条流水。
    """
    if not mode:
        return True
    return TYPE_DIR.get(change_type) == mode


@app.route("/admin/inventory")
def admin_inventory():
    """库存台账：库存统计区（A）+ 低库存看板（B）+ 出入库管理区（C）+ 变动流水（D）。

    ★ 口径分界（UI 上也必须标注，防止老板把两者相加）：
    A 区是**当前库存快照**，不受时间筛选影响；C / D 区是**本期流水**，受时间筛选影响。
    """
    if not session.get("admin"):
        return redirect("/admin/login")
    wines = load_data()

    f_wine_index = _int_arg("wine_index")
    f_change_type = (request.args.get("change_type") or "").strip()
    # ★ mode 是纯展示层分组（store 不认识），非法值回退「全部」并让四个按钮均不选中；
    #   这与下面 change_type 的「非法原样透传」刻意不同：change_type 是领域枚举，
    #   用户指定了一个不存在的类型，返回空才诚实；mode 打错参数返回空页会让人以为系统坏了。
    raw_mode = (request.args.get("mode") or "").strip()
    f_mode = raw_mode if raw_mode in INOUT_MODE_KEYS else ""
    raw_date_from = (request.args.get("date_from") or "").strip()
    raw_date_to = (request.args.get("date_to") or "").strip()
    f_date_from, f_date_to, f_preset, period_label = _resolve_period(
        request.args.get("preset"), raw_date_from, raw_date_to)

    # —— 区块A：当前库存快照（★ 全程不碰任何日期参数）——
    # ★ low_stock_wines() 只调一次：它是健康度卡（缺货 / 预警 / 安全）的唯一真相源。
    #   ⚠️ 区块B 改版成「全量在售明细」后已不再消费 low，但**绝不能顺手删掉这次调用** ——
    #   删了健康度就得改用 stock_status 重算，那正是 _stock_overview 文档里
    #   明令禁止的「两套口径互相打架」。low 仍随 context 下发，留给后续区块复用。
    low = low_stock_wines()
    ov = _stock_overview(wines, low)
    # —— 区块B：在售酒品库存明细 ——
    # ★ 复用**同一份** wines 快照（不再 load_data() 第二次）：区块A 与区块B
    #   由此物理同源，杜绝两次读取之间库存被改动导致的「统计与明细打架」。
    wine_rows = _wine_stock_rows(wines)

    # —— 区块C / D：本期流水 ——
    # ★ 非法 change_type 原样透给 store 层裁决（它返回 []），这里绝不擅自改写成 ""，
    #   否则「筛了个不存在的类型」会退化成「不筛」，用户以为查到空其实看到了全部。
    # ★ 只查一次且 limit=None：汇总吃全量、明细吃切片，二者同源。
    #   store 是「先按 date DESC,id DESC 排序再截断」，故切片 ≡ 再查一次 limit=300，
    #   但少一次往返、且从物理上消灭「两次查询之间库存被人改动」的竞态。
    logs_raw = list_inventory_logs(wine_index=f_wine_index,
                                   change_type=f_change_type or None,
                                   date_from=f_date_from or None,
                                   date_to=f_date_to or None,
                                   limit=None)
    logs_scope = [x for x in logs_raw if _in_mode(x.get("change_type"), f_mode)]

    inout = _inout_summary(logs_scope)          # ⛔ 吃全量，绝不吃 logs[:300]
    total_count = len(logs_scope)
    logs = logs_scope[:DETAIL_LIMIT]
    shown_count = len(logs)
    truncated = total_count > DETAIL_LIMIT

    # —— 按钮组 URL：模板零逻辑 ——
    # ★ 这里放的是**用户原始**的 date_from/date_to（不是预设算出来的），
    #   否则点一下分类按钮，算出来的日期会跟着跑进 URL，下次请求就被判成
    #   「手填日期」态，preset 选中态凭空丢失。
    base_args = {
        "wine_index": "" if f_wine_index is None else str(f_wine_index),
        "change_type": f_change_type,
        "date_from": raw_date_from,
        "date_to": raw_date_to,
        "mode": f_mode,
        "preset": f_preset,
    }
    base_args = {k: v for k, v in base_args.items() if v != ""}
    mode_options = [{"key": "", "label": "全部", "icon": ""}] + [
        {"key": g["key"], "label": g["label"], "icon": g["icon"]} for g in INOUT_GROUPS]
    mode_links = _build_qs_links(base_args, "mode", mode_options, current=raw_mode)
    preset_links = _build_qs_links(base_args, "preset", PERIOD_PRESETS, current=f_preset)

    return render_template("admin_inventory.html",
        logs=logs, low=low, wine_rows=wine_rows, wine_opts=_wine_options(wines),
        labels=CHANGE_TYPE_LABELS, change_types=CHANGE_TYPES,
        f_wine_index=f_wine_index, f_change_type=f_change_type,
        f_date_from=f_date_from, f_date_to=f_date_to,
        # —— 以下为增量新增 ——
        ov=ov, inout=inout, f_mode=f_mode, f_preset=f_preset,
        mode_links=mode_links, preset_links=preset_links, period_label=period_label,
        total_count=total_count, shown_count=shown_count, truncated=truncated,
        type_dir=TYPE_DIR, detail_limit=DETAIL_LIMIT,
        # ★ 归类 → 图标同样由 INOUT_GROUPS 派生下发，避免模板里复写第二份映射
        dir_icons={g["key"]: g["icon"] for g in INOUT_GROUPS})


@app.route("/admin/stocktake", methods=["GET", "POST"])
def admin_stocktake():
    """库存盘点（P0-3）：账面库存改成实盘数，差异记 ``stocktake`` 流水。

    ⛔ 盘点是库存事实修正，不是销售行为：全程不碰 sales、不影响营收与毛利。
    盘平（实盘 == 账面）时 store 层返回 ``changed=False`` 且不写流水（U3）。
    """
    if not session.get("admin"):
        return redirect("/admin/login")
    msg = ""
    err = ""
    if request.method == "POST":
        index = _int_arg("wine_index")
        actual = _int_arg("actual")
        reason = (request.form.get("reason") or "").strip()
        if index is None or actual is None:
            err = "请选择酒品并填写实盘数量"
        else:
            try:
                res = stocktake(index, actual, reason, "admin", "老板")
            except BizError as e:
                err = e.message
            else:
                if res is False:
                    err = "酒品不存在"
                elif not res["changed"]:
                    msg = "%s 账实相符（%d 瓶），未产生调整" % (res["wine_name"], res["stock_after"])
                else:
                    msg = "%s 盘点完成：%d → %d 瓶（%+d）" % (
                        res["wine_name"], res["stock_before"], res["stock_after"], res["qty_change"])
    # ★ 必须在处理完 POST 之后再取数：否则页面还显示盘点前的旧库存
    return render_template("admin_stocktake.html",
        wine_opts=_wine_options(load_data()), msg=msg, err=err)


@app.route("/admin/stockin", methods=["GET", "POST"])
def admin_stockin():
    """手动入库（P0-4）：库存 ``+qty`` 并记 ``purchase_in`` 流水。

    ⛔ K9：本次进价 ``unit_cost`` **只留档进流水，绝不回写酒品的 cost_price**。
    否则一次高价补货就会把历史已售流水的成本口径带偏。
    """
    if not session.get("admin"):
        return redirect("/admin/login")
    msg = ""
    err = ""
    if request.method == "POST":
        index = _int_arg("wine_index")
        qty = _int_arg("qty")
        unit_cost = _int_arg("unit_cost")      # 留空 = None，不等于 0
        reason = (request.form.get("reason") or "").strip()
        mode = (request.form.get("mode") or "瓶").strip()
        if index is None or qty is None:
            err = "请选择酒品并填写入库数量"
        else:
            # ★ 按箱录入时，按该酒「每箱瓶数」折算成瓶数再入库（审计口径始终是瓶）
            box_qty = 1
            if mode == "箱":
                try:
                    box_qty = int(load_data()[index].get("box_qty", 1) or 1)
                except (TypeError, ValueError, IndexError):
                    box_qty = 1
                if box_qty < 1:
                    box_qty = 1
                qty = qty * box_qty
            try:
                res = stock_in(index, qty, unit_cost, reason, "admin", "老板")
            except BizError as e:
                err = e.message
            else:
                if res is False:
                    err = "酒品不存在"
                else:
                    if mode == "箱":
                        msg = "%s 入库成功：%d → %d 瓶（+%d）【按 %d 箱 · 每箱 %d 瓶】" % (
                            res["wine_name"], res["stock_before"], res["stock_after"],
                            res["qty_change"], res["qty_change"] // box_qty, box_qty)
                    else:
                        msg = "%s 入库成功：%d → %d 瓶（+%d）" % (
                            res["wine_name"], res["stock_before"], res["stock_after"], res["qty_change"])
    return render_template("admin_stockin.html",
        wine_opts=_wine_options(load_data()), msg=msg, err=err)


@app.route("/admin/stockout", methods=["GET", "POST"])
def admin_stockout():
    """老板手动出库（P0-5）：库存 ``-qty`` 并记 ``manual_out`` 流水。

    ⛔ 手动出库是报损 / 内部领用 / 调拨等非销售出库，全程不碰 sales、不影响营收与毛利，
    与盘点、入库共用同一套审计口径。操作人恒为当前登录的老板。
    """
    if not session.get("admin"):
        return redirect("/admin/login")
    msg = ""
    err = ""
    if request.method == "POST":
        index = _int_arg("wine_index")
        qty = _int_arg("qty")
        reason = (request.form.get("reason") or "").strip()
        mode = (request.form.get("mode") or "瓶").strip()
        if index is None or qty is None:
            err = "请选择酒品并填写出库数量"
        else:
            # ★ 按箱录入时，按该酒「每箱瓶数」折算成瓶数再出库（审计口径始终是瓶）
            box_qty = 1
            if mode == "箱":
                try:
                    box_qty = int(load_data()[index].get("box_qty", 1) or 1)
                except (TypeError, ValueError, IndexError):
                    box_qty = 1
                if box_qty < 1:
                    box_qty = 1
                qty = qty * box_qty
            try:
                res = stock_out(index, qty, reason, "admin", "老板")
            except BizError as e:
                err = e.message
            else:
                if res is False:
                    err = "酒品不存在"
                else:
                    if mode == "箱":
                        msg = "%s 出库成功：%d → %d 瓶（-%d）【按 %d 箱 · 每箱 %d 瓶】" % (
                            res["wine_name"], res["stock_before"], res["stock_after"],
                            res["qty_change"], (-res["qty_change"]) // box_qty, box_qty)
                    else:
                        msg = "%s 出库成功：%d → %d 瓶（-%d）" % (
                            res["wine_name"], res["stock_before"], res["stock_after"], res["qty_change"])
    # ★ 必须在处理完 POST 之后再取数：否则页面还显示出库前的旧库存
    return render_template("admin_stockout.html",
        wine_opts=_wine_options(load_data()), msg=msg, err=err)


@app.route("/admin/set_stock", methods=["POST"])
def admin_set_stock():
    """库存编辑（管理端）：老板直接把某酒品库存改成目标数量，差异记 ``stocktake`` 流水。

    ⛔ 复用 ``store.stocktake``：设为目标值 + 写一条盘点流水，全程不碰 sales、不影响营收毛利。
    这是「编辑库存数量」的唯一写入入口，与盘点 / 入库共用同一套审计口径，避免再写一份改库存逻辑。
    成功 / 失败都 redirect 回库存台账（带 wine_index 预选 + msg/err 提示），老板改完停在原页面。
    """
    if not session.get("admin"):
        return redirect("/admin/login")
    index = _int_arg("wine_index")
    new_stock = _int_arg("new_stock")
    reason = (request.form.get("reason") or "").strip()
    safe_idx = index if index is not None else ""
    if index is None or new_stock is None:
        return redirect(url_for("admin_inventory", wine_index=safe_idx, err="请选择酒品并填写目标库存数量"))
    try:
        res = stocktake(index, new_stock, reason or "库存编辑", "admin", "老板")
    except BizError as e:
        return redirect(url_for("admin_inventory", wine_index=index, err=e.message))
    if res is False:
        return redirect(url_for("admin_inventory", wine_index=index, err="酒品不存在"))
    if not res["changed"]:
        msg = "%s 库存未变动（当前 %d 瓶）" % (res["wine_name"], res["stock_after"])
    else:
        msg = "%s 库存已更新：%d → %d 瓶" % (res["wine_name"], res["stock_before"], res["stock_after"])
    return redirect(url_for("admin_inventory", wine_index=index, msg=msg))


# ===========================================================================
# 营收确认口径（2026-08-11 修复）
#   严格收款口径：仅「钱真正到手(pay_status=已结清)」的销售计入营收。
#   - 待处理(未送达未付) / 已退货 / 赊账(已送达未结清) 一律不计入；
#   - 后台即时登记(order_id=None) 视为钱货两清，计入；
#   - 已退货订单(无论支付状态) 不计入，保证退货流水正负都剔除、营收不虚高。
# ===========================================================================

def _is_revenue_sale(s, order_map):
    """判断一条销售流水是否计入营收（严格收款口径）。

    Args:
        s: 销售流水 dict，含 ``order_id``。
        order_map: ``{order_id: order}``，用于反查订单送达 / 支付状态。
    Returns:
        bool: True = 计入营收。
    """
    oid = s.get("order_id")
    if oid is None:
        return True  # 后台即时登记：钱货两清，计入营收
    o = order_map.get(oid)
    if not o:
        return False
    if o.get("status") == "已退货":
        return False  # 已退货：无论支付状态都不计营收
    # 已送达(已配送) 或 线下登记(已完成) 且 钱已结清 才计入
    return o.get("status") in ("已配送", "已完成") and o.get("pay_status") == "已结清"


def _receivable_total(orders):
    """应收账款：已送达/已完成 但尾款未结清（赊账）的订单总额。"""
    return sum(int(o.get("total", 0) or 0) for o in orders
               if o.get("status") in ("已配送", "已完成") and o.get("pay_status") != "已结清")


def _profit_agg(sales, wines, date_from="", date_to=""):
    """把销售流水聚合成毛利视图（P0-11 / P0-12）。

    ⛔ **成本待补（``sale_cost`` 返回 None）的流水绝不按 0 计成本**，
    否则那部分营收会被当作 100% 毛利，把整体毛利率抬到失真
    （历史 149 条无快照流水正是这种情况）。它们单列进「待补桶」，
    只统计营收与条数，不参与毛利与毛利率的分子分母。

    ★ 日期过滤复用 ``dto.inventory_date_bounds``：``date`` 恒为 ``DT_FMT``
    定长格式，字典序 == 时间序，与库存台账的筛选口径逐字一致。

    Args:
        sales: 销售流水 dict 列表（含退货产生的负数行）。
        wines: 酒品列表，用于补全酒名。
        date_from: 起始日 ``"YYYY-MM-DD"``，闭区间；空串不过滤。
        date_to: 结束日 ``"YYYY-MM-DD"``，闭区间；空串不过滤。

    Returns:
        dict: ``{"total": dict, "rows": list[dict]}``，``rows`` 按毛利降序。
    """
    lo, hi = inventory_date_bounds(date_from, date_to)

    buckets = {}
    total = {"revenue": 0, "bottles": 0, "cost": 0, "profit": 0, "margin": None,
             "costed_revenue": 0, "pending_revenue": 0, "pending_count": 0,
             "sales_count": 0}

    def _bucket(idx):
        """取/建单品累加器（酒品可能已被删除，名字兜底成占位符）。"""
        if idx not in buckets:
            name = wines[idx].get("name", "") if 0 <= idx < len(wines) else "已删除酒品#%d" % idx
            buckets[idx] = {"wine_index": idx, "name": name, "revenue": 0,
                            "bottles": 0, "cost": 0, "profit": 0, "margin": None,
                            "costed_revenue": 0, "pending_revenue": 0, "pending_count": 0}
        return buckets[idx]

    for s in sales:
        d = s.get("date") or ""
        if lo and d < lo:
            continue
        if hi and d > hi:
            continue
        try:
            idx = int(s.get("wine_index"))
        except (TypeError, ValueError):
            continue

        b = _bucket(idx)
        revenue = int(s.get("total") or 0)
        bottles = int(s.get("quantity") or 0)
        cost = sale_cost(s)          # None = 成本待补，绝不当 0

        b["revenue"] += revenue
        b["bottles"] += bottles
        total["revenue"] += revenue
        total["bottles"] += bottles
        total["sales_count"] += 1

        if cost is None:
            b["pending_revenue"] += revenue
            b["pending_count"] += 1
            total["pending_revenue"] += revenue
            total["pending_count"] += 1
        else:
            b["cost"] += cost
            b["costed_revenue"] += revenue
            total["cost"] += cost
            total["costed_revenue"] += revenue

    for b in buckets.values():
        b["profit"] = b["costed_revenue"] - b["cost"]
        if b["costed_revenue"]:
            b["margin"] = round(b["profit"] * 100.0 / b["costed_revenue"], 1)
    total["profit"] = total["costed_revenue"] - total["cost"]
    if total["costed_revenue"]:
        total["margin"] = round(total["profit"] * 100.0 / total["costed_revenue"], 1)

    rows = sorted(buckets.values(), key=lambda r: r["profit"], reverse=True)
    return {"total": total, "rows": rows}


@app.route("/admin/profit")
def admin_profit():
    """毛利报表（P0-11 / P0-12）：按时间范围统计营收 / 成本 / 毛利 / 毛利率。"""
    if not session.get("admin"):
        return redirect("/admin/login")
    date_from = (request.args.get("date_from") or "").strip()
    date_to = (request.args.get("date_to") or "").strip()
    preset = (request.args.get("preset") or "").strip()

    now = datetime.now()
    if preset == "today":
        date_from = date_to = now.strftime("%Y-%m-%d")
    elif preset == "week":
        date_from = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
        date_to = now.strftime("%Y-%m-%d")
    elif preset == "month":
        date_from = now.strftime("%Y-%m-01")
        date_to = now.strftime("%Y-%m-%d")

    orders = load_orders()
    order_map = {o.get("order_id"): o for o in orders}
    rev_sales = [s for s in load_sales() if _is_revenue_sale(s, order_map)]
    agg = _profit_agg(rev_sales, load_data(), date_from, date_to)
    return render_template("admin_profit.html",
        total=agg["total"], rows=agg["rows"],
        date_from=date_from, date_to=date_to, preset=preset)


@app.route("/admin/wine/<int:index>/toggle", methods=["POST"])
def admin_toggle(index):
    if not session.get("admin"):
        return redirect("/admin/login")
    wines = load_data()
    if 0 <= index < len(wines):
        wines[index]["deleted"] = not wines[index].get("deleted", False)
        save_data(wines)
    return redirect("/admin/wines")

# ====== 员工管理 ======
@app.route("/admin/staff")
def admin_staff():
    if not session.get("admin"):
        return redirect("/admin/login")
    staff = load_staff()
    orders = load_orders()
    sales = load_sales()
    for s in staff:
        # 配送业绩
        s["total"] = sum(1 for o in orders if o.get("staff_id") == s["id"])
        s["done"] = sum(1 for o in orders if o.get("staff_id") == s["id"] and o["status"] == "已配送")
        # 销售业绩
        s["sales_amt"] = sum(x["total"] for x in sales if x.get("staff_id") == s["id"])
        s["sales_qty"] = sum(x["quantity"] for x in sales if x.get("staff_id") == s["id"])
    return render_template("admin_staff.html", staff=staff)

@app.route("/admin/staff/add", methods=["GET", "POST"])
def admin_staff_add():
    if not session.get("admin"):
        return redirect("/admin/login")
    if request.method == "POST":
        staff = load_staff()
        nid = max((s["id"] for s in staff), default=0) + 1
        uname, init_pw = _gen_staff_account(
            request.form["name"], [s.get("username", "") for s in staff])
        staff.append({
            "id": nid,
            "name": request.form["name"],
            "phone": request.form["phone"],
            "area": request.form["area"],
            "username": uname,
            "pw_hash": generate_password_hash(init_pw),
        })
        save_staff(staff)
        return redirect("/admin/staff")
    return render_template("admin_staff_edit.html", s=None)

@app.route("/admin/staff/<int:sid>/edit", methods=["GET", "POST"])
def admin_staff_edit(sid):
    if not session.get("admin"):
        return redirect("/admin/login")
    staff = load_staff()
    s = next((s for s in staff if s["id"] == sid), None)
    if not s:
        abort(404)
    if request.method == "POST":
        s["name"] = request.form["name"]
        s["phone"] = request.form["phone"]
        s["area"] = request.form["area"]
        # 停用账号只有老板明确勾选后才重新启用，避免普通资料编辑意外恢复登录权限。
        if not s.get("pw_hash") and request.form.get("reactivate") == "1":
            uname, init_pw = _gen_staff_account(
                s["name"], [x.get("username", "") for x in staff if x["id"] != sid])
            s["username"] = s.get("username") or uname
            s["pw_hash"] = generate_password_hash(init_pw)
        save_staff(staff)
        return redirect("/admin/staff")
    return render_template("admin_staff_edit.html", s=s)

@app.route("/admin/staff/<int:sid>/delete", methods=["POST"])
def admin_staff_delete(sid):
    if not session.get("admin"):
        return redirect("/admin/login")
    staff = load_staff()
    for s in staff:
        if s["id"] == sid:
            # 停用而非删除：保留历史订单、销售和库存操作的人员追溯。
            s["pw_hash"] = ""
            break
    save_staff(staff)
    return redirect("/admin/staff")

# 订单分配
@app.route("/admin/assign")
def admin_assign():
    return redirect("/admin/orders?t=pending")

@app.route("/admin/assign/<int:oid>", methods=["POST"])
def admin_assign_do(oid):
    if not session.get("admin"):
        return redirect("/admin/login")
    sid = request.form.get("sid", type=int)
    active_ids = {s.get("id") for s in load_staff() if s.get("pw_hash")}
    if sid is None or sid not in active_ids:
        return "业务员不存在或账号已停用", 400
    if not store.assign_order(oid, sid):
        abort(404)
    return redirect("/admin/orders?t=pending")

@app.route("/admin/login_style")
def admin_login_page():
    """Keep old bookmarks working without maintaining a second login UI."""
    return redirect("/admin" if session.get("admin") else "/admin/login", code=301)

# 挂上存储层事务边界：DB 模式下「一个 HTTP 请求 = 一个事务 + 全局锁」，
# 保证路由的读-改-写（load 完再 save）在并发下不丢更新；JSON 模式为空操作。
store.init_app(app)

if __name__ == "__main__":
    import os
    # 生产部署（start.sh 会 export DEPLOY_GUARD=1）时先做弱口令/默认密钥体检，
    # 不通过直接抛 RuntimeError 拒绝启动；本机开发不带该变量，静默跳过。
    if os.environ.get("DEPLOY_GUARD") == "1":
        config.assert_production_safe()
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug, use_reloader=debug)
