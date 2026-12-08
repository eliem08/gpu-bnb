"""POST /stripe/funding: Stripe's webhook for Checkout payments (see funding.py).

In the Stripe dashboard, send checkout.session.completed, checkout.session.async_payment_succeeded and
checkout.session.expired to https://<PUBLIC_URL>/stripe/funding and set its signing secret as
FUNDING_WEBHOOK_SECRET. Without it the route answers 503 and records nothing.
"""

from __future__ import annotations

import os
import threading

from .funding import Funding, FundingError

STORE_FILE = "gpu-bnb-gpu-bnb.json"  # the same ledger the API's commands use
_lock = threading.Lock()


def funding_webhook(handler, body: bytes):
    secret = os.environ.get("FUNDING_WEBHOOK_SECRET", "")
    if not secret:
        return 503, "text/plain; charset=utf-8", b"set FUNDING_WEBHOOK_SECRET"
    with _lock:
        fb = Funding(str(handler.data_dir / STORE_FILE))
        try:
            what = fb.webhook(body, handler.headers.get("Stripe-Signature", ""), secret)
        except FundingError as e:
            return 400, "text/plain; charset=utf-8", str(e).encode()
        fb.save()
    return 200, "text/plain; charset=utf-8", what.encode()


ROUTES = {"/stripe/funding": funding_webhook}
