"""Shared Checkout funding runtime (copied by _tools/funding_kit.py; no network: Stripe is faked)."""

import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from gpu_bnb.funding import Funding, FundingError

ENV = {"CONNECT_STRIPE_KEY": "sk_test_x", "PUBLIC_URL": "https://market.example"}
SECRET = "whsec_test"


class FakeStripe:
    def __init__(self, payment_status="unpaid", amount_total=None):
        self.calls, self.payment_status, self.amount_total = [], payment_status, amount_total

    def __call__(self, method, path, key, form=None, idempotency_key=None):
        self.calls.append((method, path, dict(form or {}), idempotency_key))
        if method == "POST":
            n = len([c for c in self.calls if c[0] == "POST"])
            return {
                "id": f"cs_test_{n}",
                "url": f"https://checkout.stripe.com/c/pay/cs_test_{n}",
                "expires_at": int(time.time()) + 3600,
            }
        return {
            "id": path.rsplit("/", 1)[1],
            "payment_status": self.payment_status,
            "status": "complete",
            "amount_total": self.amount_total,
            "payment_intent": "pi_123",
        }


def signed(event: dict, secret=SECRET, ts=None):
    body = json.dumps(event).encode()
    ts = int(ts if ts is not None else time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, f"t={ts},v1={sig}"


class FundingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fb = Funding(os.path.join(self.tmp.name, "ledger.json"))
        self.net = mock.patch("urllib.request.urlopen", side_effect=AssertionError("no network"))
        self.net.start()

    def tearDown(self):
        self.net.stop()
        self.tmp.cleanup()

    def test_checkout_goes_to_the_platform_and_is_reused(self):
        fake = FakeStripe()
        rec = self.fb.checkout("J1", 120.5, "USD", "Job J1", "demo", "client@example.com", env=ENV, call=fake)
        method, path, form, idem = fake.calls[0]
        self.assertEqual((method, path), ("POST", "/checkout/sessions"))
        self.assertEqual(form["line_items[0][price_data][unit_amount]"], "12050")
        self.assertEqual(
            (form["mode"], form["metadata[ref]"], form["customer_email"]), ("payment", "J1", "client@example.com")
        )
        self.assertTrue(form["success_url"].startswith("https://market.example/"))
        self.assertEqual(idem, "demo-fund-J1-12050-usd-0")
        again = self.fb.checkout("J1", 120.5, "usd", "Job J1", "demo", env=ENV, call=fake)
        self.assertEqual((again["session"], len(fake.calls)), (rec["session"], 1))  # same link, no new charge

    def test_refusals(self):
        fake = FakeStripe()
        for args, env, msg in (
            ((0.2,), ENV, "minimum"),
            ((10,), {**ENV, "CONNECT_STRIPE_KEY": ""}, "CONNECT_STRIPE_KEY"),
            ((10,), {**ENV, "PUBLIC_URL": "http://x"}, "PUBLIC_URL"),
        ):
            with self.assertRaisesRegex(FundingError, msg):
                self.fb.checkout("J1", *args, "usd", "x", "demo", env=env, call=fake)
        with self.assertRaisesRegex(FundingError, "currency"):
            self.fb.checkout("J1", 10, "dollars", "x", "demo", env=ENV, call=fake)
        self.assertEqual(fake.calls, [])

    def test_status_paid_and_amount_mismatch(self):
        self.fb.checkout("J1", 10, "usd", "x", "demo", env=ENV, call=FakeStripe())
        self.assertEqual(self.fb.refresh("J1", env=ENV, call=FakeStripe("unpaid"))["state"], "pending")
        self.assertEqual(self.fb.refresh("J1", env=ENV, call=FakeStripe("paid", 999))["state"], "amount_mismatch")
        self.fb.doc["J1"]["state"] = "pending"
        self.assertTrue(self.fb.refresh("J1", env=ENV, call=FakeStripe("paid", 1000)) and self.fb.paid("J1"))
        with self.assertRaisesRegex(FundingError, "already paid"):
            self.fb.checkout("J1", 10, "usd", "x", "demo", env=ENV, call=FakeStripe())

    def test_webhook_signature_and_replay(self):
        rec = self.fb.checkout("J1", 10, "usd", "x", "demo", env=ENV, call=FakeStripe())
        event = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": rec["session"],
                    "payment_status": "paid",
                    "amount_total": 1000,
                    "metadata": {"ref": "J1"},
                }
            },
        }
        body, sig = signed(event, secret="whsec_wrong")
        with self.assertRaisesRegex(FundingError, "bad Stripe-Signature"):
            self.fb.webhook(body, sig, SECRET)
        body, sig = signed(event, ts=time.time() - 3600)
        with self.assertRaisesRegex(FundingError, "too old"):
            self.fb.webhook(body, sig, SECRET)
        forged = {**event, "data": {"object": {**event["data"]["object"], "id": "cs_other"}}}
        self.assertEqual(self.fb.webhook(*signed(forged), SECRET), "ignored: unknown payment")
        self.assertFalse(self.fb.paid("J1"))
        self.assertEqual(self.fb.webhook(*signed(event), SECRET), "J1: paid")
        self.assertEqual(self.fb.webhook(*signed({"type": "charge.refunded"}), SECRET), "ignored charge.refunded")
        self.fb.save()
        self.assertTrue(Funding(os.path.join(self.tmp.name, "ledger.json")).paid("J1"))


if __name__ == "__main__":
    unittest.main()
