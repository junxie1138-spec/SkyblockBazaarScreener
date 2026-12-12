from __future__ import annotations

from datetime import datetime, timezone

import pytest

from data_ingestor import MayorState
from decision_client import DecisionClient, QUESTIONS
from scoring_engine import ItemRules, MarketMetrics


def make_context(product):
    return {
        "item_id": product.product_id,
        "product": product,
        "metrics": MarketMetrics(
            current_volume_24h=1200.0,
            buy_fill_rate=100.0,
            sell_fill_rate=50.0,
        ),
        "rules": ItemRules(category="misc"),
        "mayor_state": MayorState((), (), "test"),
        "now": datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc),
    }


def typed_answer():
    return {
        "answers": {
            "regime": {
                "choice": "demand_spike",
                "probabilities": {
                    "supply_surge": 0.05,
                    "demand_spike": 0.85,
                    "neutral": 0.05,
                    "high_volatility_trap": 0.05,
                },
                "confidence": 0.95,
                "answer_confidence": 0.9,
            },
            "direction": {
                "score": 4,
                "legend": ["strong_downside", "downside", "neutral", "upside", "strong_upside"],
                "probabilities": {
                    "strong_downside": 0.0,
                    "downside": 0.05,
                    "neutral": 0.05,
                    "upside": 0.8,
                    "strong_upside": 0.1,
                },
                "confidence": 0.95,
                "answer_confidence": 0.9,
            },
            "sustained": {"noul": 0.9, "confidence": 0.95},
        }
    }


def test_typed_questions_cover_choice_score_and_noul():
    assert QUESTIONS["regime"]["type"] == "choice"
    assert QUESTIONS["direction"]["type"] == "score"
    assert QUESTIONS["sustained"]["type"] == "noul"


def test_build_state_uses_normalized_bid_and_ask(config, make_product):
    client = DecisionClient(config)
    product = make_product()

    state = client.build_state(make_context(product))

    assert state["market"]["best_bid"] == 100.0
    assert state["market"]["best_ask"] == 110.0
    assert state["market"]["net_profit_per_unit_after_tax"] == pytest.approx(8.625)
    assert state["market"]["buy_order_fill_rate_per_hour"] == 100.0
    assert state["market"]["sell_offer_fill_rate_per_hour"] == 50.0


def test_parse_uses_calibrated_answer_confidence_not_entropy(config, make_product):
    client = DecisionClient(config)
    context = make_context(make_product())
    answer = typed_answer()
    # `confidence` is laya's normalized entropy: it stays near zero on a multi-option question
    # even when the calibrated answer confidence is healthy, so it must gate nothing.
    answer["answers"]["regime"]["confidence"] = 0.01
    answer["answers"]["direction"]["confidence"] = 0.01

    decision = client._parse_answer(answer, client.build_state(context))

    assert decision.regime == "demand_spike"
    assert decision.directional_score == pytest.approx(0.5)
    assert decision.sustained_probability == pytest.approx(0.9)
    assert decision.confidence == pytest.approx(0.9)
    assert decision.answer_confidence == pytest.approx(0.9)
    assert decision.mode == "model"


def test_parse_laya_zero_based_score_payload(config, make_product):
    client = DecisionClient(config)
    context = make_context(make_product())
    answer = typed_answer()
    answer["answers"]["direction"] = {
        "type": "score",
        "score": 3.2,
        "legend": {
            "0": "strong_downside",
            "1": "downside",
            "2": "neutral",
            "3": "upside",
            "4": "strong_upside",
        },
        "probabilities": {
            "0": 0.05,
            "1": 0.05,
            "2": 0.1,
            "3": 0.5,
            "4": 0.3,
        },
        "confidence": 0.8,
        "answer_confidence": 0.7,
    }

    decision = client._parse_answer(answer, client.build_state(context))

    assert decision.directional_score == pytest.approx(0.6)
    assert decision.confidence == pytest.approx(0.7)
    assert decision.answer_confidence == pytest.approx(0.7)


def test_invalid_probability_payload_is_rejected(config, make_product):
    client = DecisionClient(config)
    context = make_context(make_product())
    answer = typed_answer()
    answer["answers"]["regime"]["probabilities"]["demand_spike"] = 2.0

    with pytest.raises(ValueError, match="probabilities"):
        client._parse_answer(answer, client.build_state(context))


@pytest.mark.asyncio
async def test_disabled_provider_uses_quiet_deterministic_fallback(config, make_product):
    config["decisions"]["enabled"] = False
    client = DecisionClient(config)

    decision = await client.evaluate(make_context(make_product()))

    assert decision.mode == "fallback"
    assert decision.provider == "deterministic"
    assert decision.note == "provider_disabled"


@pytest.mark.asyncio
async def test_laya_http_starts_without_api_key(config):
    config["decisions"].update(
        enabled=True,
        provider="laya_http",
        base_url="http://127.0.0.1:8000",
        api_key="",
    )
    client = DecisionClient(config)

    await client.start()
    try:
        assert client._available
        assert client._session is not None
        assert "Authorization" not in client._session.headers
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_unavailable_provider_uses_deterministic_fallback(config, make_product):
    config["decisions"]["enabled"] = True
    config["decisions"]["provider"] = "jev"
    client = DecisionClient(config)
    client._available = False

    decision = await client.evaluate(make_context(make_product()))

    assert decision.mode == "fallback"
    assert decision.note == "provider_unavailable"


@pytest.mark.asyncio
async def test_decision_cache_hits_across_polls(config, make_product):
    config["decisions"].update(enabled=True, provider="laya_http")
    client = DecisionClient(config)
    calls = 0

    async def fake_http(state):
        nonlocal calls
        calls += 1
        return typed_answer()

    client._http_decision = fake_http
    context = make_context(make_product())
    later = {**context, "now": context["now"].replace(hour=13)}

    first = await client.evaluate(context)
    second = await client.evaluate(later)

    assert calls == 1
    assert first.cached is False
    assert second.cached is True
