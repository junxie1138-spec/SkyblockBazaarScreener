"""Typed Jev/Laya decision adapter with confidence gating and deterministic fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import aiohttp

from data_ingestor import MayorState, ProductSnapshot, depth_within
from scoring_engine import Decision, ItemRules, MarketMetrics, _clamp, _finite

logger = logging.getLogger(__name__)

REGIMES = ("supply_surge", "demand_spike", "neutral", "high_volatility_trap")
SCORE_LEGEND = ("strong_downside", "downside", "neutral", "upside", "strong_upside")
QUESTIONS = {
    "regime": {
        "type": "choice",
        "instructions": "Classify the expected short-term Bazaar regime from the supplied market and patch state.",
        "criteria": {name: name.replace("_", " ") for name in REGIMES},
    },
    "direction": {
        "type": "score",
        "instructions": "Score the expected directional price impact over the next 24 hours.",
        "criteria": list(SCORE_LEGEND),
    },
    "sustained": {
        "type": "noul",
        "instructions": "Is a post-patch price shift likely to persist for at least 24 hours?",
    },
}


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if hasattr(value, "__dict__"):
        return vars(value)
    raise ValueError("decision response is not an object")


def _probabilities(raw: Any, labels: tuple[str, ...]) -> dict[str, float]:
    if isinstance(raw, dict):
        if all(label in raw for label in labels):
            values = [_finite(raw.get(label), -1.0) for label in labels]
        elif set(raw) == {str(index) for index in range(len(labels))}:
            values = [_finite(raw[str(index)], -1.0) for index in range(len(labels))]
        else:
            raise ValueError("invalid probability payload")
    elif isinstance(raw, (list, tuple)) and len(raw) == len(labels):
        values = [_finite(value, -1.0) for value in raw]
    else:
        raise ValueError("invalid probability payload")
    if any(value < 0 or value > 1 for value in values):
        raise ValueError("probabilities must be in [0, 1]")
    total = sum(values)
    if total <= 0 or abs(total - 1) > 0.05:
        raise ValueError("probabilities must sum to one")
    return {label: value / total for label, value in zip(labels, values)}


class DecisionClient:
    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.settings = config["decisions"]
        self.provider = str(self.settings.get("provider", "jev"))
        self.enabled = bool(self.settings.get("enabled", False)) and self.provider != "disabled"
        self._session: aiohttp.ClientSession | None = None
        self._agent: Any = None
        self._semaphore = asyncio.Semaphore(self.settings.get("concurrency", 4))
        self._cache: dict[str, tuple[float, Decision]] = {}
        self._available = self.enabled

    async def start(self) -> None:
        if not self.enabled:
            return
        if self.provider in ("jev", "laya_http"):
            base_url = str(self.settings.get("base_url") or "")
            if not base_url.startswith(("http://", "https://")):
                raise ValueError("decision base_url must be http(s)")
            if self.provider == "jev" and not self.settings.get("api_key"):
                logger.warning("Jev is enabled without an API key; using deterministic fallback")
                self._available = False
                return
            headers = {"Accept": "application/json", "Content-Type": "application/json"}
            if self.settings.get("api_key"):
                headers["Authorization"] = f"Bearer {self.settings['api_key']}"
            self._session = aiohttp.ClientSession(
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self.settings["timeout_seconds"]),
            )
        elif self.provider == "laya_local":
            checkpoint = Path(str(self.settings.get("laya_checkpoint") or ""))
            if not checkpoint.is_dir() or not (checkpoint / "model.safetensors").is_file():
                logger.warning("Laya checkpoint is missing or incomplete; using deterministic fallback")
                self._available = False
                return
            try:
                self._agent = await asyncio.to_thread(self._load_laya, checkpoint)
            except Exception as exc:
                logger.warning("Laya load failed (%s); using deterministic fallback", type(exc).__name__)
                self._available = False
        else:
            raise ValueError(f"unsupported decision provider: {self.provider}")

    @staticmethod
    def _load_laya(checkpoint: Path) -> Any:
        import laya

        return laya.load(str(checkpoint))

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    async def evaluate_many(self, contexts: list[dict[str, Any]]) -> dict[str, Decision]:
        async def evaluate(context: dict[str, Any]) -> tuple[str, Decision]:
            return context["item_id"], await self.evaluate(context)

        pairs = await asyncio.gather(*(evaluate(context) for context in contexts))
        return dict(pairs)

    async def evaluate(self, context: dict[str, Any]) -> Decision:
        state = self.build_state(context)
        if not self.enabled or not self._available:
            return self._fallback(context, "provider_disabled" if not self.enabled else "provider_unavailable")
        cache_state = {key: value for key, value in state.items() if key != "observed_at"}
        cache_key = json.dumps(cache_state, sort_keys=True, separators=(",", ":"), default=str)
        cached = self._cache.get(cache_key)
        if cached and time.monotonic() - cached[0] <= self.settings["cache_ttl_seconds"]:
            return replace(cached[1], cached=True)
        async with self._semaphore:
            try:
                if self.provider in ("jev", "laya_http"):
                    answer = await self._http_decision(state)
                else:
                    answer = await self._local_decision(state)
                decision = self._parse_answer(answer, state)
            except Exception as exc:
                logger.warning("Decision provider %s failed (%s); using deterministic fallback", self.provider, type(exc).__name__)
                decision = self._fallback(context, "provider_unavailable")
        if decision.mode == "model":
            self._cache[cache_key] = (time.monotonic(), decision)
            if len(self._cache) > 512:
                oldest = min(self._cache, key=lambda key: self._cache[key][0])
                self._cache.pop(oldest, None)
        return decision

    def build_state(self, context: dict[str, Any]) -> dict[str, Any]:
        product: ProductSnapshot = context["product"]
        metrics: MarketMetrics = context["metrics"]
        rules: ItemRules = context["rules"]
        mayor_state: MayorState = context["mayor_state"]
        bid, ask = product.best_bid, product.best_ask
        bid_depth, bid_orders = depth_within(product.buy_summary, bid, 0.01, buy=True) if bid is not None else (0, 0)
        ask_depth, ask_orders = depth_within(product.sell_summary, ask, 0.01, buy=False) if ask is not None else (0, 0)
        return {
            "item_id": product.product_id,
            "category": rules.category,
            "observed_at": context.get("now", datetime.now(timezone.utc)).isoformat(),
            "market": {
                "best_bid": bid,
                "best_ask": ask,
                "spread_pct": product.spread_pct,
                "net_profit_per_unit_after_tax": (ask * (1 - self.config["market"]["tax_rate"]) - bid) if bid is not None and ask is not None else None,
                "volume_24h_estimate": metrics.current_volume_24h,
                "volume_source": metrics.volume_source,
                "volume_ratio_to_baseline": metrics.volume_ratio,
                "buy_order_fill_rate_per_hour": metrics.buy_fill_rate,
                "sell_offer_fill_rate_per_hour": metrics.sell_fill_rate,
                "price_momentum_pct": metrics.momentum_pct,
                "robust_z_bid": metrics.robust_z_bid,
                "robust_z_ask": metrics.robust_z_ask,
                "robust_z_spread": metrics.robust_z_spread,
                "activity_multiplier": metrics.activity_multiplier,
                "bid_depth_1pct": bid_depth,
                "ask_depth_1pct": ask_depth,
                "bid_orders_1pct": bid_orders,
                "sell_orders_1pct": ask_orders,
                "baseline_points": metrics.baseline_points,
            },
            "patch": {
                "patch_ids": list(rules.patch_ids),
                "drop_rate_multiplier": rules.drop_rate_multiplier,
                "recipe_delta": rules.recipe_delta,
                "sink_delta": rules.sink_delta,
                "demand_multiplier": rules.demand_multiplier,
            },
            "mayor": {
                "active": list(mayor_state.active),
                "upcoming": list(mayor_state.upcoming),
                "source": mayor_state.source,
            },
        }

    async def _http_decision(self, state: dict[str, Any]) -> dict[str, Any]:
        if self._session is None:
            raise RuntimeError("decision HTTP client is not started")
        url = urljoin(str(self.settings["base_url"]).rstrip("/") + "/", str(self.settings["endpoint"]).lstrip("/"))
        payload = {"model": self.settings.get("model") or "jev-latest", "state": state, "questions": QUESTIONS}
        async with self._session.post(url, json=payload) as response:
            response.raise_for_status()
            result = await response.json(content_type=None)
        return _mapping(result)

    async def _local_decision(self, state: dict[str, Any]) -> dict[str, Any]:
        if self._agent is None:
            raise RuntimeError("Laya agent is not loaded")
        result = await asyncio.wait_for(
            asyncio.to_thread(self._agent.predict, state, QUESTIONS),
            timeout=self.settings["timeout_seconds"],
        )
        return _mapping(result)

    def _parse_answer(self, answer: dict[str, Any], state: dict[str, Any]) -> Decision:
        answers = answer.get("answers")
        if not isinstance(answers, dict):
            raise ValueError("typed response has no answers object")
        choice = _mapping(answers["regime"])
        score = _mapping(answers["direction"])
        noul = _mapping(answers["sustained"])
        regime = str(choice.get("choice") or "")
        if regime not in REGIMES:
            raise ValueError("unknown regime choice")
        choice_probabilities = _probabilities(choice.get("probabilities"), REGIMES)
        score_probabilities = _probabilities(score.get("probabilities"), SCORE_LEGEND)
        choice_answer_confidence = max(choice_probabilities.values())
        score_answer_confidence = max(score_probabilities.values())
        # The `confidence` a typed answer carries is normalized entropy (1 - H/log k), which laya
        # documents as uncalibrated and which never nears 1 on a multi-option question. The
        # gating quantity is `answer_confidence` -- the calibrated max(p) a threshold is defined
        # against -- so read that and treat the entropy field as display-only.
        choice_confidence = _finite(choice.get("answer_confidence"), choice_answer_confidence)
        score_confidence = _finite(score.get("answer_confidence"), score_answer_confidence)
        score_value = _finite(score.get("score"), -1.0)
        legend = score.get("legend") or list(SCORE_LEGEND)
        levels = len(legend) if isinstance(legend, (list, tuple, dict)) else len(SCORE_LEGEND)
        zero_based = isinstance(legend, dict) and set(legend) == {str(index) for index in range(levels)}
        minimum_score = 0 if zero_based else 1
        if levels < 2 or score_value < minimum_score or score_value > levels - 1 + minimum_score:
            raise ValueError("score is outside the ordered legend")
        sustained = _finite(noul.get("noul"), -1.0)
        if sustained < 0 or sustained > 1:
            raise ValueError("noul must be in [0, 1]")
        directional = (score_value - minimum_score) / (levels - 1) * 2 - 1
        if regime == "high_volatility_trap":
            directional = -abs(directional)
        elif regime == "supply_surge":
            directional = -abs(directional)
        elif regime == "demand_spike":
            directional = abs(directional)
        else:
            directional = 0.0
        confidence = _clamp(min(choice_confidence, score_confidence))
        # Same quantity under the wire name laya reports; kept as a separate field so callers
        # written against the calibrated name keep working.
        answer_confidence = confidence
        return Decision(
            regime=regime,
            directional_score=_clamp(directional, -1, 1),
            sustained_probability=sustained,
            confidence=confidence,
            answer_confidence=answer_confidence,
            mode="model",
            provider=self.provider,
            note=state["item_id"],
        )

    def _fallback(self, context: dict[str, Any], note: str) -> Decision:
        rules: ItemRules = context["rules"]
        metrics: MarketMetrics = context["metrics"]
        supply_delta = rules.drop_rate_multiplier * (1 + rules.recipe_delta) - 1
        demand_delta = rules.sink_delta + rules.demand_multiplier - 1
        pressure = demand_delta - supply_delta + metrics.momentum_pct * 2
        trap = max(metrics.robust_z_bid, metrics.robust_z_ask, metrics.robust_z_spread) >= self.config["filters"]["spike_robust_z"] and metrics.volume_ratio < self.config["filters"]["spike_volume_ratio_max"]
        if trap:
            regime = "high_volatility_trap"
            directional = -1.0
        elif pressure > 0.05:
            regime = "demand_spike"
            directional = _clamp(pressure / 0.25, -1, 1)
        elif pressure < -0.05:
            regime = "supply_surge"
            directional = _clamp(pressure / 0.25, -1, 1)
        else:
            regime = "neutral"
            directional = 0.0
        sustained = _clamp(0.5 + abs(pressure) * 0.8, 0, 0.95) if regime != "neutral" else 0.5
        return Decision(
            regime=regime,
            directional_score=directional,
            sustained_probability=sustained,
            confidence=1.0,
            answer_confidence=1.0,
            mode="fallback",
            provider="deterministic",
            note=note,
        )
