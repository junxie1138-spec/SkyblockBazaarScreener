"""Async entry point for the deterministic Hypixel SkyBlock Bazaar screener."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import signal
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from data_ingestor import (
    BazaarClient,
    BazaarSnapshot,
    CoflnetHistoryAdapter,
    CsvHistoryAdapter,
    HistoryRepository,
    MayorProvider,
    merge_history,
)
from dashboard import Dashboard
from decision_client import DecisionClient
from discord_watcher import DiscordNotifier, OutbidWatcher, load_watchlist
from scoring_engine import FlipScore, ScoreEngine
from web_dashboard import WebDashboard

logger = logging.getLogger(__name__)
ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
EXPECTED_WEIGHTS = {"margin", "velocity", "liquidity", "turnover", "depth_competition", "floor_safety", "time_of_day", "momentum"}
EDITABLE_CONFIG_SPEC = {
    "app": {
        "poll_interval_seconds": (1, 3600, False, False),
        "display_top_n": (1, 100, True, False),
    },
    "market": {
        "principal": (1, None, False, False),
        "max_capital_per_item": (1, None, False, True),
        "min_volume_24h": (0, None, False, False),
        "min_net_profit_per_unit": (0, None, False, False),
        "min_flip_roi_pct": (0, 1, False, False),
        "min_roi_pct": (0, 10, False, False),
        "max_spread_pct": (0, 10, False, False),
        "min_score": (0, 100, False, False),
    },
    "weights": {key: (0, 1, False, False) for key in EXPECTED_WEIGHTS},
}

# Per-basket overrides the dashboard may edit; everything else stays a config.yaml decision.
EDITABLE_BASKET_FIELDS = {"principal": (1, None, False, False)}


def _expand_env(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        return os.environ.get(name, default if default is not None else "")

    return ENV_PATTERN.sub(replace, value)


def load_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path).resolve()
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config.yaml must contain an object")
    config = _expand_env(raw)
    required = {"app", "source", "market", "filters", "weights", "scoring", "history", "mayors", "decisions", "discord", "paths"}
    missing = required - set(config)
    if missing:
        raise ValueError(f"missing config sections: {', '.join(sorted(missing))}")
    if set(config["weights"]) != EXPECTED_WEIGHTS:
        raise ValueError("weights must contain exactly the supported scoring components")
    _validate_config(config)
    base = config_path.parent
    config["paths"]["watchlist"] = str((base / config["paths"]["watchlist"]).resolve())
    config["paths"]["tracked"] = str((base / config["paths"].get("tracked", "tracked.json")).resolve())
    config["paths"]["overrides"] = str((base / config["paths"]["overrides"]).resolve())
    config["history"]["database_path"] = str((base / config["history"]["database_path"]).resolve())
    config["history"]["csv_export_path"] = str((base / config["history"]["csv_export_path"]).resolve())
    config["_config_path"] = str(config_path)
    return config


def _validate_config(config: dict[str, Any]) -> None:
    if not math.isclose(sum(float(value) for value in config["weights"].values()), 1.0, abs_tol=1e-6):
        raise ValueError("scoring weights must sum to 1.0")

    def positive_scoring(scoring: dict[str, Any], label: str) -> None:
        for key in (
            "target_net_profit_per_unit",
            "target_fill_rate_per_hour",
            "target_depth_units",
            "momentum_lookback_hours",
            "momentum_scale_pct",
            "floor_watch_loss_pct",
        ):
            if not math.isfinite(float(scoring[key])) or float(scoring[key]) <= 0:
                raise ValueError(f"{label}.{key} must be greater than 0")

    positive_scoring(config["scoring"], "scoring")
    for name, spec in (config.get("baskets") or {}).items():
        if not isinstance(spec, dict):
            raise ValueError(f"baskets.{name} must be an object")
        weights = {**config["weights"], **(spec.get("weights") or {})}
        if set(weights) != set(config["weights"]):
            raise ValueError(f"baskets.{name}.weights must cover the supported components")
        if not math.isclose(sum(float(value) for value in weights.values()), 1.0, abs_tol=1e-6):
            raise ValueError(f"baskets.{name}.weights must sum to 1.0")
        market = {**config["market"], **(spec.get("market") or {})}
        principal = float(market.get("principal", 0))
        if not math.isfinite(principal) or principal < 1:
            raise ValueError(f"baskets.{name}.market.principal is outside its allowed range")
        if float(market["min_flip_roi_pct"]) < 0:
            raise ValueError(f"baskets.{name}.market.min_flip_roi_pct is outside its allowed range")
        basket_scoring = spec.get("scoring") if isinstance(spec.get("scoring"), dict) else {}
        positive_scoring({**config["scoring"], **basket_scoring}, f"baskets.{name}.scoring")

    def number(section: str, key: str, minimum: float, maximum: float | None = None) -> float:
        value = float(config[section][key])
        if value < minimum or (maximum is not None and value > maximum):
            raise ValueError(f"{section}.{key} is outside its allowed range")
        return value

    number("app", "poll_interval_seconds", 1)
    number("app", "request_timeout_seconds", 1)
    display_top_n = config["app"].get("display_top_n", 10)
    try:
        display_number = float(display_top_n)
    except (TypeError, ValueError) as exc:
        raise ValueError("app.display_top_n must be an integer from 1 to 100") from exc
    if isinstance(display_top_n, bool) or not math.isfinite(display_number) or not display_number.is_integer() or not 1 <= int(display_number) <= 100:
        raise ValueError("app.display_top_n must be an integer from 1 to 100")
    number("market", "tax_rate", 0, 0.10)
    number("market", "principal", 1)
    max_capital = config["market"]["max_capital_per_item"]
    if max_capital is not None:
        number("market", "max_capital_per_item", 1)
        if max_capital < config["market"]["principal"]:
            raise ValueError("market.max_capital_per_item must be >= market.principal")
    number("market", "min_volume_24h", 0)
    number("market", "min_net_profit_per_unit", 0)
    number("market", "min_flip_roi_pct", 0, 1)
    number("market", "min_roi_pct", 0, 10)
    number("market", "max_spread_pct", 0, 10)
    number("market", "min_score", 0, 100)
    number("decisions", "medium_confidence", 0, 1)
    number("decisions", "high_confidence", 0, 1)
    if config["decisions"]["medium_confidence"] > config["decisions"]["high_confidence"]:
        raise ValueError("decisions.medium_confidence must be <= high_confidence")
    if config["decisions"]["provider"] not in ("jev", "laya_http", "laya_local", "disabled"):
        raise ValueError("unsupported decisions.provider")
    if int(config["decisions"].get("concurrency", 1)) < 1:
        raise ValueError("decisions.concurrency must be at least 1")
    if float(config["decisions"].get("max_items_per_tick", 0)) < 0:
        raise ValueError("decisions.max_items_per_tick must be at least 0")
    multipliers = config["scoring"]["hourly_activity_multipliers"]
    if not isinstance(multipliers, list) or len(multipliers) != 24 or any(float(value) <= 0 for value in multipliers):
        raise ValueError("scoring.hourly_activity_multipliers must contain 24 positive values")
    for section, key in (("source", "bazaar_url"), ("source", "election_url")):
        if not str(config[section][key]).startswith(("http://", "https://")):
            raise ValueError(f"{section}.{key} must be http(s)")
    if config["history"]["external_adapter"] not in ("coflnet", "csv", "off"):
        raise ValueError("history.external_adapter must be coflnet, csv, or off")
    if config["discord"].get("enabled") and not str(config["discord"].get("webhook_url") or "").startswith(("http://", "https://")):
        raise ValueError("discord.webhook_url must be http(s) when Discord is enabled")


def normalize_config_updates(config: dict[str, Any], updates: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(updates, dict):
        raise ValueError("config update must be an object")
    candidate = deepcopy(config)
    normalized: dict[str, dict[str, Any]] = {}
    for section, values in updates.items():
        if section == "baskets":
            normalized["baskets"] = _normalize_basket_updates(config, values)
            for name, spec in normalized["baskets"].items():
                basket = candidate.setdefault("baskets", {}).setdefault(name, {})
                basket["market"] = {**(basket.get("market") or {}), **spec["market"]}
            continue
        if section not in EDITABLE_CONFIG_SPEC:
            raise ValueError(f"config section is not editable: {section}")
        if not isinstance(values, dict):
            raise ValueError(f"config section must be an object: {section}")
        allowed = EDITABLE_CONFIG_SPEC[section]
        unknown = set(values) - set(allowed)
        if unknown:
            raise ValueError(f"config fields are not editable: {section}.{sorted(unknown)[0]}")
        normalized[section] = {}
        for key, value in values.items():
            minimum, maximum, integer, nullable = allowed[key]
            if value is None and nullable:
                number = None
            else:
                if isinstance(value, bool):
                    raise ValueError(f"{section}.{key} must be a number")
                try:
                    number = float(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{section}.{key} must be a number") from exc
                if not math.isfinite(number):
                    raise ValueError(f"{section}.{key} must be finite")
                if integer and not number.is_integer():
                    raise ValueError(f"{section}.{key} must be an integer")
                if number < minimum or (maximum is not None and number > maximum):
                    raise ValueError(f"{section}.{key} is outside its allowed range")
                if integer:
                    number = int(number)
            candidate[section][key] = number
            normalized[section][key] = number
    _validate_config(candidate)
    return normalized


def _normalize_basket_updates(config: dict[str, Any], values: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """Validate per-basket edits and return them in the shape config.yaml stores them."""
    if not isinstance(values, dict):
        raise ValueError("config section must be an object: baskets")
    baskets = config.get("baskets") or {}
    normalized: dict[str, dict[str, dict[str, Any]]] = {}
    for name, spec in values.items():
        if name not in baskets:
            raise ValueError(f"unknown basket: {name}")
        if not isinstance(spec, dict):
            raise ValueError(f"basket config must be an object: {name}")
        unknown = set(spec) - set(EDITABLE_BASKET_FIELDS)
        if unknown:
            raise ValueError(f"config fields are not editable: baskets.{name}.{sorted(unknown)[0]}")
        normalized[name] = {"market": {}}
        for key, value in spec.items():
            minimum, maximum, integer, nullable = EDITABLE_BASKET_FIELDS[key]
            if isinstance(value, bool):
                raise ValueError(f"baskets.{name}.{key} must be a number")
            try:
                number = float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"baskets.{name}.{key} must be a number") from exc
            if not math.isfinite(number) or number < minimum or (maximum is not None and number > maximum):
                raise ValueError(f"baskets.{name}.{key} is outside its allowed range")
            normalized[name]["market"][key] = int(number) if integer else number
    return normalized


def _split_yaml_comment(text: str) -> tuple[str, str]:
    quote = ""
    escaped = False
    for index, char in enumerate(text):
        if quote:
            if quote == '"' and escaped:
                escaped = False
            elif quote == '"' and char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or text[index - 1].isspace()):
            return text[:index], text[index:]
    return text, ""


def _replace_yaml_scalar(line: str, value: Any) -> str:
    content = line.rstrip("\r\n")
    ending = line[len(content):]
    match = re.match(r"^(\s*[A-Za-z_][A-Za-z0-9_]*:\s*)(.*)$", content)
    if match is None:
        raise ValueError("could not locate editable config scalar")
    prefix, remainder = match.groups()
    before_comment, comment = _split_yaml_comment(remainder)
    value_text = before_comment.rstrip()
    trailing = before_comment[len(value_text):]
    if re.fullmatch(r"[-+]?\d+", value_text) and isinstance(value, (int, float)) and not isinstance(value, bool) and float(value).is_integer():
        scalar = str(int(value))
    else:
        scalar = yaml.safe_dump(value, default_flow_style=True).splitlines()[0]
    if comment and not trailing:
        trailing = " "
    return f"{prefix}{scalar}{trailing}{comment}{ending}"


def _flatten_updates(updates: dict[str, Any], prefix: tuple[str, ...] = ()):
    for key, value in updates.items():
        path = prefix + (str(key),)
        if isinstance(value, dict):
            yield from _flatten_updates(value, path)
        else:
            yield path, value


def _lookup(raw: Any, path: tuple[str, ...]) -> tuple[bool, Any]:
    node = raw
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return False, None
        node = node[key]
    return True, node


def _apply_config_updates(target: dict[str, Any], updates: dict[str, Any]) -> None:
    """Merge nested edits (basket overrides included) into the live config."""
    for key, value in updates.items():
        current = target.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            _apply_config_updates(current, value)
        else:
            target[key] = value


# Replace scalar tokens in place so comments, spacing, and line endings survive.
def save_config_updates(path: str | Path, updates: dict[str, dict[str, Any]]) -> None:
    config_path = Path(path)
    text = config_path.read_bytes().decode("utf-8")
    raw = yaml.safe_load(text)
    if not isinstance(raw, dict):
        raise ValueError("config.yaml must contain an object")
    targets = dict(_flatten_updates(updates))
    found: set[tuple[str, ...]] = set()
    output: list[str] = []
    # Indentation stack, so `market:` at the top level and `market:` inside a basket resolve to
    # different paths and a scalar edit can never land on the wrong section.
    stack: list[tuple[int, str]] = []
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        stripped = content.strip()
        key_match = re.match(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*):", content)
        if key_match and stripped and not stripped.startswith("#") and not stripped.startswith("- "):
            indent = len(key_match.group(1))
            while stack and stack[-1][0] >= indent:
                stack.pop()
            target = tuple(name for _, name in stack) + (key_match.group(2),)
            if target in targets:
                exists, current = _lookup(raw, target)
                if not exists or current != targets[target]:
                    line = _replace_yaml_scalar(line, targets[target])
                found.add(target)
            stack.append((indent, key_match.group(2)))
        output.append(line)
    missing = set(targets) - found
    if missing:
        raise ValueError("could not find config field: " + ".".join(sorted(missing)[0]))
    temporary = config_path.with_name(config_path.name + ".tmp")
    temporary.write_bytes("".join(output).encode("utf-8"))
    temporary.replace(config_path)


def load_tracked(path: str | Path) -> set[str]:
    """Items the user pinned to keep an eye on -- ids only, no order details."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise ValueError("tracked list must be a list or an object with an items list")
    tracked: set[str] = set()
    for entry in entries:
        item_id = str(entry.get("item_id") if isinstance(entry, dict) else entry or "").strip()
        if item_id:
            tracked.add(item_id)
    return tracked


def save_tracked(path: str | Path, tracked: set[str]) -> None:
    target = Path(path)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(sorted(tracked), indent=2) + "\n", encoding="utf-8")
    temporary.replace(target)


def load_overrides(path: str | Path) -> dict[str, Any]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("overrides.json must contain an object")
    if not isinstance(raw.get("items", {}), dict) or not isinstance(raw.get("patches", []), list):
        raise ValueError("overrides items must be an object and patches must be a list")
    if not isinstance(raw.get("mayors", {}), dict) or not isinstance(raw.get("category_multipliers", {}), dict):
        raise ValueError("overrides mayors and category_multipliers must be objects")
    return raw


def _mtime(path: str | Path) -> int:
    try:
        return Path(path).stat().st_mtime_ns
    except FileNotFoundError:
        return -1


class BazaarApp:
    def __init__(self, config: dict[str, Any], *, dashboard_enabled: bool = True, web_dashboard_enabled: bool = False):
        self.config = config
        self.overrides = load_overrides(config["paths"]["overrides"])
        self.watchlist = load_watchlist(config["paths"]["watchlist"])
        self.tracked = load_tracked(config["paths"]["tracked"])
        self.engine = ScoreEngine(config)
        self.repo = HistoryRepository(config)
        self.client = BazaarClient(config)
        self.mayor_provider = MayorProvider(self.client, config, self.overrides)
        self.decision_client = DecisionClient(config)
        self.notifier = DiscordNotifier(config)
        self.watcher = OutbidWatcher(config, self.notifier)
        self.dashboard = Dashboard(config) if dashboard_enabled else None
        self.web_dashboard = WebDashboard(config, self) if web_dashboard_enabled else None
        self._config_lock = asyncio.Lock()
        self._poll_lock = asyncio.Lock()
        self.external_adapter: CoflnetHistoryAdapter | CsvHistoryAdapter | None = None
        self.external_cache: dict[str, pd.DataFrame] = {}
        self.last_external_refresh = 0.0
        self.last_prune = 0.0
        self.last_snapshot: BazaarSnapshot | None = None
        self.last_scores: list[FlipScore] = []
        self.last_error: str | None = None
        self._override_mtime = _mtime(config["paths"]["overrides"])
        self._watchlist_mtime = _mtime(config["paths"]["watchlist"])
        self._tracked_mtime = _mtime(config["paths"]["tracked"])

    async def __aenter__(self) -> BazaarApp:
        try:
            await self.client.__aenter__()
            await self.mayor_provider.refresh(force=True)
            await self.decision_client.start()
            await self.notifier.start()
            adapter_name = self.config["history"]["external_adapter"]
            if adapter_name == "coflnet":
                self.external_adapter = CoflnetHistoryAdapter(self.config)
                await self.external_adapter.__aenter__()
            elif adapter_name == "csv":
                self.external_adapter = CsvHistoryAdapter(self.config["history"]["csv_export_path"])
            if self.dashboard is not None:
                self.dashboard.start()
            if self.web_dashboard is not None:
                await self.web_dashboard.start()
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        if self.web_dashboard is not None:
            await self.web_dashboard.stop()
        if self.dashboard is not None:
            self.dashboard.stop()
        await self.notifier.close()
        await self.decision_client.close()
        if isinstance(self.external_adapter, CoflnetHistoryAdapter):
            await self.external_adapter.__aexit__()
        await self.client.__aexit__()

    async def update_config(self, updates: Any) -> dict[str, dict[str, Any]]:
        async with self._poll_lock:
            async with self._config_lock:
                normalized = normalize_config_updates(self.config, updates)
                save_config_updates(self.config["_config_path"], normalized)
                _apply_config_updates(self.config, normalized)
                self.engine = ScoreEngine(self.config)
                return normalized

    async def _reload_files(self) -> None:
        override_mtime = _mtime(self.config["paths"]["overrides"])
        if override_mtime != self._override_mtime:
            self._override_mtime = override_mtime
            try:
                self.overrides = load_overrides(self.config["paths"]["overrides"])
                self.mayor_provider.active_override = list(self.config["mayors"].get("active_override") or self.overrides.get("mayors", {}).get("active") or [])
                self.mayor_provider.upcoming_override = list(self.config["mayors"].get("upcoming_override") or self.overrides.get("mayors", {}).get("upcoming") or [])
                await self.mayor_provider.refresh(force=True)
                logger.info("Reloaded overrides")
            except Exception as exc:
                logger.error("Override reload failed (%s); keeping previous file", type(exc).__name__)
        watchlist_mtime = _mtime(self.config["paths"]["watchlist"])
        if watchlist_mtime != self._watchlist_mtime:
            self._watchlist_mtime = watchlist_mtime
            try:
                self.watchlist = load_watchlist(self.config["paths"]["watchlist"])
                logger.info("Reloaded watchlist")
            except Exception as exc:
                logger.error("Watchlist reload failed (%s); keeping previous file", type(exc).__name__)
        tracked_mtime = _mtime(self.config["paths"]["tracked"])
        if tracked_mtime != self._tracked_mtime:
            self._tracked_mtime = tracked_mtime
            try:
                self.tracked = load_tracked(self.config["paths"]["tracked"])
                logger.info("Reloaded tracked items")
            except Exception as exc:
                logger.error("Tracked reload failed (%s); keeping previous list", type(exc).__name__)

    async def set_tracked(self, item_id: str, tracked: bool | None = None) -> set[str]:
        """Pin or unpin an item; a missing flag toggles it and the file is rewritten."""
        item_id = str(item_id or "").strip()
        if not item_id:
            raise ValueError("item_id is required")
        async with self._config_lock:
            if tracked is None:
                tracked = item_id not in self.tracked
            if tracked:
                self.tracked.add(item_id)
            else:
                self.tracked.discard(item_id)
            save_tracked(self.config["paths"]["tracked"], self.tracked)
            self._tracked_mtime = _mtime(self.config["paths"]["tracked"])
            return set(self.tracked)

    async def _refresh_external_history(self, candidate_ids: list[str]) -> None:
        if self.external_adapter is None:
            return
        interval = self.config["history"]["external_refresh_minutes"] * 60
        if time.monotonic() - self.last_external_refresh < interval:
            return
        watchlist_ids = {item.item_id for item in self.watchlist if item.enabled}
        limit = self.config["history"]["external_max_items"]
        selected = list(dict.fromkeys([*sorted(watchlist_ids), *candidate_ids]))[:limit]
        for item_id in selected:
            try:
                self.external_cache[item_id] = await self.external_adapter.fetch(item_id, self.config["history"]["lookback_hours"])
            except Exception as exc:
                logger.warning("External history failed for %s (%s)", item_id, type(exc).__name__)
        self.last_external_refresh = time.monotonic()

    async def poll_once(self) -> tuple[BazaarSnapshot, list[FlipScore], list[Any]]:
        async with self._poll_lock:
            return await self._poll_once()

    async def _poll_once(self) -> tuple[BazaarSnapshot, list[FlipScore], list[Any]]:
        await self._reload_files()
        snapshot = await self.client.fetch_bazaar()
        now = datetime.now(timezone.utc)
        source_age = (now.timestamp() * 1000 - snapshot.source_ts_ms) / 1000
        if source_age > self.config["app"]["max_snapshot_age_seconds"]:
            raise ValueError(f"stale Hypixel snapshot ({source_age:.0f}s old)")
        latest = await self.repo.latest_source_ts()
        if snapshot.source_ts_ms > latest:
            await self.repo.record(snapshot)
        await self.mayor_provider.refresh()
        candidate_ids = self.engine.candidate_ids(snapshot)
        watchlist_ids = {item.item_id for item in self.watchlist if item.enabled}
        candidate_ids = list(dict.fromkeys([*candidate_ids, *sorted(watchlist_ids.intersection(snapshot.products))]))
        # Warm external history for the previous poll's best items, not the alphabetical first.
        ranked_ids = [
            score.item_id
            for score in sorted(self.last_scores, key=lambda score: score.score, reverse=True)
            if score.eligible and score.item_id in snapshot.products
        ]
        await self._refresh_external_history([*ranked_ids, *candidate_ids])
        local_history = await self.repo.frame(None, self.config["history"]["lookback_hours"])
        external_frames = [frame for item_id, frame in self.external_cache.items() if item_id in candidate_ids and not frame.empty]
        history = merge_history(local_history, pd.concat(external_frames, ignore_index=True, sort=False) if external_frames else pd.DataFrame())
        # Scoring is pure CPU work over the whole market and long enough to stall the event
        # loop, which would freeze the web dashboard mid-poll. Run it on a worker thread.
        scores_by_basket = await asyncio.to_thread(
            self.engine.rank_all,
            snapshot,
            history,
            self.overrides,
            self.mayor_provider.state,
            candidate_ids,
            now,
        )
        scores = scores_by_basket[self.engine.default_basket]
        score_map: dict[str, FlipScore] = {}
        for basket_scores in scores_by_basket.values():
            for score in basket_scores:
                score_map.setdefault(score.item_id, score)
        patch_ids = {score.item_id for basket_scores in scores_by_basket.values() for score in basket_scores if score.patch_flagged}
        decision_ids: list[str] = []
        seen_ids: set[str] = set()
        for basket_scores in scores_by_basket.values():
            for item_id in self.engine.decision_candidates(
                basket_scores,
                watchlist_ids,
                patch_ids,
                self.config["decisions"]["max_items_per_tick"],
            ):
                if item_id not in seen_ids:
                    seen_ids.add(item_id)
                    decision_ids.append(item_id)
        contexts = [
            {
                "item_id": item_id,
                "product": snapshot.products[item_id],
                "metrics": score_map[item_id].metrics,
                "rules": self.engine.rules_for(item_id, self.overrides, now),
                "mayor_state": self.mayor_provider.state,
                "now": now,
            }
            for item_id in decision_ids
            if item_id in score_map
        ]
        decisions = await self.decision_client.evaluate_many(contexts)
        for basket_scores in scores_by_basket.values():
            self.engine.apply_decisions(basket_scores, decisions)
        alerts = await self.watcher.process(snapshot, self._alert_scores(scores_by_basket), self.watchlist, now)
        if time.monotonic() - self.last_prune >= 21600:
            await self.repo.prune()
            self.last_prune = time.monotonic()
        self.last_snapshot = snapshot
        self.last_scores = scores
        self.last_error = None
        decision_status = "off/deterministic" if not self.decision_client.enabled else self.decision_client.provider
        if self.dashboard is not None:
            self.dashboard.update(snapshot, scores, self.mayor_provider.state, decision_status, len(history), alerts, baskets=scores_by_basket, tracked=self.tracked)
        elif self.web_dashboard is None and self.config["app"]["log_level"].upper() != "DEBUG":
            for name, basket_scores in scores_by_basket.items():
                for side in ("BUY", "SELL"):
                    top = self.engine.top(basket_scores, side, 3, float(self.engine.market["min_score"]))
                    logger.info(
                        "%s %s top: %s",
                        name,
                        side,
                        ", ".join(f"{score.item_id}={score.score:.1f}" for score in top) or "none",
                    )
        if self.web_dashboard is not None:
            self.web_dashboard.update(snapshot, scores, self.mayor_provider.state, decision_status, len(history), alerts, baskets=scores_by_basket, tracked=self.tracked)
        return snapshot, scores, alerts

    def _alert_scores(self, scores_by_basket: dict[str, list[FlipScore]]) -> list[FlipScore]:
        """One entry per (item, side) for the watcher, preferring a board where it is eligible."""
        merged: dict[tuple[str, str], FlipScore] = {}
        for basket_scores in scores_by_basket.values():
            for score in basket_scores:
                key = (score.item_id, score.side)
                current = merged.get(key)
                if current is None or (not current.eligible and score.eligible):
                    merged[key] = score
        return list(merged.values())

    async def run(self, stop_event: asyncio.Event, *, once: bool = False, export_csv: str | Path | None = None) -> None:
        if once:
            await self.poll_once()
            if export_csv:
                count = await self.repo.export_csv(export_csv)
                logger.info("Exported %s history rows to %s", count, export_csv)
            return
        while not stop_event.is_set():
            started = time.monotonic()
            try:
                await self.poll_once()
            except Exception as exc:
                self.last_error = type(exc).__name__
                logger.exception("Poll failed: %s", self.last_error)
                if self.dashboard is not None and self.last_snapshot is not None:
                    self.dashboard.update(
                        self.last_snapshot,
                        self.last_scores,
                        self.mayor_provider.state,
                        "off/deterministic" if not self.decision_client.enabled else self.decision_client.provider,
                        0,
                        [],
                        self.last_error,
                    )
                if self.web_dashboard is not None:
                    if self.last_snapshot is not None:
                        self.web_dashboard.update(
                            self.last_snapshot,
                            self.last_scores,
                            self.mayor_provider.state,
                            "off/deterministic" if not self.decision_client.enabled else self.decision_client.provider,
                            0,
                            [],
                            self.last_error,
                        )
                    else:
                        self.web_dashboard.set_error(self.last_error)
            # Keep the configured cadence even when a poll overruns; the old trailing sleep
            # made the real interval poll_duration + interval and the ETA learned that number.
            delay = max(0.0, float(self.config["app"]["poll_interval_seconds"]) - (time.monotonic() - started))
            if delay <= 0:
                continue
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    def stop(*_: object) -> None:
        stop_event.set()

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(signum, stop)
        except (NotImplementedError, ValueError):
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic Hypixel SkyBlock Bazaar flipping and market analysis engine")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--once", action="store_true", help="Run one poll, render results, and exit")
    parser.add_argument("--export-csv", metavar="PATH", help="Export rolling history to CSV and exit")
    parser.add_argument("--no-dashboard", action="store_true", help="Disable Rich live dashboard")
    parser.add_argument(
        "--web-dashboard",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Serve the local web dashboard at http://127.0.0.1:8080",
    )
    parser.add_argument("--log-level", default=None, help="Override logging level")
    return parser


async def _async_main(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    log_level = args.log_level or config["app"]["log_level"]
    logging.basicConfig(level=getattr(logging, str(log_level).upper(), logging.INFO), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stop_event = asyncio.Event()
    _install_signal_handlers(stop_event)
    web_dashboard_enabled = args.web_dashboard and not args.once and not args.export_csv
    dashboard_enabled = not args.no_dashboard and not web_dashboard_enabled
    async with BazaarApp(
        config,
        dashboard_enabled=dashboard_enabled,
        web_dashboard_enabled=web_dashboard_enabled,
    ) as app:
        await app.run(stop_event, once=args.once or bool(args.export_csv), export_csv=args.export_csv)
    return 0


def main() -> int:
    args = build_parser().parse_args()
    try:
        return asyncio.run(_async_main(args))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logger.error("Fatal error: %s: %s", type(exc).__name__, exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
