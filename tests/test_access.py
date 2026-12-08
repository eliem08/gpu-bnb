"""GPU access handed over at a booking's start and taken back at its end, end to end with the example host agent
(examples/host_agent.py) writing a real authorized_keys file. No network beyond 127.0.0.1."""

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from unittest import mock

from gpu_bnb import access
from gpu_bnb.__main__ import main

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl ana@laptop"
PUBLIC = [(2, 1, 6, "", ("140.82.112.9", 443))]


def load_agent():
    spec = importlib.util.spec_from_file_location("host_agent", os.path.join(HERE, "examples", "host_agent.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = os.path.join(self.tmp.name, "gpu.json")
        self.keys = os.path.join(self.tmp.name, "home", ".ssh", "authorized_keys")
        with open(os.path.join(self.tmp.name, "own"), "w") as fh:
            fh.write("x")
        self.cli("host-list", "hal", "--gpu", "RTX 4090", "--vram-gb", "24", "--hourly", "1.5")

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main([*argv, "--store", self.store])
        return code, out.getvalue()

    def start_agent(self, secret):
        agent = load_agent()
        os.makedirs(os.path.dirname(self.keys))
        with open(self.keys, "w") as fh:
            fh.write("ssh-ed25519 AAAAhostsownkey host@own\n")
        srv = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            agent.make_handler(secret, self.keys, {"host": "gpu1.hal.example", "user": "renter", "port": 22}),
        )
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/"

    def local_post(self, agent_url):
        def post(url, body, signature):  # the run checks https + public address first; then we deliver locally
            req = urllib.request.Request(agent_url, data=body, headers={"X-GPU-BNB-Signature": signature})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                with e:
                    raise access.AccessError(f"the host's agent answered {e.code}") from None

        return post

    def test_grant_then_revoke_on_a_real_authorized_keys(self):
        code, out = self.cli(
            "book", "L1", "ana", "--start", "2030-01-05T18:00", "--end", "2030-01-05T20:00", "--ssh-key", KEY
        )
        self.assertEqual(code, 0, out)
        with mock.patch("socket.getaddrinfo", return_value=PUBLIC):
            code, out = self.cli("host-access", "hal", "--webhook", "https://gpu1.hal.example/gpu-bnb")
        secret = out.split("GPU_BNB_SECRET on the host's agent): ")[1].strip()
        post = self.local_post(self.start_agent(secret))
        ac = access.Access(self.store)
        from gpu_bnb.ops import load

        m = load(self.store)
        before = ac.run(m, datetime(2030, 1, 5, 17, 59), post=post, resolve=lambda *a, **k: PUBLIC)
        self.assertEqual(before, [])
        self.assertEqual(
            ac.run(m, datetime(2030, 1, 5, 18, 0), post=post, resolve=lambda *a, **k: PUBLIC),
            ["B2: access granted to ana"],
        )
        with open(self.keys) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "ssh-ed25519 AAAAhostsownkey host@own")
        self.assertTrue(lines[1].endswith(" gpu-bnb:B2") and "ana@laptop" not in lines[1])
        self.assertEqual(ac.doc["bookings"]["B2"]["connect"]["host"], "gpu1.hal.example")
        self.assertEqual(ac.run(m, datetime(2030, 1, 5, 19, 0), post=post, resolve=lambda *a, **k: PUBLIC), [])
        self.assertEqual(
            ac.run(m, datetime(2030, 1, 5, 20, 0), post=post, resolve=lambda *a, **k: PUBLIC),
            ["B2: access revoked from ana"],
        )
        with open(self.keys) as fh:
            self.assertEqual(fh.read().splitlines(), ["ssh-ed25519 AAAAhostsownkey host@own"])

    def test_agent_refuses_unsigned_and_old_requests(self):
        secret = "s" * 48
        url = self.start_agent(secret)
        body = json.dumps({"event": "grant", "booking": "B9", "ssh_key": KEY}).encode()
        for sig in ("", access.sign("wrong" * 10, body), access.sign(secret, body, ts=int(time.time()) - 3600)):
            req = urllib.request.Request(url, data=body, headers={"X-GPU-BNB-Signature": sig})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=10)
            cm.exception.close()
            self.assertEqual(cm.exception.code, 403)
        with open(self.keys) as fh:
            self.assertNotIn("B9", fh.read())

    def test_refusals_and_payment_gate(self):
        self.assertIn(
            "SSH public key",
            self.cli(
                "book", "L1", "ana", "--start", "2030-01-05T18:00", "--end", "2030-01-05T20:00", "--ssh-key", "hello"
            )[1],
        )
        self.assertIn("no bookings yet", self.cli("bookings")[1])  # nothing booked with a bad key
        for url, addr, msg in (
            ("http://x.example/h", PUBLIC, "https"),
            ("https://x.example/h", [(2, 1, 6, "", ("10.0.0.2", 443))], "public"),
        ):
            with mock.patch("socket.getaddrinfo", return_value=addr):
                self.assertIn(msg, self.cli("host-access", "hal", "--webhook", url)[1])
        self.cli("book", "L1", "ana", "--start", "2030-01-05T18:00", "--end", "2030-01-05T20:00", "--ssh-key", KEY)
        code, out = self.cli("access-run", "--now", "2030-01-05T18:30")
        self.assertEqual(code, 1)
        self.assertIn("has no access webhook", out)
        ac = access.Access(self.store)
        from gpu_bnb.ops import load

        sent = []
        lines = ac.run(
            load(self.store), datetime(2030, 1, 5, 18, 30), paid=lambda bid: False, post=lambda *a: sent.append(a) or {}
        )
        self.assertEqual((lines, sent), ([], []))
        self.assertEqual(ac.doc["bookings"]["B2"]["last_error"], "waiting for the card payment")


if __name__ == "__main__":
    unittest.main()
