"""Local-only aiohttp dashboard for live Bazaar analysis and settings."""

from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ContentTypeError, web

from data_ingestor import BazaarSnapshot, MayorState
from scoring_engine import FlipScore

logger = logging.getLogger(__name__)
WEB_ROOT = Path(__file__).parent / "web"
SORT_FIELDS = {
    "item": "display_name",
    "side": "side",
    "score": "score",
    "qty": "target_units",
    "entry": "best_bid",
    "exit": "best_ask",
    "capital": "capital_used",
    "net_profit": "net_profit_per_flip",
    "roi": "roi_pct",
    "fill": "turnover_minutes",
    "safety": "liquidity_rating",
}


def _finite(value: float) -> float | None:
    return value if math.isfinite(value) else None


def _suggest_price(alert: Any) -> float | None:
    """The price that puts you back on top: beat a buy bid, undercut a sell offer.

    Bazaar ticks by 0.1 coins, so step just past the new best and round to the grid.
    """
    best = float(getattr(alert, "new_best_price", 0) or 0)
    if best <= 0:
        return None
    if getattr(alert, "kind", "") == "OUTBID":
        return round(best + 0.1, 1)
    return max(round(best - 0.1, 1), 0.1)


def _score_payload(score: FlipScore) -> dict[str, Any]:
    return {
        "item_id": score.item_id,
        "display_name": score.display_name,
        "side": score.side,
        "score": round(score.score, 2),
        "eligible": score.eligible,
        "best_bid": score.best_bid,
        "best_ask": score.best_ask,
        "target_units": score.target_units,
        "capital_used": score.capital_used,
        "net_profit_per_unit": score.net_profit_per_unit,
        "net_profit_per_flip": score.net_profit_per_flip,
        "roi_pct": score.roi_pct,
        "spread_pct": score.spread_pct,
        "volume_24h": score.volume_24h,
        "turnover_minutes": _finite(score.turnover_minutes),
        "liquidity_rating": score.liquidity_rating,
        "warnings": list(score.warnings),
        "reject_reasons": list(score.reject_reasons),
        "baseline_points": score.metrics.baseline_points,
        "category": score.category,
    }


class WebDashboard:
    def __init__(self, config: dict[str, Any], app: Any, *, host: str = "127.0.0.1", port: int = 8080):
        self.config = config
        self.app = app
        self.host = host
        self.port = port
        self.runner: web.AppRunner | None = None
        self._payload: dict[str, Any] | None = None
        self._scores: list[FlipScore] = []
        self._baskets: dict[str, list[FlipScore]] = {}
        self._default_basket = "fast"
        self._tracked: set[str] = set()
        self._startup_error: str | None = None
        self._last_source_ts_ms: int | None = None
        self._last_source_change = 0.0
        self._calibration_path = Path(config["history"]["database_path"]).with_name("eta_calibration.json")
        self._snapshot_interval_seconds = self._load_snapshot_interval()

    async def start(self) -> None:
        application = web.Application(middlewares=[self._localhost_only])
        application.router.add_get("/", self._index)
        application.router.add_get("/api/state", self._state)
        application.router.add_post("/api/config", self._update_config)
        application.router.add_post("/api/tracked", self._update_tracked)
        application.router.add_static("/static", WEB_ROOT / "static", show_index=False)
        self.runner = web.AppRunner(application)
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.host, self.port)
        await site.start()
        sockets = site._server.sockets if site._server is not None else []
        self.port = sockets[0].getsockname()[1] if sockets else self.port
        logger.info("Web dashboard listening on http://%s:%s", self.host, self.port)

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    @web.middleware
    async def _localhost_only(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if request.url.host not in {"127.0.0.1", "localhost", "::1"}:
            raise web.HTTPForbidden(text="Local access only")
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise web.HTTPForbidden(text="Local access only")
        if request.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            raise web.HTTPForbidden(text="Local access only")
        return await handler(request)

    async def _index(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(WEB_ROOT / "index.html")

    async def _state(self, request: web.Request) -> web.Response:
        sort_by = request.query.get("sort", "score")
        if sort_by not in SORT_FIELDS:
            sort_by = "score"
        direction = request.query.get("direction", "desc")
        if direction not in {"asc", "desc"}:
            direction = "desc"
        return web.json_response(self._state_payload(sort_by, direction))

    async def _update_tracked(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (ContentTypeError, json.JSONDecodeError):
            return web.json_response({"error": "Request body must be valid JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "Request body must be an object"}, status=400)
        tracked = body.get("tracked")
        try:
            items = await self.app.set_tracked(body.get("item_id"), None if tracked is None else bool(tracked))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        self._tracked = set(items)
        if self._payload is not None:
            # Pins are presentation-only, so the cached payload can be patched in place.
            self._payload["tracked_ids"] = sorted(self._tracked)
            self._payload["tracked"] = self._tracked_payloads()
        return web.json_response({"ok": True, "tracked": sorted(self._tracked)})

    async def _update_config(self, request: web.Request) -> web.Response:
        try:
            updates = await request.json()
            applied = await self.app.update_config(updates)
        except (ContentTypeError, json.JSONDecodeError):
            return web.json_response({"error": "Request body must be valid JSON"}, status=400)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception:
            logger.exception("Could not save dashboard config")
            return web.json_response({"error": "Could not save config"}, status=500)
        if self._payload is not None:
            self._payload["config"] = self._editable_config()
            # The boards themselves only re-score on the next poll, but the number the user just
            # typed should not bounce back to the old value while they wait.
            self._refresh_basket_principals()
        return web.json_response({"ok": True, "applied": applied, "config": self._editable_config()})

    def _refresh_basket_principals(self) -> None:
        baskets = (self._payload or {}).get("baskets")
        if not isinstance(baskets, dict):
            return
        specs = self.config.get("baskets") if isinstance(self.config.get("baskets"), dict) else {}
        for name, payload in baskets.items():
            spec = specs.get(name) if isinstance(specs.get(name), dict) else {}
            market = {**self.config["market"], **(spec.get("market") if isinstance(spec.get("market"), dict) else {})}
            if isinstance(payload, dict):
                payload["principal"] = float(market["principal"])

    def set_error(self, error: str | None) -> None:
        self._startup_error = error
        if self._payload is not None:
            self._payload["status"]["error"] = error

    def update(
        self,
        snapshot: BazaarSnapshot,
        scores: list[FlipScore],
        mayor_state: MayorState,
        decision_status: str,
        history_rows: int,
        alerts: list[Any],
        error: str | None = None,
        baskets: dict[str, list[FlipScore]] | None = None,
        tracked: set[str] | None = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        observed_at = time.monotonic()
        self._scores = scores
        self._tracked = set(tracked or ())
        if baskets:
            self._baskets = baskets
            self._default_basket = next(iter(baskets))
        source_age = max(0.0, (now.timestamp() * 1000 - snapshot.source_ts_ms) / 1000)
        fetch_age = max(0.0, (now - snapshot.fetched_at).total_seconds())
        self._observe_snapshot(snapshot.source_ts_ms, observed_at, source_age)
        min_baseline = int(self.config["filters"]["min_baseline_points"])
        baseline_by_item = {score.item_id: score.metrics.baseline_points for score in scores}
        market_items = len(snapshot.products)
        # Bookless products can never warm; counting them pinned the whole market on "warming".
        book_items = [item_id for item_id, product in snapshot.products.items() if product.has_book]
        warming = sum(baseline_by_item.get(item_id, 0) < min_baseline for item_id in book_items)
        remaining_snapshots = max(
            0,
            max((min_baseline - baseline_by_item.get(item_id, 0) for item_id in book_items), default=0),
        )
        if market_items == 0:
            baseline_status = "waiting"
            eta_seconds = None
        elif remaining_snapshots == 0:
            baseline_status = "ready"
            eta_seconds = 0.0
        else:
            baseline_status = "warming"
            since_source = max(0.0, observed_at - self._last_source_change)
            eta_seconds = max(0.0, self._snapshot_interval_seconds - since_source) + (remaining_snapshots - 1) * self._snapshot_interval_seconds
        min_score = float(self.config["market"]["min_score"])
        eligible_items = {score.item_id for score in scores if score.eligible and score.score >= min_score}
        limit = int(self.config["app"].get("display_top_n", 10))
        basket_payload = self._basket_payloads(limit, min_score)
        default = basket_payload[self._default_basket]
        buy = default["buy"]
        sell = default["sell"]
        recommendations = default["recommendations"]
        alert_lines = [
            f"{alert.side} {alert.item_id}: {alert.kind} {alert.my_price:,.2f} -> {alert.new_best_price:,.2f}"
            for alert in alerts
        ][-8:]
        alert_details = [
            {
                "side": alert.side,
                "item_id": alert.item_id,
                "kind": alert.kind,
                "my_price": alert.my_price,
                "new_best_price": alert.new_best_price,
                "suggested_price": _suggest_price(alert),
            }
            for alert in alerts
        ][-8:]
        self._startup_error = None
        self._payload = {
            "status": {
                "state": "live",
                "market_items": market_items,
                "eligible_items": len(eligible_items),
                "warming_items": warming,
                "baseline": baseline_status,
                "min_baseline_points": min_baseline,
                "eta_seconds": _finite(eta_seconds) if eta_seconds is not None else None,
                "snapshot_interval_seconds": self._snapshot_interval_seconds,
                "source_age_seconds": round(source_age, 1),
                "fetch_age_seconds": round(fetch_age, 1),
                "history_rows": history_rows,
                "mayor_active": list(mayor_state.active),
                "mayor_upcoming": list(mayor_state.upcoming),
                "decisions": decision_status,
                "error": error,
                "last_poll_at": snapshot.fetched_at.isoformat(),
                "source_ts_ms": snapshot.source_ts_ms,
            },
            "buy": buy,
            "sell": sell,
            "recommendations": recommendations,
            "baskets": basket_payload,
            "default_basket": self._default_basket,
            "tracked": self._tracked_payloads(),
            "tracked_ids": sorted(self._tracked),
            "alerts": alert_lines,
            "alert_details": alert_details,
            "config": self._editable_config(),
            "server_time": now.isoformat(),
        }

    def _tracked_payloads(self) -> list[dict[str, Any]]:
        """Pinned items, listed whether or not they are eligible right now."""
        if not self._tracked:
            return []
        baskets = self._baskets or {self._default_basket: self._scores}
        best: dict[str, FlipScore] = {}
        for scores in baskets.values():
            for score in scores:
                if score.item_id not in self._tracked:
                    continue
                current = best.get(score.item_id)
                if (
                    current is None
                    or (not current.eligible and score.eligible)
                    or (current.eligible == score.eligible and score.score > current.score)
                ):
                    best[score.item_id] = score
        return [_score_payload(score) for score in sorted(best.values(), key=lambda item: item.item_id)]

    def _basket_payloads(
        self,
        limit: int,
        min_score: float,
        sort_by: str = "score",
        direction: str = "desc",
    ) -> dict[str, dict[str, Any]]:
        baskets = self._baskets or {self._default_basket: self._scores}
        specs = self.config.get("baskets") if isinstance(self.config.get("baskets"), dict) else {}
        payloads: dict[str, dict[str, Any]] = {}
        for name, scores in baskets.items():
            spec = specs.get(name) if isinstance(specs.get(name), dict) else {}
            market = {**self.config["market"], **(spec.get("market") if isinstance(spec.get("market"), dict) else {})}
            payloads[name] = {
                "label": str(spec.get("label") or name.title()),
                "horizon": str(spec.get("horizon") or ""),
                "principal": float(market["principal"]),
                "eligible_items": len({score.item_id for score in scores if score.eligible and score.score >= min_score}),
                "buy": [
                    _score_payload(score)
                    for score in self._top(scores, "BUY", limit, sort_by, direction, min_score)
                ],
                "sell": [
                    _score_payload(score)
                    for score in self._top(scores, "SELL", limit, sort_by, direction, min_score)
                ],
                "recommendations": [
                    _score_payload(score)
                    for score in self._recommendations(scores, limit, sort_by, direction, min_score)
                ],
            }
        if self._default_basket not in payloads and payloads:
            self._default_basket = next(iter(payloads))
        return payloads

    def _state_payload(self, sort_by: str = "score", direction: str = "desc") -> dict[str, Any]:
        if self._payload is not None:
            if sort_by == "score" and direction == "desc":
                return self._payload
            limit = int(self.config["app"].get("display_top_n", 10))
            min_score = float(self.config["market"]["min_score"])
            basket_payload = self._basket_payloads(limit, min_score, sort_by, direction)
            default = basket_payload[self._default_basket]
            return {
                **self._payload,
                "buy": default["buy"],
                "sell": default["sell"],
                "recommendations": default["recommendations"],
                "baskets": basket_payload,
            }
        return {
            "status": {
                "state": "waiting",
                "market_items": 0,
                "eligible_items": 0,
                "warming_items": 0,
                "baseline": "waiting",
                "min_baseline_points": int(self.config["filters"]["min_baseline_points"]),
                "eta_seconds": None,
                "snapshot_interval_seconds": self._snapshot_interval_seconds,
                "source_age_seconds": None,
                "fetch_age_seconds": None,
                "history_rows": 0,
                "mayor_active": [],
                "mayor_upcoming": [],
                "decisions": "starting",
                "error": self._startup_error,
                "last_poll_at": None,
                "source_ts_ms": None,
            },
            "buy": [],
            "sell": [],
            "recommendations": [],
            "baskets": {},
            "default_basket": self._default_basket,
            "tracked": [],
            "tracked_ids": [],
            "alerts": [],
            "alert_details": [],
            "config": self._editable_config(),
            "server_time": datetime.now(timezone.utc).isoformat(),
        }

    def _editable_config(self) -> dict[str, Any]:
        return {
            "app": {
                "poll_interval_seconds": self.config["app"]["poll_interval_seconds"],
                "display_top_n": self.config["app"].get("display_top_n", 10),
            },
            "market": {
                key: self.config["market"][key]
                for key in (
                    "max_capital_per_item",
                    "min_volume_24h",
                    "min_net_profit_per_unit",
                    "min_flip_roi_pct",
                    "min_roi_pct",
                    "max_spread_pct",
                    "min_score",
                )
            },
            "weights": dict(self.config["weights"]),
        }

    @staticmethod
    def _sort_key(score: FlipScore, sort_by: str) -> tuple[Any, str, str]:
        value = getattr(score, SORT_FIELDS[sort_by])
        if sort_by == "item":
            value = value.casefold()
        elif sort_by == "safety":
            value = {"SAFE": 0, "WATCH": 1, "RISKY": 2}.get(value, 3)
        return value, score.item_id, score.side

    @staticmethod
    def _top(
        scores: list[FlipScore],
        side: str,
        limit: int,
        sort_by: str = "score",
        direction: str = "desc",
        min_score: float = 0.0,
    ) -> list[FlipScore]:
        return sorted(
            (score for score in scores if score.side == side and score.eligible and score.score >= min_score),
            key=lambda score: WebDashboard._sort_key(score, sort_by),
            reverse=direction == "desc",
        )[:limit]

    @staticmethod
    def _recommendations(
        scores: list[FlipScore],
        limit: int,
        sort_by: str = "score",
        direction: str = "desc",
        min_score: float = 0.0,
    ) -> list[FlipScore]:
        best_by_item: dict[str, FlipScore] = {}
        for score in scores:
            if not score.eligible or score.score < min_score:
                continue
            current = best_by_item.get(score.item_id)
            if current is None or score.score > current.score:
                best_by_item[score.item_id] = score
        return sorted(
            best_by_item.values(),
            key=lambda score: WebDashboard._sort_key(score, sort_by),
            reverse=direction == "desc",
        )[:limit]

    def _load_snapshot_interval(self) -> float:
        fallback = float(self.config["app"]["poll_interval_seconds"])
        try:
            payload = json.loads(self._calibration_path.read_text(encoding="utf-8"))
            interval = float(payload["snapshot_interval_seconds"])
        except (OSError, ValueError, TypeError, KeyError):
            return fallback
        return interval if math.isfinite(interval) and interval >= 1 else fallback

    def _save_snapshot_interval(self) -> None:
        temporary = self._calibration_path.with_name(self._calibration_path.name + ".tmp")
        try:
            self._calibration_path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps({"snapshot_interval_seconds": self._snapshot_interval_seconds}),
                encoding="utf-8",
            )
            temporary.replace(self._calibration_path)
        except OSError as exc:
            logger.warning("Could not persist ETA calibration: %s", type(exc).__name__)

    def _observe_snapshot(self, source_ts_ms: int, observed_at: float, source_age_seconds: float) -> None:
        if self._last_source_ts_ms is None:
            self._last_source_change = observed_at - source_age_seconds
        elif source_ts_ms > self._last_source_ts_ms:
            interval = max(round(observed_at - self._last_source_change, 3), 1.0)
            if not math.isclose(interval, self._snapshot_interval_seconds, abs_tol=0.001):
                self._snapshot_interval_seconds = interval
                self._save_snapshot_interval()
            self._last_source_change = observed_at
        self._last_source_ts_ms = source_ts_ms
