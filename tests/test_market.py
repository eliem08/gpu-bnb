"""Live market prices for hosts and renters (the public market is faked here; it was checked live by hand)."""

import json
import os
import tempfile
import unittest
import urllib.parse
from unittest import mock

from gpu_bnb.market import MarketError, cached_overview, offers, rates


def market(prices, name="RTX 4090", frac=1.0):
    def get(url):
        q = json.loads(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["q"][0])
        want = (q.get("gpu_name") or {}).get("eq", name)
        rows = [
            {
                "id": i,
                "gpu_name": want,
                "gpu_ram": 24564,
                "dph_total": p,
                "gpu_frac": frac,
                "reliability": 0.99,
                "geolocation": "Oregon, US",
            }
            for i, p in enumerate(prices)
        ]
        return {"offers": [*rows, {"id": 99, "gpu_name": want, "dph_total": 0.01, "gpu_frac": 0.25}]}

    return get


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.net = mock.patch("urllib.request.urlopen", side_effect=AssertionError("no network"))
        self.net.start()

    def tearDown(self):
        self.net.stop()

    def test_quartiles_and_fractional_slices_left_out(self):
        found = offers("RTX 4090", get=market([0.30, 0.40, 0.50, 0.60, 0.70]))
        self.assertEqual(len(found), 5)  # the 0.25 slice is not a whole GPU
        (row,) = rates(found)
        self.assertEqual((row["offers"], row["median"]), (5, 0.5))
        self.assertLess(row["p25"], row["median"])
        self.assertGreater(row["p75"], row["median"])

    def test_overview_is_cached_and_tolerates_failures(self):
        calls = []

        def get(url):
            calls.append(url)
            if "H100" in url:
                raise MarketError("slow")
            return market([0.4, 0.5])(url)

        with tempfile.TemporaryDirectory() as tmp:
            store = os.path.join(tmp, "g.json")
            rows, age = cached_overview(store, get=get, now=1000)
            self.assertEqual(age, 0)
            self.assertNotIn("H100 SXM", {r["gpu"] for r in rows})
            n = len(calls)
            rows2, age = cached_overview(store, get=get, now=1300)
            self.assertEqual((rows2, age, len(calls)), (rows, 300, n))
            cached_overview(store, get=get, now=2000)
            self.assertGreater(len(calls), n)  # older than 10 minutes: asked again
            with self.assertRaisesRegex(MarketError, "no answer"):
                cached_overview(os.path.join(tmp, "h.json"), get=lambda url: (_ for _ in ()).throw(MarketError("x")))


if __name__ == "__main__":
    unittest.main()
