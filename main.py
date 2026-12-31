import os, re, secrets, uuid, logging
from urllib.parse import quote
import requests
from flask import Flask, session, request, redirect, url_for, render_template_string, abort, jsonify, flash

BASE = os.environ["MUNIX_DOMAIN"].strip().rstrip("/")
if not BASE.startswith("http"):
    BASE = "https://" + BASE
BASE = BASE.removesuffix("/api/v1")
API_KEY = os.environ["MUNIX_API_KEY"]
# The docs don't list the "paid" status name, so it is configurable (exact match, any case)
PAID = {s.strip().lower() for s in os.getenv("MUNIX_PAID_STATUSES", "paid,success,approved,verified,completed").split(",")}
DEAD = {"cancelled", "canceled", "rejected", "failed", "expired"}
AMOUNT, PAISE = "2.00", 200

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE") == "1")

class ApiError(Exception):
    pass

def api(method, path, body=None):
    url = f"{BASE}/api/v1/payment/{path}"
    try:
        r = requests.request(method, url, json=body, headers={"X-API-Key": API_KEY},
                             timeout=20, allow_redirects=False)
    except requests.RequestException as e:
        app.logger.error("%s %s failed: %r", method, url, e)
        raise ApiError(f"Could not connect to {url} ({type(e).__name__}).")
    try:
        data = r.json()
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        app.logger.error("%s %s -> %s %s %r", method, url, r.status_code,
                         r.headers.get("Location"), r.text[:500])
        raise ApiError(f"{url} returned HTTP {r.status_code} without valid JSON. See the server log.")
    app.logger.info("%s %s -> %s %s", method, path, r.status_code, data)
    if not r.ok:
        msg = data.get("error") or data.get("message") or data.get("detail")
        raise ApiError(str(msg or f"Payment server returned {r.status_code}"))
    # Accept {..}, {"data": {..}} or {"order": {..}}
    for key in ("data", "order", "payment"):
        if isinstance(data.get(key), dict):
            data = {**data, **data[key]}
    return data

def current_status():
    """Ask Munixpay (never the browser) whether this session's order is paid."""
    pid = session["payment_id"]
    d = api("GET", f"status/{quote(pid, safe='')}")
    status = str(d.get("status", "unknown")).lower()
    if status in PAID:
        amount_ok = str(d.get("amount_paise")) == str(PAISE)
        order_ok = d.get("order_id") in (None, session["order_id"])
        if amount_ok and order_ok:
            session["authed"] = True
    session["status"] = status
    return status

@app.before_request
def csrf():
    session.setdefault("csrf", secrets.token_hex(16))
    if request.method == "POST" and request.form.get("csrf") != session["csrf"]:
        abort(400)

PAGE = """
<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>₹2 test sign-in</title>
<style>
:root{--bg:#eef2f8;--card:#fff;--ink:#14213d;--line:#c5cede;--go:#1f5eff;color-scheme:light dark}
@media(prefers-color-scheme:dark){:root{--bg:#0f1626;--card:#19233a;--ink:#e8edf7;--line:#34415e;--go:#3b72ff}}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif;padding:20px}
main{max-width:380px;margin:6vh auto;background:var(--card);border:1px solid var(--line);border-top:8px solid var(--go);border-radius:6px;padding:24px}
h1{margin:0 0 8px;font-size:1.6rem}
.btn,input{box-sizing:border-box;width:100%;padding:12px;margin-top:12px;border-radius:6px;font:inherit;text-align:center}
.btn{display:block;border:0;background:var(--go);color:#fff;cursor:pointer;text-decoration:none}
.alt{background:none;border:1px solid var(--line);color:var(--ink)}
input{border:1px solid var(--line);background:var(--bg);color:var(--ink)}
.msg{border-left:4px solid var(--go);padding-left:10px}
</style>
<main>
{% macro post(action, label, cls="") %}
<form method="post" action="{{ action }}"><input type="hidden" name="csrf" value="{{ session.csrf }}"><button class="btn {{ cls }}">{{ label }}</button></form>
{% endmacro %}
{% for m in get_flashed_messages() %}<p class="msg">{{ m }}</p>{% endfor %}
{% if session.authed %}
  <h1>You're signed in</h1><p>Your ₹2 payment was confirmed.</p>
  {{ post("/logout", "Sign out", "alt") }}
{% elif session.payment_id %}
  <h1>Pay ₹2 to sign in</h1><p>Status: <b id="st">{{ session.status }}</b></p>
  {% if session.checkout %}<a class="btn" href="{{ session.checkout }}" target="_blank" rel="noopener">Open payment page</a>{% endif %}
  <form method="post" action="/verify"><input type="hidden" name="csrf" value="{{ session.csrf }}">
    <input name="utr" inputmode="numeric" pattern="[0-9]{12}" maxlength="12" placeholder="12-digit UTR from your UPI app" required>
    <button class="btn">Submit UTR</button></form>
  {{ post("/recheck", "Check again", "alt") }}
  {{ post("/cancel", "Cancel order", "alt") }}
  <script>setInterval(async()=>{const d=await(await fetch("/status")).json();
    if(d.status)document.getElementById("st").textContent=d.status;
    if(d.authed||d.dead)location.reload()},6000)</script>
{% else %}
  <h1>Test sign-in</h1><p>Pay ₹2 by UPI to get access.</p>
  {{ post("/start", "Pay ₹2 and sign in") }}
{% endif %}
</main>
"""

@app.get("/")
def home():
    return render_template_string(PAGE)

def clear_order():
    for k in ("payment_id", "order_id", "checkout", "status"):
        session.pop(k, None)

@app.post("/start")
def start():
    if session.get("payment_id"):
        return redirect("/")
    # Keep the order_id so a retry returns the same order instead of a new one
    order_id = session.setdefault("order_id", "AUTH_" + uuid.uuid4().hex[:16])
    try:
        d = api("POST", "create", {"amount": AMOUNT, "order_id": order_id})
        pid = d.get("payment_id") or d.get("id")
        if not pid:
            raise ApiError("No payment ID in the response. Check the server log.")
        link = str(d.get("checkout_url") or "")
        if link.startswith("/"):
            link = BASE + link
        session.update(payment_id=str(pid), status=str(d.get("status", "pending")).lower(),
                       checkout=link if link.startswith("http") else "")
    except ApiError as e:
        flash(str(e))
    return redirect("/")

def act(fn):
    if session.get("payment_id"):
        try:
            fn(session["payment_id"])
        except ApiError as e:
            flash(str(e))
    return redirect("/")

@app.post("/verify")
def verify():
    utr = request.form.get("utr", "").strip()
    if not re.fullmatch(r"\d{12}", utr):
        flash("Enter the 12-digit UTR.")
        return redirect("/")
    def run(pid):
        api("POST", "verify", {"payment_id": pid, "utr": utr})
        if current_status() not in PAID:
            flash("UTR received. Waiting for confirmation.")
    return act(run)

@app.post("/recheck")
def recheck():
    def run(pid):
        api("POST", f"recheck/{quote(pid, safe='')}")
        current_status()
    return act(run)

@app.post("/cancel")
def cancel():
    def run(pid):
        api("POST", f"cancel/{quote(pid, safe='')}")
        clear_order()
        flash("Order cancelled.")
    return act(run)

@app.get("/status")
def status():
    if not session.get("payment_id"):
        return jsonify(dead=True)
    try:
        s = current_status()
    except ApiError:
        return jsonify(status=None)
    if s in DEAD:
        clear_order()
        flash(f"Order {s}. Start again.")
    return jsonify(status=s, authed=session.get("authed", False), dead=s in DEAD)

@app.post("/logout")
def logout():
    session.clear()
    return redirect("/")

if __name__ == "__main__":
    logging.basicConfig()
    app.logger.setLevel(logging.INFO)
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)))
