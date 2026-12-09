"""Operating commands: run the GPU marketplace against a persistent store (also served by the web app).

Bookings and payouts here are a ledger. Charging renters and paying hosts is done by the operator's payment
provider; `payouts` prints what is owed.
"""

import itertools
import json
import os
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime

from . import access, connect, funding
from .core import Booking, BookingError, Listing, Market

OPS = (
    "host-list",
    "find",
    "book",
    "cancel",
    "complete",
    "listings",
    "bookings",
    "payouts",
    "host-access",
    "access-run",
    "access",
    "market-rates",
    *connect.COMMANDS,
    *funding.COMMANDS,
)


def when(text: str) -> datetime:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise BookingError(f"{text!r} is not a date-time like 2026-12-01T18:00") from None


def load(path: str) -> Market:
    m = Market()
    try:
        with open(path, encoding="utf-8-sig") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return m
    if not isinstance(doc, dict) or "listings" not in doc:
        raise BookingError(f"{path}: not a gpu-bnb store")
    for k, v in doc["listings"].items():
        v["windows"] = [tuple(w) for w in v["windows"]]
        m.listings[k] = Listing(**v)
    for k, v in doc["bookings"].items():
        v["start"], v["end"] = datetime.fromisoformat(v["start"]), datetime.fromisoformat(v["end"])
        m.bookings[k] = Booking(**v)
    m.payouts = defaultdict(float, doc.get("payouts", {}))
    m._ids = itertools.count(int(doc.get("next_id", 1)))
    return m


def save(m: Market, path: str):
    next_id = next(m._ids)
    m._ids = itertools.count(next_id)
    bookings = {}
    for k, b in m.bookings.items():
        bookings[k] = {**asdict(b), "start": b.start.isoformat(), "end": b.end.isoformat()}
    doc = {
        "listings": {k: asdict(v) for k, v in m.listings.items()},
        "bookings": bookings,
        "payouts": dict(m.payouts),
        "next_id": next_id,
    }
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
    os.replace(tmp, path)


def _window(text: str) -> tuple[int, int]:
    try:
        a, b = (int(x) for x in text.split("-"))
    except ValueError:
        raise BookingError(f"window must look like 18-24 (hours), got {text!r}") from None
    if not 0 <= a < b <= 24:
        raise BookingError(f"window hours must satisfy 0 <= start < end <= 24, got {text!r}")
    return a, b


def add_ops(sub):
    store = os.environ.get("GPU_BNB_STORE", "gpu-bnb.json")
    p = sub.add_parser("host-list", help="a host lists a GPU for rent")
    p.add_argument("host")
    p.add_argument("--gpu", required=True, help="model, e.g. 'RTX 4090'")
    p.add_argument("--vram-gb", type=int, required=True)
    p.add_argument("--hourly", type=float, required=True, help="USD per hour")
    p.add_argument("--region", default="us")
    p.add_argument("--count", type=int, default=1)
    p.add_argument("--window", action="append", default=[], help="daily hours available, e.g. 18-24 (repeatable)")
    p = sub.add_parser("find", help="GPUs free for a time slot, best value first")
    p.add_argument("--start", required=True, help="e.g. 2026-12-01T18:00")
    p.add_argument("--end", required=True)
    p.add_argument("--min-vram", type=int, default=0)
    p.add_argument("--gpu")
    p.add_argument("--region")
    p.add_argument("--max-price", type=float)
    p.add_argument("--market", action="store_true", help="also show the cheapest live offers on Vast.ai")
    p = sub.add_parser("market-rates", help="what single GPUs rent for right now on a public market (Vast.ai)")
    p.add_argument("--gpu", help="one model, e.g. 'RTX 4090'")
    p.add_argument("--top", type=int, default=15)
    p = sub.add_parser("book", help="reserve a listing for a slot")
    p.add_argument("listing_id")
    p.add_argument("renter")
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--ssh-key", help="the renter's SSH public key: given to the host for the booking's hours only")
    p = sub.add_parser("cancel", help="cancel a booking; the refund follows the cancellation policy")
    p.add_argument("booking_id")
    p.add_argument("--by", choices=["renter", "host"], default="renter")
    p = sub.add_parser("complete", help="close a finished booking and credit the host")
    p.add_argument("booking_id")
    p.add_argument("--interrupted-hours", type=float, default=0.0, help="hours the GPU was unavailable")
    sub.add_parser("listings", help="every listing with its reliability")
    sub.add_parser("bookings", help="every booking and its status")
    sub.add_parser("payouts", help="what each host is owed, and refunds due to renters")
    connect.add_commands(sub)
    funding.add_commands(sub, "booking_id")
    p = sub.add_parser("host-access", help="where to send a host's access changes (prints the signing secret once)")
    p.add_argument("host")
    p.add_argument("--webhook", required=True, help="https address of the host's agent (examples/host_agent.py)")
    p = sub.add_parser("access-run", help="grant and revoke access that is due (run every minute)")
    p.add_argument("--now", help="pretend it is this time (for testing), e.g. 2026-12-01T18:00")
    sub.add_parser("access", help="a booking's access: granted, revoked, how to connect").add_argument("booking_id")
    for name in OPS:
        sub.choices[name].add_argument("--store", default=store)


def _get(table: dict, key: str, what: str):
    if key not in table:
        raise BookingError(f"no {what} {key!r}")
    return table[key]


def run_ops(a) -> int:
    if a.cmd in connect.COMMANDS:
        return connect.run_command(a, _earned, "gpu-bnb")
    try:
        m = load(a.store)
        if a.cmd in funding.COMMANDS:
            return _fund(m, a)
        if a.cmd in ("host-access", "access-run", "access"):
            return _access(m, a)
        _run(m, a)
        save(m, a.store)
        return 0
    except (BookingError, access.AccessError, funding.FundingError) as e:
        print(f"refused: {e}")
        return 1


def _run(m: Market, a):
    c = a.cmd
    if c == "host-list":
        windows = [_window(w) for w in a.window] or [(0, 24)]
        l = m.list_gpu(a.host, a.gpu, a.vram_gb, a.hourly, a.region, a.count, windows)
        print(f"{l.listing_id}: {l.count} x {l.gpu} {l.vram_gb}GB at ${l.hourly:.2f}/h in {l.region}")
    elif c == "find":
        start, end = when(a.start), when(a.end)
        found = m.search(start, end, a.min_vram, a.gpu, a.region, a.max_price)
        for l in found:
            host, fee = m.quote(l, start, end)
            print(
                f"{l.listing_id:<5}{l.gpu:<16}{l.vram_gb:>3}GB  ${host + fee:>8.2f} total  {l.reliability:.0%} reliable"
            )
        if not found:
            print("nothing free for that slot")
        if a.market:
            _market_offers(start, end, a)
    elif c == "book":
        _get(m.listings, a.listing_id, "listing")
        ac = access.Access(a.store)
        if a.ssh_key:
            ac.set_key("check", a.ssh_key)  # refuse a bad key before booking anything
            ac.doc["bookings"].pop("check")
        b = m.book(a.listing_id, a.renter, when(a.start), when(a.end))
        print(f"{b.booking_id} confirmed: ${b.total:.2f} (host ${b.host_amount:.2f} + fee ${b.fee:.2f})")
        if a.ssh_key:
            ac.set_key(b.booking_id, a.ssh_key)
            ac.save()
            print(f"  access goes to the host at {b.start:%Y-%m-%d %H:%M} and is taken back at {b.end:%H:%M}")
    elif c == "cancel":
        _get(m.bookings, a.booking_id, "booking")
        b = m.cancel(a.booking_id, datetime.now(), a.by)
        print(f"{b.booking_id} cancelled by {a.by}: refund ${b.refund:.2f} of ${b.total:.2f}")
    elif c == "complete":
        _get(m.bookings, a.booking_id, "booking")
        _require_paid(a.store, a.booking_id)
        b = m.complete(a.booking_id, a.interrupted_hours)
        print(f"{b.booking_id} completed" + (f"; refund ${b.refund:.2f} for the interruption" if b.refund else ""))
    elif c == "market-rates":
        from .market import MarketError, cached_overview, offers, rates

        age = 0
        try:
            if a.gpu:
                rows = rates(offers(a.gpu, limit=200, cheapest=False))
            else:
                rows, age = cached_overview(a.store)
        except MarketError as e:
            raise BookingError(str(e)) from None
        if not rows:
            print("no live offers for that GPU")
        for r in rows[: max(1, a.top)]:
            print(
                f"{r['gpu']:<20}{r['offers']:>5} offers  ${r['p25']:.2f} / ${r['median']:.2f} / ${r['p75']:.2f} per hour"
                "  (25th / median / 75th)"
            )
        mine = [l for l in m.listings.values() if not a.gpu or l.gpu.lower() == a.gpu.lower()]
        by = {r["gpu"].lower(): r for r in rows}
        for l in mine:
            r = by.get(l.gpu.lower())
            if r:
                where = "below" if l.hourly < r["p25"] else "above" if l.hourly > r["p75"] else "within"
                print(f"  your {l.listing_id} {l.gpu} at ${l.hourly:.2f}/h is {where} the middle half of the market")
        print(
            f"Vast.ai on-demand prices{f', fetched {age // 60} min ago' if age >= 60 else ', live'}; they change within minutes"
        )
    elif c == "listings":
        for l in m.listings.values():
            hours = ", ".join(f"{s}-{e}" for s, e in l.windows)
            print(
                f"{l.listing_id:<5}{l.host:<14}{l.count} x {l.gpu:<14}${l.hourly:>6.2f}/h  {l.reliability:.0%}  {hours}"
            )
        if not m.listings:
            print("no listings yet")
    elif c == "bookings":
        for b in m.bookings.values():
            print(
                f"{b.booking_id:<5}{b.status:<11}{b.listing_id:<5}{b.renter:<14}{b.start:%Y-%m-%d %H:%M} to {b.end:%H:%M}"
            )
        if not m.bookings:
            print("no bookings yet")
    else:
        for host, amount in sorted(m.payouts.items()):
            print(f"pay host {host:<14} ${amount:,.2f}")
        refunds = sum(b.refund for b in m.bookings.values())
        # an interruption refund returns its share of the fee too
        fees = sum(b.fee * (1 - b.refund / b.total) for b in m.bookings.values() if b.status == "completed")
        print(f"refunds due      ${refunds:,.2f}\nplatform fees    ${fees:,.2f}")


def _earned(store: str) -> dict:
    """Cumulative amounts owed to each host (the ledger only ever adds to them)."""
    return {h: v for h, v in load(store).payouts.items() if v > 0}


def _paid_fn(store: str):
    fb = funding.Funding(store)
    required = os.environ.get("GPU_BNB_REQUIRE_FUNDING") == "1"
    return lambda bid: fb.paid(bid) if (fb.get(bid) or required) else True


def _require_paid(store: str, booking_id: str):
    rec = funding.Funding(store).get(booking_id)
    if rec and rec["state"] != "paid":
        raise BookingError(f"{booking_id}: the renter's card payment is {rec['state']}; see fund-status {booking_id}")
    if not rec and os.environ.get("GPU_BNB_REQUIRE_FUNDING") == "1":
        raise BookingError(f"{booking_id} was not paid through Stripe; send the renter the link from fund")


def _fund(m: Market, a) -> int:
    b = _get(m.bookings, a.booking_id, "booking")
    fb = funding.Funding(a.store)
    if a.cmd == "fund":
        if b.status != "confirmed":
            raise BookingError(f"{a.booking_id} is {b.status}; only a confirmed booking is paid for")
        name = f"GPU booking {b.booking_id}: {b.start:%Y-%m-%d %H:%M} to {b.end:%Y-%m-%d %H:%M}"
        rec = fb.checkout(a.booking_id, b.total, a.currency, name, "gpu-bnb", a.email)
        fb.save()
        print(f"{a.booking_id}: send {b.renter} this link to pay {rec['amount']:,.2f} {rec['currency'].upper()}:")
        print(f"  {rec['url']}")
        return 0
    rec = fb.refresh(a.booking_id)
    fb.save()
    print(f"{a.booking_id}: card payment {rec['state']} ({rec['amount']:,.2f} {rec['currency'].upper()})")
    return 0 if rec["state"] == "paid" else 1


def _access(m: Market, a) -> int:
    ac = access.Access(a.store)
    if a.cmd == "host-access":
        if not any(l.host == a.host for l in m.listings.values()):
            raise BookingError(f"no listing by host {a.host!r}")
        secret = ac.set_host(a.host, a.webhook)
        ac.save()
        print(f"{a.host}: access changes go to {a.webhook}")
        print(f"  signing secret (shown once; set it as GPU_BNB_SECRET on the host's agent): {secret}")
        return 0
    if a.cmd == "access-run":
        lines = ac.run(m, when(a.now) if a.now else datetime.now(), _paid_fn(a.store))
        ac.save()
        for line in lines:
            print(line)
        if not lines:
            print("nothing due")
        return 1 if any("failed" in line or "not sent" in line for line in lines) else 0
    b = _get(m.bookings, a.booking_id, "booking")
    rec = ac.doc["bookings"].get(a.booking_id)
    if not rec:
        print(f"{a.booking_id}: no SSH key given at booking, so access is arranged with the host directly")
        return 0
    state = "revoked" if rec.get("revoked") else "granted" if rec.get("granted") else "not yet granted"
    print(f"{a.booking_id} ({b.status}, {b.start:%Y-%m-%d %H:%M} to {b.end:%H:%M}): access {state}")
    c = rec.get("connect") or {}
    if c.get("host") and state == "granted":
        print(f"  connect: ssh {c.get('user') + '@' if c.get('user') else ''}{c['host']} -p {c.get('port', 22)}")
    if rec.get("last_error"):
        print(f"  last problem: {rec['last_error']}")
    return 0


def _market_offers(start, end, a):
    from .market import MarketError, link, offers

    hours = (end - start).total_seconds() / 3600
    try:
        found = offers(a.gpu, a.min_vram, limit=50)
    except MarketError as e:
        print(f"market: {e}")
        return
    if a.max_price is not None:
        found = [o for o in found if o["hourly"] * hours <= a.max_price]
    for o in found[:5]:
        print(
            f"  market  {o['gpu']:<16}{o['vram_gb']:>3}GB  ${o['hourly'] * hours:>8.2f} total  "
            f"{o['reliability']:.0%} reliable  {o['region']}  on Vast.ai: {link(o['id'])}"
        )
    if not found:
        print("  market: no live outside offer fits")
