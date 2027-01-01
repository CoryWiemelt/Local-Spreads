# Local Spreads

Local discovery for restaurants & bars, daily food/drink specials, live music,
places to stay, and bands — rebuilt with a real backend so listings and banners
save server-side and show to every visitor (the old chatgpt.site version was a
demo that stored posts only on one device).

Python 3.12 standard library only (`http.server` + `sqlite3`). No pip installs.

## Run locally

```bash
cd ~/workspace/local-spreads
python3 app.py            # http://localhost:8000
PORT=9000 python3 app.py  # custom port
```

First run creates `local_spreads.db` (SQLite) and seeds it: Grafton/Alton, IL
venues, places to stay, bands, the Hawg Pit $2 drink special, the Peach Live
New Year's Eve show, and the Hawg Pit Pitmaster Bundle top banner
(Dec 28, 2026 – Jan 3, 2027, linking to hawgpitbarbeque.com). Delete the `.db`
file to reseed from scratch. Uploaded photos land in `uploads/`.

## What's in it

- Tabs: Discover (hero + date/category filters over specials & shows),
  Restaurants & bars, Places to Stay, Services, Shops, Bands, Saved
  (hearts, stored in the visitor's browser localStorage). Each tab shows
  only its own category — the hero headline is Discover-only; the search
  box stays visible on every tab and filters that tab (switching tabs
  clears the search). The paid top banner shows on all tabs.
- Top banner: active paid banner from the DB, whole banner clickable to its
  link URL; otherwise the "Your business here / Advertise here" placeholder.
- Search filters the seeded directory by city/state/ZIP text. Default area is
  Alton/Grafton, IL. (No external places API in v1 — see below.)
- List or advertise (prices shown before checkout):
  - Add a restaurant/bar — Free · Add a band — Free · Post a live show — Free
    (go live immediately)
  - Food special — $5/week · Drink special — $5/week
  - Top banner — **$9/week** · Yearly business plan — $99/year
    All paid items are **subscriptions, recurring until cancelled**
    (yearly = unlimited specials & shows for one venue)
  - Paid items publish only after payment is confirmed (or admin approval).
  - Specials/banners auto-hide after their end date; yearly plans record an
    expiry date.
- Admin at `/admin`: approve/remove listings, specials, banners, venues,
  bands, yearly plans; edit banner dates; force a banner active; view orders.

## Environment variables

| Var | Default | Purpose |
|---|---|---|
| `PORT` | `8000` | Listen port |
| `ADMIN_PASSWORD` | `localspreads-admin` | **Local dev only — set a real one before deploying** |
| `DATABASE_PATH` | `./local_spreads.db` | SQLite file location |
| `STRIPE_SECRET_KEY` | _(unset)_ | Presence switches payments out of demo mode |
| `STRIPE_WEBHOOK_SECRET` | _(unset)_ | Verifies Stripe webhook signatures; required to take payments |
| `BASE_URL` | `https://localspreads.com` | Public URL for Stripe success/cancel redirects |
| `STRIPE_LINK_BANNER` / `STRIPE_LINK_SPECIAL` | one-time links (replace!) | Must point to **subscription** Payment Links: $9/week banner, $5/week special, recurring until cancelled |
| `STRIPE_LINK_YEARLY` | one-time $99 link (replace!) | Must point to a **subscription** Payment Link: $99/year recurring until cancelled |

## Payments: Stripe Checkout (wired, keys pending)

With no Stripe keys set, checkout is a clearly-marked **test mode**: the review
page shows the total, "Due today: $0.00", and a Publish button. No payment
details are collected and no charge is made. Orders are recorded with
`provider='demo'`. This is the current live behavior until keys are added.

With keys set, the flow is real Stripe Checkout (stdlib `urllib` only, no
pip packages):

1. Buyer submits a paid item (banner $9, special $5, yearly $99) and lands on
   `/checkout/<order_id>`.
2. "Pay with Stripe" POSTs to `/checkout/<order_id>/pay`, which creates a
   Stripe Checkout Session server-side (`POST api.stripe.com/v1/checkout/sessions`,
   amount from the order row/`PRICES`, order id in metadata +
   `client_reference_id`, per-order idempotency key) and 303-redirects the
   buyer to Stripe's hosted payment page.
3. Stripe redirects back to `BASE_URL/checkout/<order_id>?success=1` (or
   `?canceled=1`). The success page alone **never** activates anything.
4. Stripe POSTs `checkout.session.completed` to
   **`https://localspreads.com/stripe/webhook`**. The app verifies the
   `Stripe-Signature` HMAC-SHA256 with `STRIPE_WEBHOOK_SECRET` (5-minute
   tolerance), checks amount/currency against the order, then calls
   `confirm_order()` — idempotent, so duplicate webhooks are harmless.
   Bad signatures get HTTP 400.
5. Safety: if `STRIPE_SECRET_KEY` is set but `STRIPE_WEBHOOK_SECRET` is not,
   the pay button returns 503 — the app refuses to take money it cannot
   confirm/activate.

Tests (fake secret, stubbed HTTP, no network): `python3 test_stripe.py`.

### Turning it on (Cory)

1. In Stripe Dashboard → Developers → API keys, copy the **secret key**
   (`sk_live_…`). Test first with `sk_test_…` if preferred.
2. In Stripe Dashboard → Developers → Webhooks, add endpoint
   `https://localspreads.com/stripe/webhook`, event
   `checkout.session.completed`, and copy its **signing secret** (`whsec_…`).
3. In Render → local-spreads service → Environment, add
   `STRIPE_SECRET_KEY` and `STRIPE_WEBHOOK_SECRET` (and `BASE_URL` only if
   the public URL ever differs). Enter values **only** in the Render
   dashboard / secure entry — never in chat, never committed to git.
4. Deploy/restart, then buy one $9 banner end-to-end and confirm it goes
   live and the order shows `paid`/`stripe` in `/admin`. Refund that test
   charge in Stripe if it was a live key.

## Deploying (later, not done yet)

- Any host that runs Python works (Render, Railway, a VPS). Start command:
  `python3 app.py`; set `PORT` (hosts usually inject it), `ADMIN_PASSWORD`,
  and the Stripe vars.
- SQLite + `uploads/` need a **persistent disk** on the host, or move
  `DATABASE_PATH`/`uploads` to attached storage. On hosts with ephemeral
  filesystems (e.g. plain Vercel functions) data would reset — prefer a
  small persistent-disk service, or migrate to Postgres + object storage.
- **localspreads.com** DNS was pointed at Render on 2027-01-01 (GoDaddy
  A `@` → 216.24.57.1, CNAME `www` → local-spreads.onrender.com; Render
  custom domains added). Verify HTTPS is live before adding Stripe keys,
  since the webhook endpoint depends on it.

## Later steps / known limits

- External places data (Google Places or similar) so search works for any
  U.S. town, not just seeded listings.
- User accounts for businesses (edit own listings, yearly-plan self-serve
  posting without per-item checkout).
- Email receipts/notifications; image resizing for uploads.
- Rate limiting is a simple per-IP brake; add a CAPTCHA if spam shows up.

## Recurring subscriptions (all paid items)

Banner ($9/week), specials ($5/week), and yearly plan ($99/year) are all
subscriptions until cancelled. Code support (2027-01-01):

- `STRIPE_LINK_BANNER` / `STRIPE_LINK_SPECIAL` / `STRIPE_LINK_YEARLY`
  must be Stripe **subscription** Payment Links ($9/week, $5/week,
  $99/year). The app appends `?client_reference_id=<order_id>`
  exactly as for the other links; Stripe carries that onto the Checkout
  Session. (The secret-key API fallback also creates a subscription
  sessions: `mode=subscription`, weekly/yearly recurring price.)
- Webhook events the endpoint must subscribe to:
  `checkout.session.completed`, `invoice.paid`,
  `customer.subscription.deleted`.
  - `checkout.session.completed` confirms the order, stores
    `stripe_subscription_id` / `stripe_customer_id` on the item
    (banner/listing/yearly plan), and dates run from payment
    (weekly: +6 days end; yearly expiry +365 days).
  - `invoice.paid` with `billing_reason=subscription_cycle` is a renewal.
    Invoices have no `client_reference_id`, so the plan is matched by the
    stored subscription id; end date/expiry extends to the invoice line
    period end (fallback +7 days weekly / +365 yearly). Amount/currency
    validated per item kind. The first invoice (`subscription_create`) does not double-extend,
    and duplicate delivery of an invoice is a no-op (`last_invoice_id`).
  - `customer.subscription.deleted` marks the item `cancelled` (hidden). Cancelling
    at period end keeps the plan approved until Stripe ends it, which is
    when this event fires.
- Customers cancel through Stripe (customer portal / receipt links /
  dashboard) — there is no in-app cancel button yet.
- Still to do outside the code: create $9/week + $5/week subscription
  Payment Links in Stripe, swap `STRIPE_LINK_BANNER`/`STRIPE_LINK_SPECIAL`
  defaults (or Render env), ensure webhook has the three events above,
  and deactivate old one-time links.
