#!/usr/bin/env python3
"""Local Spreads — restaurants, specials, live music, stays, services, shops, bands.

Python 3.12 standard library only (http.server + sqlite3). No pip installs.
Run:  python3 app.py            (PORT env var, default 8000)

Payments: demo/test mode unless STRIPE_SECRET_KEY is set. With keys set,
buyers pay through Stripe Checkout (hosted page) and the signed
/stripe/webhook confirms the order — never the success URL alone.
See README.md. No keys are invented here; nothing charges in demo mode.
"""
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote_plus, urlencode, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DATABASE_PATH", os.path.join(BASE, "local_spreads.db"))
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", os.path.join(BASE, "uploads"))
PORT = int(os.environ.get("PORT", "8000"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "localspreads-admin")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
BASE_URL = os.environ.get("BASE_URL", "https://localspreads.com").rstrip("/")
PAYMENT_LINKS = {  # public Stripe Payment Link URLs (not secrets)
    "banner": os.environ.get("STRIPE_LINK_BANNER",
        "https://buy.stripe.com/6oUaEYcR5bPae9pesR6Ri0f"),
    "special": os.environ.get("STRIPE_LINK_SPECIAL",
        "https://buy.stripe.com/28E3cwbN11aw6GX84t6Ri0g"),
    "yearly": os.environ.get("STRIPE_LINK_YEARLY",
        "https://buy.stripe.com/00w00k9ET5qM4yP5Wl6Ri0e"),
}
DEMO_PAYMENTS = not (STRIPE_SECRET_KEY or all(PAYMENT_LINKS.values()))

PRICES = {  # cents
    "food": 500, "drink": 500, "banner": 900, "yearly": 9900,
}
FREE_TYPES = {"venue", "band", "show"}
PAID_TYPES = set(PRICES)
MAX_BODY = 3 * 1024 * 1024
MAX_PHOTO = 2 * 1024 * 1024

STATES = ["Alabama","Alaska","Arizona","Arkansas","California","Colorado","Connecticut",
"Delaware","Florida","Georgia","Hawaii","Idaho","Illinois","Indiana","Iowa","Kansas",
"Kentucky","Louisiana","Maine","Maryland","Massachusetts","Michigan","Minnesota",
"Mississippi","Missouri","Montana","Nebraska","Nevada","New Hampshire","New Jersey",
"New Mexico","New York","North Carolina","North Dakota","Ohio","Oklahoma","Oregon",
"Pennsylvania","Rhode Island","South Carolina","South Dakota","Tennessee","Texas",
"Utah","Vermont","Virginia","Washington","West Virginia","Wisconsin","Wyoming"]

# ---------------------------------------------------------------- database
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

SCHEMA = """
CREATE TABLE IF NOT EXISTS venues(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'restaurant',
  category TEXT DEFAULT '', city TEXT DEFAULT '', state TEXT DEFAULT 'Illinois',
  address TEXT DEFAULT '', phone TEXT DEFAULT '', website TEXT DEFAULT '',
  description TEXT DEFAULT '', photo TEXT DEFAULT '', status TEXT DEFAULT 'approved',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS bands(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, genre TEXT DEFAULT '',
  city TEXT DEFAULT '', state TEXT DEFAULT 'Illinois', description TEXT DEFAULT '',
  website TEXT DEFAULT '', photo TEXT DEFAULT '', status TEXT DEFAULT 'approved',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS listings(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL,  -- food|drink|show
  headline TEXT NOT NULL, venue TEXT DEFAULT '', band TEXT DEFAULT '',
  city TEXT DEFAULT '', state TEXT DEFAULT 'Illinois', address TEXT DEFAULT '',
  details TEXT DEFAULT '', start_date TEXT, end_date TEXT, start_time TEXT DEFAULT '',
  recurring TEXT DEFAULT '', photo TEXT DEFAULT '', status TEXT DEFAULT 'approved',
  stripe_subscription_id TEXT DEFAULT '', stripe_customer_id TEXT DEFAULT '',
  last_invoice_id TEXT DEFAULT '',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS banners(
  id INTEGER PRIMARY KEY, headline TEXT NOT NULL, venue TEXT DEFAULT '',
  city TEXT DEFAULT '', state TEXT DEFAULT 'Illinois', details TEXT DEFAULT '',
  link_url TEXT DEFAULT '', start_date TEXT, end_date TEXT, photo TEXT DEFAULT '',
  status TEXT DEFAULT 'pending', force_active INTEGER DEFAULT 0,
  stripe_subscription_id TEXT DEFAULT '', stripe_customer_id TEXT DEFAULT '',
  last_invoice_id TEXT DEFAULT '',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS yearly_plans(
  id INTEGER PRIMARY KEY, venue TEXT NOT NULL, city TEXT DEFAULT '',
  state TEXT DEFAULT 'Illinois', email TEXT DEFAULT '', start_date TEXT,
  expiry_date TEXT, status TEXT DEFAULT 'pending',
  stripe_subscription_id TEXT DEFAULT '', stripe_customer_id TEXT DEFAULT '',
  last_invoice_id TEXT DEFAULT '',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, item_type TEXT NOT NULL, item_id INTEGER NOT NULL,
  amount_cents INTEGER NOT NULL, status TEXT DEFAULT 'pending',  -- pending|paid|failed
  provider TEXT DEFAULT 'demo', provider_ref TEXT DEFAULT '',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP, paid_at TEXT);
"""

SEED_VENUES = [
    # name, kind, category, city, address, phone, description
    ("Hawg Pit BBQ","restaurant","Barbecue Restaurant","Grafton","821 W Main St","(618) 786-3000",
     "Slow-smoked barbecue, cold drinks, and a big patio on the Great River Road in Grafton."),
    ("Grafton Pub","restaurant","Bar","Grafton","225 W Main St","",""),
    ("Bluff City Grill","restaurant","Restaurant","Alton","111 E Broadway","",""),
    ("Elijah P's Burgers & Brews","restaurant","Burgers & Brews","Alton","401 Piasa St","",""),
    ("Gentelin's on Broadway","restaurant","Restaurant","Alton","122 E Broadway","",""),
    ("Old Bakery Beer Company","restaurant","Brewery","Alton","400 Landmarks Blvd","",""),
    ("Tony's Restaurant","restaurant","Restaurant","Alton","312 Piasa St","",""),
    ("Tres Caminos Mexican Restaurant","restaurant","Mexican","Grafton","121 E Main St","",""),
    ("Sauced","restaurant","Restaurant","Grafton","204 E Main St","",""),
    ("Sump Coffee","restaurant","Coffee","Grafton","200 W Main St","",""),
    ("Fin Inn","restaurant","Restaurant","Grafton","1500 W Main St","",""),
    ("The Loading Dock","restaurant","Restaurant & Bar","Grafton","401 Front St","",""),
    ("Big Kahuna","restaurant","Bar","Grafton","300 W Main St","",""),
    ("Casa Tequila","restaurant","Mexican","Grafton","200 W Main St","",""),
    ("Pere Marquette Lodge","stay","Lodge","Grafton","13653 Lodge Blvd","",""),
    ("Hampton Inn","stay","Hotel","Alton","4 Commerce Dr","",""),
    ("Best Western Premier","stay","Hotel","Alton","3559 College Ave","",""),
    ("Quality Inn","stay","Hotel","Alton","1900 Homer M Adams Pkwy","",""),
    ("Super 8 by Wyndham","stay","Hotel","Alton","1800 Homer M Adams Pkwy","",""),
]
SEED_BANDS = [
    ("Peach Live","Rock & Country Covers","Grafton",
     "High-energy covers for bars, patios, and private parties along the river."),
    ("River Road Ramblers","Country & Southern Rock","Alton",""),
    ("The Loading Dock House Band","Blues & Classic Rock","Grafton",""),
    ("Twin Rivers Trio","Acoustic & Americana","Jerseyville",""),
]

def init_db():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    conn = db()
    conn.executescript(SCHEMA)
    # Migration for DBs created before recurring subscriptions.
    for table in ("yearly_plans", "banners", "listings"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col in ("stripe_subscription_id", "stripe_customer_id",
                    "last_invoice_id"):
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col}"
                             " TEXT DEFAULT ''")
    if conn.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 0:
        for name, kind, cat, city, addr, phone, desc in SEED_VENUES:
            conn.execute(
                "INSERT INTO venues(name,kind,category,city,state,address,phone,description)"
                " VALUES(?,?,?,?, 'Illinois',?,?,?)", (name, kind, cat, city, addr, phone, desc))
    if conn.execute("SELECT COUNT(*) FROM bands").fetchone()[0] == 0:
        for name, genre, city, desc in SEED_BANDS:
            conn.execute("INSERT INTO bands(name,genre,city,state,description)"
                         " VALUES(?,?,?,'Illinois',?)", (name, genre, city, desc))
    if conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO listings(kind,headline,venue,city,state,address,details,recurring)"
            " VALUES('drink',?,?,?,?,?,?,?)",
            ("$2 Natural Light, Stag & PBR", "Hawg Pit BBQ", "Grafton", "Illinois",
             "821 W. Main St.", "Natural Light, Stag, and PBR are $2 each. All day, every day.",
             "All day · Every day"))
        conn.execute(
            "INSERT INTO listings(kind,headline,venue,band,city,state,address,details,"
            "start_date,end_date,start_time) VALUES('show',?,?,?,?,?,?,?,?,?,?)",
            ("Peach Live - New Year's Eve", "Grafton Pub", "Peach Live", "Grafton", "Illinois",
             "225 W Main St", "New Year's Eve performance starting at 8 p.m., continuing to midnight.",
             "2026-12-31", "2026-12-31", "8:00 PM"))
    if conn.execute("SELECT COUNT(*) FROM banners").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO banners(headline,venue,city,state,details,link_url,start_date,end_date,status)"
            " VALUES(?,?,?,?,?,?,?,?,'approved')",
            ("Pitmaster Bundle $49 — free shipping", "Hawg Pit BBQ", "Grafton", "Illinois",
             "Hawg Pit BBQ rub + sauce + hat bundle.", "https://hawgpitbarbeque.com",
             "2026-12-28", "2027-01-03"))
    conn.commit()
    conn.close()

def rows(sql, args=()):
    conn = db()
    out = [dict(r) for r in conn.execute(sql, args).fetchall()]
    conn.close()
    return out

def active_banner():
    today = date.today().isoformat()
    found = rows(
        "SELECT * FROM banners WHERE status='approved' AND"
        " (force_active=1 OR (start_date<=? AND end_date>=?))"
        " ORDER BY force_active DESC, id DESC LIMIT 1", (today, today))
    return found[0] if found else None

def public_data():
    today = date.today().isoformat()
    listings = rows(
        "SELECT * FROM listings WHERE status='approved' AND"
        " (recurring<>'' OR end_date IS NULL OR end_date>=?) ORDER BY start_date, id", (today,))
    return {
        "banner": active_banner(),
        "listings": listings,
        "venues": rows("SELECT * FROM venues WHERE status='approved' AND kind='restaurant' ORDER BY city,name"),
        "stays": rows("SELECT * FROM venues WHERE status='approved' AND kind='stay' ORDER BY city,name"),
        "services": rows("SELECT * FROM venues WHERE status='approved' AND kind='service' ORDER BY city,name"),
        "shops": rows("SELECT * FROM venues WHERE status='approved' AND kind='shop' ORDER BY city,name"),
        "bands": rows("SELECT * FROM bands WHERE status='approved' ORDER BY name"),
        "shows": [l for l in listings if l["kind"] == "show"],
        "today": today,
        "demo_payments": DEMO_PAYMENTS,
    }

# ---------------------------------------------------------------- validation
def clean(value, limit=300):
    return str(value or "").strip()[:limit]

def valid_date(value):
    try:
        return date.fromisoformat(value).isoformat()
    except Exception:
        return None

def save_photo(data_url):
    """Accept a data: URL from the browser file input; store under uploads/."""
    if not data_url:
        return ""
    m = re.match(r"^data:image/(png|jpe?g|webp|gif);base64,([A-Za-z0-9+/=]+)$", data_url)
    if not m:
        raise ValueError("Photo must be a PNG, JPG, WebP, or GIF image.")
    raw = base64.b64decode(m.group(2))
    if len(raw) > MAX_PHOTO:
        raise ValueError("Photo is too large (2 MB max).")
    ext = "jpg" if m.group(1) in ("jpg", "jpeg") else m.group(1)
    name = f"{secrets.token_hex(10)}.{ext}"
    with open(os.path.join(UPLOAD_DIR, name), "wb") as fh:
        fh.write(raw)
    return "/uploads/" + name

RATE = {}  # ip -> [timestamps]; simple spam brake
def rate_ok(ip):
    now = time.time()
    hits = [t for t in RATE.get(ip, []) if now - t < 3600]
    RATE[ip] = hits + [now]
    return len(hits) < 20

def submit(kind, f):
    """Insert a submission. Returns (item_id, order_id_or_None)."""
    if f.get("website_hp"):  # honeypot
        raise ValueError("Submission rejected.")
    today = date.today()
    start = valid_date(clean(f.get("start_date"))) or today.isoformat()
    end = valid_date(clean(f.get("end_date"))) or (today + timedelta(days=6)).isoformat()
    if end < start:
        raise ValueError("End date must be after the start date.")
    state = clean(f.get("state"), 60) or "Illinois"
    city = clean(f.get("city"), 80)
    photo = save_photo(f.get("photo_data", ""))
    conn = db()
    try:
        if kind == "venue":
            name = clean(f.get("name"), 120)
            if not name or not city:
                raise ValueError("Venue name and city are required.")
            cur = conn.execute(
                "INSERT INTO venues(name,kind,category,city,state,address,phone,website,description,photo)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (name, f.get("venue_kind") if f.get("venue_kind") in
                 ("restaurant", "stay", "service", "shop") else "restaurant",
                 clean(f.get("category"), 80), city, state, clean(f.get("address"), 160),
                 clean(f.get("phone"), 40), clean(f.get("website"), 300),
                 clean(f.get("description"), 1000), photo))
        elif kind == "band":
            name = clean(f.get("name"), 120)
            if not name or not city:
                raise ValueError("Band name and city are required.")
            cur = conn.execute(
                "INSERT INTO bands(name,genre,city,state,description,website,photo) VALUES(?,?,?,?,?,?,?)",
                (name, clean(f.get("genre"), 80), city, state,
                 clean(f.get("description"), 1000), clean(f.get("website"), 300), photo))
        elif kind in ("food", "drink", "show"):
            headline = clean(f.get("headline"), 160)
            venue = clean(f.get("venue"), 120)
            if not headline or not venue or not city:
                raise ValueError("Headline, venue, and city are required.")
            status = "approved" if kind == "show" else "pending"
            cur = conn.execute(
                "INSERT INTO listings(kind,headline,venue,band,city,state,address,details,"
                "start_date,end_date,start_time,photo,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (kind, headline, venue, clean(f.get("band"), 120), city, state,
                 clean(f.get("address"), 160), clean(f.get("details"), 1000),
                 start, end if kind != "show" else start,
                 clean(f.get("start_time"), 30), photo, status))
        elif kind == "banner":
            headline = clean(f.get("headline"), 160)
            venue = clean(f.get("venue"), 120)
            link = clean(f.get("link_url"), 500)
            if not headline or not venue or not city:
                raise ValueError("Headline, venue, and city are required.")
            if link and not re.match(r"^https?://", link):
                raise ValueError("Banner link must start with http:// or https://")
            cur = conn.execute(
                "INSERT INTO banners(headline,venue,city,state,details,link_url,start_date,end_date,photo)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (headline, venue, city, state, clean(f.get("details"), 1000),
                 link, start, end, photo))
        elif kind == "yearly":
            venue = clean(f.get("venue"), 120)
            email = clean(f.get("email"), 160)
            if not venue or not city or "@" not in email:
                raise ValueError("Venue, city, and a valid email are required.")
            expiry = (today + timedelta(days=365)).isoformat()
            cur = conn.execute(
                "INSERT INTO yearly_plans(venue,city,state,email,start_date,expiry_date)"
                " VALUES(?,?,?,?,?,?)", (venue, city, state, email, today.isoformat(), expiry))
        else:
            raise ValueError("Unknown submission type.")
        item_id = cur.lastrowid
        order_id = None
        if kind in PAID_TYPES:
            cur = conn.execute(
                "INSERT INTO orders(item_type,item_id,amount_cents,provider) VALUES(?,?,?,?)",
                (kind, item_id, PRICES[kind], "demo" if DEMO_PAYMENTS else "stripe"))
            order_id = cur.lastrowid
        conn.commit()
        return item_id, order_id
    finally:
        conn.close()

def confirm_order(order_id, provider_ref=""):
    """Mark an order paid and activate its item. Idempotent: the status
    flip is a single conditional UPDATE, so a duplicate webhook (or a
    demo double-click) cannot re-activate or extend anything — item
    dates are fixed at submission time. Demo mode calls this from the
    test checkout; live Stripe calls it only from the signature-verified
    webhook."""
    conn = db()
    try:
        order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not order:
            return False
        cur = conn.execute(
            "UPDATE orders SET status='paid', paid_at=CURRENT_TIMESTAMP,"
            " provider_ref=CASE WHEN ?<>'' THEN ? ELSE provider_ref END"
            " WHERE id=? AND status<>'paid'",
            (provider_ref, provider_ref, order_id))
        if cur.rowcount:
            table = {"food": "listings", "drink": "listings", "banner": "banners",
                     "yearly": "yearly_plans"}[order["item_type"]]
            conn.execute(f"UPDATE {table} SET status='approved' WHERE id=?",
                         (order["item_id"],))
            today = date.today()
            if order["item_type"] == "yearly":
                conn.execute(
                    "UPDATE yearly_plans SET start_date=?, expiry_date=? WHERE id=?",
                    (today.isoformat(),
                     (today + timedelta(days=365)).isoformat(),
                     order["item_id"]))
            else:  # weekly subscription: first week runs from payment
                conn.execute(
                    f"UPDATE {table} SET start_date=?, end_date=? WHERE id=?",
                    (today.isoformat(),
                     (today + timedelta(days=6)).isoformat(),
                     order["item_id"]))
        conn.commit()
        return True
    finally:
        conn.close()

ORDER_LABELS = {"food": "Food special — $5/week, renews until cancelled",
                "drink": "Drink special — $5/week, renews until cancelled",
                "banner": "Top banner — $9/week, renews until cancelled",
                "yearly": "Yearly business plan — renews yearly until cancelled"}

def order_summary(order_id):
    found = rows("SELECT * FROM orders WHERE id=?", (order_id,))
    if not found:
        return None
    order = found[0]
    order["label"] = ORDER_LABELS.get(order["item_type"], order["item_type"])
    return order

# ---------------------------------------------------------------- stripe
STRIPE_API = "https://api.stripe.com/v1"

def stripe_checkout_params(order):
    """Form fields for POST /v1/checkout/sessions (Stripe's form encoding
    uses bracketed keys for nested objects). Amount comes from the order
    row, which was priced from PRICES at submission — never from the
    browser."""
    label = ORDER_LABELS.get(order["item_type"], order["item_type"])
    params = {
        "mode": "subscription",
        "success_url": f"{BASE_URL}/checkout/{order['id']}?success=1",
        "cancel_url": f"{BASE_URL}/checkout/{order['id']}?canceled=1",
        "client_reference_id": str(order["id"]),
        "metadata[order_id]": str(order["id"]),
        "metadata[item_type]": order["item_type"],
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][unit_amount]": str(order["amount_cents"]),
        "line_items[0][price_data][product_data][name]": f"Local Spreads — {label}",
    }
    # All paid items are subscriptions until cancelled (API-checkout
    # fallback; live path is subscription Payment Links).
    params["line_items[0][price_data][recurring][interval]"] = (
        "year" if order["item_type"] == "yearly" else "week")
    params["subscription_data[metadata][order_id]"] = str(order["id"])
    return params

def create_stripe_checkout_session(order, opener=None):
    """Create a Stripe Checkout Session for an order; return its hosted
    payment URL. Raises RuntimeError with a buyer-safe message on any
    Stripe/network failure (details go to stderr, never the secret key)."""
    data = urlencode(stripe_checkout_params(order)).encode()
    req = urllib.request.Request(
        f"{STRIPE_API}/checkout/sessions", data=data, method="POST",
        headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}",
                 "Content-Type": "application/x-www-form-urlencoded",
                 # Same order retried within Stripe's idempotency window
                 # returns the same session instead of piling up new ones.
                 "Idempotency-Key": f"local-spreads-order-{order['id']}"})
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=30) as resp:
            session = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:500]
        print(f"Stripe checkout session failed ({exc.code}): {detail}",
              file=sys.stderr)
        raise RuntimeError("Payment provider rejected the checkout. "
                           "Please try again later.") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        print(f"Stripe checkout session error: {exc}", file=sys.stderr)
        raise RuntimeError("Could not reach the payment provider. "
                           "Please try again.") from None
    if not session.get("url"):
        print(f"Stripe session missing url: {session.get('id')}", file=sys.stderr)
        raise RuntimeError("Payment provider returned no checkout page.")
    conn = db()
    conn.execute("UPDATE orders SET provider='stripe', provider_ref=? WHERE id=?",
                 (session.get("id", ""), order["id"]))
    conn.commit()
    conn.close()
    return session["url"]

def verify_stripe_signature(payload, header, secret, tolerance=300, now=None):
    """Verify a Stripe-Signature header: 't=<unix>,v1=<hmac hex>' where
    the HMAC-SHA256 is over b'<t>.<raw payload>'. Constant-time compare;
    rejects timestamps outside the tolerance window (replay guard)."""
    if not secret or not header:
        return False
    timestamp, signatures = None, []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    if not timestamp or not signatures:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - ts) > tolerance:
        return False
    signed = timestamp.encode() + b"." + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)

# table, price key, end-date column, renewal fallback days per item type
SUB_TABLES = {"yearly_plans": ("yearly", "expiry_date", 365),
              "banners": ("banner", "end_date", 7),
              "listings": (None, "end_date", 7)}  # listings price by kind

def _item_by_subscription(sub_id):
    """Find subscribed item across yearly_plans/banners/listings.
    Returns dict(row, table, price_cents, end_col, period_days) or None."""
    if not sub_id:
        return None
    for table, (price_key, end_col, days) in SUB_TABLES.items():
        found = rows(f"SELECT * FROM {table} WHERE stripe_subscription_id=?",
                     (sub_id,))
        if found:
            row = found[0]
            key = price_key or row.get("kind")
            return {"row": row, "table": table, "end_col": end_col,
                    "period_days": days,
                    "price_cents": PRICES.get(key)}
    return None

def handle_stripe_webhook(payload, signature_header):
    """Returns (http_status, json_dict). Signature-verified events only.

    All paid items are subscriptions until cancelled: banner $9/week,
    food/drink special $5/week, yearly plan $99/year.
    - checkout.session.completed: confirms order (amount+currency checked),
      stores subscription/customer ids on the item, dates run from payment.
    - invoice.paid: renewal, matched by stored subscription id (invoices
      carry no client_reference_id); end date extends to invoice line
      period end (fallback +7 days weekly / +365 yearly from
      max(today, current end)). First invoice no double-extend; duplicate
      invoice no-op (last_invoice_id); amount/currency validated per kind.
    - customer.subscription.deleted: item status 'cancelled' (hidden).
      Cancel-at-period-end stays approved until Stripe ends it.
    Everything else acknowledged and ignored."""
    if not STRIPE_WEBHOOK_SECRET:
        return 501, {"error": "Stripe not configured."}
    if not verify_stripe_signature(payload, signature_header,
                                   STRIPE_WEBHOOK_SECRET):
        return 400, {"error": "Invalid signature."}
    try:
        event = json.loads(payload.decode())
    except ValueError:
        return 400, {"error": "Invalid JSON."}
    etype = event.get("type", "")
    obj = (event.get("data") or {}).get("object") or {}

    if etype == "invoice.paid":
        sub_id = obj.get("subscription") or (
            ((obj.get("parent") or {}).get("subscription_details") or {})
            .get("subscription"))
        item = _item_by_subscription(sub_id)
        if not item:
            return 200, {"received": True, "ignored": "unknown subscription"}
        row, table = item["row"], item["table"]
        if obj.get("currency") not in (None, "usd"):
            return 400, {"error": "Currency mismatch."}
        if obj.get("amount_paid") is not None and item["price_cents"] and \
                int(obj["amount_paid"]) != item["price_cents"]:
            print(f"Stripe renewal amount mismatch for {table} {row['id']}: "
                  f"{obj['amount_paid']} != {item['price_cents']}",
                  file=sys.stderr)
            return 400, {"error": "Amount mismatch."}
        if row.get("last_invoice_id") and \
                row["last_invoice_id"] == obj.get("id"):
            return 200, {"received": True, "duplicate": True}
        if obj.get("billing_reason") == "subscription_cycle":
            end = None
            lines = ((obj.get("lines") or {}).get("data") or [])
            if lines:
                end_ts = ((lines[0].get("period") or {}).get("end"))
                if end_ts:
                    end = date.fromtimestamp(int(end_ts)).isoformat()
            if not end:
                base = date.today()
                try:
                    base = max(base, date.fromisoformat(row[item["end_col"]]))
                except Exception:
                    pass
                end = (base + timedelta(days=item["period_days"])).isoformat()
            conn = db()
            conn.execute(
                f"UPDATE {table} SET status='approved', {item['end_col']}=?,"
                " last_invoice_id=? WHERE id=?",
                (end, obj.get("id", ""), row["id"]))
            conn.commit(); conn.close()
            return 200, {"received": True, "renewed_id": row["id"],
                         "table": table, item["end_col"]: end}
        conn = db()
        conn.execute(f"UPDATE {table} SET last_invoice_id=? WHERE id=?",
                     (obj.get("id", ""), row["id"]))
        conn.commit(); conn.close()
        return 200, {"received": True, "id": row["id"], "table": table}

    if etype == "customer.subscription.deleted":
        item = _item_by_subscription(obj.get("id"))
        if item:
            conn = db()
            conn.execute(
                f"UPDATE {item['table']} SET status='cancelled' WHERE id=?",
                (item["row"]["id"],))
            conn.commit(); conn.close()
            return 200, {"received": True, "cancelled_id": item["row"]["id"],
                         "table": item["table"]}
        return 200, {"received": True, "ignored": "unknown subscription"}

    if etype != "checkout.session.completed":
        return 200, {"received": True, "ignored": etype}
    session = obj
    if session.get("payment_status") not in (None, "paid"):
        return 200, {"received": True, "ignored": "not paid"}
    raw_id = (session.get("metadata") or {}).get("order_id") \
        or session.get("client_reference_id") or ""
    try:
        order_id = int(raw_id)
    except (TypeError, ValueError):
        return 400, {"error": "Missing order reference."}
    order = order_summary(order_id)
    if not order:
        return 400, {"error": "Unknown order."}
    if session.get("amount_total") is not None and \
            int(session["amount_total"]) != order["amount_cents"]:
        print(f"Stripe amount mismatch for order {order_id}: "
              f"{session['amount_total']} != {order['amount_cents']}",
              file=sys.stderr)
        return 400, {"error": "Amount mismatch."}
    if session.get("currency") not in (None, "usd"):
        return 400, {"error": "Currency mismatch."}
    confirm_order(order_id, provider_ref=session.get("id", ""))
    table = {"food": "listings", "drink": "listings", "banner": "banners",
             "yearly": "yearly_plans"}[order["item_type"]]
    conn = db()
    conn.execute(
        f"UPDATE {table} SET stripe_subscription_id=?,"
        " stripe_customer_id=? WHERE id=?",
        (session.get("subscription") or "",
         session.get("customer") or "", order["item_id"]))
    conn.commit(); conn.close()
    return 200, {"received": True, "order_id": order_id}


# ---------------------------------------------------------------- front end
CSS = """
*{box-sizing:border-box}body{margin:0;background:#141210;color:#f5efe4;
font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif}
a{color:#f5a83d}header{position:sticky;top:0;z-index:20;background:#141210;
border-bottom:1px solid #2c2721;padding:12px 16px;box-shadow:0 6px 18px rgba(0,0,0,.45)}
.logo{font-size:28px;font-weight:900;letter-spacing:.5px}.logo .sp{color:#f5a83d}
.logo .dot{color:#f5a83d}
nav{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:10px}
nav button{background:none;border:0;color:#cfc6b4;font-size:16px;font-weight:600;
padding:10px 12px;cursor:pointer;border-bottom:3px solid transparent}
nav button.on{color:#fff;border-bottom-color:#f5a83d}
.pillbtn{margin-left:auto;background:none;border:1.5px solid #f5a83d;color:#f5a83d;
border-radius:14px;padding:10px 16px;font-weight:700;cursor:pointer}
main{max-width:980px;margin:0 auto;padding:16px}
.banner{position:relative;z-index:0;display:block;text-decoration:none;color:#f5efe4;border:1px solid #3a332a;
border-radius:18px;padding:26px;margin:8px 0 22px;
background:linear-gradient(120deg,#241a10,#171310 60%)}
.banner h2{font-size:38px;margin:6px 0}.eyebrow{letter-spacing:3px;font-size:12px;
font-weight:800;color:#f5a83d;text-transform:uppercase}
.btn{display:inline-block;background:none;border:1.5px solid #f5a83d;color:#f5a83d;
border-radius:12px;padding:10px 18px;font-weight:700;cursor:pointer;font-size:15px}
.btn.solid{background:#f5a83d;color:#1c1508}
.hero h1{font-size:52px;line-height:1.05;margin:10px 0}.hero h1 .hl{color:#f5a83d}
.hero p{font-size:19px;color:#d8cfbc;max-width:640px}
.searchcard{background:#1e1a16;border:1px solid #332c24;border-radius:18px;padding:20px;margin:20px 0}
.searchcard input{width:100%;padding:14px;border-radius:12px;border:1px solid #443b30;
background:#141210;color:#fff;font-size:16px;margin:10px 0}
h2.sec{font-size:34px;margin:26px 0 12px}
.pills{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}
.pills button{background:#221d18;color:#e8dfcc;border:1px solid #3a332a;border-radius:999px;
padding:8px 16px;cursor:pointer;font-weight:600}
.pills button.on{background:#f5a83d;color:#1c1508;border-color:#f5a83d}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:14px}
.card{background:#1e1a16;border:1px solid #332c24;border-radius:16px;padding:18px}
.card h3{margin:8px 0;font-size:21px}.muted{color:#b7ab93}.card p{color:#d8cfbc}
.badge{display:inline-block;font-size:11px;font-weight:800;letter-spacing:1.5px;
padding:4px 10px;border-radius:999px;color:#141210}
.b-drink{background:#b79ced}.b-show{background:#5fd0b7}.b-food{background:#f5a83d}
.b-stay{background:#93a7bb}.b-service{background:#e08a5f}.b-shop{background:#7fb069}
.b-cat{background:#3a332a;color:#e8dfcc}
.card img{width:100%;border-radius:12px;margin-bottom:10px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:12px}
.heart{background:none;border:0;font-size:22px;cursor:pointer;color:#8a7d64}
.heart.saved{color:#f5a83d}
footer{border-top:1px solid #2c2721;margin-top:40px;padding:28px 16px;text-align:center}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.7);display:none;z-index:50;
overflow:auto;padding:18px}.modal.open{display:block}
.sheet{background:#1e1a16;border:1px solid #3a332a;border-radius:18px;max-width:560px;
margin:30px auto;padding:24px}.sheet h2{margin-top:0}
label{display:block;margin:12px 0 4px;font-weight:600;color:#e8dfcc}
input,select,textarea{width:100%;padding:12px;border-radius:10px;border:1px solid #443b30;
background:#141210;color:#fff;font-size:15px}
.opt{display:flex;justify-content:space-between;gap:10px;width:100%;text-align:left;
background:#221d18;color:#f5efe4;border:1px solid #3a332a;border-radius:14px;
padding:16px;margin:8px 0;cursor:pointer;font-size:16px}
.opt b{color:#f5a83d;white-space:nowrap}
.close{float:right;background:none;border:0;color:#cfc6b4;font-size:24px;cursor:pointer}
.err{color:#ff9c8a}.ok{color:#8fe3b0}.hp{display:none}
@media(max-width:640px){.hero h1{font-size:38px}.banner h2{font-size:30px}
header{padding:10px 12px}.logo{font-size:24px}
nav{flex-wrap:nowrap;overflow-x:auto;overflow-y:hidden;margin:8px -12px 0;
padding:0 12px;scrollbar-width:none;-webkit-overflow-scrolling:touch}
nav::-webkit-scrollbar{display:none}
nav button{flex:0 0 auto;white-space:nowrap;padding:8px 10px}
.pillbtn{flex:0 0 auto;white-space:nowrap;margin-left:6px;padding:8px 14px}}
"""

JS = r"""
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let DATA=null, tab='discover', dateFilter='all', catFilter='all', query='';
let saved=JSON.parse(localStorage.getItem('ls_saved')||'[]');
const $=id=>document.getElementById(id);
const BADGE={drink:['DRINK SPECIAL','b-drink'],food:['FOOD SPECIAL','b-food'],show:['LIVE MUSIC','b-show']};
function fmtDate(d){if(!d)return'';const x=new Date(d+'T12:00:00');
 return x.toLocaleDateString(undefined,{weekday:'short',month:'short',day:'numeric'});}
function when(l){if(l.recurring)return esc(l.recurring);
 let s=fmtDate(l.start_date);if(l.start_time)s+=' '+esc(l.start_time);
 if(l.end_date&&l.end_date!==l.start_date)s+=' – '+fmtDate(l.end_date);return s;}
function matchQ(...parts){if(!query)return true;
 return parts.join(' ').toLowerCase().includes(query.toLowerCase());}
function isSaved(type,id){return saved.some(s=>s.type===type&&s.id===id);}
function toggleSave(type,id){saved=isSaved(type,id)?saved.filter(s=>!(s.type===type&&s.id===id))
 :[...saved,{type,id}];localStorage.setItem('ls_saved',JSON.stringify(saved));render();}
function heart(type,id){return `<button class="heart ${isSaved(type,id)?'saved':''}"
 onclick="toggleSave('${type}',${id})" title="Save">${isSaved(type,id)?'♥':'♡'}</button>`;}
function directions(name,addr,city,state){const q=encodeURIComponent([name,addr,city,state].filter(Boolean).join(', '));
 return `https://www.google.com/maps/search/?api=1&query=${q}`;}
function copyLink(){navigator.clipboard&&navigator.clipboard.writeText(location.href);
 alert('Link copied');}
function openModal(html){$('sheet').innerHTML='<button class="close" onclick="closeModal()">×</button>'+html;
 $('modal').classList.add('open');}
function closeModal(){$('modal').classList.remove('open');}
function detailListing(id){const l=DATA.listings.find(x=>x.id===id);if(!l)return;
 const[b,cls]=BADGE[l.kind];
 openModal(`<span class="badge ${cls}">${b}</span><h2>${esc(l.headline)}</h2>
 <p class="muted">${esc(l.venue)}${l.address?' · '+esc(l.address):''} · ${esc(l.city)}, ${esc(l.state)}</p>
 <p>${esc(l.details)}</p><p class="muted">${when(l)}</p>
 <div class="row"><a class="btn solid" target="_blank" rel="noopener"
 href="${directions(l.venue,l.address,l.city,l.state)}">Get Directions</a>
 <button class="btn" onclick="copyLink()">Copy link</button></div>`);}
function venueBadge(v){return v.kind==='stay'?'b-stay':v.kind==='service'?'b-service':v.kind==='shop'?'b-shop':'b-cat';}
function allVenues(){return [...DATA.venues,...DATA.stays,...(DATA.services||[]),...(DATA.shops||[])];}
function detailVenue(id){const v=allVenues().find(x=>x.id===id);if(!v)return;
 openModal(`${v.photo?`<img src="${esc(v.photo)}" style="width:100%;border-radius:12px">`:''}
 <span class="badge ${venueBadge(v)}">${esc(v.category||v.kind)}</span>
 <h2>${esc(v.name)}</h2><p class="muted">${esc(v.address)} · ${esc(v.city)}, ${esc(v.state)}
 ${v.phone?' · '+esc(v.phone):''}</p><p>${esc(v.description)}</p>
 <div class="row"><a class="btn solid" target="_blank" rel="noopener"
 href="${directions(v.name,v.address,v.city,v.state)}">Get Directions</a>
 <button class="btn" onclick="copyLink()">Copy link</button>${heart('venue',v.id)}</div>`);}
function detailBand(id){const b=DATA.bands.find(x=>x.id===id);if(!b)return;
 const shows=DATA.shows.filter(s=>(s.band||'').toLowerCase()===b.name.toLowerCase());
 openModal(`<span class="badge b-show">${esc(b.genre)}</span><h2>${esc(b.name)}</h2>
 <p class="muted">${esc(b.city)}, ${esc(b.state)}</p><p>${esc(b.description)}</p>
 <h3>Upcoming shows</h3>${shows.length?shows.map(s=>`<p><b>${esc(s.headline)}</b><br>
 <span class="muted">${esc(s.venue)} · ${esc(s.city)} · ${when(s)}</span></p>`).join('')
 :'<p class="muted">No upcoming shows listed yet.</p>'}
 <div class="row"><button class="btn" onclick="copyLink()">Copy link</button>${heart('band',b.id)}</div>`);}
function listingCard(l){const[b,cls]=BADGE[l.kind];
 return `<div class="card">${l.photo?`<img src="${esc(l.photo)}">`:''}
 <span class="badge ${cls}">${b}</span><h3>${esc(l.headline)}</h3>
 <p class="muted">${esc(l.venue)}${l.address?' · '+esc(l.address):''} · ${esc(l.city)}</p>
 <p>${esc(l.details)}</p><p class="muted">${when(l)}</p>
 <div class="row"><button class="btn" onclick="detailListing(${l.id})">Details</button></div></div>`;}
function venueCard(v){return `<div class="card">${v.photo?`<img src="${esc(v.photo)}">`:''}
 <span class="badge ${venueBadge(v)}">${esc(v.category||v.kind)}</span>
 <h3>${esc(v.name)}</h3><p class="muted">${esc(v.city)}, ${esc(v.state)}<br>${esc(v.address)}
 ${v.phone?'<br>'+esc(v.phone):''}</p>
 <div class="row"><button class="btn" onclick="detailVenue(${v.id})">Details</button>
 <a class="btn" target="_blank" rel="noopener" href="${directions(v.name,v.address,v.city,v.state)}">Directions</a>
 ${heart('venue',v.id)}</div></div>`;}
function bandCard(b){return `<div class="card"><span class="badge b-show">${esc(b.genre)}</span>
 <h3>${esc(b.name)}</h3><p class="muted">${esc(b.city)}, ${esc(b.state)}</p>
 <p>${esc(b.description)}</p><div class="row">
 <button class="btn" onclick="detailBand(${b.id})">View shows</button>${heart('band',b.id)}</div></div>`;}
function inWindow(l){if(dateFilter==='all'||l.recurring)return true;
 const today=new Date(DATA.today+'T12:00:00');let end=new Date(today);
 if(dateFilter==='today'){}else if(dateFilter==='weekend'){
   end.setDate(end.getDate()+((7-end.getDay())%7));}else{end.setDate(end.getDate()+6);}
 const s=l.start_date?new Date(l.start_date+'T12:00:00'):today;
 const e=l.end_date?new Date(l.end_date+'T12:00:00'):s;
 return e>=today&&s<=end;}
function render(){
 document.querySelectorAll('nav button[data-tab]').forEach(b=>
   b.classList.toggle('on',b.dataset.tab===tab));
 const b=DATA.banner;
 $('banner').innerHTML=b?`<div class="eyebrow">Sponsored</div><h2>${esc(b.headline)}</h2>
  <p>${esc(b.details)}</p>${b.link_url?`<p class="btn">Order at ${esc(b.link_url.replace(/^https?:\/\//,''))}</p>`:''}<p class="muted">${esc(b.venue)} · ${esc(b.city)}, ${esc(b.state)}
  · ${fmtDate(b.start_date)} – ${fmtDate(b.end_date)}</p>`
 :`<div class="eyebrow">Your business here</div><h2>Put your special in the spotlight</h2>
  <p>Promote your business or event at the top of Local Spreads.</p>
  <span class="btn">Advertise here</span>`;
 const el=$('content');
 $('hero').style.display=tab==='discover'?'':'none';
 const PH={discover:'City, state, or ZIP — try Grafton or Alton, IL',
  restaurants:'Search restaurants & bars by name or town',
  stays:'Search places to stay by name or town',
  services:'Search services — plumbing, salon, auto…',
  shops:'Search shops by name or town',
  bands:'Search by band, genre, or town',saved:'Search your saved places'};
 $('q').placeholder=PH[tab]||PH.discover;
 if(tab==='discover'){
  let items=DATA.listings.filter(l=>inWindow(l)&&(catFilter==='all'||l.kind===catFilter)
    &&matchQ(l.headline,l.venue,l.city,l.state,l.details));
  el.innerHTML=`<h2 class="sec">What's happening</h2>
  <div class="pills">${[['all','All dates'],['today','Today'],['weekend','This weekend'],
    ['week','Next 7 days']].map(([v,t])=>`<button class="${dateFilter===v?'on':''}"
    onclick="dateFilter='${v}';render()">${t}</button>`).join('')}</div>
  <div class="pills">${[['all','All listings'],['food','Food specials'],['show','Live music'],
    ['drink','Drink specials']].map(([v,t])=>`<button class="${catFilter===v?'on':''}"
    onclick="catFilter='${v}';render()">${t}</button>`).join('')}</div>
  <div class="grid">${items.map(listingCard).join('')||'<p class="muted">Nothing listed here yet.</p>'}</div>`;
 }else if(['restaurants','stays','services','shops'].includes(tab)){
  const SRC={restaurants:[DATA.venues,'Restaurants & bars','No restaurants or bars listed yet.'],
   stays:[DATA.stays,'Places to Stay','No places to stay listed yet.'],
   services:[DATA.services||[],'Local Services','No services listed yet — add your business free with List or advertise.'],
   shops:[DATA.shops||[],'Shops','No shops listed yet — add your business free with List or advertise.']};
  const[src,title,empty]=SRC[tab];
  const list=src.filter(v=>matchQ(v.name,v.city,v.state,v.address,v.category,v.description));
  el.innerHTML=`<h2 class="sec">${title}</h2>
  <div class="grid">${list.map(venueCard).join('')||`<p class="muted">${query?'No matches — try another town.':empty}</p>`}</div>`;
 }else if(tab==='bands'){
  const list=DATA.bands.filter(b=>matchQ(b.name,b.genre,b.city,b.state));
  el.innerHTML=`<h2 class="sec">Bands</h2>
  <div class="grid">${list.map(bandCard).join('')||`<p class="muted">${query?'No bands match that search.':'No bands listed yet — add yours free with List or advertise.'}</p>`}</div>`;
 }else if(tab==='saved'){
  const vs=allVenues().filter(v=>isSaved('venue',v.id)
    &&matchQ(v.name,v.city,v.state,v.category));
  const bs=DATA.bands.filter(b=>isSaved('band',b.id)
    &&matchQ(b.name,b.genre,b.city,b.state));
  el.innerHTML=`<h2 class="sec">Saved</h2>`+((vs.length||bs.length)
   ?`<div class="grid">${vs.map(venueCard).join('')}${bs.map(bandCard).join('')}</div>`
   :`<p class="muted">${query?'Nothing saved matches that search.':
     'Nothing saved yet. Tap the heart on a place or band and it will show up here on this device.'}</p>`);
 }
}
function setTab(t){tab=t;query='';const q=$('q');if(q)q.value='';
 history.replaceState(null,'',t==='discover'?location.pathname:'#'+t);
 render();window.scrollTo({top:0,behavior:'smooth'});}
function doSearch(){query=$('q').value.trim();render();}
async function load(){const h=location.hash.replace('#','');
 if(['restaurants','stays','services','shops','bands','saved'].includes(h))tab=h;
 DATA=await(await fetch('/api/data')).json();render();}
load();
"""

JS_FORMS = r"""
const OPTIONS=[
 ['venue','Add a business','Free'],['band','Add a band','Free'],
 ['show','Post a live show','Free'],['food','Post a food special','$5/week, renews until cancelled'],
 ['drink','Post a drink special','$5/week, renews until cancelled'],
 ['banner','Advertise in the top banner','$9/week, renews until cancelled'],
 ['yearly','Yearly business plan','$99/year, renews until cancelled']];
function listOrAdvertise(){openModal(`<h2>List or advertise</h2>
 <p class="muted">Free listings go live right away. Paid posts show the price
 before checkout.</p>`+OPTIONS.map(([k,t,p])=>
 `<button class="opt" onclick="showForm('${k}')"><span>${t}</span><b>${p}</b></button>`).join(''));}
function stateSelect(){return `<label>State</label><select name="state">`+
 STATES_JS.map(s=>`<option ${s==='Illinois'?'selected':''}>${s}</option>`).join('')+'</select>';}
function dates(){const t=new Date(),e=new Date(Date.now()+6*864e5);
 const f=d=>d.toISOString().slice(0,10);
 return `<label>Start date</label><input type="date" name="start_date" value="${f(t)}">
 <label>End date</label><input type="date" name="end_date" value="${f(e)}">`;}
function photoField(){return `<label>Photo (optional, 2 MB max)</label>
 <input type="file" id="photo" accept="image/*">`;}
function showForm(kind){
 const F={
 venue:`<h2>Add a business</h2><p class="muted">Free listing.</p>
  <label>Business name *</label><input name="name" required maxlength="120">
  <label>Type</label><select name="venue_kind"><option value="restaurant">Restaurant / bar</option>
  <option value="stay">Place to stay</option>
  <option value="service">Local service (construction, plumbing, salon, auto…)</option>
  <option value="shop">Shop / retail</option></select>
  <label>Category</label><input name="category" placeholder="Barbecue, Hotel, Plumbing, Salon, Auto repair, Boutique…" maxlength="80">
  <label>City *</label><input name="city" required maxlength="80">${stateSelect()}
  <label>Address</label><input name="address" maxlength="160">
  <label>Phone</label><input name="phone" maxlength="40">
  <label>Website</label><input name="website" maxlength="300">
  <label>Description</label><textarea name="description" rows="3" maxlength="1000"></textarea>${photoField()}`,
 band:`<h2>Add a band</h2><p class="muted">Free listing.</p>
  <label>Band name *</label><input name="name" required maxlength="120">
  <label>Genre</label><input name="genre" maxlength="80">
  <label>City *</label><input name="city" required maxlength="80">${stateSelect()}
  <label>Website</label><input name="website" maxlength="300">
  <label>Description</label><textarea name="description" rows="3" maxlength="1000"></textarea>${photoField()}`,
 show:`<h2>Post a live show</h2><p class="muted">Free.</p>
  <label>Headline *</label><input name="headline" required maxlength="160">
  <label>Band</label><input name="band" maxlength="120">
  <label>Venue *</label><input name="venue" required maxlength="120">
  <label>City *</label><input name="city" required maxlength="80">${stateSelect()}
  <label>Address</label><input name="address" maxlength="160">
  <label>Date</label><input type="date" name="start_date" value="${new Date().toISOString().slice(0,10)}">
  <label>Start time</label><input name="start_time" placeholder="8:00 PM" maxlength="30">
  <label>Details</label><textarea name="details" rows="3" maxlength="1000"></textarea>${photoField()}`,
 food:`<h2>Post a food special</h2><p class="muted">$5/week, renews until cancelled.</p>${specialFields()}`,
 drink:`<h2>Post a drink special</h2><p class="muted">$5/week, renews until cancelled.</p>${specialFields()}`,
 banner:`<h2>Advertise in the top banner</h2><p class="muted">$9/week, renews until cancelled.
  The whole banner links to your page.</p>
  <label>Headline *</label><input name="headline" required maxlength="160">
  <label>Venue / business name *</label><input name="venue" required maxlength="120">
  <label>City *</label><input name="city" required maxlength="80">${stateSelect()}
  <label>Link URL (where the banner goes)</label>
  <input name="link_url" placeholder="https://yourbusiness.com" maxlength="500">
  <label>Details</label><textarea name="details" rows="3" maxlength="1000"></textarea>
  ${dates()}${photoField()}`,
 yearly:`<h2>Yearly business plan</h2><p class="muted">$99.00 per year — unlimited
  specials and live shows for one venue. Renews automatically each year
  until you cancel.</p>
  <label>Venue name *</label><input name="venue" required maxlength="120">
  <label>City *</label><input name="city" required maxlength="80">${stateSelect()}
  <label>Email *</label><input name="email" type="email" required maxlength="160">`};
 openModal(`<form id="subform">${F[kind]}
  <input class="hp" name="website_hp" tabindex="-1" autocomplete="off">
  <p class="err" id="formerr"></p>
  <div class="row"><button class="btn solid" type="submit">
  ${['venue','band','show'].includes(kind)?'Publish free listing':'Continue to checkout'}</button>
  <button class="btn" type="button" onclick="listOrAdvertise()">Back</button></div></form>`);
 $('subform').onsubmit=async ev=>{ev.preventDefault();
  const fd=new FormData(ev.target),body=Object.fromEntries(fd.entries());
  const file=$('photo')&&$('photo').files[0];
  if(file){if(file.size>2*1024*1024){$('formerr').textContent='Photo is too large (2 MB max).';return;}
   body.photo_data=await new Promise(r=>{const fr=new FileReader();
    fr.onload=()=>r(fr.result);fr.readAsDataURL(file);});}
  const res=await fetch('/api/submit/'+kind,{method:'POST',
   headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const out=await res.json();
  if(!res.ok){$('formerr').textContent=out.error||'Something went wrong.';return;}
  if(out.checkout_url){location.href=out.checkout_url;return;}
  closeModal();await load();alert('Published — it is live now.');};}
function specialFields(){return `
  <label>Headline *</label><input name="headline" required maxlength="160">
  <label>Venue *</label><input name="venue" required maxlength="120">
  <label>City *</label><input name="city" required maxlength="80">${stateSelect()}
  <label>Address</label><input name="address" maxlength="160">
  <label>Details</label><textarea name="details" rows="3" maxlength="1000"></textarea>
  ${dates()}${photoField()}`;}
"""

SITE_URL = "https://localspreads.com"
SEO_TITLE = ("Local Spreads — Restaurants, Bars, Daily Specials, Live Music, "
             "Services & Shops in Grafton, Alton & River Towns")
SEO_DESC = ("Find local restaurants, bars, daily food and drink specials, "
            "live music, places to stay, local services and shops in "
            "Grafton, Alton, Godfrey, Elsah, Jerseyville, Hardin and "
            "Mississippi River towns. List your business free on Local Spreads.")
SEO_KEYWORDS = ("local restaurants, bars, daily specials, food specials, "
                "drink specials, live music, bands, places to stay, local "
                "services, shops, Grafton IL, Alton IL, Godfrey IL, Elsah, "
                "Jerseyville, Hardin, river towns, Mississippi River")
# Inline SVG favicon: orange target mark on dark, matches the logo dot.
FAVICON_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"
               "<rect width='64' height='64' rx='14' fill='#141210'/>"
               "<circle cx='32' cy='32' r='20' fill='none' stroke='#f5a623' "
               "stroke-width='6'/><circle cx='32' cy='32' r='7' "
               "fill='#f5a623'/></svg>")
FAVICON_URI = "data:image/svg+xml," + quote_plus(FAVICON_SVG)
JSON_LD = json.dumps({
    "@context": "https://schema.org",
    "@graph": [
        {"@type": "WebSite", "name": "Local Spreads", "url": SITE_URL + "/",
         "description": SEO_DESC,
         "potentialAction": {"@type": "SearchAction",
                             "target": SITE_URL + "/?q={search_term_string}",
                             "query-input": "required name=search_term_string"}},
        {"@type": "Organization", "name": "Local Spreads",
         "url": SITE_URL + "/",
         "description": SEO_DESC,
         "areaServed": [{"@type": "City", "name": n} for n in
                        ("Grafton, IL", "Alton, IL", "Godfrey, IL",
                         "Elsah, IL", "Jerseyville, IL", "Hardin, IL")],
         "knowsAbout": ["restaurants", "bars", "daily specials",
                        "live music", "places to stay", "local services",
                        "shops"]},
    ]})
SEO_HEAD = f"""<title>{SEO_TITLE}</title>
<meta name="description" content="{SEO_DESC}">
<meta name="keywords" content="{SEO_KEYWORDS}">
<meta name="robots" content="index,follow">
<link rel="canonical" href="{SITE_URL}/">
<link rel="icon" type="image/svg+xml" href="{FAVICON_URI}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Local Spreads">
<meta property="og:title" content="{SEO_TITLE}">
<meta property="og:description" content="{SEO_DESC}">
<meta property="og:url" content="{SITE_URL}/">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{SEO_TITLE}">
<meta name="twitter:description" content="{SEO_DESC}">
<script type="application/ld+json">{JSON_LD}</script>"""

def robots_txt():
    return (f"User-agent: *\nAllow: /\nDisallow: /admin\n"
            f"Disallow: /checkout/\nDisallow: /api/\n"
            f"Sitemap: {SITE_URL}/sitemap.xml\n")

def sitemap_xml():
    urls = [("/", "1.0", "daily"), ("/#restaurants", "0.9", "daily"),
            ("/#stays", "0.8", "weekly"), ("/#services", "0.9", "weekly"),
            ("/#shops", "0.9", "weekly"), ("/#bands", "0.8", "daily")]
    items = "".join(
        f"<url><loc>{SITE_URL}{p}</loc><changefreq>{f}</changefreq>"
        f"<priority>{pr}</priority></url>" for p, pr, f in urls)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            f"{items}</urlset>")

def homepage():
    banner = active_banner()
    if banner and banner.get("link_url"):
        banner_open = (f'<a class="banner" id="banner" href="{html.escape(banner["link_url"], quote=True)}"'
                       ' target="_blank" rel="noopener">')
        banner_close = "</a>"
    else:
        banner_open = '<a class="banner" id="banner" href="#" onclick="listOrAdvertise();return false">'
        banner_close = "</a>"
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
{SEO_HEAD}
<style>{CSS}</style></head><body>
<header><div class="logo"><span class="dot">◎</span> LOCAL <span class="sp">SPREADS</span></div>
<nav>
<button data-tab="discover" onclick="setTab('discover')">Discover</button>
<button data-tab="restaurants" onclick="setTab('restaurants')">Restaurants &amp; bars</button>
<button data-tab="stays" onclick="setTab('stays')">Places to Stay</button>
<button data-tab="services" onclick="setTab('services')">Services</button>
<button data-tab="shops" onclick="setTab('shops')">Shops</button>
<button data-tab="bands" onclick="setTab('bands')">Bands</button>
<button data-tab="saved" onclick="setTab('saved')">Saved</button>
<button class="pillbtn" onclick="listOrAdvertise()">+ List or advertise</button>
</nav></header>
<main>
{banner_open}<div class="eyebrow">Your business here</div>
<h2>Put your special in the spotlight</h2>{banner_close}
<section class="hero" id="hero"><div class="eyebrow">Restaurants · Specials · Live Music · Services · Shops</div>
<h1>Find local restaurants, <span class="hl">daily specials, and live music.</span></h1>
<p>Search any U.S. town for places to eat and drink, what's on special, who's playing,
where to stay, and local services and shops.</p></section>
<div class="searchcard"><input id="q" placeholder="City, state, or ZIP — try Grafton or Alton, IL"
 onkeydown="if(event.key==='Enter')doSearch()" oninput="doSearch()">
<button class="btn solid" onclick="doSearch()">Search</button></div>
<section id="content"></section>
</main>
<footer><div class="logo"><span class="dot">◎</span> LOCAL <span class="sp">SPREADS</span></div>
<p class="muted">Restaurants, specials, live music, services, and shops across the U.S.</p>
<button class="btn" onclick="listOrAdvertise()">List or advertise</button></footer>
<div class="modal" id="modal" onclick="if(event.target===this)closeModal()">
<div class="sheet" id="sheet"></div></div>
<script>const STATES_JS={json.dumps(STATES)};</script>
<script>{JS}</script><script>{JS_FORMS}</script>
</body></html>"""

def checkout_page(order, notice=""):
    amount = order["amount_cents"] / 100
    if order["status"] == "paid":
        body = ('<p class="ok">Paid — your post is live.</p>'
                '<p><a class="btn solid" href="/">Back to Local Spreads</a></p>')
    elif DEMO_PAYMENTS:
        body = f"""<p><b>{html.escape(order['label'])}</b></p>
        <p>Total: <b>${amount:.2f}</b> · Due today: <b>$0.00</b></p>
        <p class="muted">Test mode — no payment details are collected and no charge
        will be made. (Live Stripe checkout turns on when Stripe keys are configured;
        see README.)</p>
        <form method="post" action="/checkout/{order['id']}/confirm">
        <button class="btn solid" type="submit">Publish (test mode)</button></form>"""
    else:
        note = ""
        if notice == "success":
            note = ('<p class="ok">Payment received — confirming with Stripe. '
                    'Refresh in a few seconds; your post goes live as soon '
                    'as confirmation lands.</p>')
        elif notice == "canceled":
            note = '<p class="muted">Checkout canceled — no charge was made.</p>'
        period = "year" if order["item_type"] == "yearly" else "week"
        recur = (f'<p class="muted">This is a subscription: ${amount:.2f} '
                 f'charged today and automatically each {period} until '
                 'you cancel.</p>')
        body = f"""{note}<p><b>{html.escape(order['label'])}</b></p>
        <p>Total due today: <b>${amount:.2f}</b></p>{recur}
        <p class="muted">You will pay on Stripe's secure checkout page.
        Your post goes live once Stripe confirms payment.</p>
        <form method="post" action="/checkout/{order['id']}/pay">
        <button class="btn solid" type="submit">Pay ${amount:.2f} with Stripe</button></form>"""
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Checkout — Local Spreads</title><meta name="robots" content="noindex"><style>{CSS}</style></head><body><main>
<div class="logo"><span class="dot">◎</span> LOCAL <span class="sp">SPREADS</span></div>
<h2 class="sec">Review &amp; checkout</h2><div class="card">{body}</div>
</main></body></html>"""

# ---------------------------------------------------------------- admin
def admin_token():
    return hmac.new(ADMIN_PASSWORD.encode(), b"local-spreads-admin",
                    hashlib.sha256).hexdigest()

def is_admin(handler):
    cookie = handler.headers.get("Cookie", "")
    return f"ls_admin={admin_token()}" in cookie

def admin_page(msg=""):
    def table(title, items, kind):
        out = [f"<h2 class='sec'>{title}</h2>"]
        if not items:
            out.append("<p class='muted'>None.</p>")
        for it in items:
            name = it.get("headline") or it.get("name") or it.get("venue") or ""
            extra = ""
            if kind == "yearly_plans":
                extra = (f" <span class='muted'>expires "
                         f"{html.escape(str(it.get('expiry_date') or ''))}"
                         f"{' · subscription on file' if it.get('stripe_subscription_id') else ''}</span>")
            if kind == "banners":
                extra = f"""<form method="post" action="/admin/action" style="display:inline">
                <input type="hidden" name="kind" value="banners">
                <input type="hidden" name="id" value="{it['id']}">
                <input type="date" name="start_date" value="{html.escape(it['start_date'] or '')}" style="width:auto">
                <input type="date" name="end_date" value="{html.escape(it['end_date'] or '')}" style="width:auto">
                <button class="btn" name="action" value="dates">Save dates</button>
                <button class="btn" name="action" value="force">Make active banner</button></form>"""
            out.append(f"""<div class="card"><b>#{it['id']} {html.escape(str(name))}</b>
            <span class="muted">{html.escape(str(it.get('kind','')))} ·
            {html.escape(str(it.get('city','')))} · status: {html.escape(str(it.get('status','')))}
            {('· ' + html.escape(it['link_url'])) if it.get('link_url') else ''}</span>
            <div class="row">
            <form method="post" action="/admin/action" style="display:inline">
            <input type="hidden" name="kind" value="{kind}">
            <input type="hidden" name="id" value="{it['id']}">
            <button class="btn" name="action" value="approve">Approve</button>
            <button class="btn" name="action" value="remove">Remove</button></form>{extra}</div></div>""")
        return "".join(out)
    orders = rows("SELECT * FROM orders ORDER BY id DESC LIMIT 50")
    order_html = "".join(
        f"<div class='card'>#{o['id']} {html.escape(o['item_type'])} item {o['item_id']} — "
        f"${o['amount_cents']/100:.2f} · {html.escape(o['status'])} · {html.escape(o['provider'])}"
        f" · {html.escape(o['created_at'] or '')}</div>" for o in orders) or "<p class='muted'>None.</p>"
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Admin — Local Spreads</title><meta name="robots" content="noindex"><style>{CSS}</style></head><body><main>
<h1>Local Spreads admin</h1>{('<p class=ok>'+html.escape(msg)+'</p>') if msg else ''}
{table("Banners", rows("SELECT * FROM banners ORDER BY id DESC"), "banners")}
{table("Specials & shows", rows("SELECT * FROM listings ORDER BY id DESC"), "listings")}
{table("Venues", rows("SELECT * FROM venues ORDER BY id DESC"), "venues")}
{table("Bands", rows("SELECT * FROM bands ORDER BY id DESC"), "bands")}
{table("Yearly plans", rows("SELECT * FROM yearly_plans ORDER BY id DESC"), "yearly_plans")}
<h2 class="sec">Orders</h2>{order_html}
</main></body></html>"""

ADMIN_TABLES = {"banners", "listings", "venues", "bands", "yearly_plans"}

def admin_action(form):
    kind = form.get("kind", [""])[0]
    if kind not in ADMIN_TABLES:
        return "Unknown section."
    item_id = int(form.get("id", ["0"])[0])
    action = form.get("action", [""])[0]
    conn = db()
    if action == "approve":
        conn.execute(f"UPDATE {kind} SET status='approved' WHERE id=?", (item_id,))
    elif action == "remove":
        conn.execute(f"DELETE FROM {kind} WHERE id=?", (item_id,))
    elif action == "force" and kind == "banners":
        conn.execute("UPDATE banners SET force_active=0")
        conn.execute("UPDATE banners SET force_active=1,status='approved' WHERE id=?", (item_id,))
    elif action == "dates" and kind == "banners":
        start = valid_date(form.get("start_date", [""])[0])
        end = valid_date(form.get("end_date", [""])[0])
        if start and end:
            conn.execute("UPDATE banners SET start_date=?,end_date=? WHERE id=?",
                         (start, end, item_id))
    conn.commit()
    conn.close()
    return "Done."

# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, body, ctype="text/html; charset=utf-8", status=200, extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, status=200):
        self.send_body(json.dumps(obj), "application/json", status)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("Request too large.")
        return self.rfile.read(length) if length else b""

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self.send_body(homepage())
        elif path == "/robots.txt":
            self.send_body(robots_txt(), "text/plain; charset=utf-8")
        elif path == "/sitemap.xml":
            self.send_body(sitemap_xml(), "application/xml; charset=utf-8")
        elif path in ("/favicon.ico", "/favicon.svg"):
            self.send_body(FAVICON_SVG, "image/svg+xml")
        elif path == "/api/data":
            self.send_json(public_data())
        elif path == "/health":
            self.send_json({"ok": True, "demo_payments": DEMO_PAYMENTS})
        elif path.startswith("/checkout/"):
            try:
                order = order_summary(int(path.split("/")[2]))
            except Exception:
                order = None
            query = parse_qs(urlparse(self.path).query)
            notice = ("success" if "success" in query
                      else "canceled" if "canceled" in query else "")
            self.send_body(checkout_page(order, notice) if order
                           else "Order not found.",
                           status=200 if order else 404)
        elif path.startswith("/uploads/"):
            name = os.path.basename(path)
            full = os.path.join(UPLOAD_DIR, name)
            if os.path.isfile(full):
                ext = name.rsplit(".", 1)[-1].lower()
                ctype = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp",
                         "gif": "image/gif"}.get(ext, "application/octet-stream")
                with open(full, "rb") as fh:
                    self.send_body(fh.read(), ctype)
            else:
                self.send_body("Not found.", status=404)
        elif path == "/admin":
            if is_admin(self):
                self.send_body(admin_page())
            else:
                self.send_body(f"""<!DOCTYPE html><html><head><meta charset="utf-8">
                <title>Admin login</title><style>{CSS}</style></head><body><main>
                <h1>Local Spreads admin</h1><form method="post" action="/admin/login">
                <label>Password</label><input type="password" name="password">
                <div class="row"><button class="btn solid">Log in</button></div>
                </form></main></body></html>""")
        else:
            self.send_body("Not found.", status=404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            raw = self.read_body()
            if path.startswith("/api/submit/"):
                kind = path.rsplit("/", 1)[-1]
                if kind not in FREE_TYPES | PAID_TYPES:
                    return self.send_json({"error": "Unknown type."}, 404)
                if not rate_ok(self.client_address[0]):
                    return self.send_json({"error": "Too many submissions — try later."}, 429)
                fields = json.loads(raw or b"{}")
                item_id, order_id = submit(kind, fields)
                out = {"ok": True, "id": item_id}
                if order_id:
                    out["checkout_url"] = f"/checkout/{order_id}"
                return self.send_json(out)
            if path.startswith("/checkout/") and path.endswith("/pay"):
                if DEMO_PAYMENTS:
                    return self.send_body("Demo mode — use the test publish "
                                          "button.", status=501)
                if not STRIPE_WEBHOOK_SECRET:
                    # Never take money we cannot confirm/activate.
                    return self.send_body(
                        "Payments are not fully configured yet. "
                        "Please try again later.", status=503)
                order = order_summary(int(path.split("/")[2]))
                if not order:
                    return self.send_body("Order not found.", status=404)
                if order["status"] == "paid":
                    return self.send_body(checkout_page(order))
                link_key = order["item_type"] if order["item_type"] in (
                    "banner", "yearly") else "special"
                if PAYMENT_LINKS.get(link_key):
                    url = (f"{PAYMENT_LINKS[link_key]}"
                           f"?client_reference_id={order['id']}")
                else:
                    try:
                        url = create_stripe_checkout_session(order)
                    except RuntimeError as exc:
                        return self.send_body(str(exc), status=502)
                return self.send_body("", status=303,
                                      extra={"Location": url})
            if path.startswith("/checkout/") and path.endswith("/confirm"):
                if not DEMO_PAYMENTS:
                    return self.send_body("Use the Stripe pay button.",
                                          status=501)
                order_id = int(path.split("/")[2])
                if not confirm_order(order_id):
                    return self.send_body("Order not found.", status=404)
                return self.send_body(checkout_page(order_summary(order_id)))
            if path == "/stripe/webhook":
                status, out = handle_stripe_webhook(
                    raw, self.headers.get("Stripe-Signature", ""))
                return self.send_json(out, status)
            form = parse_qs(raw.decode())
            if path == "/admin/login":
                if hmac.compare_digest(form.get("password", [""])[0], ADMIN_PASSWORD):
                    return self.send_body(admin_page("Logged in."), extra={
                        "Set-Cookie": f"ls_admin={admin_token()}; HttpOnly; Path=/; SameSite=Lax"})
                return self.send_body("Wrong password.", status=403)
            if path == "/admin/action":
                if not is_admin(self):
                    return self.send_body("Log in first.", status=403)
                return self.send_body(admin_page(admin_action(form)))
            self.send_body("Not found.", status=404)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:  # keep the server up; surface a plain error
            self.send_json({"error": f"Server error: {exc}"}, 500)

def main():
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Local Spreads on http://0.0.0.0:{PORT} "
          f"({'demo payments' if DEMO_PAYMENTS else 'Stripe Checkout live'})")
    server.serve_forever()

if __name__ == "__main__":
    main()
