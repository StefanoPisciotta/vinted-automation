"""Vinted price research.

Uses Vinted's internal catalog search API (the same one the website calls).
We first hit the homepage to obtain anonymous session cookies, then query
/api/v2/catalog/items. This is read-only and unauthenticated, but Vinted's
bot-protection (DataDome) can still block it; on any failure we degrade
gracefully and return None so the bot can fall back to a manual estimate.
"""

from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass

import httpx

log = logging.getLogger("pricing")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


@dataclass
class PriceResearch:
    sample_count: int
    low: float
    high: float
    median: float
    suggested: float
    currency_symbol: str
    comparables: list[dict] = None  # [{"title","price"}], for the AI to judge

    def __post_init__(self):
        if self.comparables is None:
            self.comparables = []

    def band(self) -> str:
        """Just the observed market band (no naive 'suggested' — the AI sets that)."""
        s = self.currency_symbol
        return (
            f"{self.sample_count} comparable listings on Vinted: "
            f"{s}{self.low:.0f}–{s}{self.high:.0f} (median {s}{self.median:.0f})"
        )

    def summary(self) -> str:
        return self.band()


class PricingClient:
    def __init__(
        self,
        domain: str,
        currency_symbol: str,
        sample_size: int,
        undercut_factor: float,
        timeout: int,
    ):
        self.domain = domain
        self.currency_symbol = currency_symbol
        self.sample_size = sample_size
        self.undercut_factor = undercut_factor
        self.timeout = timeout

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=f"https://{self.domain}",
            headers={
                "User-Agent": _UA,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
            },
            timeout=self.timeout,
            follow_redirects=True,
        )

    def research(self, query: str) -> PriceResearch | None:
        """Return price stats for `query`, or None if research failed."""
        try:
            with self._client() as client:
                # Seed anonymous cookies.
                client.get("/")
                resp = client.get(
                    "/api/v2/catalog/items",
                    params={
                        "search_text": query,
                        "per_page": str(self.sample_size),
                        "order": "relevance",
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:  # noqa: BLE001 - any failure -> graceful None
            log.warning("Price research failed for %r: %s", query, exc)
            return None

        prices: list[float] = []
        comparables: list[dict] = []
        for item in data.get("items", []):
            # Vinted returns price as a nested object or string depending on version.
            price = item.get("price")
            value = None
            if isinstance(price, dict):
                value = price.get("amount")
            elif isinstance(price, (str, int, float)):
                value = price
            try:
                if value is not None:
                    pv = float(value)
                    if pv > 0:
                        prices.append(pv)
                        comparables.append(
                            {"title": str(item.get("title", ""))[:80], "price": round(pv, 2)}
                        )
            except (TypeError, ValueError):
                continue

        prices = [p for p in prices if p > 0]
        if len(prices) < 3:
            log.info("Not enough comparables for %r (%d found)", query, len(prices))
            return None

        prices.sort()
        median = statistics.median(prices)
        # Trim extreme outliers for the low/high band (10th–90th percentile-ish).
        lo_idx = max(0, int(len(prices) * 0.1))
        hi_idx = min(len(prices) - 1, int(len(prices) * 0.9))
        low = prices[lo_idx]
        high = prices[hi_idx]
        suggested = round(median * self.undercut_factor, 0)

        research = PriceResearch(
            sample_count=len(prices),
            low=low,
            high=high,
            median=median,
            suggested=max(suggested, 1.0),
            currency_symbol=self.currency_symbol,
            comparables=comparables,
        )
        log.info("Price research %r -> %s", query, research.summary())
        return research
