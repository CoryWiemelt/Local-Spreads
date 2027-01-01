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
      params["mode"] == "payment"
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

print(f"\n{len(passed)} checks passed")
