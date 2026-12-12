from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pandas as pd
import pytest
from aiohttp import ClientSession

from data_ingestor import BazaarSnapshot, MayorState
from main import normalize_config_updates
from scoring_engine import ScoreEngine
from web_dashboard import WebDashboard


class FakeApp:
    def __init__(self, config):
        self.config = config
        self.update_count = 0
        self.tracked: set[str] = set()

    async def set_tracked(self, item_id, tracked=None):
        item_id = str(item_id or "").strip()
        if not item_id:
            raise ValueError("item_id is required")
        if tracked is None:
            tracked = item_id not in self.tracked
        if tracked:
            self.tracked.add(item_id)
        else:
            self.tracked.discard(item_id)
        return set(self.tracked)

    async def update_config(self, updates):
        normalized = normalize_config_updates(self.config, updates)
        for section, values in normalized.items():
            self.config[section].update(values)
        self.update_count += 1
        return normalized


async def start_dashboard(config):
    app = FakeApp(config)
    dashboard = WebDashboard(config, app, port=0)
    await dashboard.start()
    return app, dashboard


@pytest.mark.asyncio
async def test_web_dashboard_serves_ui_assets_and_waiting_state(config):
    _, dashboard = await start_dashboard(config)
    try:
        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.get(f"{base}/") as response:
                assert response.status == 200
                html = await response.text()
                assert "Bazaar Screener" in html
                assert 'data-sort="roi"' in html
                assert 'data-sort="net_profit"' in html
            async with session.get(f"{base}/static/styles.css") as response:
                assert response.status == 200
                assert "text/css" in response.headers["Content-Type"]
            async with session.get(f"{base}/api/state") as response:
                payload = await response.json()
                assert payload["status"]["state"] == "waiting"
                assert payload["recommendations"] == []
                assert payload["config"]["market"]["max_capital_per_item"] is None
    finally:
        await dashboard.stop()


@pytest.mark.asyncio
async def test_web_dashboard_publishes_live_scores_and_warmup(config, make_product):
    _, dashboard = await start_dashboard(config)
    try:
        now = datetime.now(timezone.utc)
        product = make_product()
        snapshot = BazaarSnapshot(int(now.timestamp() * 1000), now, {product.product_id: product})
        scores = ScoreEngine(config).rank(snapshot, pd.DataFrame(), {}, MayorState((), (), "test"), [product.product_id], now)
        dashboard.update(snapshot, scores, MayorState((), (), "test"), "off/deterministic", 0, [])

        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.get(f"{base}/api/state") as response:
                payload = await response.json()
        assert payload["status"]["market_items"] == 1
        assert payload["status"]["eligible_items"] == 1
        assert payload["status"]["warming_items"] == 1
        assert payload["status"]["baseline"] == "warming"
        assert payload["recommendations"][0]["item_id"] == "TEST_ITEM"
        assert payload["buy"] and payload["sell"]
    finally:
        await dashboard.stop()


@pytest.mark.asyncio
async def test_web_dashboard_publishes_one_board_per_basket(config, make_product):
    _, dashboard = await start_dashboard(config)
    try:
        now = datetime.now(timezone.utc)
        product = make_product()
        snapshot = BazaarSnapshot(int(now.timestamp() * 1000), now, {product.product_id: product})
        overrides = {"items": {product.product_id: {"target_capital": 5000}}}
        engine = ScoreEngine(config)
        baskets = engine.rank_all(snapshot, pd.DataFrame(), overrides, MayorState((), (), "test"), [product.product_id], now)
        dashboard.update(
            snapshot,
            baskets["fast"],
            MayorState((), (), "test"),
            "off/deterministic",
            0,
            [],
            baskets=baskets,
        )

        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.get(f"{base}/api/state") as response:
                payload = await response.json()

        assert set(payload["baskets"]) == {"fast", "medium", "long"}
        assert payload["default_basket"] == "fast"
        assert payload["baskets"]["long"]["label"] == "Long"
        assert payload["baskets"]["long"]["horizon"] == "days"
        # Compare against whatever config.yaml currently says: the principal is a user setting,
        # not a fixed contract, and editing it must not break the suite.
        long_market = {**config["market"], **(config["baskets"]["long"].get("market") or {})}
        assert payload["baskets"]["long"]["principal"] == long_market["principal"]
        assert payload["baskets"]["fast"]["principal"] == config["market"]["principal"]
        assert payload["baskets"]["fast"]["eligible_items"] == 1
        # The flat keys stay as the default board so older clients keep working.
        assert payload["buy"] == payload["baskets"]["fast"]["buy"]
        assert payload["sell"] == payload["baskets"]["fast"]["sell"]
    finally:
        await dashboard.stop()


@pytest.mark.asyncio
async def test_web_dashboard_applies_minimum_score(config, make_product):
    config["market"]["min_score"] = 60.0
    _, dashboard = await start_dashboard(config)
    try:
        now = datetime.now(timezone.utc)
        products = {
            "HIGH_SCORE": make_product(product_id="HIGH_SCORE"),
            "LOW_SCORE": make_product(product_id="LOW_SCORE"),
        }
        snapshot = BazaarSnapshot(int(now.timestamp() * 1000), now, products)
        base_scores = ScoreEngine(config).rank(
            snapshot,
            pd.DataFrame(),
            {},
            MayorState((), (), "test"),
            list(products),
            now,
        )
        scores = [replace(score, score=80.0 if score.item_id == "HIGH_SCORE" else 40.0) for score in base_scores]
        dashboard.update(snapshot, scores, MayorState((), (), "test"), "off/deterministic", 0, [])

        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.get(f"{base}/api/state") as response:
                payload = await response.json()
            async with session.get(f"{base}/api/state?sort=roi&direction=asc") as response:
                sorted_payload = await response.json()

        assert payload["status"]["eligible_items"] == 1
        assert {row["item_id"] for row in payload["recommendations"]} == {"HIGH_SCORE"}
        assert {row["item_id"] for row in payload["buy"]} == {"HIGH_SCORE"}
        assert {row["item_id"] for row in payload["sell"]} == {"HIGH_SCORE"}
        assert {row["item_id"] for row in sorted_payload["recommendations"]} == {"HIGH_SCORE"}
        assert payload["config"]["market"]["min_score"] == 60.0
    finally:
        await dashboard.stop()


@pytest.mark.asyncio
async def test_web_dashboard_sorts_columns_before_display_limit(config, make_product):
    config["app"]["display_top_n"] = 1
    _, dashboard = await start_dashboard(config)
    try:
        now = datetime.now(timezone.utc)
        products = {
            "HIGH_SCORE": make_product(product_id="HIGH_SCORE"),
            "HIGH_PROFIT": make_product(product_id="HIGH_PROFIT"),
        }
        snapshot = BazaarSnapshot(int(now.timestamp() * 1000), now, products)
        base_scores = ScoreEngine(config).rank(
            snapshot,
            pd.DataFrame(),
            {},
            MayorState((), (), "test"),
            list(products),
            now,
        )
        scores = [
            replace(
                score,
                score=90.0 if score.item_id == "HIGH_SCORE" else 10.0,
                net_profit_per_flip=100.0 if score.item_id == "HIGH_SCORE" else 1_000.0,
                roi_pct=0.5 if score.item_id == "HIGH_SCORE" else 0.1,
            )
            for score in base_scores
        ]
        dashboard.update(snapshot, scores, MayorState((), (), "test"), "off/deterministic", 0, [])

        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.get(f"{base}/api/state") as response:
                by_score = await response.json()
            async with session.get(f"{base}/api/state?sort=net_profit&direction=desc") as response:
                by_profit = await response.json()
            async with session.get(f"{base}/api/state?sort=score&direction=asc") as response:
                score_ascending = await response.json()
            async with session.get(f"{base}/api/state?sort=roi&direction=asc") as response:
                roi_ascending = await response.json()
            async with session.get(f"{base}/api/state?sort=roi&direction=desc") as response:
                roi_descending = await response.json()
            async with session.get(f"{base}/api/state?sort=item&direction=asc") as response:
                item_ascending = await response.json()
            async with session.get(f"{base}/api/state?sort=invalid") as response:
                fallback = await response.json()
            async with session.get(f"{base}/api/state?sort=roi&direction=invalid") as response:
                fallback_direction = await response.json()

        assert by_score["recommendations"][0]["item_id"] == "HIGH_SCORE"
        assert by_profit["recommendations"][0]["item_id"] == "HIGH_PROFIT"
        assert by_profit["buy"][0]["item_id"] == "HIGH_PROFIT"
        assert by_profit["sell"][0]["item_id"] == "HIGH_PROFIT"
        assert score_ascending["recommendations"][0]["item_id"] == "HIGH_PROFIT"
        assert roi_ascending["recommendations"][0]["item_id"] == "HIGH_PROFIT"
        assert roi_descending["recommendations"][0]["item_id"] == "HIGH_SCORE"
        assert item_ascending["recommendations"][0]["item_id"] == "HIGH_PROFIT"
        assert fallback["recommendations"][0]["item_id"] == "HIGH_SCORE"
        assert fallback_direction["recommendations"][0]["item_id"] == "HIGH_SCORE"
    finally:
        await dashboard.stop()


@pytest.mark.asyncio
async def test_web_dashboard_applies_valid_config_and_rejects_invalid_weights(config):
    app, dashboard = await start_dashboard(config)
    try:
        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.post(
                f"{base}/api/config",
                json={"app": {"poll_interval_seconds": 30}, "market": {"min_flip_roi_pct": 0.06}},
            ) as response:
                payload = await response.json()
                assert response.status == 200
                assert payload["ok"] is True
                assert payload["config"]["app"]["poll_interval_seconds"] == 30
            async with session.post(f"{base}/api/config", json={"weights": {"margin": 0.5}}) as response:
                payload = await response.json()
                assert response.status == 400
                assert "sum to 1.0" in payload["error"]
        assert app.update_count == 1
    finally:
        await dashboard.stop()


@pytest.mark.asyncio
async def test_web_dashboard_rejects_non_local_host(config):
    _, dashboard = await start_dashboard(config)
    try:
        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.get(f"{base}/api/state", headers={"Host": "example.com"}) as response:
                assert response.status == 403
    finally:
        await dashboard.stop()


@pytest.mark.asyncio
async def test_web_dashboard_tracks_and_untracks_items(config, make_product):
    app, dashboard = await start_dashboard(config)
    try:
        now = datetime.now(timezone.utc)
        product = make_product()
        snapshot = BazaarSnapshot(int(now.timestamp() * 1000), now, {product.product_id: product})
        overrides = {"items": {product.product_id: {"target_capital": 1_000_000}}}
        engine = ScoreEngine(config)
        baskets = engine.rank_all(snapshot, pd.DataFrame(), overrides, MayorState((), (), "test"), [product.product_id], now)
        dashboard.update(
            snapshot,
            baskets["fast"],
            MayorState((), (), "test"),
            "off/deterministic",
            0,
            [],
            baskets=baskets,
            tracked=set(),
        )

        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.post(f"{base}/api/tracked", json={"item_id": "TEST_ITEM"}) as response:
                assert response.status == 200
                applied = await response.json()
            async with session.get(f"{base}/api/state") as response:
                payload = await response.json()

        assert applied["tracked"] == ["TEST_ITEM"]
        assert payload["tracked_ids"] == ["TEST_ITEM"]
        assert payload["tracked"][0]["item_id"] == "TEST_ITEM"
        assert payload["tracked"][0]["best_bid"] == 100.0

        async with ClientSession() as session:
            async with session.post(
                f"{base}/api/tracked", json={"item_id": "TEST_ITEM", "tracked": False}
            ) as response:
                assert response.status == 200
            async with session.get(f"{base}/api/state") as response:
                payload = await response.json()

        assert payload["tracked_ids"] == []
        assert payload["tracked"] == []
    finally:
        await dashboard.stop()


def test_suggested_relist_price_steps_past_the_new_best():
    from types import SimpleNamespace

    from web_dashboard import _suggest_price

    assert _suggest_price(SimpleNamespace(kind="OUTBID", new_best_price=14508.3)) == 14508.4
    assert _suggest_price(SimpleNamespace(kind="UNDERCUT", new_best_price=1180.0)) == 1179.9
    assert _suggest_price(SimpleNamespace(kind="UNDERCUT", new_best_price=0.05)) == 0.1
    assert _suggest_price(SimpleNamespace(kind="OUTBID", new_best_price=0)) is None


@pytest.mark.asyncio
async def test_web_dashboard_warming_ignores_products_without_a_book(config, make_product):
    _, dashboard = await start_dashboard(config)
    try:
        now = datetime.now(timezone.utc)
        book = make_product(product_id="HAS_BOOK")
        no_book = make_product(product_id="NO_BOOK", buy_summary=(), sell_summary=())
        products = {book.product_id: book, no_book.product_id: no_book}
        snapshot = BazaarSnapshot(int(now.timestamp() * 1000), now, products)
        scores = ScoreEngine(config).rank(
            snapshot,
            pd.DataFrame(),
            {},
            MayorState((), (), "test"),
            list(products),
            now,
        )
        dashboard.update(snapshot, scores, MayorState((), (), "test"), "off/deterministic", 0, [])

        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.get(f"{base}/api/state") as response:
                payload = await response.json()

        assert payload["status"]["market_items"] == 2
        assert payload["status"]["warming_items"] == 1
        assert payload["status"]["baseline"] == "warming"
    finally:
        await dashboard.stop()


@pytest.mark.asyncio
async def test_web_dashboard_rejects_cross_site_origin(config):
    _, dashboard = await start_dashboard(config)
    try:
        base = f"http://127.0.0.1:{dashboard.port}"
        async with ClientSession() as session:
            async with session.post(
                f"{base}/api/tracked",
                json={"item_id": "TEST_ITEM"},
                headers={"Origin": "https://example.com"},
            ) as response:
                assert response.status == 403
            async with session.post(
                f"{base}/api/tracked",
                json={"item_id": ""},
                headers={"Origin": base},
            ) as response:
                assert response.status == 400
    finally:
        await dashboard.stop()
