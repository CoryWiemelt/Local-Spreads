#!/usr/bin/env python3
"""Local tests for Stripe wiring. No real keys, no network: the Stripe
HTTP call is stubbed and webhook signatures use a fake secret.
Run: python3 test_stripe.py
"""
import hashlib
import hmac
import io
import json
import os
import tempfile
import time
import urllib.parse

# Point the app at a throwaway DB before importing it. Demo mode: no keys.
_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "test.db")
os.environ["UPLOAD_DIR"] = os.path.join(_tmp, "uploads")
os.environ.pop("STRIPE_SECRET_KEY", None)
os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
for _k in ("STRIPE_LINK_BANNER", "STRIPE_LINK_SPECIAL", "STRIPE_LINK_YEARLY"):
    os.environ[_k] = ""

import app  # noqa: E402

app.init_db()
passed = []


def check(name, cond):
    assert cond, f"FAILED: {name}"
    passed.append(name)
    print(f"ok - {name}")


# --- demo mode unchanged -------------------------------------------------
check("demo mode when no key", app.DEMO_PAYMENTS is True)
_, banner_order = app.submit("banner", {
    "headline": "Test banner", "venue": "Test Bar", "city": "Grafton",
    "link_url": "https://example.com"})
order = app.order_summary(banner_order)
check("banner order priced $9 from PRICES", order["amount_cents"] == 900)
page = app.checkout_page(order)
check("demo checkout shows $0 due + test publish",
      "Due today" in page and "Publish (test mode)" in page)
check("demo confirm activates banner",
      app.confirm_order(banner_order) and
      app.rows("SELECT status FROM banners WHERE id=?",
               (order["item_id"],))[0]["status"] == "approved")
check("confirm twice is idempotent",
      app.confirm_order(banner_order) and
      app.order_summary(banner_order)["status"] == "paid")

# --- checkout session request construction (stubbed HTTP) ----------------
_, special_order = app.submit("food", {
    "headline": "$5 tacos", "venue": "Test Bar", "city": "Grafton"})
sorder = app.order_summary(special_order)
params = app.stripe_checkout_params(sorder)
check("params: mode/amount/currency",
      params["mode"] == "subscription"
      and params["line_items[0][price_data][recurring][interval]"] == "week"
      and params["line_items[0][price_data][unit_amount]"] == "500"
      and params["line_items[0][price_data][currency]"] == "usd")
check("params: order ref in metadata + client_reference_id",
      params["metadata[order_id]"] == str(special_order)
      and params["client_reference_id"] == str(special_order))
check("params: success/cancel back to app",
      params["success_url"] ==
      f"https://localspreads.com/checkout/{special_order}?success=1"
      and params["cancel_url"].endswith("?canceled=1"))
check("params: product name describes item",
      "Food special" in
      params["line_items[0][price_data][product_data][name]"])

captured = {}


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def fake_opener(req, timeout=None):
    captured["url"] = req.full_url
    captured["auth"] = req.headers.get("Authorization")
    captured["idem"] = req.headers.get("Idempotency-key")
    captured["form"] = dict(urllib.parse.parse_qsl(req.data.decode()))
    body = json.dumps({"id": "cs_test_fake123",
                       "url": "https://checkout.stripe.com/c/pay/cs_test_fake123"})
    return FakeResp(body.encode())


app.STRIPE_SECRET_KEY = "sk_test_FAKE_not_real"
url = app.create_stripe_checkout_session(sorder, opener=fake_opener)
check("session URL returned", url.startswith("https://checkout.stripe.com/"))
check("POSTs to Stripe checkout sessions endpoint",
      captured["url"] == "https://api.stripe.com/v1/checkout/sessions")
check("Bearer auth + idempotency key per order",
      captured["auth"] == "Bearer sk_test_FAKE_not_real"
      and captured["idem"] == f"local-spreads-order-{special_order}")
check("form body carries amount + metadata",
      captured["form"]["line_items[0][price_data][unit_amount]"] == "500"
      and captured["form"]["metadata[order_id]"] == str(special_order))
check("session id stored as provider_ref",
      app.order_summary(special_order)["provider_ref"] == "cs_test_fake123")
check("order NOT paid by session creation alone",
      app.order_summary(special_order)["status"] == "pending")

# --- webhook signature verification --------------------------------------
FAKE_SECRET = "whsec_FAKE_test_secret"
app.STRIPE_WEBHOOK_SECRET = FAKE_SECRET


def signed(payload_bytes, secret=FAKE_SECRET, ts=None):
    ts = int(time.time()) if ts is None else ts
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload_bytes,
                   hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def completed_event(order_id, amount, currency="usd"):
    return json.dumps({
        "type": "checkout.session.completed",
        "data": {"object": {
            "id": "cs_test_fake123", "payment_status": "paid",
            "amount_total": amount, "currency": currency,
            "client_reference_id": str(order_id),
            "metadata": {"order_id": str(order_id)}}}}).encode()


payload = completed_event(special_order, 500)
status, out = app.handle_stripe_webhook(payload, signed(payload))
check("valid signed webhook confirms order",
      status == 200 and app.order_summary(special_order)["status"] == "paid")
check("webhook activated the special",
      app.rows("SELECT status FROM listings WHERE id=?",
               (sorder["item_id"],))[0]["status"] == "approved")
status, _ = app.handle_stripe_webhook(payload, signed(payload))
check("duplicate webhook still 200, no double effect",
      status == 200 and app.order_summary(special_order)["status"] == "paid")

_, yearly_order = app.submit("yearly", {
    "venue": "Test Bar", "city": "Grafton", "email": "a@b.com"})
ypayload = completed_event(yearly_order, 9900)
status, _ = app.handle_stripe_webhook(ypayload, signed(ypayload, secret="whsec_WRONG"))
check("bad signature rejected 400, order untouched",
      status == 400 and app.order_summary(yearly_order)["status"] == "pending")
status, _ = app.handle_stripe_webhook(
    ypayload, signed(ypayload, ts=int(time.time()) - 3600))
check("stale timestamp rejected (replay guard)",
      status == 400 and app.order_summary(yearly_order)["status"] == "pending")
bad_amount = completed_event(yearly_order, 100)
status, _ = app.handle_stripe_webhook(bad_amount, signed(bad_amount))
check("amount mismatch rejected, order untouched",
      status == 400 and app.order_summary(yearly_order)["status"] == "pending")
other = json.dumps({"type": "payment_intent.created",
                    "data": {"object": {}}}).encode()
status, out = app.handle_stripe_webhook(other, signed(other))
check("unrelated event acknowledged + ignored",
      status == 200 and out.get("ignored") == "payment_intent.created")
status, _ = app.handle_stripe_webhook(ypayload, signed(ypayload))
check("valid yearly webhook confirms $99 plan",
      status == 200 and app.order_summary(yearly_order)["status"] == "paid")

# --- recurring yearly subscription ---------------------------------------
yorder = app.order_summary(yearly_order)
yparams = app.stripe_checkout_params(yorder)
check("yearly API checkout is a yearly subscription",
      yparams["mode"] == "subscription"
      and yparams["line_items[0][price_data][recurring][interval]"] == "year"
      and yparams["subscription_data[metadata][order_id]"] == str(yearly_order))

_, sub_order = app.submit("yearly", {
    "venue": "Sub Bar", "city": "Grafton", "email": "s@b.com"})
sub_event = json.dumps({
    "type": "checkout.session.completed",
    "data": {"object": {
        "id": "cs_sub_1", "payment_status": "paid", "mode": "subscription",
        "amount_total": 9900, "currency": "usd",
        "client_reference_id": str(sub_order), "metadata": {},
        "subscription": "sub_TEST123", "customer": "cus_TEST123"}}}).encode()
status, _ = app.handle_stripe_webhook(sub_event, signed(sub_event))
plan = app.rows("SELECT * FROM yearly_plans WHERE id=?",
                (app.order_summary(sub_order)["item_id"],))[0]
check("subscription checkout confirms + stores subscription id",
      status == 200 and plan["status"] == "approved"
      and plan["stripe_subscription_id"] == "sub_TEST123"
      and plan["stripe_customer_id"] == "cus_TEST123")
first_expiry = plan["expiry_date"]

def invoice_event(inv_id, reason, period_end=None):
    line = {"period": {"end": period_end}} if period_end else {}
    return json.dumps({
        "type": "invoice.paid",
        "data": {"object": {
            "id": inv_id, "subscription": "sub_TEST123",
            "amount_paid": 9900, "currency": "usd",
            "billing_reason": reason,
            "lines": {"data": [line]}}}}).encode()

# First invoice (subscription_create) must not double-extend.
ev = invoice_event("in_first", "subscription_create")
status, _ = app.handle_stripe_webhook(ev, signed(ev))
plan = app.rows("SELECT * FROM yearly_plans WHERE id=?", (plan["id"],))[0]
check("first invoice does not double-extend expiry",
      status == 200 and plan["expiry_date"] == first_expiry)
# Renewal extends to the invoice period end; duplicate is a no-op.
import datetime as _dt
renew_end = int(_dt.datetime(2029, 1, 1, tzinfo=_dt.timezone.utc).timestamp())
ev = invoice_event("in_renew1", "subscription_cycle", renew_end)
status, out = app.handle_stripe_webhook(ev, signed(ev))
plan = app.rows("SELECT * FROM yearly_plans WHERE id=?", (plan["id"],))[0]
check("renewal invoice extends expiry to period end",
      status == 200 and plan["expiry_date"] in ("2028-12-31", "2029-01-01")
      and plan["status"] == "approved")
status, out = app.handle_stripe_webhook(ev, signed(ev))
check("duplicate renewal invoice is a no-op",
      status == 200 and out.get("duplicate") is True)
# Unknown subscription renewal is acknowledged, nothing touched.
ev = json.dumps({"type": "invoice.paid", "data": {"object": {
    "id": "in_x", "subscription": "sub_NOPE", "amount_paid": 9900,
    "currency": "usd", "billing_reason": "subscription_cycle",
    "lines": {"data": []}}}}).encode()
status, out = app.handle_stripe_webhook(ev, signed(ev))
check("unknown subscription invoice ignored",
      status == 200 and "ignored" in out)
# Cancellation ending marks the plan cancelled.
ev = json.dumps({"type": "customer.subscription.deleted",
                 "data": {"object": {"id": "sub_TEST123"}}}).encode()
status, _ = app.handle_stripe_webhook(ev, signed(ev))
plan = app.rows("SELECT * FROM yearly_plans WHERE id=?", (plan["id"],))[0]
check("subscription.deleted cancels plan",
      status == 200 and plan["status"] == "cancelled")


# --- recurring weekly banner + special -----------------------------------
def sub_checkout(order_id, amount, sub, cus="cus_W"):
    ev = json.dumps({"type": "checkout.session.completed", "data": {"object": {
        "id": "cs_" + sub, "payment_status": "paid", "mode": "subscription",
        "amount_total": amount, "currency": "usd",
        "client_reference_id": str(order_id), "metadata": {},
        "subscription": sub, "customer": cus}}}).encode()
    return app.handle_stripe_webhook(ev, signed(ev))

def inv(sub, inv_id, amount, reason="subscription_cycle", period_end=None):
    line = {"period": {"end": period_end}} if period_end else {}
    ev = json.dumps({"type": "invoice.paid", "data": {"object": {
        "id": inv_id, "subscription": sub, "amount_paid": amount,
        "currency": "usd", "billing_reason": reason,
        "lines": {"data": [line]}}}}).encode()
    return app.handle_stripe_webhook(ev, signed(ev))

_, b_order = app.submit("banner", {"headline": "Weekly banner",
    "venue": "Test Bar", "city": "Grafton", "link_url": "https://example.com"})
bparams = app.stripe_checkout_params(app.order_summary(b_order))
check("banner API checkout is weekly subscription",
      bparams["mode"] == "subscription"
      and bparams["line_items[0][price_data][recurring][interval]"] == "week")
status, _ = sub_checkout(b_order, 900, "sub_BANNER1")
banner = app.rows("SELECT * FROM banners WHERE id=?",
                  (app.order_summary(b_order)["item_id"],))[0]
check("banner checkout stores subscription/customer, approved",
      status == 200 and banner["status"] == "approved"
      and banner["stripe_subscription_id"] == "sub_BANNER1"
      and banner["stripe_customer_id"] == "cus_W")
first_end = banner["end_date"]
status, _ = inv("sub_BANNER1", "in_b_first", 900, "subscription_create")
banner = app.rows("SELECT * FROM banners WHERE id=?", (banner["id"],))[0]
check("banner first invoice no double-extend",
      status == 200 and banner["end_date"] == first_end)
status, _ = inv("sub_BANNER1", "in_b_bad", 500)
check("banner renewal wrong amount rejected", status == 400)
status, out = inv("sub_BANNER1", "in_b_renew", 900)  # fallback +7
banner = app.rows("SELECT * FROM banners WHERE id=?", (banner["id"],))[0]
import datetime as _d2
exp = (_d2.date.fromisoformat(first_end) + _d2.timedelta(days=7)).isoformat()
check("banner renewal fallback extends end_date +7",
      status == 200 and banner["end_date"] == exp)
status, out = inv("sub_BANNER1", "in_b_renew", 900)
check("banner duplicate invoice no-op",
      status == 200 and out.get("duplicate") is True)
ev = json.dumps({"type": "customer.subscription.deleted",
                 "data": {"object": {"id": "sub_BANNER1"}}}).encode()
status, _ = app.handle_stripe_webhook(ev, signed(ev))
banner = app.rows("SELECT * FROM banners WHERE id=?", (banner["id"],))[0]
check("banner subscription.deleted cancels",
      status == 200 and banner["status"] == "cancelled")

_, d_order = app.submit("drink", {"headline": "$3 wells",
    "venue": "Test Bar", "city": "Grafton"})
status, _ = sub_checkout(d_order, 500, "sub_DRINK1")
listing = app.rows("SELECT * FROM listings WHERE id=?",
                   (app.order_summary(d_order)["item_id"],))[0]
check("special checkout stores subscription, approved",
      status == 200 and listing["status"] == "approved"
      and listing["stripe_subscription_id"] == "sub_DRINK1")
status, _ = inv("sub_DRINK1", "in_d_bad", 900)
check("special renewal wrong amount rejected", status == 400)
pend = int(_dt.datetime(2028, 6, 1, tzinfo=_dt.timezone.utc).timestamp())
status, _ = inv("sub_DRINK1", "in_d_renew", 500, period_end=pend)
listing = app.rows("SELECT * FROM listings WHERE id=?", (listing["id"],))[0]
check("special renewal extends to period end",
      status == 200 and listing["end_date"] in ("2028-05-31", "2028-06-01"))
ev = json.dumps({"type": "customer.subscription.deleted",
                 "data": {"object": {"id": "sub_DRINK1"}}}).encode()
app.handle_stripe_webhook(ev, signed(ev))
listing = app.rows("SELECT * FROM listings WHERE id=?", (listing["id"],))[0]
check("special subscription.deleted cancels", listing["status"] == "cancelled")
home2 = app.homepage()
check("weekly recurring copy present",
      "$9/week, renews until cancelled" in home2
      and "$5/week, renews until cancelled" in home2)

# --- category tabs are clean ---------------------------------------------
home = app.homepage()
check("hero has id and is toggled by tab",
      'id="hero"' in home and "$('hero').style.display" in home
      and "tab==='discover'" in home)
check("search stays outside hero and filters current tab",
      home.index('id="hero"') < home.index('id="q"')
      and "tab='discover';render" not in home)

print(f"\n{len(passed)} checks passed")
