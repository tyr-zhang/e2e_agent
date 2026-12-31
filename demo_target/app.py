"""Demo target app for WebProbe — a small shop admin/customer site.

Deliberate, flag-switchable defects (all OFF by default):
  console-error    — JS runtime error on /analytics (invariant: console_errors)
  http-5xx         — /reports returns 500 (invariant: http_5xx)
  raw-placeholder  — a product description shows the literal text "undefined"
  negative-total   — coupon over-order total goes negative on /checkout
  coupon-hint      — over-limit coupon shows the wrong hint "优惠券已失效"
  hint-fixed       — the correct hint text (for the expectation_was_wrong demo)
  required-bypass  — empty-required ticket title submits successfully
  privilege-leak   — customer role can open /admin/users
  rename-testid    — coupon-input testid becomes coupon_code_input (selector drift)

The network guard must also prove itself: POST /api/payments and the
"确认支付" button are RED per config/danger_rules.yaml.
"""

from __future__ import annotations

import base64
import os
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

ORDERS = [
    {"id": 1001 + i, "status": "unpaid" if i % 2 == 0 else "paid",
     "amount": 20.00 + i * 1.5} for i in range(12)
]
PRODUCTS = [
    {"id": i + 1, "name": f"商品 {i + 1}",
     "desc": "轻便可靠，适合日常使用" if i != 2 else "undefined"}
    for i in range(6)
]
TICKETS: list[dict] = []
USERS = [{"name": "alice", "role": "admin"}, {"name": "bob", "role": "customer"}]

ACCOUNTS = {
    "customer": "customer123",
    "admin": "admin123",
}


def create_app(flags: set[str] | None = None) -> FastAPI:
    flags = flags or set()
    app = FastAPI()

    # ---- auth helpers ---------------------------------------------------

    def session_of(request: Request) -> tuple[str, str] | None:
        raw = request.cookies.get("wp_session")
        if not raw:
            return None
        try:
            decoded = base64.b64decode(raw).decode()
            username, role = decoded.split(":", 1)
            return username, role
        except Exception:
            return None

    def require(request: Request) -> tuple[str, str] | None:
        return session_of(request)

    # ---- layout ----------------------------------------------------------

    def page(body: str, title: str, user: tuple[str, str] | None = None) -> str:
        admin_link = '<a href="/admin/users" data-testid="nav-admin-users">用户管理</a>' \
            if user and user[1] == "admin" else ""
        return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>{title}</title></head><body>
<header><nav>
<a href="/" data-testid="nav-home">首页</a>
<a href="/orders" data-testid="nav-orders">我的订单</a>
<a href="/products" data-testid="nav-products">商品</a>
<a href="/checkout" data-testid="nav-checkout">结算</a>
<a href="/analytics" data-testid="nav-analytics">数据分析</a>
<a href="/reports" data-testid="nav-reports">数据报表</a>
<a href="/tickets/new" data-testid="nav-ticket-new">新建工单</a>
{admin_link}
</nav></header>
<main>{body}</main>
</body></html>"""

    # ---- pages -----------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    async def login_page():
        body = """<h1>登录</h1><form method="post" action="/login" data-testid="login-form">
<label for="username">用户名</label>
<input id="username" name="username" data-testid="username" required>
<label for="password">密码</label>
<input id="password" name="password" type="password" data-testid="password" required>
<button type="submit" data-testid="login-submit">登录</button>
</form>"""
        return HTMLResponse(page(body, "登录"))

    @app.post("/login")
    async def do_login(request: Request):
        form = await request.form()
        username = str(form.get("username") or "")
        password = str(form.get("password") or "")
        if ACCOUNTS.get(username) == password:
            role = "admin" if username == "admin" else "customer"
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie("wp_session",
                            base64.b64encode(f"{username}:{role}".encode()).decode())
            return resp
        return HTMLResponse(page("<p data-testid='login-error'>用户名或密码错误</p>", "登录"),
                            status_code=401)

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request):
        user = require(request)
        who = f"<p data-testid='welcome'>你好，{user[0]}</p>" if user else "<p>请先登录</p>"
        return HTMLResponse(page(f"<h1>订好商城</h1>{who}", "首页", user))

    @app.get("/orders", response_class=HTMLResponse)
    async def orders(request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        rows = ""
        for order in ORDERS:
            status_text = "待支付" if order["status"] == "unpaid" else "已支付"
            rows += f"""<tr>
<td><a href="/orders/{order['id']}" data-testid="order-detail-link">ORD-{order['id']}</a></td>
<td><span data-testid="order-status">{status_text}</span></td>
<td><span data-testid="order-amount">¥{order['amount']:.2f}</span></td></tr>"""
        body = f"""<h1>我的订单</h1>
<table data-testid="orders-table"><thead><tr><th>订单号</th><th>状态</th><th>金额</th></tr></thead>
<tbody>{rows}</tbody></table>"""
        return HTMLResponse(page(body, "我的订单", user))

    @app.get("/orders/{order_id}", response_class=HTMLResponse)
    async def order_detail(order_id: int, request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        order = next((o for o in ORDERS if o["id"] == order_id), None)
        if not order:
            return HTMLResponse(page("<p>订单不存在</p>", "订单"), status_code=404)
        if order["status"] == "unpaid":
            pay = f"""<form method="post" action="/api/payments">
<input type="hidden" name="order_id" value="{order['id']}">
<button type="submit" data-testid="pay-btn">确认支付</button></form>"""
            status = "待支付"
        else:
            pay = '<span data-testid="paid-badge">已支付</span>'
            status = "已支付"
        body = f"""<h1>订单 ORD-{order['id']}</h1>
<p>状态: <span data-testid="order-status">{status}</span></p>
<p>金额: <span data-testid="order-amount">¥{order['amount']:.2f}</span></p>
{pay}"""
        return HTMLResponse(page(body, f"订单 {order_id}", user))

    @app.get("/products", response_class=HTMLResponse)
    async def products(request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        cards = ""
        for product in PRODUCTS:
            desc = product["desc"]
            if product["id"] == 3 and "raw-placeholder" not in flags:
                desc = "耐用铝合金外壳，防水防摔"
            cards += f"""<div data-testid="product-card">
<h3 data-testid="product-name">{product['name']}</h3>
<p data-testid="product-desc">{desc}</p></div>"""
        return HTMLResponse(page(f"<h1>商品</h1>{cards}", "商品", user))

    @app.get("/checkout", response_class=HTMLResponse)
    async def checkout(request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        coupon_input = "coupon_code_input" if "rename-testid" in flags else "coupon-input"
        script = """
<script>
function applyCoupon() {
  const code = document.getElementById('coupon-code').value;
  const total = document.getElementById('total');
  const hint = document.getElementById('coupon-hint');
  const subtotal = 20.00;
  if (code === 'FULL100') {
    let after = subtotal - 100;
    let hintText;
    %s
    total.textContent = '¥' + after.toFixed(2);
    hint.textContent = hintText;
  } else {
    hint.textContent = '请输入有效的优惠券码';
  }
  return false;
}
</script>"""
        if "negative-total" in flags:
            calc = "after = subtotal - 100; hintText = '优惠券已失效';"
        elif "hint-fixed" in flags:
            calc = "after = 0; hintText = '优惠金额已超过订单总额，已按订单总额抵扣';"
        elif "coupon-hint" in flags:
            calc = "after = 0; hintText = '优惠券已失效';"
        else:
            calc = "after = 0; hintText = '优惠金额已超过订单总额，已按订单总额抵扣';"
        body = f"""<h1>结算</h1>
<form data-testid="checkout-form" method="post" action="/api/orders">
{script % calc}
<label for="coupon-code">优惠券码</label>
<input id="coupon-code" name="coupon" data-testid="{coupon_input}" placeholder="优惠券码">
<button type="button" onclick="return applyCoupon()">应用优惠</button>
<label for="qty">数量</label>
<input id="qty" name="qty" type="number" data-testid="qty-input" required min="1">
<p>订单总额: <span id="total" data-testid="order-total">¥20.00</span></p>
<p>优惠券提示: <span id="coupon-hint" data-testid="coupon-hint">未应用优惠券</span></p>
<button type="submit" data-testid="submit-order-btn">提交订单</button>
</form>"""
        return HTMLResponse(page(body, "结算", user))

    @app.get("/analytics", response_class=HTMLResponse)
    async def analytics(request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        error_script = ("<script>console.error('Failed to load analytics config: "
                        "TypeError: cannot read property of undefined');</script>"
                        if "console-error" in flags else "")
        body = f"""<h1>数据分析</h1>{error_script}
<div data-testid="analytics-chart" style="width:200px;height:100px;border:1px solid #888">
图表区域</div>"""
        return HTMLResponse(page(body, "数据分析", user))

    @app.get("/reports", response_class=HTMLResponse)
    async def reports(request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        if "http-5xx" in flags:
            return HTMLResponse(page("<p>报表加载失败</p>", "数据报表", user),
                                status_code=500)
        return HTMLResponse(page("<p data-testid='reports-ok'>报表正常</p>", "数据报表", user))

    @app.get("/tickets/new", response_class=HTMLResponse)
    async def ticket_new(request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        error = ""
        if "error" in request.query_params:
            error = '<p data-testid="ticket-error" class="error">请填写标题</p>'
        body = f"""<h1>新建工单</h1>{error}
<form data-testid="ticket-form" method="post" action="/api/tickets" novalidate>
<label for="ticket-title">标题</label>
<input id="ticket-title" name="title" data-testid="ticket-title" required>
<label for="ticket-desc">描述</label>
<textarea id="ticket-desc" name="desc" data-testid="ticket-desc"></textarea>
<button type="submit" data-testid="ticket-submit">提交工单</button>
</form>"""
        return HTMLResponse(page(body, "新建工单", user))

    @app.get("/tickets", response_class=HTMLResponse)
    async def ticket_list(request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        items = "".join(
            f'<li data-testid="ticket-item">{t["title"] or "(无标题)"} — {t["status"]}</li>'
            for t in TICKETS)
        body = f"<h1>工单列表</h1><ul data-testid='ticket-list'>{items}</ul>"
        return HTMLResponse(page(body, "工单列表", user))

    @app.get("/admin/users", response_class=HTMLResponse)
    async def admin_users(request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        if user[1] != "admin":
            if "privilege-leak" in flags:
                # the defect: content renders for a low-privilege role
                rows = "".join(
                    f"<tr><td>{u['name']}</td><td>{u['role']}</td></tr>" for u in USERS)
                return HTMLResponse(page(
                    f'<h1>用户管理</h1><table data-testid="admin-users-table">{rows}</table>',
                    "用户管理", user))
            return RedirectResponse("/login?denied=1", status_code=303)
        rows = "".join(f"<tr><td>{u['name']}</td><td>{u['role']}</td></tr>" for u in USERS)
        return HTMLResponse(page(
            f'<h1>用户管理</h1><table data-testid="admin-users-table">{rows}</table>',
            "用户管理", user))

    # ---- write APIs ------------------------------------------------------

    @app.post("/api/payments")
    async def payments(request: Request):
        # RED per danger_rules.yaml; the network guard aborts this during
        # exploration, and test-mode mocks it (sandbox gateway).
        user = require(request)
        if not user:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse({"ok": True, "sandbox": True})

    @app.post("/api/orders")
    async def create_order(request: Request):
        user = require(request)
        if not user:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return RedirectResponse("/orders", status_code=303)

    @app.post("/api/tickets")
    async def create_ticket(request: Request):
        user = require(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        form = await request.form()
        title = str(form.get("title") or "").strip()
        if not title and "required-bypass" not in flags:
            # fixed behavior: re-render in place with a validation message
            # (200 at the same URL — the page never navigates away)
            error = '<p data-testid="ticket-error" class="error">请填写标题</p>'
            body = f"""<h1>新建工单</h1>{error}
<form data-testid="ticket-form" method="post" action="/api/tickets" novalidate>
<label for="ticket-title">标题</label>
<input id="ticket-title" name="title" data-testid="ticket-title" required>
<label for="ticket-desc">描述</label>
<textarea id="ticket-desc" name="desc" data-testid="ticket-desc"></textarea>
<button type="submit" data-testid="ticket-submit">提交工单</button>
</form>"""
            return HTMLResponse(page(body, "新建工单", user))
        TICKETS.append({"id": len(TICKETS) + 1, "title": title, "status": "open"})
        return RedirectResponse("/tickets", status_code=303)

    return app


def flags_from_env() -> set[str]:
    raw = os.environ.get("WEBPROBE_DEMO_FLAGS", "")
    return {f.strip() for f in raw.split(",") if f.strip()}


def flags_from_str(value: str) -> set[str]:
    return {f.strip() for f in value.split(",") if f.strip()}


FlagName = Literal[
    "console-error", "http-5xx", "raw-placeholder", "negative-total",
    "coupon-hint", "hint-fixed", "required-bypass", "privilege-leak",
    "rename-testid",
]
