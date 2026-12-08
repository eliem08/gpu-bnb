"""A host's access agent for gpu-bnb: adds a renter's SSH key when a booking starts and removes it when it ends.

Run it on the GPU machine behind HTTPS (a reverse proxy such as Caddy, or a tunnel), as the account renters log
in to:

    GPU_BNB_SECRET=<secret printed by host-access> python host_agent.py --port 8790 \\
        --authorized-keys ~/.ssh/authorized_keys --connect-host gpu1.host.example --connect-user renter

Only requests signed with the secret and less than 5 minutes old are accepted. Keys it adds carry a
"gpu-bnb:<booking>" comment, and revoking removes exactly that line, never your own keys.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY_RE = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com) [A-Za-z0-9+/=]+")
BOOKING_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_lock = threading.Lock()


def verify(secret: str, body: bytes, header: str, tolerance: int = 300) -> bool:
    fields = [p.split("=", 1) for p in header.split(",") if "=" in p]
    ts = next((v for k, v in fields if k == "t"), "")
    if not ts.isdigit() or abs(time.time() - int(ts)) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return any(k == "v1" and hmac.compare_digest(expected, v) for k, v in fields)


def apply(path: str, event: str, booking: str, key: str) -> None:
    tag = f"gpu-bnb:{booking}"
    with _lock:
        try:
            with open(path, encoding="utf-8") as fh:
                lines = [l.rstrip("\n") for l in fh]
        except FileNotFoundError:
            lines = []
        lines = [l for l in lines if not l.endswith(" " + tag)]
        if event == "grant":
            m = KEY_RE.match(key)
            lines.append(f"{m.group(0)} {tag}")  # only type and key: the renter's comment is dropped
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("".join(l + "\n" for l in lines))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def make_handler(secret: str, keys_path: str, connect: dict):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(n, 20_000))
            if not verify(secret, body, self.headers.get("X-GPU-BNB-Signature", "")):
                return self._send(403, {"error": "bad signature"})
            try:
                msg = json.loads(body)
                event, booking, key = msg["event"], msg["booking"], msg.get("ssh_key", "")
            except (ValueError, KeyError, TypeError):
                return self._send(400, {"error": "bad request"})
            if event not in ("grant", "revoke") or not BOOKING_RE.match(str(booking)):
                return self._send(400, {"error": "bad request"})
            if event == "grant" and not KEY_RE.match(key):
                return self._send(400, {"error": "bad key"})
            apply(keys_path, event, booking, key)
            return self._send(200, connect if event == "grant" else {"ok": True})

        def _send(self, code, obj):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            sys.stderr.write(f"host-agent {fmt % args}\n")

    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(prog="host_agent")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--bind", default="127.0.0.1", help="keep it local and put HTTPS in front")
    ap.add_argument("--authorized-keys", default=os.path.expanduser("~/.ssh/authorized_keys"))
    ap.add_argument("--connect-host", default="", help="what renters ssh to")
    ap.add_argument("--connect-user", default="")
    ap.add_argument("--connect-port", type=int, default=22)
    a = ap.parse_args(argv)
    secret = os.environ.get("GPU_BNB_SECRET", "")
    if len(secret) < 32:
        sys.exit("set GPU_BNB_SECRET to the secret printed by host-access")
    connect = {"host": a.connect_host, "user": a.connect_user, "port": a.connect_port}
    srv = ThreadingHTTPServer((a.bind, a.port), make_handler(secret, a.authorized_keys, connect))
    print(f"host agent on {a.bind}:{a.port}, keys in {a.authorized_keys}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
