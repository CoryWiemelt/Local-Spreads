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

- Tabs: Discover (date + category filters), Restaurants & bars, Places to
  Stay, Bands, Saved (hearts, stored in the visitor's browser localStorage).
- Top banner: active paid banner from the DB, whole banner clickable to its
  link URL; otherwise the "Your business here / Advertise here" placeholder.
- Search filters the seeded directory by city/state/ZIP text. Default area is
  Alton/Grafton, IL. (No external places API in v1 — see below.)
- List or advertise (prices shown before checkout):
  - Add a restaurant/bar — Free · Add a band — Free · Post a live show — Free
    (go live immediately)
  - Food special — $5 / 7 days · Drink special — $5 / 7 days
  - Top banner — **$9 / 7 days** · Yearly business plan — $99 / year,
    unlimited specials & shows for one venue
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
| `STRIPE_WEBHOOK_SECRET` | _(unset)_ | For verifying Stripe webhooks |

## Payments: demo mode now, Stripe next

With no Stripe keys set, checkout is a clearly-marked **test mode**: the review
page shows the total, "Due today: $0.00", and a Publish button. No payment
details are collected and no charge is made. Orders are still recorded in the
`orders` table with `provider='demo'`.

To go live with Stripe (integration points are marked `TODO(stripe)` in
`app.py`):

1. Create a Stripe account / use Cory's existing one; get the secret key.
2. In `checkout_page()`, when `STRIPE_SECRET_KEY` is set, create a Stripe
   Checkout Session for the order amount with success/cancel URLs, and
   redirect the buyer there.
3. Implement `/stripe/webhook`: verify the `Stripe-Signature` header with
   `STRIPE_WEBHOOK_SECRET`, and on `checkout.session.completed` call the
   existing `confirm_order(order_id)` — it marks the order paid and activates
   the special/banner/plan. Never activate from the success URL alone.
4. Set both env vars on the host. Do not commit keys.

## Deploying (later, not done yet)

- Any host that runs Python works (Render, Railway, a VPS). Start command:
  `python3 app.py`; set `PORT` (hosts usually inject it), `ADMIN_PASSWORD`,
  and the Stripe vars.
- SQLite + `uploads/` need a **persistent disk** on the host, or move
  `DATABASE_PATH`/`uploads` to attached storage. On hosts with ephemeral
  filesystems (e.g. plain Vercel functions) data would reset — prefer a
  small persistent-disk service, or migrate to Postgres + object storage.
- Point **localspreads.com** at the host: it's currently a parked GoDaddy
  page. In GoDaddy DNS, replace the parking records with the host's
  A/CNAME records and enable HTTPS on the host. (Not done — Cory's call.)

## Later steps / known limits

- External places data (Google Places or similar) so search works for any
  U.S. town, not just seeded listings.
- User accounts for businesses (edit own listings, yearly-plan self-serve
  posting without per-item checkout).
- Email receipts/notifications; image resizing for uploads.
- Rate limiting is a simple per-IP brake; add a CAPTCHA if spam shows up.
