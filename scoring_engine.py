"""Deterministic Bazaar filters, liquidity math, and weighted 0-100 scoring."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

import numpy as np
import pandas as pd

from data_ingestor import BazaarSnapshot, MayorState, ProductSnapshot, depth_within

logger = logging.getLogger(__name__)
Side = Literal["BUY", "SELL"]


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


@dataclass(frozen=True, slots=True)
class BasketProfile:
    """One holding-horizon view of the market: the same items scored for a different exit."""

    name: str
    label: str
    horizon: str
    weights: dict[str, float]
    market: dict[str, Any]
    scoring: dict[str, Any]
    filters: dict[str, Any]
    decisions: dict[str, Any]


def _merged(base: dict[str, Any], override: Any) -> dict[str, Any]:
    merged = dict(base)
    if isinstance(override, dict):
        merged.update(override)
    return merged


def build_baskets(config: dict[str, Any]) -> dict[str, BasketProfile]:
    """Resolve each basket's effective config, falling back to the top-level sections.

    A config with no `baskets` section behaves exactly as before: one `fast` basket that
    inherits every top-level value.
    """
    raw = config.get("baskets")
    if not isinstance(raw, dict) or not raw:
        raw = {"fast": {"label": "Fast", "horizon": "minutes"}}
    profiles: dict[str, BasketProfile] = {}
    for name, spec in raw.items():
        spec = spec if isinstance(spec, dict) else {}
        profiles[str(name)] = BasketProfile(
            name=str(name),
            label=str(spec.get("label") or str(name).title()),
            horizon=str(spec.get("horizon") or ""),
            weights={key: float(value) for key, value in _merged(config["weights"], spec.get("weights")).items()},
            market=_merged(config["market"], spec.get("market")),
            scoring=_merged(config["scoring"], spec.get("scoring")),
            filters=_merged(config["filters"], spec.get("filters")),
            decisions=_merged(config["decisions"], spec.get("decisions")),
        )
    return profiles


def categorize(product_id: str) -> str:
    item = product_id.upper()
    rules: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("enchanting", ("ENCHANTMENT", "ENCHANTED_BOOK", "EXP_BOTTLE")),
        ("dungeons", ("DUNGEON", "NECRON", "WATCHER", "MASTER_")),
        ("pets", ("PET_", "_PET", "TAMING")),
        ("runecrafting", ("RUNE_", "_RUNE", "CATALYST", "SIGIL")),
        ("alchemy", ("POTION", "BREWING", "GLASS_BOTTLE", "NETHER_WART", "BLAZE_POWDER")),
        ("foraging", ("_LOG", "LOG_", "WOOD", "SAPLING", "LEAVES", "_VINE", "FORAGING", "TREE_")),
        ("farming", ("WHEAT", "POTATO", "CARROT", "MELON", "PUMPKIN", "SUGAR_CANE", "CACTUS", "COCOA", "MUSHROOM", "HONEY", "FARM", "COMPOST", "FERTILIZER", "GARDEN", "FLOUR", "KERNEL")),
        ("fishing", ("FISH", "SALMON", "COD", "PUFFERFISH", "TROUT", "PRISMARINE", "INK_SACK", "SPONGE", "FISHING", "_ROD", "BAIT", "CHUM", "SHARK", "WHALE", "OCTOPUS", "TURTLE", "SEA_CREATURE")),
        ("mining", ("INGOT", "ORE_", "_ORE", "GEMSTONE", "MITHRIL", "TITANIUM", "GLACITE", "DWARVEN", "MINING", "PICKAXE", "COBBLESTONE", "STONE", "COAL", "IRON_", "GOLD_", "DIAMOND", "EMERALD", "REDSTONE", "LAPIS", "QUARTZ", "NETHERITE", "SAND", "GRAVEL", "OBSIDIAN", "NETHERRACK", "REFINED_MINERAL", "GLOSSY_GEMSTONE")),
        ("slayer", ("SLYTHEREN", "REVENANT", "TARANTULA", "SVEN", "VOIDGLOOM", "INFERNO", "RIFT", "BLAZE", "GHAST", "ZOMBIE", "SKELETON", "SPIDER", "ENDERMAN", "WITHER", "DRAGON", "SHARD", "ESSENCE", "SLAYER")),
        ("combat", ("SWORD", "BLADE", "BOW", "DUNGEON", "RELIC", "SOUL", "BONE", "STRING", "GUNPOWDER", "ROTTEN_FLESH", "ENDER_PEARL", "SHULKER", "NECRONOMICUS")),
        ("carpentry", ("PLANKS", "FURNITURE", "TRAPDOOR", "FENCE", "STAIRS", "SLAB", "DOOR", "CHEST")),
    )
    for category, tokens in rules:
        if any(token in item for token in tokens):
            return category
    return "misc"


@dataclass(slots=True)
class ItemRules:
    category: str
    npc_sell_price: float = 0.0
    drop_rate_multiplier: float = 1.0
    recipe_delta: float = 0.0
    sink_delta: float = 0.0
    demand_multiplier: float = 1.0
    min_volume_24h: float | None = None
    min_net_profit_per_unit: float | None = None
    min_net_profit_per_flip: float | None = None
    max_capital: float | None = None
    target_capital: float | None = None
    patch_flagged: bool = False
    patch_ids: tuple[str, ...] = ()


@dataclass(slots=True)
class MarketMetrics:
    baseline_points: int = 0
    median_bid: float | None = None
    median_ask: float | None = None
    median_spread: float | None = None
    mad_bid: float | None = None
    mad_ask: float | None = None
    mad_spread: float | None = None
    robust_z_bid: float = 0.0
    robust_z_ask: float = 0.0
    robust_z_spread: float = 0.0
    median_volume_24h: float = 0.0
    current_volume_24h: float = 0.0
    volume_ratio: float = 1.0
    volume_source: str = "weekly_proxy"
    buy_fill_rate: float = 0.0
    sell_fill_rate: float = 0.0
    recent_buy_fill_rate: float | None = None
    recent_sell_fill_rate: float | None = None
    momentum_pct: float = 0.0
    activity_multiplier: float = 1.0
    activity_source: str = "config"


@dataclass(slots=True)
class Decision:
    regime: str
    directional_score: float
    sustained_probability: float
    confidence: float
    answer_confidence: float
    mode: Literal["model", "fallback", "disabled"]
    provider: str
    cached: bool = False
    note: str = ""


@dataclass(slots=True)
class FlipScore:
    item_id: str
    side: Side
    score: float
    base_score: float
    eligible: bool
    basket: str = "fast"
    reject_reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    best_bid: float = 0.0
    best_ask: float = 0.0
    spread_pct: float = 0.0
    net_profit_per_unit: float = 0.0
    net_profit_per_flip: float = 0.0
    roi_pct: float = 0.0
    target_units: int = 0
    capital_used: float = 0.0
    volume_24h: float = 0.0
    volume_source: str = "weekly_proxy"
    buy_fill_rate: float = 0.0
    sell_fill_rate: float = 0.0
    entry_fill_minutes: float = math.inf
    exit_fill_minutes: float = math.inf
    turnover_minutes: float = math.inf
    bid_depth: int = 0
    ask_depth: int = 0
    competitors: int = 0
    concentration: float = 1.0
    floor_loss_pct: float = 1.0
    liquidity_rating: Literal["SAFE", "WATCH", "RISKY"] = "RISKY"
    activity_multiplier: float = 1.0
    category: str = "misc"
    mayor_multiplier: float = 1.0
    patch_flagged: bool = False
    patch_ids: tuple[str, ...] = ()
    patch_adjustment: float = 0.0
    decision_adjustment: float = 0.0
    components: dict[str, float] = field(default_factory=dict)
    penalties: dict[str, float] = field(default_factory=dict)
    metrics: MarketMetrics = field(default_factory=MarketMetrics)
    decision: Decision | None = None

    @property
    def display_name(self) -> str:
        return self.item_id.replace("_", " ").title()

    @property
    def side_fill_rate(self) -> float:
        return self.buy_fill_rate if self.side == "BUY" else self.sell_fill_rate

    def refill_minutes(self, quantity: int) -> float:
        if self.side_fill_rate <= 0:
            return math.inf
        return quantity / self.side_fill_rate * 60 / max(self.activity_multiplier, 0.01)


class ScoreEngine:
    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.market = config["market"]
        self.filters = config["filters"]
        self.scoring = config["scoring"]
        self.weights = config["weights"]
        if not math.isclose(sum(self.weights.values()), 1.0, abs_tol=1e-6):
            raise ValueError("scoring weights must sum to 1.0")
        self.baskets = build_baskets(config)
        for profile in self.baskets.values():
            if set(profile.weights) != set(self.weights):
                raise ValueError(f"basket {profile.name} weights must cover the supported components")
            if not math.isclose(sum(profile.weights.values()), 1.0, abs_tol=1e-6):
                raise ValueError(f"basket {profile.name} weights must sum to 1.0")
        self.default_basket = next(iter(self.baskets))

    def rules_for(self, item_id: str, overrides: dict[str, Any], now: datetime | None = None) -> ItemRules:
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return self._rules(item_id, overrides, now)

    def _rules(self, item_id: str, overrides: dict[str, Any], now: datetime) -> ItemRules:
        direct = (overrides.get("items") or {}).get(item_id, {})
        rules = ItemRules(category=str(direct.get("category") or categorize(item_id)))
        rules.npc_sell_price = _finite(direct.get("npc_sell_price"))
        rules.drop_rate_multiplier = _finite(direct.get("drop_rate_multiplier"), 1.0)
        rules.recipe_delta = _finite(direct.get("recipe_delta"))
        rules.sink_delta = _finite(direct.get("sink_delta"))
        rules.demand_multiplier = _finite(direct.get("demand_multiplier"), 1.0)
        for key in ("min_volume_24h", "min_net_profit_per_unit", "min_net_profit_per_flip", "max_capital", "target_capital"):
            if direct.get(key) is not None:
                setattr(rules, key, _finite(direct[key]))
        watch_parameters = direct.get("watchlist_parameters") or {}
        for key in ("min_volume_24h", "min_net_profit_per_unit", "min_net_profit_per_flip", "max_capital", "target_capital"):
            if watch_parameters.get(key) is not None:
                setattr(rules, key, _finite(watch_parameters[key]))

        matched: list[str] = []
        for patch in overrides.get("patches") or []:
            if not self._patch_matches(patch, item_id, rules.category, now):
                continue
            matched.append(str(patch.get("id") or "patch"))
            rules.drop_rate_multiplier *= _finite(patch.get("drop_rate_multiplier"), 1.0)
            rules.recipe_delta += _finite(patch.get("recipe_delta"))
            rules.sink_delta += _finite(patch.get("sink_delta"))
            rules.demand_multiplier *= _finite(patch.get("demand_multiplier"), 1.0)
            if patch.get("npc_sell_price") is not None:
                rules.npc_sell_price = _finite(patch["npc_sell_price"])
        rules.patch_flagged = bool(matched)
        rules.patch_ids = tuple(matched)
        return rules

    @staticmethod
    def _patch_matches(patch: dict[str, Any], item_id: str, category: str, now: datetime) -> bool:
        try:
            effective = pd.to_datetime(patch.get("effective_at"), utc=True) if patch.get("effective_at") else None
            expires = pd.to_datetime(patch.get("expires_at"), utc=True) if patch.get("expires_at") else None
        except (TypeError, ValueError):
            logger.warning("Ignoring patch %s with invalid dates", patch.get("id", "unknown"))
            return False
        now_ts = pd.Timestamp(now)
        if effective is not None and now_ts < effective:
            return False
        if expires is not None and now_ts > expires:
            return False
        items = patch.get("item_ids")
        categories = patch.get("categories")
        if items is not None:
            return "*" in items or item_id in items
        if categories is not None:
            return category in categories
        return False

    def _limits(self, rules: ItemRules, profile: BasketProfile) -> tuple[float, float, float, float, float]:
        max_capital = rules.max_capital if rules.max_capital is not None else profile.market["max_capital_per_item"]
        principal = rules.target_capital if rules.target_capital is not None else profile.market["principal"]
        # Expressed as a share of the principal so the bar moves with the budget instead of
        # silently emptying the board whenever the number is changed. A per-item override in
        # overrides.json still wins, because it states an absolute figure on purpose.
        min_flip_profit = principal * profile.market["min_flip_roi_pct"]
        if rules.min_net_profit_per_flip is not None:
            min_flip_profit = rules.min_net_profit_per_flip
        return (
            rules.min_volume_24h if rules.min_volume_24h is not None else profile.market["min_volume_24h"],
            rules.min_net_profit_per_unit if rules.min_net_profit_per_unit is not None else profile.market["min_net_profit_per_unit"],
            min_flip_profit,
            max_capital if max_capital is not None else math.inf,
            principal,
        )

    def candidate_ids(self, snapshot: BazaarSnapshot) -> list[str]:
        return sorted(snapshot.products)

    def rank(
        self,
        snapshot: BazaarSnapshot,
        history: pd.DataFrame,
        overrides: dict[str, Any],
        mayor_state: MayorState,
        product_ids: list[str] | None = None,
        now: datetime | None = None,
        basket: str | None = None,
    ) -> list[FlipScore]:
        """Score a single basket -- the default one unless another is named."""
        name = basket or self.default_basket
        return self.rank_all(snapshot, history, overrides, mayor_state, product_ids, now, baskets=[name])[name]

    def rank_all(
        self,
        snapshot: BazaarSnapshot,
        history: pd.DataFrame,
        overrides: dict[str, Any],
        mayor_state: MayorState,
        product_ids: list[str] | None = None,
        now: datetime | None = None,
        baskets: list[str] | None = None,
    ) -> dict[str, list[FlipScore]]:
        """Score every basket from one pass over rules and metrics.

        Rules and metrics do not depend on the holding horizon, so they are built once and
        shared; only the per-basket weights, thresholds and targets differ.
        """
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        ids = product_ids if product_ids is not None else list(snapshot.products)
        groups = {item_id: frame for item_id, frame in history.groupby("product_id")} if not history.empty else {}
        prepared: list[tuple[ProductSnapshot, ItemRules, MarketMetrics]] = []
        for item_id in ids:
            product = snapshot.products.get(item_id)
            if product is None:
                continue
            prepared.append(
                (
                    product,
                    self._rules(item_id, overrides, now),
                    self._metrics(product, groups.get(item_id), now),
                )
            )
        results: dict[str, list[FlipScore]] = {}
        for name in baskets if baskets is not None else list(self.baskets):
            profile = self.baskets[name]
            scores: list[FlipScore] = []
            for product, rules, metrics in prepared:
                scores.extend(self._score_product(product, rules, metrics, mayor_state, overrides, now, profile))
            results[name] = scores
        return results

    def _metrics(self, product: ProductSnapshot, history: pd.DataFrame | None, now: datetime) -> MarketMetrics:
        metrics = MarketMetrics(
            buy_fill_rate=product.buy_moving_week / 168,
            sell_fill_rate=product.sell_moving_week / 168,
            current_volume_24h=min(product.buy_moving_week, product.sell_moving_week) / 7,
            activity_multiplier=float(self.scoring["hourly_activity_multipliers"][now.hour]),
        )
        if history is None or history.empty or "ts" not in history.columns:
            return metrics

        ts_ns = history["ts"].astype("int64").to_numpy()
        order = np.argsort(ts_ns, kind="stable")
        ts_ns = ts_ns[order]
        bid = self._numeric_column(history, "best_bid", "buy_price")[order]
        ask = self._numeric_column(history, "best_ask", "sell_price")[order]
        has_weeks = "buy_moving_week" in history.columns and "sell_moving_week" in history.columns
        if has_weeks:
            buy_week = self._numeric_column(history, "buy_moving_week", "")[order]
            sell_week = self._numeric_column(history, "sell_moving_week", "")[order]

        # Drop duplicate timestamps the way the merge intended: keep the newest row.
        if len(ts_ns) > 1:
            keep = np.empty(len(ts_ns), dtype=bool)
            keep[:-1] = ts_ns[1:] != ts_ns[:-1]
            keep[-1] = True
            ts_ns, bid, ask = ts_ns[keep], bid[keep], ask[keep]
            if has_weeks:
                buy_week, sell_week = buy_week[keep], sell_week[keep]

        valid = (bid > 0) & (ask >= bid)
        if not valid.any():
            return metrics
        ts_ns, bid, ask = ts_ns[valid], bid[valid], ask[valid]
        if has_weeks:
            buy_week = np.nan_to_num(buy_week[valid], nan=0.0)
            sell_week = np.nan_to_num(sell_week[valid], nan=0.0)

        metrics.baseline_points = int(len(bid))
        spread = ask - bid
        metrics.median_bid = float(np.median(bid))
        metrics.median_ask = float(np.median(ask))
        metrics.median_spread = float(np.median(spread))
        metrics.mad_bid = float(np.median(np.abs(bid - metrics.median_bid)))
        metrics.mad_ask = float(np.median(np.abs(ask - metrics.median_ask)))
        metrics.mad_spread = float(np.median(np.abs(spread - metrics.median_spread)))

        if has_weeks:
            metrics.median_volume_24h = float(np.median(np.minimum(buy_week, sell_week) / 7))
            if metrics.median_volume_24h > 0:
                metrics.volume_ratio = metrics.current_volume_24h / metrics.median_volume_24h

            hours = ts_ns.astype(float) / 3_600_000_000_000
            dt = np.diff(hours)
            buy_rates, buy_valid = self._rate_series(dt, np.diff(buy_week), metrics.buy_fill_rate)
            sell_rates, sell_valid = self._rate_series(dt, np.diff(sell_week), metrics.sell_fill_rate)
            recent_buy = float(np.median(buy_rates)) if buy_valid.sum() >= 2 else None
            recent_sell = float(np.median(sell_rates)) if sell_valid.sum() >= 2 else None
            metrics.recent_buy_fill_rate = recent_buy
            metrics.recent_sell_fill_rate = recent_sell
            blend = self.scoring["recent_velocity_blend"]
            if recent_buy is not None:
                metrics.buy_fill_rate = (1 - blend) * metrics.buy_fill_rate + blend * recent_buy
            if recent_sell is not None:
                metrics.sell_fill_rate = (1 - blend) * metrics.sell_fill_rate + blend * recent_sell

            # Hourly activity is the flow per hour, not the level of the rolling weekly counter.
            if len(ts_ns) >= 8 and (ts_ns[-1] - ts_ns[0]) / 1e9 >= 86400 and buy_valid.any():
                end_hour = ((ts_ns[1:] // 3_600_000_000_000) % 24)[buy_valid]
                overall = float(np.median(buy_rates))
                this_hour = end_hour == now.hour
                if overall > 0 and this_hour.any():
                    historical = _clamp(float(np.median(buy_rates[this_hour])) / overall, 0.25, 2.5)
                    configured = float(self.scoring["hourly_activity_multipliers"][now.hour])
                    metrics.activity_multiplier = 0.5 * configured + 0.5 * historical
                    metrics.activity_source = "history_blend"

        lookback_ns = int(now.timestamp() * 1_000_000_000) - int(
            float(self.scoring["momentum_lookback_hours"]) * 3_600_000_000_000
        )
        first_index = int(np.searchsorted(ts_ns, lookback_ns, side="left"))
        if first_index >= len(ts_ns):
            first_index = len(ts_ns) - 1
        first_mid = float((bid[first_index] + ask[first_index]) / 2)
        if product.best_bid is not None and product.best_ask is not None and first_mid > 0:
            current_mid = (product.best_bid + product.best_ask) / 2
            metrics.momentum_pct = current_mid / first_mid - 1

        if product.best_bid is not None:
            metrics.robust_z_bid = self._robust_z(product.best_bid, metrics.median_bid, metrics.mad_bid, max(abs(metrics.median_bid or 0) * 1e-6, 1e-9))
        if product.best_ask is not None:
            metrics.robust_z_ask = self._robust_z(product.best_ask, metrics.median_ask, metrics.mad_ask, max(abs(metrics.median_ask or 0) * 1e-6, 1e-9))
        if product.spread is not None:
            metrics.robust_z_spread = self._robust_z(product.spread, metrics.median_spread, metrics.mad_spread, max(abs(metrics.median_spread or 0) * 0.01, (product.best_bid or 0) * 1e-6, 1e-9))
        return metrics

    @staticmethod
    def _numeric_column(frame: pd.DataFrame, column: str, fallback: str) -> np.ndarray:
        if column in frame.columns:
            values = frame[column]
        elif fallback and fallback in frame.columns:
            values = frame[fallback]
        else:
            return np.zeros(len(frame), dtype=float)
        array = values.to_numpy()
        if array.dtype.kind not in "iuf":
            array = pd.to_numeric(values, errors="coerce").to_numpy(dtype=float)
        return array.astype(float, copy=False)

    def _rate_series(self, dt: np.ndarray, delta: np.ndarray, baseline: float) -> tuple[np.ndarray, np.ndarray]:
        upper = max(baseline * self.filters["max_recent_velocity_multiplier"], 1.0)
        valid = (dt > 0) & (dt <= 6) & (delta >= 0) & (delta / np.maximum(dt, 1e-9) <= upper)
        return delta[valid] / dt[valid], valid

    @staticmethod
    def _robust_z(value: float, median: float | None, mad: float | None, floor: float) -> float:
        if median is None or mad is None:
            return 0.0
        scale = max(mad, floor)
        return 0.6744897501960817 * abs(value - median) / scale

    def _score_product(
        self,
        product: ProductSnapshot,
        rules: ItemRules,
        metrics: MarketMetrics,
        mayor_state: MayorState,
        overrides: dict[str, Any],
        now: datetime,
        profile: BasketProfile,
    ) -> list[FlipScore]:
        bid, ask = product.best_bid, product.best_ask
        if bid is None or ask is None:
            return [self._rejected(product.product_id, side, rules, ["missing_order_book"], profile) for side in ("BUY", "SELL")]
        if bid <= 0 or ask <= 0:
            return [self._rejected(product.product_id, side, rules, ["invalid_price"], profile) for side in ("BUY", "SELL")]

        min_volume, min_profit, min_flip_profit, max_capital, principal = self._limits(rules, profile)
        profit = ask * (1 - profile.market["tax_rate"]) - bid
        principal_units = int(principal // bid)
        roi = profit / bid
        spread_pct = (ask - bid) / bid
        volume_24h = metrics.current_volume_24h

        bid_depth, bid_orders = depth_within(product.buy_summary, bid, 0.01, buy=True)
        ask_depth, ask_orders = depth_within(product.sell_summary, ask, 0.01, buy=False)
        activity = max(metrics.activity_multiplier, 0.01)
        if metrics.buy_fill_rate > 0 and metrics.sell_fill_rate > 0:
            minutes_per_unit = 60 / activity * (1 / metrics.buy_fill_rate + 1 / metrics.sell_fill_rate)
            turnover_units = int(profile.scoring["max_fill_minutes"] / minutes_per_unit)
        else:
            turnover_units = 0
        target_units = max(0, min(bid_depth, ask_depth, turnover_units))
        if math.isfinite(max_capital):
            target_units = min(target_units, int(max_capital // bid))
        # The principal is the whole budget for this basket: size every opportunity as if this
        # much money went into it, then let depth and fill time trim the quantity.
        target_units = min(target_units, principal_units)
        capital_used = target_units * bid
        flip_profit = profit * target_units

        rejects: list[str] = []
        warnings: list[str] = []
        if target_units < principal_units:
            warnings.append("liquidity_limited")
        if bid >= ask:
            rejects.append("crossed_or_locked_book")
        if bid > max_capital or target_units < 1:
            rejects.append("capital_limit")
        if spread_pct > profile.market["max_spread_pct"]:
            rejects.append("spread_limit")
        if volume_24h < min_volume:
            rejects.append("volume_limit")
        if profit < min_profit:
            rejects.append("unit_profit_limit")
        if flip_profit < min_flip_profit:
            rejects.append("flip_profit_limit")
        if roi < profile.market["min_roi_pct"]:
            rejects.append("roi_limit")

        bid_top = product.buy_summary[0]
        ask_top = product.sell_summary[0]
        bid_concentration = bid_top.amount / max(bid_depth, 1)
        ask_concentration = ask_top.amount / max(ask_depth, 1)
        competitors = bid_orders + ask_orders
        max_concentration = max(bid_concentration, ask_concentration)
        if self._wall_flag(bid_top.amount, bid_top.orders, bid_depth, bid_concentration, profile) or self._wall_flag(ask_top.amount, ask_top.orders, ask_depth, ask_concentration, profile):
            rejects.append("thin_backed_wall")

        enough_baseline = metrics.baseline_points >= profile.filters["min_baseline_points"]
        max_z = max(metrics.robust_z_bid, metrics.robust_z_ask, metrics.robust_z_spread)
        if not enough_baseline:
            warnings.append("baseline_warming")
        elif max_z >= profile.filters["spike_robust_z"]:
            if metrics.volume_ratio <= profile.filters["spike_volume_ratio_max"]:
                rejects.append("price_spike_without_volume")
            else:
                warnings.append("price_spike_with_volume")
        if spread_pct >= profile.filters["wide_spread_pct"]:
            if min(metrics.buy_fill_rate, metrics.sell_fill_rate) <= profile.filters["wide_spread_fill_rate_max"]:
                rejects.append("wide_spread_low_fill")
            else:
                warnings.append("wide_spread")
        if max_concentration >= 0.65:
            warnings.append("top_book_concentrated")

        entry_minutes = target_units / metrics.buy_fill_rate * 60 / max(metrics.activity_multiplier, 0.01) if metrics.buy_fill_rate > 0 else math.inf
        exit_minutes = target_units / metrics.sell_fill_rate * 60 / max(metrics.activity_multiplier, 0.01) if metrics.sell_fill_rate > 0 else math.inf
        turnover = entry_minutes + exit_minutes
        if turnover > profile.scoring["max_fill_minutes"]:
            warnings.append("slow_turnover")

        floor_per_unit = self._floor_per_unit(product, target_units, rules.npc_sell_price, profile)
        floor_loss = max(0.0, (bid - floor_per_unit) / bid)
        mayor_multiplier = self._mayor_multiplier(rules.category, mayor_state, overrides)
        supply_delta = rules.drop_rate_multiplier * (1 + rules.recipe_delta) - 1
        demand_delta = rules.sink_delta + rules.demand_multiplier - 1
        patch_direction = _clamp((demand_delta - supply_delta) / 0.25, -1, 1)
        patch_adjustment = patch_direction * profile.scoring["deterministic_patch_max_adjustment"]

        components = self._components(
            profit,
            metrics,
            bid_depth,
            ask_depth,
            competitors,
            max_concentration,
            floor_loss,
            turnover,
            profile,
        )
        penalties = self._penalties(spread_pct, max_concentration, max_z, competitors, metrics.volume_ratio, profile)
        if floor_loss <= profile.scoring["floor_safe_loss_pct"] and turnover <= profile.scoring["max_fill_minutes"]:
            liquidity_rating = "SAFE"
        elif floor_loss <= profile.scoring["floor_watch_loss_pct"] and turnover <= profile.scoring["max_fill_minutes"] * 2:
            liquidity_rating = "WATCH"
        else:
            liquidity_rating = "RISKY"

        results: list[FlipScore] = []
        target_rate = profile.scoring["target_fill_rate_per_hour"]
        depth_scale = math.log1p(profile.scoring["target_depth_units"])
        for side in ("BUY", "SELL"):
            side_components = dict(components)
            buy_weight, sell_weight = (0.65, 0.35) if side == "BUY" else (0.35, 0.65)
            side_components["velocity"] = buy_weight * _clamp(metrics.buy_fill_rate / target_rate) + sell_weight * _clamp(metrics.sell_fill_rate / target_rate)
            side_components["liquidity"] = buy_weight * _clamp(math.log1p(bid_depth) / depth_scale) + sell_weight * _clamp(math.log1p(ask_depth) / depth_scale)
            side_base = float(np.dot(np.array([side_components[key] for key in profile.weights]), np.array(list(profile.weights.values())))) * 100
            side_base = _clamp(side_base * mayor_multiplier + patch_adjustment - sum(penalties.values()), 0, 100)
            results.append(
                FlipScore(
                    item_id=product.product_id,
                    side=side,
                    score=0.0 if rejects else side_base,
                    base_score=0.0 if rejects else side_base,
                    eligible=not rejects,
                    basket=profile.name,
                    reject_reasons=list(rejects),
                    warnings=list(warnings),
                    best_bid=bid,
                    best_ask=ask,
                    spread_pct=spread_pct,
                    net_profit_per_unit=profit,
                    net_profit_per_flip=flip_profit,
                    roi_pct=roi,
                    target_units=target_units,
                    capital_used=capital_used,
                    volume_24h=volume_24h,
                    volume_source=metrics.volume_source,
                    buy_fill_rate=metrics.buy_fill_rate,
                    sell_fill_rate=metrics.sell_fill_rate,
                    entry_fill_minutes=entry_minutes,
                    exit_fill_minutes=exit_minutes,
                    turnover_minutes=turnover,
                    bid_depth=bid_depth,
                    ask_depth=ask_depth,
                    competitors=competitors,
                    concentration=max_concentration,
                    floor_loss_pct=floor_loss,
                    liquidity_rating=liquidity_rating,
                    activity_multiplier=metrics.activity_multiplier,
                    category=rules.category,
                    mayor_multiplier=mayor_multiplier,
                    patch_flagged=rules.patch_flagged,
                    patch_ids=rules.patch_ids,
                    patch_adjustment=patch_adjustment,
                    components=side_components,
                    penalties=penalties,
                    metrics=metrics,
                )
            )
        return results

    def _wall_flag(self, top_amount: int, top_orders: int, depth: int, concentration: float, profile: BasketProfile) -> bool:
        backing = max(depth - top_amount, 0)
        return (
            top_amount >= profile.filters["wall_min_amount"]
            and top_orders <= profile.filters["wall_max_orders"]
            and concentration >= profile.filters["wall_concentration_ratio"]
            and backing <= profile.filters["wall_max_backing_units"]
        )

    def _floor_per_unit(self, product: ProductSnapshot, units: int, npc_price: float, profile: BasketProfile) -> float:
        remaining = units
        proceeds = 0.0
        for level in product.buy_summary:
            take = min(remaining, level.amount)
            proceeds += take * level.price
            remaining -= take
            if remaining <= 0:
                break
        insta_sell = proceeds * (1 - profile.market["tax_rate"]) / max(units, 1)
        if npc_price > 0:
            return min(insta_sell, npc_price)
        return insta_sell

    def _mayor_multiplier(self, category: str, mayor_state: MayorState, overrides: dict[str, Any]) -> float:
        if not self.config["mayors"].get("enabled", True):
            return 1.0
        configured = dict(self.config["mayors"].get("category_multipliers") or {})
        configured.update(overrides.get("category_multipliers") or {})
        multiplier = 1.0
        for name in mayor_state.active:
            perks = {key.lower(): value for key, value in configured.get(name, {}).items()}
            if not perks:
                perks = {key.lower(): value for key, value in configured.get(name.title(), {}).items()}
            multiplier *= _finite(perks.get(category, perks.get("all", 1.0)), 1.0)
        upcoming_weight = self.config["mayors"].get("upcoming_weight", 0.35)
        for name in mayor_state.upcoming:
            perks = {key.lower(): value for key, value in configured.get(name, {}).items()}
            if not perks:
                perks = {key.lower(): value for key, value in configured.get(name.title(), {}).items()}
            effect = _finite(perks.get(category, perks.get("all", 1.0)), 1.0)
            multiplier *= 1 + (effect - 1) * upcoming_weight
        return _clamp(multiplier, 0.75, 1.25)

    def _components(
        self,
        profit: float,
        metrics: MarketMetrics,
        bid_depth: int,
        ask_depth: int,
        competitors: int,
        concentration: float,
        floor_loss: float,
        turnover: float,
        profile: BasketProfile,
    ) -> dict[str, float]:
        margin = _clamp(profit / profile.scoring["target_net_profit_per_unit"])
        entry_rate = _clamp(metrics.buy_fill_rate / profile.scoring["target_fill_rate_per_hour"])
        exit_rate = _clamp(metrics.sell_fill_rate / profile.scoring["target_fill_rate_per_hour"])
        velocity = 0.5 * entry_rate + 0.5 * exit_rate
        depth_scale = math.log1p(profile.scoring["target_depth_units"])
        liquidity = 0.5 * _clamp(math.log1p(bid_depth) / depth_scale) + 0.5 * _clamp(math.log1p(ask_depth) / depth_scale)
        target_turnover = profile.scoring["target_turnover_minutes"]
        max_turnover = profile.scoring["max_fill_minutes"]
        if turnover <= target_turnover:
            turnover_score = 1.0
        elif math.isinf(turnover):
            turnover_score = 0.0
        else:
            turnover_score = _clamp(1 - (turnover - target_turnover) / max(max_turnover - target_turnover, 1))
        ideal_min = profile.scoring["ideal_competitors_min"]
        ideal_max = profile.scoring["ideal_competitors_max"]
        if competitors < ideal_min:
            competition_score = _clamp(competitors / max(ideal_min, 1)) * 0.6
        elif competitors <= ideal_max:
            competition_score = 1.0
        else:
            competition_score = _clamp(1 - (competitors - ideal_max) / max(profile.scoring["competition_hard_max"] - ideal_max, 1))
        depth_competition = 0.65 * competition_score + 0.35 * (1 - _clamp(concentration))
        floor_safety = _clamp(1 - floor_loss / profile.scoring["floor_watch_loss_pct"])
        time_of_day = _clamp((metrics.activity_multiplier - 0.5) / 1.0)
        momentum = _clamp(0.5 + metrics.momentum_pct / profile.scoring["momentum_scale_pct"])
        return {
            "margin": margin,
            "velocity": velocity,
            "liquidity": liquidity,
            "turnover": turnover_score,
            "depth_competition": depth_competition,
            "floor_safety": floor_safety,
            "time_of_day": time_of_day,
            "momentum": momentum,
        }

    def _penalties(self, spread_pct: float, concentration: float, robust_z: float, competitors: int, volume_ratio: float, profile: BasketProfile) -> dict[str, float]:
        penalties: dict[str, float] = {}
        wide = _clamp((spread_pct - 0.05) / max(profile.market["max_spread_pct"] - 0.05, 1e-9))
        if wide > 0:
            penalties["wide_spread"] = wide * profile.scoring["wide_spread_penalty"]
        concentrated = _clamp((concentration - 0.5) / 0.5)
        if concentrated > 0:
            penalties["concentration"] = concentrated * profile.scoring["concentration_penalty"]
        volatile = _clamp((robust_z - profile.filters["spike_robust_z"]) / max(profile.filters["spike_robust_z"], 1e-9))
        if volatile > 0:
            penalties["volatility"] = volatile * profile.scoring["volatility_penalty"]
        contested = _clamp((competitors - profile.scoring["ideal_competitors_max"]) / max(profile.scoring["competition_hard_max"] - profile.scoring["ideal_competitors_max"], 1))
        if contested > 0:
            penalties["competition"] = contested * profile.scoring["competition_penalty"]
        if volume_ratio < 1:
            penalties["low_volume"] = (1 - _clamp(volume_ratio)) * profile.scoring["low_volume_penalty"]
        return penalties

    @staticmethod
    def _rejected(item_id: str, side: Side, rules: ItemRules, reasons: list[str], profile: BasketProfile) -> FlipScore:
        return FlipScore(item_id=item_id, side=side, score=0.0, base_score=0.0, eligible=False, basket=profile.name, reject_reasons=reasons, category=rules.category)

    def apply_decisions(self, scores: list[FlipScore], decisions: dict[str, Decision]) -> list[FlipScore]:
        for score in scores:
            decision = decisions.get(score.item_id)
            if decision is None:
                continue
            score.decision = decision
            adjustment = 0.0
            profile = self.baskets.get(score.basket)
            settings = profile.decisions if profile is not None else self.config["decisions"]
            if decision.mode == "model":
                # Gate on the calibrated answer confidence only. `sustained_probability` is the
                # probability that a post-patch shift persists, not a confidence in the answer
                # itself; a basket that holds for days opts into it because persistence is what
                # it is betting on, while a minutes-long basket does not.
                gate = min(decision.confidence, decision.answer_confidence)
                if settings.get("gate_on_sustained"):
                    gate = min(gate, decision.sustained_probability)
                if gate >= settings["high_confidence"]:
                    adjustment = decision.directional_score * gate * settings["max_adjustment"]
                    if decision.regime == "high_volatility_trap":
                        adjustment = -abs(adjustment)
                elif gate >= settings["medium_confidence"]:
                    score.warnings.append("decision_medium_confidence")
                else:
                    score.warnings.append("decision_low_confidence_fallback")
            elif decision.mode == "fallback":
                if decision.note != "provider_disabled":
                    score.warnings.append("decision_deterministic_fallback")
            score.decision_adjustment = adjustment
            score.score = _clamp(score.base_score + adjustment, 0, 100) if score.eligible else 0.0
        return scores

    @staticmethod
    def top(scores: list[FlipScore], side: Side, limit: int = 10, min_score: float = 0.0) -> list[FlipScore]:
        return sorted(
            (score for score in scores if score.side == side and score.eligible and score.score >= min_score),
            key=lambda score: score.score,
            reverse=True,
        )[:limit]

    @staticmethod
    def decision_candidates(scores: list[FlipScore], watchlist_ids: set[str], patch_ids: set[str], limit: int) -> list[str]:
        forced = sorted(item_id for item_id in watchlist_ids | patch_ids if any(score.item_id == item_id for score in scores))
        ranked = sorted(
            (score for score in scores if score.eligible and score.item_id not in forced),
            key=lambda score: max(score.score, 0),
            reverse=True,
        )
        selected: list[str] = []
        seen: set[str] = set()
        for score in ranked:
            if score.item_id not in seen:
                selected.append(score.item_id)
                seen.add(score.item_id)
            if len(forced) + len(selected) >= limit:
                break
        return (forced + selected)[:limit]
