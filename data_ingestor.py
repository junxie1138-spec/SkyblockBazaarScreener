"""Async market ingestion, mayor state, and rolling local/third-party history."""

from __future__ import annotations

import asyncio
import csv
import logging
import math
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import aiohttp
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OrderLevel:
    price: float
    amount: int
    orders: int


@dataclass(frozen=True, slots=True)
class ProductSnapshot:
    product_id: str
    buy_summary: tuple[OrderLevel, ...]
    sell_summary: tuple[OrderLevel, ...]
    buy_price: float
    sell_price: float
    buy_volume: int
    sell_volume: int
    buy_moving_week: float
    sell_moving_week: float
    buy_orders: int
    sell_orders: int

    @property
    def best_bid(self) -> float | None:
        return self.buy_summary[0].price if self.buy_summary else None

    @property
    def best_ask(self) -> float | None:
        return self.sell_summary[0].price if self.sell_summary else None

    @property
    def spread(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid

    @property
    def spread_pct(self) -> float | None:
        if self.best_bid is None or self.best_ask is None or self.best_bid <= 0:
            return None
        return (self.best_ask - self.best_bid) / self.best_bid

    @property
    def has_book(self) -> bool:
        """True when both sides exist and the book is not crossed."""
        return (
            self.best_bid is not None
            and self.best_ask is not None
            and self.best_bid > 0
            and self.best_ask >= self.best_bid
        )


@dataclass(frozen=True, slots=True)
class BazaarSnapshot:
    source_ts_ms: int
    fetched_at: datetime
    products: dict[str, ProductSnapshot]


@dataclass(frozen=True, slots=True)
class MayorState:
    active: tuple[str, ...]
    upcoming: tuple[str, ...]
    source: str


def _number(value: Any, field: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{field} must be finite and non-negative")
    return result


def _integer(value: Any, field: str) -> int:
    result = _number(value, field)
    if not result.is_integer():
        raise ValueError(f"{field} must be an integer")
    return int(result)


def _parse_levels(raw: Any, side: str, *, descending: bool | None = None) -> tuple[OrderLevel, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{side}_summary must be a list")
    levels: list[OrderLevel] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError(f"{side}_summary entries must be objects")
        price = _number(entry.get("pricePerUnit"), f"{side}.pricePerUnit")
        amount = _integer(entry.get("amount"), f"{side}.amount")
        orders = _integer(entry.get("orders"), f"{side}.orders")
        if amount > 0 and orders > 0:
            levels.append(OrderLevel(price, amount, orders))
    reverse = side == "buy" if descending is None else descending
    return tuple(sorted(levels, key=lambda level: level.price, reverse=reverse))


def parse_bazaar_payload(payload: Any, fetched_at: datetime | None = None) -> BazaarSnapshot:
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise ValueError("Hypixel returned success=false or a non-object payload")
    raw_products = payload.get("products")
    if not isinstance(raw_products, dict):
        raise ValueError("Hypixel payload has no products object")
    source_ts = _integer(payload.get("lastUpdated"), "lastUpdated")
    if source_ts < 1_000_000_000_000:
        source_ts *= 1_000

    products: dict[str, ProductSnapshot] = {}
    for product_id, raw in raw_products.items():
        if not isinstance(product_id, str) or not isinstance(raw, dict):
            logger.warning("Skipping malformed Bazaar product %r", product_id)
            continue
        try:
            quick = raw.get("quick_status")
            if not isinstance(quick, dict):
                raise ValueError("quick_status must be an object")
            # Hypixel's summary names are inverted: sell_summary contains buy orders.
            buy_summary = _parse_levels(raw.get("sell_summary", []), "sell", descending=True)
            sell_summary = _parse_levels(raw.get("buy_summary", []), "buy", descending=False)
            products[product_id] = ProductSnapshot(
                product_id=product_id,
                buy_summary=buy_summary,
                sell_summary=sell_summary,
                buy_price=_number(quick.get("sellPrice"), "sellPrice"),
                sell_price=_number(quick.get("buyPrice"), "buyPrice"),
                buy_volume=_integer(quick.get("sellVolume"), "sellVolume"),
                sell_volume=_integer(quick.get("buyVolume"), "buyVolume"),
                buy_moving_week=_number(quick.get("sellMovingWeek"), "sellMovingWeek"),
                sell_moving_week=_number(quick.get("buyMovingWeek"), "buyMovingWeek"),
                buy_orders=_integer(quick.get("sellOrders"), "sellOrders"),
                sell_orders=_integer(quick.get("buyOrders"), "buyOrders"),
            )
        except ValueError as exc:
            logger.warning("Skipping product %s: %s", product_id, exc)
    if not products:
        raise ValueError("Hypixel payload contained no valid products")
    return BazaarSnapshot(source_ts, fetched_at or datetime.now(timezone.utc), products)


def depth_within(levels: tuple[OrderLevel, ...], reference: float, pct: float, *, buy: bool) -> tuple[int, int]:
    amount = 0
    orders = 0
    for level in levels:
        inside = level.price >= reference * (1 - pct) if buy else level.price <= reference * (1 + pct)
        if not inside:
            break
        amount += level.amount
        orders += level.orders
    return amount, orders


class BazaarClient:
    def __init__(self, config: dict[str, Any]):
        self.config = config
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> BazaarClient:
        headers = {"User-Agent": self.config["app"]["user_agent"], "Accept": "application/json"}
        if self.config["source"].get("api_key"):
            headers["API-Key"] = self.config["source"]["api_key"]
        timeout = aiohttp.ClientTimeout(total=self.config["app"]["request_timeout_seconds"])
        self._session = aiohttp.ClientSession(headers=headers, timeout=timeout)
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._session is not None:
            await self._session.close()

    async def _get_json(self, url: str) -> Any:
        if self._session is None:
            raise RuntimeError("BazaarClient must be used as an async context manager")
        retries = self.config["app"]["max_retries"]
        for attempt in range(retries + 1):
            try:
                async with self._session.get(url) as response:
                    if response.status == 429:
                        retry_after = response.headers.get("Retry-After")
                        try:
                            delay = float(retry_after) if retry_after else 0.0
                        except ValueError:
                            delay = 0.0
                        if attempt < retries:
                            await asyncio.sleep(max(delay, 2 ** attempt, 1.0))
                            continue
                    response.raise_for_status()
                    return await response.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt >= retries:
                    raise
                logger.warning("Hypixel request failed (%s); retrying", type(exc).__name__)
                await asyncio.sleep(2 ** attempt)
        raise RuntimeError("unreachable")

    async def fetch_bazaar(self) -> BazaarSnapshot:
        payload = await self._get_json(self.config["source"]["bazaar_url"])
        return parse_bazaar_payload(payload)

    async def fetch_election(self) -> dict[str, Any]:
        payload = await self._get_json(self.config["source"]["election_url"])
        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise ValueError("Hypixel election request failed")
        return payload


class MayorProvider:
    def __init__(self, client: BazaarClient, config: dict[str, Any], overrides: dict[str, Any] | None = None):
        self.client = client
        self.config = config["mayors"]
        mayor_overrides = (overrides or {}).get("mayors", {})
        self.active_override = list(self.config.get("active_override") or mayor_overrides.get("active") or [])
        self.upcoming_override = list(self.config.get("upcoming_override") or mayor_overrides.get("upcoming") or [])
        self.state = MayorState((), (), "disabled")
        self.last_refresh = 0.0

    @property
    def due(self) -> bool:
        if not self.config.get("enabled", True):
            return False
        if self.active_override or self.upcoming_override:
            return False
        if not self.config.get("auto_refresh", True):
            return False
        return time.monotonic() - self.last_refresh >= self.config["refresh_interval_minutes"] * 60

    async def refresh(self, force: bool = False) -> MayorState:
        if not self.config.get("enabled", True):
            self.state = MayorState((), (), "disabled")
            return self.state
        if self.active_override or self.upcoming_override:
            self.state = MayorState(tuple(self.active_override), tuple(self.upcoming_override), "manual")
            return self.state
        if not force and not self.due:
            return self.state
        try:
            payload = await self.client.fetch_election()
            mayor = payload.get("mayor") or {}
            active = str(mayor.get("name") or "").strip()
            upcoming: list[str] = []
            election = payload.get("current") or {}
            candidates = election.get("candidates") or []
            if candidates:
                leader = max(candidates, key=lambda candidate: candidate.get("votes", 0))
                if leader.get("name"):
                    upcoming.append(str(leader["name"]))
            self.state = MayorState(
                tuple(name for name in (active,) if name),
                tuple(upcoming),
                "hypixel_projection" if upcoming else "hypixel",
            )
            self.last_refresh = time.monotonic()
        except Exception as exc:
            logger.warning("Mayor refresh failed; keeping %s state: %s", self.state.source, type(exc).__name__)
        return self.state


HISTORY_COLUMNS = [
    "source_ts_ms",
    "fetched_ts_ms",
    "product_id",
    "best_bid",
    "best_ask",
    "buy_price",
    "sell_price",
    "buy_listed",
    "sell_listed",
    "buy_moving_week",
    "sell_moving_week",
    "buy_orders",
    "sell_orders",
    "bid_top_amount",
    "bid_top_orders",
    "ask_top_amount",
    "ask_top_orders",
    "bid_depth_1pct",
    "ask_depth_1pct",
    "bid_orders_1pct",
    "ask_orders_1pct",
]


class HistoryRepository:
    def __init__(self, config: dict[str, Any]):
        self.config = config["history"]
        self.path = Path(self.config["database_path"])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        # The scoring window is loaded once and then appended incrementally. Reading the
        # whole 72h market from SQLite on every poll costs tens of seconds and ~1 GB of RAM.
        self._cache: pd.DataFrame | None = None
        self._cache_cutoff_ms = 0
        self._cache_max_ts_ms = 0
        self._cache_ids: set[str] = set()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS market_history (
                    source_ts_ms INTEGER NOT NULL,
                    fetched_ts_ms INTEGER NOT NULL,
                    product_id TEXT NOT NULL,
                    best_bid REAL,
                    best_ask REAL,
                    buy_price REAL,
                    sell_price REAL,
                    buy_listed REAL,
                    sell_listed REAL,
                    buy_moving_week REAL,
                    sell_moving_week REAL,
                    buy_orders INTEGER,
                    sell_orders INTEGER,
                    bid_top_amount INTEGER,
                    bid_top_orders INTEGER,
                    ask_top_amount INTEGER,
                    ask_top_orders INTEGER,
                    bid_depth_1pct REAL,
                    ask_depth_1pct REAL,
                    bid_orders_1pct INTEGER,
                    ask_orders_1pct INTEGER,
                    PRIMARY KEY (source_ts_ms, product_id)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_product_ts ON market_history(product_id, source_ts_ms)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_ts ON market_history(source_ts_ms)"
            )

    @staticmethod
    def _row(snapshot: BazaarSnapshot, product: ProductSnapshot) -> tuple[Any, ...]:
        bid = product.best_bid
        ask = product.best_ask
        bid_depth, bid_orders = depth_within(product.buy_summary, bid, 0.01, buy=True) if bid is not None else (0, 0)
        ask_depth, ask_orders = depth_within(product.sell_summary, ask, 0.01, buy=False) if ask is not None else (0, 0)
        bid_top = product.buy_summary[0] if product.buy_summary else None
        ask_top = product.sell_summary[0] if product.sell_summary else None
        return (
            snapshot.source_ts_ms,
            int(snapshot.fetched_at.timestamp() * 1000),
            product.product_id,
            bid,
            ask,
            product.buy_price,
            product.sell_price,
            product.buy_volume,
            product.sell_volume,
            product.buy_moving_week,
            product.sell_moving_week,
            product.buy_orders,
            product.sell_orders,
            bid_top.amount if bid_top else 0,
            bid_top.orders if bid_top else 0,
            ask_top.amount if ask_top else 0,
            ask_top.orders if ask_top else 0,
            bid_depth,
            ask_depth,
            bid_orders,
            ask_orders,
        )

    async def record(self, snapshot: BazaarSnapshot) -> int:
        return await asyncio.to_thread(self._record_sync, snapshot)

    def _record_sync(self, snapshot: BazaarSnapshot) -> int:
        rows = [self._row(snapshot, product) for product in snapshot.products.values()]
        placeholders = ",".join("?" for _ in HISTORY_COLUMNS)
        with self._connect() as connection:
            before = connection.total_changes
            connection.executemany(
                f"INSERT OR IGNORE INTO market_history ({','.join(HISTORY_COLUMNS)}) VALUES ({placeholders})",
                rows,
            )
            return connection.total_changes - before

    async def latest_source_ts(self) -> int:
        return await asyncio.to_thread(self._latest_source_ts_sync)

    def _latest_source_ts_sync(self) -> int:
        with self._connect() as connection:
            return int(connection.execute("SELECT COALESCE(MAX(source_ts_ms), 0) FROM market_history").fetchone()[0])

    async def frame(self, product_ids: list[str] | None, lookback_hours: float) -> pd.DataFrame:
        """Rows for the requested products; None means the whole cached window.

        The returned frame is the repository's live cache: callers must not mutate it.
        """
        return await asyncio.to_thread(self._frame_sync, product_ids, lookback_hours)

    def _frame_sync(self, product_ids: list[str] | None, lookback_hours: float) -> pd.DataFrame:
        if product_ids is not None and not product_ids:
            return self._empty_history()
        cutoff = int((time.time() - lookback_hours * 3600) * 1000)
        self._refresh_cache(cutoff)
        frame = self._cache if self._cache is not None else self._empty_history()
        if product_ids is not None and not frame.empty:
            wanted = set(product_ids)
            if not wanted.issuperset(self._cache_ids):
                frame = frame.loc[frame["product_id"].isin(wanted)]
        return frame

    @staticmethod
    def _empty_history() -> pd.DataFrame:
        return pd.DataFrame(columns=[*HISTORY_COLUMNS, "ts"])

    def _refresh_cache(self, cutoff: int) -> None:
        """Load the window once, then read only rows newer than the cache on each poll."""
        if self._cache is None or cutoff < self._cache_cutoff_ms:
            self._cache = self._read_history("source_ts_ms >= ?", cutoff)
            self._cache_cutoff_ms = cutoff
            self._cache_max_ts_ms = int(self._cache["source_ts_ms"].max()) if not self._cache.empty else 0
            self._cache_ids = set(self._cache["product_id"]) if not self._cache.empty else set()
            return
        new_rows = self._read_history("source_ts_ms > ?", self._cache_max_ts_ms)
        if not new_rows.empty:
            self._cache = pd.concat([self._cache, new_rows], ignore_index=True, sort=False)
            self._cache_max_ts_ms = int(new_rows["source_ts_ms"].max())
            self._cache_ids.update(new_rows["product_id"])
        # Drop old rows every ~10 minutes instead of copying the whole frame on every poll.
        if self._cache_cutoff_ms < cutoff - 600_000:
            self._cache = self._cache.loc[self._cache["source_ts_ms"] >= cutoff - 600_000].reset_index(drop=True)
            self._cache_cutoff_ms = cutoff - 600_000
            self._cache_ids = set(self._cache["product_id"])

    def _read_history(self, where: str, value: int) -> pd.DataFrame:
        with self._connect() as connection:
            frame = pd.read_sql_query(
                f"SELECT * FROM market_history WHERE {where} ORDER BY product_id, source_ts_ms",
                connection,
                params=[value],
            )
        if not frame.empty:
            frame["ts"] = pd.to_datetime(frame["source_ts_ms"], unit="ms", utc=True)
        return frame

    async def export_csv(self, path: str | Path) -> int:
        return await asyncio.to_thread(self._export_csv_sync, Path(path))

    def _export_csv_sync(self, path: Path) -> int:
        path.parent.mkdir(parents=True, exist_ok=True)
        count = 0
        with self._connect() as connection, path.open("w", newline="", encoding="utf-8") as handle:
            cursor = connection.execute("SELECT * FROM market_history ORDER BY product_id, source_ts_ms")
            writer = csv.writer(handle)
            writer.writerow(HISTORY_COLUMNS)
            while rows := cursor.fetchmany(50_000):
                writer.writerows(rows)
                count += len(rows)
        return count

    async def prune(self) -> int:
        return await asyncio.to_thread(self._prune_sync)

    def _prune_sync(self) -> int:
        cutoff = int((time.time() - self.config["retention_days"] * 86400) * 1000)
        with self._connect() as connection:
            deleted = connection.execute("DELETE FROM market_history WHERE source_ts_ms < ?", (cutoff,)).rowcount
            return max(deleted, 0)


class HistoricalDataAdapter(Protocol):
    async def fetch(self, item_id: str, lookback_hours: float) -> pd.DataFrame:
        ...


class CoflnetHistoryAdapter:
    def __init__(self, config: dict[str, Any]):
        self.config = config["history"]
        self.base_url = self.config["coflnet_base_url"].rstrip("/")
        self.timeout = aiohttp.ClientTimeout(total=self.config["external_timeout_seconds"])
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> CoflnetHistoryAdapter:
        self._session = aiohttp.ClientSession(
            headers={"User-Agent": config_user_agent(), "Accept": "application/json"},
            timeout=self.timeout,
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._session is not None:
            await self._session.close()

    async def fetch(self, item_id: str, lookback_hours: float) -> pd.DataFrame:
        if self._session is None:
            raise RuntimeError("CoflnetHistoryAdapter must be used as an async context manager")
        if lookback_hours <= 24:
            route = "history/day"
        elif lookback_hours <= 168:
            route = "history/week"
        else:
            route = "history"
        url = f"{self.base_url}/{quote(item_id, safe='')}/{route}"
        params: dict[str, str] = {}
        if route == "history":
            end = datetime.now(timezone.utc)
            start = end - timedelta(hours=lookback_hours)
            params = {"start": start.isoformat(), "end": end.isoformat()}
        async with self._lock:
            payload = await self._get_json(url, params)
            await asyncio.sleep(self.config["external_request_delay_seconds"])
        if not isinstance(payload, list):
            raise ValueError("Coflnet history response must be a list")
        rows: list[dict[str, Any]] = []
        for entry in payload:
            if not isinstance(entry, dict) or not entry.get("timestamp"):
                continue
            try:
                timestamp = pd.to_datetime(entry["timestamp"], utc=True)
                rows.append(
                    {
                        "ts": timestamp,
                        "source_ts_ms": int(timestamp.timestamp() * 1000),
                        "product_id": item_id,
                        "best_bid": float(entry.get("sell", 0) or 0),
                        "best_ask": float(entry.get("buy", 0) or 0),
                        "buy_price": float(entry.get("sell", 0) or 0),
                        "sell_price": float(entry.get("buy", 0) or 0),
                        "buy_listed": float(entry.get("sellVolume", 0) or 0),
                        "sell_listed": float(entry.get("buyVolume", 0) or 0),
                        "buy_moving_week": float(entry.get("sellMovingWeek", 0) or 0),
                        "sell_moving_week": float(entry.get("buyMovingWeek", 0) or 0),
                        "source": "coflnet",
                    }
                )
            except (TypeError, ValueError):
                continue
        return pd.DataFrame(rows)

    async def _get_json(self, url: str, params: dict[str, str]) -> Any:
        if self._session is None:
            raise RuntimeError("adapter is closed")
        for attempt in range(3):
            async with self._session.get(url, params=params) as response:
                if response.status == 429 and attempt < 2:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = float(retry_after) if retry_after else 2 ** attempt
                    except ValueError:
                        delay = 2 ** attempt
                    await asyncio.sleep(max(delay, 1.0))
                    continue
                response.raise_for_status()
                return await response.json(content_type=None)
        raise RuntimeError("Coflnet retry loop exhausted")


def config_user_agent() -> str:
    return "SkyblockBazaarScreener/0.1 (+local deterministic market analysis)"


class CsvHistoryAdapter:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    async def fetch(self, item_id: str, lookback_hours: float) -> pd.DataFrame:
        frame = await asyncio.to_thread(pd.read_csv, self.path)
        if frame.empty:
            return frame
        if "ts" not in frame:
            frame["ts"] = pd.to_datetime(frame["source_ts_ms"], unit="ms", utc=True)
        else:
            frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
        cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=lookback_hours)
        return frame.loc[(frame["product_id"] == item_id) & (frame["ts"] >= cutoff)].copy()


def merge_history(local: pd.DataFrame, external: pd.DataFrame) -> pd.DataFrame:
    if local.empty:
        return external.copy()
    if external.empty:
        return local
    combined = pd.concat([local, external], ignore_index=True, sort=False)
    if "source" not in combined:
        combined["source"] = "local"
    combined["source"] = combined["source"].fillna("local")
    # _metrics de-duplicates each product's rows by timestamp, so a global sort here would
    # copy and sort the whole market every poll for no benefit.
    return combined
