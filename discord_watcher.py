"""Watchlist outbid/undercut detection and deterministic Discord webhook alerts."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import aiohttp

from data_ingestor import BazaarSnapshot, ProductSnapshot, depth_within
from scoring_engine import FlipScore, Side

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WatchItem:
    item_id: str
    side: Side
    price: float
    quantity: int
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class WatchAlert:
    item_id: str
    side: Side
    kind: Literal["OUTBID", "UNDERCUT", "DEPTH_CHANGE"]
    my_price: float
    new_best_price: float
    coin_delta_per_unit: float
    coin_delta_total: float
    quantity: int
    top_amount: int
    top_orders: int
    level_amount: int
    level_orders: int
    competitors: int
    flip_score: float | None
    refill_minutes: float


def load_watchlist(path: str | Path) -> list[WatchItem]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise ValueError("watchlist must be a list or an object with an items list")
    items: list[WatchItem] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("watchlist entries must be objects")
        item_id = str(entry.get("item_id") or "").strip()
        side = str(entry.get("side") or "").upper()
        price = float(entry.get("price"))
        quantity = int(entry.get("quantity"))
        if not item_id or side not in ("BUY", "SELL"):
            raise ValueError("watchlist item_id and side (BUY/SELL) are required")
        if not math.isfinite(price) or price <= 0 or quantity <= 0:
            raise ValueError(f"invalid watchlist price/quantity for {item_id}")
        items.append(WatchItem(item_id, side, price, quantity, bool(entry.get("enabled", True))))
    return items


class DiscordNotifier:
    def __init__(self, config: dict[str, Any]):
        self.config = config["discord"]
        self._session: aiohttp.ClientSession | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("enabled") and self.config.get("webhook_url"))

    async def start(self) -> None:
        if self.enabled:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.config["request_timeout_seconds"])
            )

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    async def send(self, alert: WatchAlert) -> bool:
        if not self.enabled:
            return False
        if self._session is None:
            raise RuntimeError("DiscordNotifier must be started")
        color = 0x2ECC71 if alert.side == "BUY" else 0xE67E22
        score_text = f"{alert.flip_score:.1f}/100" if alert.flip_score is not None else "filtered"
        refill_text = f"{alert.refill_minutes:.1f} min" if math.isfinite(alert.refill_minutes) else "no fill estimate"
        payload = {
            "content": f"Bazaar {alert.kind.lower()}: {alert.item_id}",
            "allowed_mentions": {"parse": []},
            "embeds": [
                {
                    "title": f"{alert.item_id.replace('_', ' ').title()} — {alert.kind}",
                    "color": color,
                    "fields": [
                        {"name": "Side", "value": alert.side, "inline": True},
                        {"name": "My price", "value": f"{alert.my_price:,.2f}", "inline": True},
                        {"name": "New best", "value": f"{alert.new_best_price:,.2f}", "inline": True},
                        {"name": "Coin delta / unit", "value": f"{alert.coin_delta_per_unit:,.2f}", "inline": True},
                        {"name": "Coin delta × qty", "value": f"{alert.coin_delta_total:,.2f}", "inline": True},
                        {"name": "Quantity", "value": str(alert.quantity), "inline": True},
                        {"name": "Best top depth", "value": f"{alert.top_amount:,} units / {alert.top_orders} orders", "inline": True},
                        {"name": "Depth at my price", "value": f"{alert.level_amount:,} units / {alert.level_orders} orders", "inline": True},
                        {"name": "Est. competitors", "value": str(alert.competitors), "inline": True},
                        {"name": "Flip score", "value": score_text, "inline": True},
                        {"name": "Time to refill", "value": refill_text, "inline": True},
                    ],
                    "footer": {"text": "Deterministic Bazaar screener"},
                }
            ],
        }
        for attempt in range(2):
            async with self._session.post(self.config["webhook_url"], json=payload) as response:
                if response.status == 429 and attempt == 0:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = float(retry_after) if retry_after else 1.0
                    except ValueError:
                        delay = 1.0
                    await asyncio.sleep(max(delay, 0.5))
                    continue
                response.raise_for_status()
                return True
        return False


@dataclass(slots=True)
class _AlertState:
    last_sent: float = 0.0
    last_amount: int = 0
    last_orders: int = 0


class OutbidWatcher:
    def __init__(self, config: dict[str, Any], notifier: DiscordNotifier):
        self.config = config["discord"]
        self.notifier = notifier
        self.state: dict[tuple[str, Side], _AlertState] = {}

    def detect(
        self,
        snapshot: BazaarSnapshot,
        scores: list[FlipScore],
        watchlist: list[WatchItem],
        now: datetime | None = None,
    ) -> list[WatchAlert]:
        now = now or datetime.now(timezone.utc)
        monotonic_now = time.monotonic()
        score_map = {(score.item_id, score.side): score for score in scores}
        alerts: list[WatchAlert] = []
        for item in watchlist:
            if not item.enabled:
                continue
            product = snapshot.products.get(item.item_id)
            if product is None:
                continue
            key = (item.item_id, item.side)
            previous = self.state.setdefault(key, _AlertState())
            best, kind = self._best_and_kind(product, item)
            if best is None:
                continue
            triggered = False
            if item.side == "BUY":
                triggered = best.price > item.price + self.config["price_tolerance"]
            else:
                triggered = best.price < item.price - self.config["price_tolerance"]
            if not triggered and self.config.get("alert_on_tie_depth_change"):
                tied = abs(best.price - item.price) <= self.config["price_tolerance"]
                triggered = tied and (best.amount != previous.last_amount or best.orders != previous.last_orders)
                if triggered:
                    kind = "DEPTH_CHANGE"
            if not triggered:
                previous.last_amount = best.amount
                previous.last_orders = best.orders
                continue
            if monotonic_now - previous.last_sent < self.config["cooldown_seconds"]:
                previous.last_amount = best.amount
                previous.last_orders = best.orders
                continue
            score = score_map.get(key)
            if score is None:
                competitors = self._competitors(product)
                refill = math.inf
                flip_score = None
            else:
                competitors = score.competitors
                refill = score.refill_minutes(item.quantity)
                flip_score = score.score if score.eligible else None
            delta_per_unit = best.price - item.price if item.side == "BUY" else item.price - best.price
            level_amount, level_orders = self._depth_at_price(product, item)
            alerts.append(
                WatchAlert(
                    item_id=item.item_id,
                    side=item.side,
                    kind=kind,
                    my_price=item.price,
                    new_best_price=best.price,
                    coin_delta_per_unit=delta_per_unit,
                    coin_delta_total=delta_per_unit * item.quantity,
                    quantity=item.quantity,
                    top_amount=best.amount,
                    top_orders=best.orders,
                    level_amount=level_amount,
                    level_orders=level_orders,
                    competitors=competitors,
                    flip_score=flip_score,
                    refill_minutes=refill,
                )
            )
            previous.last_sent = monotonic_now
            previous.last_amount = best.amount
            previous.last_orders = best.orders
        return alerts

    @staticmethod
    def _depth_at_price(product: ProductSnapshot, item: WatchItem) -> tuple[int, int]:
        levels = product.buy_summary if item.side == "BUY" else product.sell_summary
        matched = [level for level in levels if math.isclose(level.price, item.price, rel_tol=0.0, abs_tol=1e-9)]
        return sum(level.amount for level in matched), sum(level.orders for level in matched)

    @staticmethod
    def _best_and_kind(product: ProductSnapshot, item: WatchItem):
        if item.side == "BUY":
            return (product.buy_summary[0], "OUTBID") if product.buy_summary else (None, "OUTBID")
        return (product.sell_summary[0], "UNDERCUT") if product.sell_summary else (None, "UNDERCUT")

    @staticmethod
    def _competitors(product: ProductSnapshot) -> int:
        bid = product.best_bid
        ask = product.best_ask
        _, bid_orders = depth_within(product.buy_summary, bid, 0.01, buy=True) if bid is not None else (0, 0)
        _, ask_orders = depth_within(product.sell_summary, ask, 0.01, buy=False) if ask is not None else (0, 0)
        return bid_orders + ask_orders

    async def process(
        self,
        snapshot: BazaarSnapshot,
        scores: list[FlipScore],
        watchlist: list[WatchItem],
        now: datetime | None = None,
    ) -> list[WatchAlert]:
        alerts = self.detect(snapshot, scores, watchlist, now)
        for alert in alerts:
            try:
                delivered = await self.notifier.send(alert)
                if self.notifier.enabled and not delivered:
                    # Do not let a failed send hide the alert for a whole cooldown.
                    self.state[(alert.item_id, alert.side)].last_sent = 0.0
                    logger.warning("Discord alert was not delivered for %s %s", alert.item_id, alert.side)
            except Exception as exc:
                self.state[(alert.item_id, alert.side)].last_sent = 0.0
                logger.warning("Discord alert failed for %s %s: %s", alert.item_id, alert.side, type(exc).__name__)
        return alerts
