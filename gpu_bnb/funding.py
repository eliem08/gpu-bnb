"""Collect a buyer's money through Stripe Checkout into the platform's Stripe balance (shared runtime).

This is the money in; connect.py's payout-send is the money out, and it draws on the same balance.

  fund REF [--email E]   create a Checkout payment for what the buyer owes on REF and print its link
  fund-status REF        ask Stripe whether it was paid (the webhook does this automatically)

Safety:
- The payment goes to the platform account (CONNECT_STRIPE_KEY, the same key that sends payouts), never to the
  hosted server's own billing account (STRIPE_SECRET_KEY).
- One Checkout per reference and amount: the Stripe idempotency key comes from both, so a retry after a timeout
  returns the same payment page instead of a second charge.
- "paid" is only recorded from Stripe itself: a fund-status lookup, or a webhook whose Stripe-Signature checks
  out against FUNDING_WEBHOOK_SECRET (whsec_...) and is less than 5 minutes old.
- Records live beside the ledger in <store>.funding.json.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API = "https://api.stripe.com/v1"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CUR_RE = re.compile(r"^[a-z]{3}$")
TOLERANCE = 300


class FundingError(ValueError):
    pass


def _call(method: str, path: str, key: str, form: dict | None = None, idempotency_key: str | None = None) -> dict:
    auth = base64.b64encode(f"{key}:".encode()).decode()
    headers = {"Authorization": f"Basic {auth}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(f"{API}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        with e:
            try:
                msg = json.loads(e.read()).get("error", {}).get("message", "")
            except ValueError:
                msg = ""
        raise FundingError(f"Stripe refused ({e.code}): {msg or 'no detail'}") from None
    except (urllib.error.URLError, OSError) as e:
        raise FundingError(f"could not reach Stripe: {e}; it is safe to run the same command again") from None


def _key(env=None) -> str:
    key = (env if env is not None else os.environ).get("CONNECT_STRIPE_KEY", "")
    if not key.startswith(("sk_", "rk_")):
        raise FundingError("set CONNECT_STRIPE_KEY to the platform's Stripe secret key")
    return key


class Funding:
    def __init__(self, store: str):
        self.path = f"{os.path.splitext(store)[0]}.funding.json"
        try:
            with open(self.path, encoding="utf-8") as fh:
                self.doc = json.load(fh)
        except FileNotFoundError:
            self.doc = {}
        if not isinstance(self.doc, dict):
            raise FundingError(f"{self.path}: not a funding record")

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.doc, fh, indent=2)
        os.replace(tmp, self.path)

    def get(self, ref: str) -> dict | None:
        return self.doc.get(ref)

    def paid(self, ref: str) -> bool:
        return (self.doc.get(ref) or {}).get("state") == "paid"

    def checkout(self, ref, amount, currency, name, product, email="", env=None, call=None) -> dict:
        """Create (or return the existing) Checkout payment for REF."""
        cents = round(float(amount) * 100)
        if cents < 50:
            raise FundingError(f"{ref}: nothing to collect (Stripe's minimum charge is 0.50)")
        currency = currency.lower()
        if not CUR_RE.match(currency):
            raise FundingError(f"{currency!r} is not a currency code like usd")
        if email and not EMAIL_RE.match(email):
            raise FundingError(f"{email!r} is not an email address")
        rec = self.doc.get(ref)
        if rec and rec["state"] == "paid":
            raise FundingError(f"{ref} is already paid ({rec['amount']:.2f} {rec['currency'].upper()})")
        if rec and rec["state"] == "pending" and rec["cents"] == cents and rec.get("expires", 0) > time.time():
            return rec
        base = (env if env is not None else os.environ).get("PUBLIC_URL", "").rstrip("/")
        if not base.startswith("https://"):
            raise FundingError("set PUBLIC_URL to the site's https address (Stripe sends the buyer back there)")
        form = {
            "mode": "payment",
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": currency,
            "line_items[0][price_data][unit_amount]": str(cents),
            "line_items[0][price_data][product_data][name]": name[:200],
            "client_reference_id": ref,
            "metadata[ref]": ref,
            "metadata[product]": product,
            "payment_intent_data[metadata][ref]": ref,
            "payment_intent_data[transfer_group]": f"{product}-{ref}",
            "success_url": f"{base}/?paid={urllib.parse.quote(ref)}",
            "cancel_url": f"{base}/?cancelled={urllib.parse.quote(ref)}",
        }
        if email:
            form["customer_email"] = email
        attempt = (rec or {}).get("attempt", 0) + (1 if rec else 0)
        res = (call or _call)(
            "POST", "/checkout/sessions", _key(env), form, f"{product}-fund-{ref}-{cents}-{currency}-{attempt}"
        )
        if not str(res.get("id", "")).startswith("cs_") or not res.get("url"):
            raise FundingError(f"unexpected answer from Stripe: {str(res)[:200]}")
        self.doc[ref] = {
            "session": res["id"],
            "url": res["url"],
            "cents": cents,
            "amount": cents / 100,
            "currency": currency,
            "state": "pending",
            "attempt": attempt,
            "expires": int(res.get("expires_at") or time.time() + 23 * 3600),
        }
        return self.doc[ref]

    def refresh(self, ref: str, env=None, call=None) -> dict:
        rec = self.doc.get(ref)
        if not rec:
            raise FundingError(f"no Checkout payment for {ref}; run fund {ref} first")
        if rec["state"] == "paid":
            return rec
        res = (call or _call)("GET", f"/checkout/sessions/{rec['session']}", _key(env))
        self._apply(ref, res)
        return rec

    def _apply(self, ref: str, session: dict) -> bool:
        rec = self.doc.get(ref)
        if not rec or session.get("id") != rec["session"]:
            return False
        if session.get("payment_status") == "paid":
            if session.get("amount_total") is not None and int(session["amount_total"]) != rec["cents"]:
                rec["state"] = "amount_mismatch"
                return True
            rec["state"] = "paid"
            rec["paid_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            rec["payment_intent"] = session.get("payment_intent") or ""
        elif session.get("status") == "expired":
            rec["state"] = "expired"
        return True

    def webhook(self, body: bytes, signature: str, secret: str, now: float | None = None) -> str:
        """Verify a Stripe webhook and record a completed Checkout. Returns what happened."""
        if not secret.startswith("whsec_"):
            raise FundingError("FUNDING_WEBHOOK_SECRET is not set")
        parts = dict(p.split("=", 1) for p in signature.split(",") if "=" in p)
        stamps = [v for k, v in (p.split("=", 1) for p in signature.split(",") if "=" in p) if k == "v1"]
        try:
            ts = int(parts.get("t", ""))
        except ValueError:
            raise FundingError("bad Stripe-Signature") from None
        expected = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        if not any(hmac.compare_digest(expected, s) for s in stamps):
            raise FundingError("bad Stripe-Signature")
        if abs((now or time.time()) - ts) > TOLERANCE:
            raise FundingError("webhook too old (possible replay)")
        event = json.loads(body)
        kind = event.get("type", "")
        if kind not in (
            "checkout.session.completed",
            "checkout.session.async_payment_succeeded",
            "checkout.session.expired",
        ):
            return f"ignored {kind}"
        session = (event.get("data") or {}).get("object") or {}
        ref = (session.get("metadata") or {}).get("ref") or session.get("client_reference_id") or ""
        if not self._apply(ref, session):
            return "ignored: unknown payment"
        return f"{ref}: {self.doc[ref]['state']}"


def add_commands(sub, what: str = "ref"):
    p = sub.add_parser("fund", help="collect what the buyer owes through Stripe Checkout and print the payment link")
    p.add_argument(what)
    p.add_argument("--email", default="", help="the buyer's email, filled in on the payment page")
    p.add_argument("--currency", default="usd")
    sub.add_parser("fund-status", help="ask Stripe whether the buyer has paid").add_argument(what)


COMMANDS = ("fund", "fund-status")
