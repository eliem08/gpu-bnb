"""Hand GPU access to the renter when a booking starts and take it back when it ends.

- The host registers where to send access changes: `host-access HOST --webhook https://gpu1.host.example/gpu-bnb`.
  A signing secret is printed once; the host's agent uses it to check that requests really come from here.
  `examples/host_agent.py` is a ready agent that adds and removes SSH keys in authorized_keys.
- The renter gives an SSH public key when booking: `book L1 ana --start ... --end ... --ssh-key "ssh-ed25519 ..."`.
- `access-run` (run it every minute from cron or a scheduler) sends "grant" to the host when a booking's start time
  arrives and "revoke" when it ends, is cancelled or completed. A failed call is retried on the next run and shown
  by `access`. A booking paid by card gets access only once Stripe has confirmed the payment.

Each request is JSON signed like Stripe's webhooks: header X-GPU-BNB-Signature: t=<unix time>,v1=<HMAC-SHA256 of
"<t>.<body>" with the host's secret>. Webhook addresses must be https on a public address.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

SSH_KEY_RE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com) "
    r"[A-Za-z0-9+/=]{40,1000}( [^\r\n]{0,100})?$"
)


class AccessError(ValueError):
    pass


def check_webhook(url: str, resolve=None) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname:
        raise AccessError("the access webhook must be an https address")
    try:
        infos = (resolve or socket.getaddrinfo)(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except OSError:
        raise AccessError(f"{parts.hostname} does not resolve") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise AccessError(f"{parts.hostname} is not a public address")
    return url.strip()


def sign(secret: str, body: bytes, ts: int | None = None) -> str:
    ts = int(ts if ts is not None else time.time())
    return f"t={ts},v1={hmac.new(secret.encode(), f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()}"


def verify(secret: str, body: bytes, header: str, now: float | None = None, tolerance: int = 300) -> bool:
    """For the host's side: is this request really from the marketplace, and recent?"""
    fields = [p.split("=", 1) for p in header.split(",") if "=" in p]
    ts = next((v for k, v in fields if k == "t"), "")
    if not ts.isdigit() or abs((now or time.time()) - int(ts)) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return any(k == "v1" and hmac.compare_digest(expected, v) for k, v in fields)


def _post(url: str, body: bytes, signature: str) -> dict:
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None  # a host webhook that redirects is treated as a failure, never followed

    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json", "X-GPU-BNB-Signature": signature}
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=15) as r:
            raw = r.read(10_000)
    except urllib.error.HTTPError as e:
        with e:
            raise AccessError(f"the host's agent answered {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise AccessError(f"could not reach the host's agent: {e}") from None
    try:
        out = json.loads(raw or b"{}")
    except ValueError:
        out = {}
    return out if isinstance(out, dict) else {}


class Access:
    def __init__(self, store: str):
        self.path = f"{os.path.splitext(store)[0]}.access.json"
        try:
            with open(self.path, encoding="utf-8") as fh:
                self.doc = json.load(fh)
        except FileNotFoundError:
            self.doc = {}
        self.doc.setdefault("hosts", {})
        self.doc.setdefault("bookings", {})

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.doc, fh, indent=2)
        os.replace(tmp, self.path)

    def set_host(self, host: str, url: str, resolve=None) -> str:
        url = check_webhook(url, resolve)
        secret = secrets.token_hex(24)
        self.doc["hosts"][host] = {"url": url, "secret": secret}
        return secret

    def set_key(self, booking_id: str, key: str):
        key = " ".join(key.split())
        if not SSH_KEY_RE.match(key):
            raise AccessError("--ssh-key must be an SSH public key line, e.g. 'ssh-ed25519 AAAA... me@laptop'")
        self.doc["bookings"].setdefault(booking_id, {})["ssh_key"] = key

    def run(self, market, now: datetime, paid=lambda bid: True, post=None, resolve=None) -> list[str]:
        """Send every grant and revoke that is due. Returns one line per action taken or failed."""
        out = []
        for bid, b in market.bookings.items():
            rec = self.doc["bookings"].get(bid)
            if not rec or not rec.get("ssh_key"):
                continue
            listing = market.listings.get(b.listing_id)
            host = self.doc["hosts"].get(listing.host) if listing else None
            active = b.status == "confirmed" and b.start <= now < b.end
            if active and not rec.get("granted"):
                if not paid(bid):
                    rec["last_error"] = "waiting for the card payment"
                    continue
                event = "grant"
            elif (
                rec.get("granted")
                and not rec.get("revoked")
                and not active
                and (now >= b.end or b.status != "confirmed")
            ):
                event = "revoke"
            else:
                continue
            if not host:
                rec["last_error"] = f"host {listing.host if listing else '?'} has no access webhook (host-access)"
                out.append(f"{bid}: {event} not sent: {rec['last_error']}")
                continue
            body = json.dumps(
                {
                    "event": event,
                    "booking": bid,
                    "listing": b.listing_id,
                    "renter": b.renter,
                    "ssh_key": rec["ssh_key"],
                    "until": b.end.isoformat(timespec="minutes"),
                },
                sort_keys=True,
            ).encode()
            try:
                check_webhook(host["url"], resolve)  # re-checked on every call: DNS can change
                answer = (post or _post)(host["url"], body, sign(host["secret"], body))
            except AccessError as e:
                rec["last_error"] = str(e)
                out.append(f"{bid}: {event} failed, will retry: {e}")
                continue
            rec[{"grant": "granted", "revoke": "revoked"}[event]] = now.isoformat(timespec="seconds")
            rec.pop("last_error", None)
            if event == "grant":
                rec["connect"] = {k: str(v)[:200] for k, v in answer.items() if k in ("host", "port", "user", "note")}
            out.append(f"{bid}: access {'granted to' if event == 'grant' else 'revoked from'} {b.renter}")
        return out
