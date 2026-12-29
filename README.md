# Smart Deal Finder — Reusable Wishlist & Deal Matching Platform

Engine-first, low-compute, fast-response wishlist-based deal matching platform for Telegram — with **hybrid matching (Exact + RapidFuzz + hard attribute/variant/accessory gates)**, **4-layer price-aware deduplication**, a **durable PostgreSQL outbox** (no Redis/Celery needed), and **smart cached Affiliaters + EarnKaro affiliate link conversion**.

## Architecture

- **1 FastAPI app, 3 clean logical layers:**
  - `POST /webhooks/listener` — receives forwarded deals / group posts / admin channel posts (Bot API Token A) and edits (`EXPIRED` / `OOS`).
  - `app/services/` — pure deal engine independent of Telegram (parse → normalize → 4-layer dedup → SQL candidate retrieval → hard gates + RapidFuzz score → **convert ONCE via Affiliaters/EarnKaro only when ≥ 1 match** → outbox bulk insert).
  - `POST /webhooks/wishlist` — handles user commands (`/start`, `/add`, `/list`, `/remove`, `/pause`, `/resume`) (Bot API Token B).
  - `POST /api/v1/*` — scoped REST API (`X-API-Key`: `ingest`, `bot`, `admin`) so WhatsApp, a web app, or TopDealsFinder can reuse the exact same engine later.

### Affiliate Routing (Always `convert_only`, Cached Once Per Deal)

| Platform | Priority Order | Endpoint |
|---|---|---|
| `amazon` | Affiliaters → EarnKaro fallback | `https://app-api.affiliaters.in/api/converter/public` |
| `flipkart`, `myntra`, `ajio`, `croma`, etc. | EarnKaro → Affiliaters fallback | `https://ekaro-api.affiliaters.in/api/converter/public` |

- Unmatched deals and duplicate deals trigger **0** affiliate API calls.
- A deal matching 500 users triggers **1** affiliate API call (cached on `deals.affiliate_url`).
- Built-in sliding-window rate limiter (`55/min`) and circuit breakers for `429`, `401`, and `inactive plan` errors.
- Always sends `"convert_option": "convert_only"` (never auto-posts to external channels).

## Quickstart (Local)

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
copy .env.example .env
# Edit .env with your keys / Neon DATABASE_URL
pytest
uvicorn app.main:app --reload
```

## Database Migrations (Neon PostgreSQL)

Set `DATABASE_URL` (pooled Neon URL) and `DATABASE_DIRECT_URL` (direct Neon URL) in `.env`, then run:

```bash
alembic upgrade head
```

## Setting Telegram Webhooks (After Deploy on Render)

```bash
# Listener Bot
curl "https://api.telegram.org/bot<LISTENER_BOT_TOKEN>/setWebhook?url=https://<YOUR_DOMAIN>/webhooks/listener&secret_token=<LISTENER_WEBHOOK_SECRET>"

# Wishlist Bot
curl "https://api.telegram.org/bot<WISHLIST_BOT_TOKEN>/setWebhook?url=https://<YOUR_DOMAIN>/webhooks/wishlist&secret_token=<WISHLIST_WEBHOOK_SECRET>"
```

## Wishlist Bot Commands

- `/add Samsung 990 EVO SSD 1TB | 5000`
- `/add iPhone 16 | 45000 | platform: amazon, flipkart | exclude: cover`
- `/add Royal Enfield accessories | discount: 30`
- `/list` — view saved wishlists
- `/remove <id>` — disable a wishlist
- `/pause` / `/resume` — control alert delivery

## Dry-Run Match Debugger

Inspect how the engine parses a raw deal and why each wishlist matched or got rejected — without saving the deal or calling EarnKaro/Affiliaters:

```bash
curl -X POST http://localhost:8000/api/v1/deals/dry-run \
  -H "X-API-Key: change-me-dev-key" \
  -H "Content-Type: application/json" \
  -d '{"raw_text": "iPhone 16 Back Cover ₹299 https://www.amazon.in/dp/B0COV12345"}'
```

## Sankmo-Style Auto-Forwarder (Public & Private Third-Party Channels)

To monitor **third-party public (`@channel`) and private (`https://t.me/+...`) channels** without asking end-users to log in, run **one dedicated secondary Telegram account** on your server:

1. Install the optional `userbot` dependency:
   ```bash
   uv pip install -e ".[userbot]"
   ```
2. Get `TG_API_ID` and `TG_API_HASH` from https://my.telegram.org (using a **dedicated secondary account**, never your personal account) and add them + `ENGINE_INGEST_API_KEY` (your `listener` key) to `.env`.
3. Run one-time login (saves gitignored `./sessions/deal_worker.session` and prints `TG_SESSION_STRING` for cloud deploys):
   ```bash
   python -m bots.userbot_forwarder --login
   ```
4. Add channels dynamically anytime (zero restarts — the worker syncs every 60s and auto-joins safely):
   ```bash
   curl -X POST http://localhost:8000/api/v1/sources \
     -H "X-API-Key: <LISTENER_INGEST_KEY>" \
     -H "Content-Type: application/json" \
     -d '{"name": "Amazon Loot", "source_type": "telegram_userbot", "identifier": "https://t.me/+YOUR_INVITE_LINK"}'
   ```
5. Start the worker:
   ```bash
   python -m bots.userbot_forwarder
   ```
   Pause/remove any channel anytime with `PATCH` / `DELETE /api/v1/sources/{id}`.
