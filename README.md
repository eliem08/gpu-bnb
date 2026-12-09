<!-- sell-kit:start -->
# GPU BnB

[![CI](https://github.com/eliem08/gpu-bnb/actions/workflows/ci.yml/badge.svg)](https://github.com/eliem08/gpu-bnb/actions/workflows/ci.yml)

> **Rent out the GPUs you are not using, by the hour.**

**Who it's for:** People and labs with idle GPUs, and the developers who need short bursts of compute.

**The problem:** Idle GPUs earn nothing, and renters can't easily find trustworthy short-term capacity.

**What you get:** Listings with availability windows, overlap-safe booking for multi-GPU rigs, pricing and fees, cancellations and host reliability scores. Payouts go to hosts through Stripe Connect, exactly once.

## Quickstart

Customers receive a release archive with the wheel and the examples. Python 3.10+ and no other dependencies.

```bash
pip install gpu_bnb-0.1.0-py3-none-any.whl
gpu-bnb host-list maya --gpu "RTX 4090" --vram-gb 24 --hourly 0.6 --window 18-24 --store gpu-bnb.json
gpu-bnb find --start 2026-12-01T18:00 --end 2026-12-01T22:00 --min-vram 24 --store gpu-bnb.json
gpu-bnb book L1 sam --start 2026-12-01T18:00 --end 2026-12-01T22:00 --store gpu-bnb.json
```

## Web app and API

Every command is also a JSON API endpoint and a browser form, served by the built-in web app.

```bash
gpu-bnb-web --port 8000          # then open http://127.0.0.1:8000
gpu-bnb-web keys create --label "first customer"   # prints an API key (stored hashed)
docker build -t gpu-bnb . && docker run -p 8000:8000 -e API_KEYS=sk_... -v gpu-bnb-data:/data gpu-bnb
```

Every API call needs `Authorization: Bearer <key>` once any key exists; a server on a public address refuses to start without one. Calls are rate-limited per key (60/min, `--rate`) and metered: `gpu-bnb-web usage` prints calls per key for billing.

Endpoints: `POST /api/demo`, `POST /api/search`, `POST /api/host-list`, `POST /api/find`, `POST /api/market-rates`, `POST /api/book`, `POST /api/cancel`, `POST /api/complete`, `POST /api/listings`, `POST /api/bookings`, `POST /api/payouts`, `POST /api/payee-onboard`, `POST /api/payee-status`, `POST /api/payout-send`, `POST /api/fund`, `POST /api/fund-status`, `POST /api/host-access`, `POST /api/access-run`, `POST /api/access`, plus `GET /healthz` and `GET /api/spec` (machine-readable field list).
Files are sent as `{"name": ..., "content": ...}`, folders as `{"files": [...]}` or a base64 zip.

## Deploy and sell

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/eliem08/gpu-bnb)

`render.yaml` (one click, above) and `fly.toml` (`fly launch --copy-config`) both run the Dockerfile with a persistent `/data` volume and a `/healthz` check.
To sell self-serve, set four variables and point a Stripe webhook at `https://<your-host>/billing/webhook` (events `checkout.session.completed` and `customer.subscription.deleted`):

| Variable | Example |
|---|---|
| `STRIPE_SECRET_KEY` | `sk_live_...` |
| `STRIPE_WEBHOOK_SECRET` | `whsec_...` |
| `STRIPE_PRICES` | `team=price_123,business=price_456` |
| `PUBLIC_URL` | `https://gpu-bnb.example.com` |
| `PLAN_QUOTAS` (optional) | `team=10000,business=250000` successful calls per key per month |

Buyers pick a plan on `/pricing`, pay on Stripe Checkout and see their API key once on the success page. Cancelling the subscription revokes the key. A selling server always requires a key.

## Pricing

Monthly plans start with a 14-day free trial. Prices in USD, billed monthly unless noted.

| Plan | Price | Includes |
|---|---|---|
| **Host** | Free + 15% platform fee | List any GPU; Availability windows; Payouts |
| **Host Pro** | $19 per month, 10% fee | Multi-GPU listings; Reliability score |
| **Operator** | $999 per month | Run your own GPU marketplace; Self-hosted deployment |

To start a trial or buy a plan, [request access](https://github.com/eliem08/gpu-bnb/issues/new?title=GPU%20BnB%20trial&labels=sales).

Plan note: every plan runs the same software, and every API key unlocks all of it. Monthly call volumes are
enforced when `PLAN_QUOTAS` is set (see Deploy and sell); seat and agent limits are licence terms the code does
not enforce. Support, SLA and done-for-you items are services.

## Licence

Proprietary. Copyright (c) 2026 eliem08. All rights reserved. Use requires a paid plan or an active trial; see [LICENSE](LICENSE).
<!-- sell-kit:end -->

## What it does

- **Listings**: GPU model, VRAM, count, hourly price, region, availability
  windows (recurring daily hours, e.g. 00:00–08:00 and 13:00–17:00)
- **Search**: filter by min VRAM, GPU model, region, max price and a requested
  time window; sorted by price and host reliability
- **Booking** with no double-booking (interval overlap checks) and window validation
- **Pricing**: host rate × hours + 15% platform fee; long-booking discount
- **Cancellation policy**: full refund > 24h before start, 50% within 24h, none after start
- **Reliability**: sessions delivered vs. host-cancelled/interrupted → score shown in search
- **Payouts** ledger per host

## Quickstart

```bash
pip install -e .
gpu-bnb demo
```

## Paying hosts through Stripe Connect

The ledger says what is owed; these commands pay it:

```bash
gpu-bnb payee-onboard maya --email them@example.com   # creates a Stripe Express account, prints its onboarding link
gpu-bnb payee-status maya                                # can that account receive transfers yet?
gpu-bnb payout-send --dry-run                                  # who would be paid what
gpu-bnb payout-send                                            # pay it
```

- `payout-send` transfers what each host is owed from completed rentals, less anything already sent.
- Each transfer's Stripe idempotency key comes from the ledger's state, so running it twice, or retrying after a
  timeout, never pays twice.
- Payees still finishing Stripe's onboarding are skipped and named, and a failed transfer is reported, not
  recorded.
- Transfers are logged in `<store>.connect.json` beside the ledger.
- Set `CONNECT_STRIPE_KEY` to the platform's Stripe secret key. It is kept apart from `STRIPE_SECRET_KEY`,
  which the hosted server uses to sell its own plans. Also set `PUBLIC_URL`, where Stripe sends payees back
  after onboarding.
- Transfers draw on the platform's Stripe balance, so the buyers' money has to be collected there first
  (Checkout, Payment Links or invoices). Stripe refuses a transfer the balance cannot cover.
- It is built to Stripe's Connect API and tested against a stand-in, not yet against a live account.

## Useful before you have many hosts

```bash
gpu-bnb market-rates                         # what popular GPUs rent for right now (Vast.ai, public prices)
#   RTX 4090   15 offers  $0.34 / $0.40 / $0.43 per hour  (25th / median / 75th)
#   your L1 RTX 4090 at $0.60/h is above the middle half of the market
gpu-bnb find --start 2026-12-20T18:00 --end 2026-12-20T20:00 --min-vram 24 --market
```

- **Hosts price against the market:** `market-rates` reads live single-GPU on-demand offers for ten popular
  models (or one with `--gpu`), gives quartile prices, and says where each of your listings sits.
  - The overview is kept for 10 minutes, so repeat calls answer at once.
  - A model whose query times out is skipped, not fatal.
- **Renters are not turned away:** `find --market` adds the cheapest live outside offers that fit after your
  own listings. With `VAST_REFERRAL_ID` set, the link carries your referral ID.
- **Read-only:** nothing is rented through the outside market by this tool, and fractional GPU slices are left
  out. Checked live on 9 Dec 2026, when RTX 4090s were $0.34 to $0.43 an hour.

## Payment and access, start to finish

```bash
gpu-bnb book L1 ana --start 2026-12-20T18:00 --end 2026-12-20T22:00 --ssh-key "ssh-ed25519 AAAA... ana@laptop"
gpu-bnb fund B2 --email ana@example.com        # Stripe Checkout link for the renter
gpu-bnb host-access hal --webhook https://gpu1.hal.example/gpu-bnb   # prints the host's signing secret once
gpu-bnb access-run                             # every minute from cron: grants and revokes that are due
gpu-bnb access B2                              # granted? how to connect?
gpu-bnb complete B2                            # refused until Stripe confirms the payment
```

- **Payment:** the renter pays the booking total through Stripe Checkout into the platform's balance, the
  same account `payout-send` pays hosts from.
  - A booking paid by card is completed, and given access, only once Stripe confirms the payment.
  - `GPU_BNB_REQUIRE_FUNDING=1` makes that the rule for every booking.
  - The Stripe webhook is `/stripe/funding` with `FUNDING_WEBHOOK_SECRET`, as in agent-work.
- **Access:** at the booking's start, `access-run` sends the host's agent a signed "grant" with the renter's
  SSH key. At the end, or on cancellation, it sends "revoke".
  - Failures are retried on the next run and shown by `access`.
  - Webhooks must be https on a public address, checked on every call, and redirects are not followed.
- **The host's side:** `examples/host_agent.py` runs on the GPU machine behind HTTPS.
  - It accepts only requests signed with the host's secret and less than 5 minutes old.
  - It adds the key to `authorized_keys` tagged with the booking, and removes exactly that line. The host's
    own keys are never touched.
- **Tested end to end** on this machine: grant at 18:00 and revoke at 20:00 wrote and cleaned a real
  `authorized_keys` file, and unsigned or old requests were refused.
- **Not yet tested live:** no real GPU host or Stripe account yet. Access is SSH keys only; containers or
  Jupyter tokens would need their own agent.

## Roadmap

- Host agent: container sandbox (gVisor/Kata), auto-pause when owner starts gaming
- Verified hardware via gpuvitals health reports
- Spot-style dynamic pricing and job-level (not time-level) rentals

## Development

Zero runtime dependencies; Python 3.10+.

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m unittest discover -s tests -t .           # unit + CLI smoke tests
ruff check . && ruff format --check .               # lint + format
```

```
gpu_bnb/core.py       domain logic (pure, importable, fully tested)
gpu_bnb/__main__.py   CLI (`gpu-bnb ...` / `python -m gpu_bnb ...`)
tests/                unit tests + generated CLI smoke tests
```

CI runs lint and tests on Ubuntu and Windows across Python 3.10, 3.12 and 3.13.
Design, data model, trade-offs and production path: **[ARCHITECTURE.md](ARCHITECTURE.md)**.

Part of the [agent-economy](https://github.com/eliem08/agent-economy) portfolio (idea #19).
