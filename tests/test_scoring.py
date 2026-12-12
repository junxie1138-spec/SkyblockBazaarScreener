from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from data_ingestor import BazaarSnapshot, MayorState, OrderLevel
from scoring_engine import Decision, ScoreEngine


NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def rank_one(engine, product, *, history=None, overrides=None, mayor=None):
    snapshot = BazaarSnapshot(product_id_ts(), NOW, {product.product_id: product})
    return engine.rank(
        snapshot,
        history if history is not None else pd.DataFrame(),
        overrides or {},
        mayor or MayorState((), (), "test"),
        [product.product_id],
        NOW,
    )


def product_id_ts():
    return 1_796_874_576_790


def test_principal_caps_the_position_and_is_what_gets_deployed(config, make_product):
    config["market"]["principal"] = 5_000

    buy, sell = rank_one(ScoreEngine(config), make_product())

    # 5000 coins at a bid of 100 buys 50 units, and that is the whole budget.
    assert buy.target_units == 50
    assert buy.capital_used == pytest.approx(5_000.0)
    assert sell.capital_used == pytest.approx(5_000.0)


def test_basket_principal_overrides_the_global_one(config, make_product):
    config["market"]["principal"] = 100_000
    config["baskets"]["long"]["market"] = {"principal": 4_000}

    engine = ScoreEngine(config)
    product = make_product()
    snapshot = BazaarSnapshot(product_id_ts(), NOW, {product.product_id: product})
    results = engine.rank_all(snapshot, pd.DataFrame(), {}, MayorState((), (), "test"), [product.product_id], NOW)

    fast_buy = next(score for score in results["fast"] if score.side == "BUY")
    long_buy = next(score for score in results["long"] if score.side == "BUY")
    assert fast_buy.target_units == 86
    assert long_buy.target_units == 40
    assert long_buy.capital_used == pytest.approx(4_000.0)


def test_normal_book_scores_both_sides_with_correct_tax_and_fill_math(config, make_product):
    engine = ScoreEngine(config)
    product = make_product()
    # A principal large enough that the safe-liquidity cap decides the size, not the budget.
    overrides = {"items": {product.product_id: {"target_capital": 1_000_000}}}

    buy, sell = rank_one(engine, product, overrides=overrides)

    assert buy.eligible and sell.eligible
    assert buy.best_bid == 100.0
    assert buy.best_ask == 110.0
    assert buy.net_profit_per_unit == pytest.approx(8.625)
    assert buy.target_units == 86
    assert buy.net_profit_per_flip == pytest.approx(741.75)
    assert buy.roi_pct == pytest.approx(0.08625)
    assert buy.buy_fill_rate == pytest.approx(100.0)
    assert buy.sell_fill_rate == pytest.approx(50.0)
    assert buy.entry_fill_minutes == pytest.approx(86 / 100 * 60 / 1.3)
    assert buy.exit_fill_minutes == pytest.approx(86 / 50 * 60 / 1.3)
    assert buy.turnover_minutes == pytest.approx(86 / 100 * 60 / 1.3 + 86 / 50 * 60 / 1.3)
    assert buy.turnover_minutes <= config["scoring"]["max_fill_minutes"]
    assert buy.liquidity_rating == "SAFE"


def test_top_filters_scores_below_minimum(config, make_product):
    buy, sell = rank_one(ScoreEngine(config), make_product())
    below = replace(buy, score=59.9)
    at_minimum = replace(sell, score=60.0)

    assert ScoreEngine.top([below, at_minimum], "BUY", 10, 60.0) == []
    assert ScoreEngine.top([below, at_minimum], "SELL", 10, 60.0) == [at_minimum]


def test_position_uses_maximum_safe_liquidity(config, make_product):
    product = make_product()
    overrides = {"items": {product.product_id: {"target_capital": 1_000_000}}}

    buy, sell = rank_one(ScoreEngine(config), product, overrides=overrides)

    assert buy.eligible and sell.eligible
    assert buy.target_units == 86
    assert buy.capital_used == pytest.approx(8_600.0)
    assert buy.net_profit_per_flip == pytest.approx(741.75)


def test_minimum_flip_profit_rejects_when_safe_liquidity_is_too_low(config, make_product):
    # The bar is a share of the principal: asking for 62.5% of an 8M bank is not reachable.
    config["market"]["min_flip_roi_pct"] = 0.625

    scores = rank_one(ScoreEngine(config), make_product())

    assert all(not score.eligible for score in scores)
    assert all("flip_profit_limit" in score.reject_reasons for score in scores)
    assert all(score.target_units == 86 for score in scores)
    assert all(score.net_profit_per_flip < 8_000_000 * 0.625 for score in scores)


def test_minimum_flip_profit_rejects_when_capital_cap_is_too_low(config, make_product):
    config["market"]["min_flip_roi_pct"] = 500.0 / 8_000_000
    config["market"]["max_capital_per_item"] = 5_000.0

    scores = rank_one(ScoreEngine(config), make_product())

    assert all(not score.eligible for score in scores)
    assert all("flip_profit_limit" in score.reject_reasons for score in scores)
    assert all(score.target_units == 50 for score in scores)
    assert all(score.net_profit_per_flip < 500.0 for score in scores)


def test_unlimited_capital_still_caps_at_safe_liquidity(config, make_product):
    config["market"]["max_capital_per_item"] = None
    product = make_product()
    overrides = {"items": {product.product_id: {"target_capital": 1_000_000_000}}}

    buy, _ = rank_one(ScoreEngine(config), product, overrides=overrides)

    assert buy.eligible
    assert buy.target_units == 86
    assert buy.capital_used == pytest.approx(8_600.0)
    assert "liquidity_limited" in buy.warnings


def test_buy_and_sell_scores_emphasize_their_own_order_side(config, make_product):
    engine = ScoreEngine(config)
    product = make_product(
        sell_summary=(OrderLevel(110.0, 500, 5), OrderLevel(120.0, 1000, 10)),
        buy_moving_week=336000.0,
        sell_moving_week=16800.0,
    )

    buy, sell = rank_one(engine, product)

    assert buy.eligible and sell.eligible
    assert buy.score > sell.score
    assert buy.components["velocity"] > sell.components["velocity"]
    assert buy.components["liquidity"] > sell.components["liquidity"]


def test_crossed_book_is_rejected(config, make_product):
    engine = ScoreEngine(config)
    product = make_product(
        buy_summary=(OrderLevel(120.0, 500, 5),),
        sell_summary=(OrderLevel(110.0, 500, 5),),
    )

    scores = rank_one(engine, product)

    assert all(not score.eligible for score in scores)
    assert all("crossed_or_locked_book" in score.reject_reasons for score in scores)


def test_price_spike_without_volume_is_rejected(config, make_product):
    engine = ScoreEngine(config)
    timestamps = pd.date_range(NOW - timedelta(hours=9), periods=10, freq="h", tz="UTC")
    history = pd.DataFrame(
        {
            "product_id": ["TEST_ITEM"] * 10,
            "ts": timestamps,
            "best_bid": [100.0] * 10,
            "best_ask": [110.0] * 10,
            "buy_moving_week": [16800.0] * 10,
            "sell_moving_week": [8400.0] * 10,
        }
    )
    product = make_product(
        buy_summary=(OrderLevel(150.0, 500, 5), OrderLevel(149.0, 1000, 10)),
        sell_summary=(OrderLevel(160.0, 500, 5), OrderLevel(161.0, 1000, 10)),
        buy_price=150.0,
        sell_price=160.0,
        buy_moving_week=1680.0,
        sell_moving_week=1680.0,
    )

    scores = rank_one(engine, product, history=history)

    assert all(not score.eligible for score in scores)
    assert all("price_spike_without_volume" in score.reject_reasons for score in scores)


def test_thin_backed_wall_is_rejected(config, make_product):
    engine = ScoreEngine(config)
    product = make_product(buy_summary=(OrderLevel(100.0, 1000, 1),))

    scores = rank_one(engine, product)

    assert all(not score.eligible for score in scores)
    assert all("thin_backed_wall" in score.reject_reasons for score in scores)


def test_wide_spread_with_low_fill_is_rejected(config, make_product):
    config["market"]["min_volume_24h"] = 0
    engine = ScoreEngine(config)
    product = make_product(
        sell_summary=(OrderLevel(140.0, 500, 5), OrderLevel(141.0, 1000, 10)),
        sell_price=140.0,
        buy_moving_week=168.0,
        sell_moving_week=168.0,
    )

    scores = rank_one(engine, product)

    assert all(not score.eligible for score in scores)
    assert all("wide_spread_low_fill" in score.reject_reasons for score in scores)


def test_safe_liquidity_caps_at_one_percent_depth(config, make_product):
    engine = ScoreEngine(config)
    product = make_product(
        buy_summary=(
            OrderLevel(100.0, 500, 5),
            OrderLevel(90.0, 500, 5),
            OrderLevel(80.0, 5000, 50),
        ),
        buy_moving_week=1000000.0,
        sell_moving_week=500000.0,
    )

    buy, _ = rank_one(engine, product)

    assert buy.target_units == 500
    assert buy.capital_used == pytest.approx(50_000.0)
    assert buy.floor_loss_pct == pytest.approx(0.0125)


def test_floor_safety_simulates_dump_into_visible_bids(config, make_product):
    product = make_product(
        buy_summary=(
            OrderLevel(100.0, 500, 5),
            OrderLevel(90.0, 500, 5),
            OrderLevel(80.0, 5000, 50),
        ),
    )

    engine = ScoreEngine(config)
    net_per_unit = engine._floor_per_unit(product, 1000, 0.0, engine.baskets[engine.default_basket])

    assert net_per_unit == pytest.approx(93.8125)


def test_mayor_and_patch_modifiers_are_applied(config, make_product):
    engine = ScoreEngine(config)
    product = make_product()
    overrides = {
        "items": {product.product_id: {"target_capital": 5000}},
        "patches": [
            {
                "id": "demand_patch",
                "item_ids": [product.product_id],
                "effective_at": "2026-12-01T00:00:00Z",
                "demand_multiplier": 1.2,
            }
        ],
    }

    buy, _ = rank_one(
        engine,
        product,
        overrides=overrides,
        mayor=MayorState(("Derpy",), (), "test"),
    )

    assert buy.mayor_multiplier == pytest.approx(1.02)
    assert buy.patch_flagged
    assert buy.patch_ids == ("demand_patch",)
    assert buy.patch_adjustment == pytest.approx(4.0)


def test_model_adjustment_is_confidence_gated_and_cannot_rescue_rejection(config, make_product):
    # Pin the thresholds so this test does not move when the production tuning changes.
    config["decisions"]["high_confidence"] = 0.9
    config["decisions"]["medium_confidence"] = 0.6
    engine = ScoreEngine(config)
    product = make_product()
    overrides = {"items": {product.product_id: {"target_capital": 5000}}}
    buy, sell = rank_one(engine, product, overrides=overrides)
    base = buy.base_score
    high = Decision("demand_spike", 0.5, 0.9, 0.95, 0.95, "model", "test")

    engine.apply_decisions([buy], {product.product_id: high})

    assert buy.score == pytest.approx(base + 0.5 * 0.95 * 8.0)

    medium = Decision("demand_spike", 0.5, 0.7, 0.7, 0.7, "model", "test")
    engine.apply_decisions([sell], {product.product_id: medium})
    assert sell.score == pytest.approx(sell.base_score)
    assert "decision_medium_confidence" in sell.warnings

    rejected = make_product(
        buy_summary=(OrderLevel(120.0, 500, 5),),
        sell_summary=(OrderLevel(110.0, 500, 5),),
    )
    rejected_score = rank_one(engine, rejected)[0]
    engine.apply_decisions([rejected_score], {rejected.product_id: high})
    assert rejected_score.score == 0.0


def test_persistence_probability_does_not_veto_a_confident_decision(config, make_product):
    config["decisions"]["high_confidence"] = 0.5
    config["decisions"]["medium_confidence"] = 0.3
    engine = ScoreEngine(config)
    product = make_product()
    overrides = {"items": {product.product_id: {"target_capital": 5000}}}
    buy, _ = rank_one(engine, product, overrides=overrides)
    base = buy.base_score
    # Confidence clears the bar on its own; the persistence probability used to cap the gate
    # below it and silently zero the adjustment.
    decision = Decision("demand_spike", 0.4, 0.05, 0.8, 0.8, "model", "test")

    engine.apply_decisions([buy], {product.product_id: decision})

    assert buy.score == pytest.approx(base + 0.4 * 0.8 * 8.0)
    assert decision.sustained_probability == pytest.approx(0.05)


def test_baskets_default_to_one_fast_profile(config, make_product):
    config.pop("baskets", None)
    engine = ScoreEngine(config)
    product = make_product()
    overrides = {"items": {product.product_id: {"target_capital": 5000}}}

    assert list(engine.baskets) == ["fast"]
    assert engine.default_basket == "fast"
    ranked = rank_one(engine, product, overrides=overrides)
    together = engine.rank_all(
        BazaarSnapshot(product_id_ts(), NOW, {product.product_id: product}),
        pd.DataFrame(),
        overrides,
        MayorState((), (), "test"),
        [product.product_id],
        NOW,
    )
    assert [(score.item_id, score.side, score.score) for score in ranked] == [
        (score.item_id, score.side, score.score) for score in together["fast"]
    ]


def test_configured_baskets_rank_separately_and_share_metrics(config, make_product):
    engine = ScoreEngine(config)
    product = make_product()
    snapshot = BazaarSnapshot(product_id_ts(), NOW, {product.product_id: product})

    results = engine.rank_all(snapshot, pd.DataFrame(), {}, MayorState((), (), "test"), [product.product_id], NOW)

    assert set(results) == {"fast", "medium", "long"}
    for name, scores in results.items():
        assert scores
        assert {score.basket for score in scores} == {name}
    # Rules and metrics are built once and shared, so the same item sees one history read.
    assert results["fast"][0].metrics == results["long"][0].metrics


def test_basket_weights_must_sum_to_one(config):
    config["baskets"] = {"broken": {"weights": {"margin": 1.0}}}

    with pytest.raises(ValueError, match="must sum to 1.0"):
        ScoreEngine(config)


def test_only_a_basket_that_opts_in_gates_on_persistence(config, make_product):
    config["baskets"] = {
        "fast": {"label": "Fast", "horizon": "minutes"},
        "long": {
            "label": "Long",
            "horizon": "days",
            "decisions": {"gate_on_sustained": True, "max_adjustment": 10.0},
        },
    }
    engine = ScoreEngine(config)
    product = make_product()
    snapshot = BazaarSnapshot(product_id_ts(), NOW, {product.product_id: product})
    overrides = {"items": {product.product_id: {"target_capital": 5000}}}
    results = engine.rank_all(snapshot, pd.DataFrame(), overrides, MayorState((), (), "test"), [product.product_id], NOW)
    # Confident about direction, dubious that the move lasts.
    decision = Decision("demand_spike", 0.5, 0.05, 0.9, 0.9, "model", "test")

    engine.apply_decisions(results["fast"], {product.product_id: decision})
    engine.apply_decisions(results["long"], {product.product_id: decision})

    fast_buy = next(score for score in results["fast"] if score.side == "BUY")
    long_buy = next(score for score in results["long"] if score.side == "BUY")
    assert fast_buy.decision_adjustment == pytest.approx(0.5 * 0.9 * 8.0)
    assert long_buy.decision_adjustment == 0.0
    assert "decision_low_confidence_fallback" in long_buy.warnings


def test_candidate_ids_include_the_full_market_without_a_cap(config, make_product, make_snapshot):
    products = {
        f"ITEM_{index:03d}": make_product(product_id=f"ITEM_{index:03d}")
        for index in range(200)
    }
    products["CROSSED"] = make_product(
        product_id="CROSSED",
        buy_summary=(OrderLevel(120.0, 500, 5),),
        sell_summary=(OrderLevel(110.0, 500, 5),),
    )
    snapshot = make_snapshot(products)

    selected = ScoreEngine(config).candidate_ids(snapshot)

    assert len(selected) == 201
    assert set(selected) == set(products)
    assert selected == sorted(products)


def test_hourly_activity_uses_flow_per_hour_not_the_weekly_counter(config, make_product):
    engine = ScoreEngine(config)
    product = make_product()
    timestamps = pd.date_range(NOW - timedelta(hours=48), periods=49, freq="h", tz="UTC")
    rates = [100.0 if timestamp.hour == NOW.hour else 400.0 for timestamp in timestamps[1:]]
    values = [0.0]
    for rate in rates:
        values.append(values[-1] + rate)
    history = pd.DataFrame(
        {
            "product_id": [product.product_id] * len(timestamps),
            "ts": timestamps,
            "best_bid": [100.0] * len(timestamps),
            "best_ask": [110.0] * len(timestamps),
            "buy_moving_week": values,
            "sell_moving_week": values,
        }
    )

    metrics = engine._metrics(product, history, NOW)

    configured = float(config["scoring"]["hourly_activity_multipliers"][NOW.hour])
    # The current hour flows at one quarter of the rest, so the historical ratio is 0.25.
    assert metrics.activity_source == "history_blend"
    assert metrics.activity_multiplier == pytest.approx(0.5 * configured + 0.5 * 0.25)


def test_momentum_uses_the_configured_lookback(config, make_product):
    config["scoring"]["momentum_lookback_hours"] = 24
    engine = ScoreEngine(config)
    product = make_product(
        buy_summary=(OrderLevel(200.0, 500, 5),),
        sell_summary=(OrderLevel(200.0, 500, 5),),
        buy_price=200.0,
        sell_price=200.0,
    )
    timestamps = pd.date_range(NOW - timedelta(hours=48), periods=49, freq="h", tz="UTC")
    mids = [50.0] * 24 + [100.0] * 24 + [200.0]
    history = pd.DataFrame(
        {
            "product_id": [product.product_id] * len(timestamps),
            "ts": timestamps,
            "best_bid": mids,
            "best_ask": mids,
            "buy_moving_week": [16800.0] * len(timestamps),
            "sell_moving_week": [8400.0] * len(timestamps),
        }
    )

    metrics = engine._metrics(product, history, NOW)

    # 24h before NOW the mid was 100; the product is now at 200.
    assert metrics.momentum_pct == pytest.approx(1.0)
