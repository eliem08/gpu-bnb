"""gpu-bnb: a booking paid by card is completed (and the host credited) only once Stripe confirms it."""

import contextlib
import io
import os
import tempfile
import time
import unittest
from unittest import mock

from gpu_bnb.__main__ import main

ENV = {"CONNECT_STRIPE_KEY": "sk_test_x", "PUBLIC_URL": "https://gpus.example"}


def stripe(paid):
    def call(method, path, key, form=None, idempotency_key=None):
        if method == "POST":
            assert form["line_items[0][price_data][unit_amount]"] == "345"
            return {
                "id": "cs_test_1",
                "url": "https://checkout.stripe.com/c/pay/cs_test_1",
                "expires_at": int(time.time()) + 3600,
            }
        return {"id": "cs_test_1", "payment_status": "paid" if paid else "unpaid", "amount_total": 345}

    return call


class BookingFundingTests(unittest.TestCase):
    def test_complete_waits_for_the_card_payment(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = os.path.join(tmp, "g.json")

            def cli(*argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    code = main([*argv, "--store", store])
                return code, out.getvalue()

            cli("host-list", "hal", "--gpu", "RTX 4090", "--vram-gb", "24", "--hourly", "1.5")
            code, out = cli("book", "L1", "ana", "--start", "2030-01-05T18:00", "--end", "2030-01-05T20:00")
            self.assertIn("confirmed: $3.45", out)
            with mock.patch.dict(os.environ, ENV), mock.patch("gpu_bnb.funding._call", stripe(False)):
                code, out = cli("fund", "B2", "--email", "ana@example.com")
                self.assertEqual(code, 0, out)
                self.assertIn("pay 3.45 USD", out)
                self.assertIn("card payment is pending", cli("complete", "B2")[1])
            with mock.patch.dict(os.environ, ENV), mock.patch("gpu_bnb.funding._call", stripe(True)):
                self.assertEqual(cli("fund-status", "B2")[0], 0)
            self.assertEqual(cli("complete", "B2")[0], 0)
            with mock.patch.dict(os.environ, {"GPU_BNB_REQUIRE_FUNDING": "1"}):
                cli("book", "L1", "bo", "--start", "2030-01-06T18:00", "--end", "2030-01-06T20:00")
                self.assertIn("not paid through Stripe", cli("complete", "B3")[1])


if __name__ == "__main__":
    unittest.main()
