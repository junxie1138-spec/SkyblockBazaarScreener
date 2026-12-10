from __future__ import annotations

import json
from datetime import datetime, timezone
from io import StringIO
from types import SimpleNamespace

import pandas as pd
from rich.console import Console

import dashboard as dashboard_module
from dashboard import Dashboard
from data_ingestor import BazaarSnapshot, MayorState
from scoring_engine import ScoreEngine


def test_narrow_dashboard_stacks_score_panels(config, make_product):
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    snapshot_now = datetime.now(timezone.utc)
    product = make_product()
    snapshot = BazaarSnapshot(int(snapshot_now.timestamp() * 1000), snapshot_now, {product.product_id: product})
    scores = ScoreEngine(config).rank(
        snapshot,
        pd.DataFrame(),
        {"items": {product.product_id: {"target_capital": 1_000_000}}},
        MayorState((), (), "test"),
        [product.product_id],
        now,
    )
    dashboard = Dashboard(config)
    output = StringIO()
    dashboard.console = Console(file=output, width=80, height=50, force_terminal=False, color_system=None)

    dashboard.console.print(dashboard.render(snapshot, scores, MayorState((), (), "test"), "off/deterministic", 1))

    text = output.getvalue()
    assert "Test Item" in text
    assert "Buy-order entries" in text
    assert "Sell-offer exits" in text
    assert "Trade recommendations" in text
    assert "Buy 86 @ 100" in text
    assert "Capital 9K" in text
    assert "Sell 86 @ 110" in text
    assert "Net 742" in text
    assert "Est fill 2h" in text
    assert "warming=1/1" in text
    assert "baseline=warming (8+ pts/item)" in text
    assert "eta=~3m" in text


def test_dashboard_eta_uses_observed_snapshot_cadence(config, make_product, monkeypatch):
    now = datetime.now(timezone.utc)
    product = make_product()
    snapshot = BazaarSnapshot(int(now.timestamp() * 1000), now, {product.product_id: product})
    scores = ScoreEngine(config).rank(snapshot, pd.DataFrame(), {}, MayorState((), (), "test"), [product.product_id], now)
    dashboard = Dashboard(config)
    output = StringIO()
    dashboard.console = Console(file=output, width=140, height=40, force_terminal=False, color_system=None)
    clock = [100.0]
    monkeypatch.setattr(dashboard_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    dashboard.console.print(dashboard.render(snapshot, scores, MayorState((), (), "test"), "off/deterministic", 0))
    assert "eta=~3m" in output.getvalue()

    output.seek(0)
    output.truncate(0)
    clock[0] = 220.0
    newer = BazaarSnapshot(snapshot.source_ts_ms + 1_000, now, {product.product_id: product})
    dashboard.console.print(dashboard.render(newer, scores, MayorState((), (), "test"), "off/deterministic", 0))
    assert "eta=~16m" in output.getvalue()

    output.seek(0)
    output.truncate(0)
    clock[0] = 280.0
    dashboard.console.print(dashboard.render(newer, scores, MayorState((), (), "test"), "off/deterministic", 0))
    assert "eta=~15m" in output.getvalue()


def test_eta_calibration_persists_across_dashboard_restarts(config, make_product, monkeypatch):
    now = datetime.now(timezone.utc)
    product = make_product()
    snapshot = BazaarSnapshot(int(now.timestamp() * 1000), now, {product.product_id: product})
    scores = ScoreEngine(config).rank(snapshot, pd.DataFrame(), {}, MayorState((), (), "test"), [product.product_id], now)
    clock = [100.0]
    monkeypatch.setattr(dashboard_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    dashboard = Dashboard(config)

    dashboard._observe_snapshot(snapshot.source_ts_ms, clock[0], 0)
    clock[0] = 220.0
    dashboard._observe_snapshot(snapshot.source_ts_ms + 1_000, clock[0], 0)

    payload = json.loads(dashboard._calibration_path.read_text(encoding="utf-8"))
    assert payload["snapshot_interval_seconds"] == 120.0
    restarted = Dashboard(config)
    assert restarted._snapshot_interval_seconds == 120.0

    output = StringIO()
    restarted.console = Console(file=output, width=140, height=40, force_terminal=False, color_system=None)
    clock[0] = 1_000.0
    restarted.console.print(restarted.render(snapshot, scores, MayorState((), (), "test"), "off/deterministic", 0))
    assert "eta=~16m" in output.getvalue()


def test_invalid_eta_calibration_falls_back_to_poll_interval(config):
    dashboard = Dashboard(config)
    dashboard._calibration_path.write_text("not-json", encoding="utf-8")

    restarted = Dashboard(config)

    assert restarted._snapshot_interval_seconds == config["app"]["poll_interval_seconds"]


def test_dashboard_reports_warmup_until_full_market_baseline_ready(config, make_product):
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    snapshot_now = datetime.now(timezone.utc)
    products = {
        "TEST_ITEM": make_product(),
        "OTHER_ITEM": make_product(product_id="OTHER_ITEM"),
    }
    snapshot = BazaarSnapshot(int(snapshot_now.timestamp() * 1000), snapshot_now, products)
    timestamps = pd.date_range(now - pd.Timedelta(hours=7), periods=8, freq="h", tz="UTC")
    history = pd.DataFrame(
        {
            "product_id": ["TEST_ITEM"] * 8 + ["OTHER_ITEM"] * 8,
            "ts": list(timestamps) * 2,
            "best_bid": [100.0] * 16,
            "best_ask": [110.0] * 16,
            "buy_moving_week": [16800.0] * 16,
            "sell_moving_week": [8400.0] * 16,
        }
    )
    dashboard = Dashboard(config)
    output = StringIO()
    dashboard.console = Console(file=output, width=140, height=40, force_terminal=False, color_system=None)
    engine = ScoreEngine(config)

    scores = engine.rank(snapshot, history.iloc[:8], {}, MayorState((), (), "test"), list(products), now)
    dashboard.console.print(dashboard.render(snapshot, scores, MayorState((), (), "test"), "off/deterministic", 8))
    assert "warming=1/2" in output.getvalue()
    assert "baseline=warming (8+ pts/item)" in output.getvalue()
    assert "eta=~3m" in output.getvalue()

    output.seek(0)
    output.truncate(0)
    scores = engine.rank(snapshot, history, {}, MayorState((), (), "test"), list(products), now)
    dashboard.console.print(dashboard.render(snapshot, scores, MayorState((), (), "test"), "off/deterministic", 16))
    assert "warming=0/2" in output.getvalue()
    assert "baseline=ready (8+ pts/item)" in output.getvalue()
    assert "eta=0m" in output.getvalue()


def test_recommendation_table_shows_trade_plan_once_per_item(config, make_product):
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    snapshot_now = datetime.now(timezone.utc)
    product = make_product()
    snapshot = BazaarSnapshot(int(snapshot_now.timestamp() * 1000), snapshot_now, {product.product_id: product})
    scores = ScoreEngine(config).rank(
        snapshot,
        pd.DataFrame(),
        {"items": {product.product_id: {"target_capital": 1_000_000}}},
        MayorState((), (), "test"),
        [product.product_id],
        now,
    )
    dashboard = Dashboard(config)
    output = StringIO()
    console = Console(file=output, width=140, height=30, force_terminal=False, color_system=None)

    console.print(dashboard._recommendation_table(scores))

    text = output.getvalue()
    assert text.count("Test Item") == 1
    for expected in ("Buy qty", "Entry", "Capital", "Sell", "Net profit", "Est fill"):
        assert expected in text
    for expected in ("86", "100", "9K", "110", "742", "2h"):
        assert expected in text
