"""Live GPU rental prices from a public market, so a new marketplace is useful before it has many hosts.

- `market-rates [--gpu "RTX 4090"]`: what single GPUs rent for right now on Vast.ai's public on-demand offers,
  per model: how many offers, and the 25th, 50th and 75th percentile price per hour. A host can price a listing
  against the market instead of guessing.
- `find ... --market`: after your own listings, the cheapest live outside offers that fit, so a renter is not
  turned away while your own supply is thin. With VAST_REFERRAL_ID set, the link carries your referral ID.

Read-only: nothing is rented through the outside market by this tool, and its prices can change within minutes.
Only whole GPUs count (fractional slices are left out).
"""

from __future__ import annotations

import json
import os
import statistics
import urllib.error
import urllib.parse
import urllib.request

API = "https://console.vast.ai/api/v0/bundles/"
MAX_BYTES = 8 * 1024 * 1024
POPULAR = (
    "RTX 3090",
    "RTX 4090",
    "RTX 5090",
    "RTX A6000",
    "A40",
    "L40S",
    "A100 PCIE",
    "A100 SXM4",
    "H100 PCIE",
    "H100 SXM",
)


class MarketError(ValueError):
    pass


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "gpu-bnb", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        with e:
            raise MarketError(f"the market answered {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise MarketError(f"could not reach the market: {e}") from None
    if len(raw) > MAX_BYTES:
        raise MarketError("the market's answer was too large")
    try:
        return json.loads(raw)
    except ValueError:
        raise MarketError("the market's answer was not JSON") from None


def offers(gpu: str | None = None, min_vram: int = 0, limit: int = 500, get=None, cheapest=True) -> list[dict]:
    """Live single-GPU offers; cheapest=False samples the market instead of taking only the cheapest."""
    q: dict = {"rentable": {"eq": True}, "num_gpus": {"eq": 1}, "type": "on-demand", "limit": max(1, min(limit, 1000))}
    if cheapest:
        q["order"] = [["dph_total", "asc"]]
    if gpu:
        q["gpu_name"] = {"eq": gpu}
    if min_vram:
        q["gpu_ram"] = {"gte": min_vram * 1024}
    doc = (get or _get)(f"{API}?{urllib.parse.urlencode({'q': json.dumps(q)})}")
    out = []
    for o in (doc or {}).get("offers") or []:
        try:
            price, name = float(o["dph_total"]), str(o["gpu_name"])
        except (KeyError, TypeError, ValueError):
            continue
        if price <= 0 or float(o.get("gpu_frac") or 1) < 1:
            continue
        out.append(
            {
                "id": o.get("id"),
                "gpu": name,
                "vram_gb": round(float(o.get("gpu_ram") or 0) / 1024),
                "hourly": round(price, 3),
                "region": str(o.get("geolocation") or "")[:40],
                "reliability": float(o.get("reliability") or 0),
            }
        )
    return out


def rates(found: list[dict]) -> list[dict]:
    by: dict[str, list[float]] = {}
    for o in found:
        by.setdefault(o["gpu"], []).append(o["hourly"])
    rows = []
    for name, prices in by.items():
        prices.sort()
        if len(prices) >= 4:
            q1, med, q3 = statistics.quantiles(prices, n=4)
        else:
            q1 = med = q3 = statistics.median(prices)
        rows.append(
            {"gpu": name, "offers": len(prices), "p25": round(q1, 3), "median": round(med, 3), "p75": round(q3, 3)}
        )
    return sorted(rows, key=lambda r: (-r["offers"], r["gpu"]))


def link(offer_id) -> str:
    ref = os.environ.get("VAST_REFERRAL_ID", "").strip()
    base = "https://cloud.vast.ai/create/"
    return f"{base}?ref_id={urllib.parse.quote(ref)}" if ref else base


def overview(models=POPULAR, get=None) -> list[dict]:
    """Rates for the popular models, one query each (the public API returns a small sample otherwise)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(name):
        try:
            return offers(name, limit=200, get=get, cheapest=False)
        except MarketError:
            return []  # one slow model does not sink the rest

    with ThreadPoolExecutor(max_workers=4) as pool:
        found = list(pool.map(one, models))
    rows = [row for batch in found for row in rates(batch)]
    if not rows:
        raise MarketError("no answer from the market; try again in a minute")
    return rows


def cached_overview(store: str, max_age: int = 600, get=None, now: float | None = None) -> tuple[list[dict], int]:
    """(rows, age in seconds). Kept beside the store for 10 minutes, so repeat calls answer at once."""
    import time

    path = f"{os.path.splitext(store)[0]}.market.json"
    now = now or time.time()
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        if now - doc["at"] < max_age:
            return doc["rows"], int(now - doc["at"])
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        pass
    rows = overview(get=get)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"at": now, "rows": rows}, fh)
    os.replace(tmp, path)
    return rows, 0
