from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from main import BazaarApp, _validate_config, load_config, load_tracked, normalize_config_updates, save_config_updates, save_tracked


def test_config_loads_and_resolves_paths(config):
    assert config["source"]["bazaar_url"].startswith("https://")
    assert config["history"]["database_path"].endswith("history.sqlite")
    assert config["market"]["max_capital_per_item"] is None
    assert config["weights"]["margin"] == 0.22


def test_enabled_discord_requires_webhook_url(config):
    invalid = deepcopy(config)
    invalid["discord"]["enabled"] = True
    invalid["discord"]["webhook_url"] = ""

    with pytest.raises(ValueError, match="discord.webhook_url"):
        _validate_config(invalid)


def test_env_expansion_in_config(tmp_path, monkeypatch):
    raw = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8"))
    raw["source"]["api_key"] = "${TEST_HYPIXEL_KEY:-fallback}"
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setenv("TEST_HYPIXEL_KEY", "secret-for-test")

    loaded = load_config(path)

    assert loaded["source"]["api_key"] == "secret-for-test"
    assert loaded["_config_path"] == str(path.resolve())


@pytest.mark.asyncio
async def test_partial_startup_failure_closes_client(config, monkeypatch):
    app = BazaarApp(config, dashboard_enabled=False)
    opened = False
    closed = False

    async def open_client():
        nonlocal opened
        opened = True

    async def close_client(*_):
        nonlocal closed
        closed = True

    async def refresh_mayor(*_, **__):
        return None

    async def fail_decisions():
        raise RuntimeError("startup failure")

    monkeypatch.setattr(app.client, "__aenter__", open_client)
    monkeypatch.setattr(app.client, "__aexit__", close_client)
    monkeypatch.setattr(app.mayor_provider, "refresh", refresh_mayor)
    monkeypatch.setattr(app.decision_client, "start", fail_decisions)

    with pytest.raises(RuntimeError, match="startup failure"):
        await app.__aenter__()

    assert opened
    assert closed


def test_config_updates_are_allowlisted_and_validated(config):
    original = deepcopy(config)
    weights = dict(config["weights"])
    weights["margin"] += 0.01
    weights["momentum"] -= 0.01

    normalized = normalize_config_updates(
        config,
        {
            "app": {"poll_interval_seconds": 30, "display_top_n": 5},
            "market": {
                "max_capital_per_item": None,
                "min_flip_roi_pct": 0.06,
                "min_score": 65,
            },
            "weights": weights,
        },
    )

    assert normalized["app"]["poll_interval_seconds"] == 30
    assert normalized["market"]["max_capital_per_item"] is None
    assert normalized["market"]["min_score"] == 65
    assert config == original
    with pytest.raises(ValueError, match="not editable"):
        normalize_config_updates(config, {"source": {"api_key": "changed"}})
    with pytest.raises(ValueError, match="not editable"):
        normalize_config_updates(config, {"market": {"tax_rate": 0.02}})
    with pytest.raises(ValueError, match="market.min_score"):
        normalize_config_updates(config, {"market": {"min_score": 101}})
    with pytest.raises(ValueError, match="sum to 1.0"):
        normalize_config_updates(config, {"weights": {"margin": 0.5}})


def test_save_config_updates_preserves_comments_and_formatting(tmp_path):
    path = tmp_path / "config.yaml"
    original = (
        "# Runtime settings\r\n"
        "app:\r\n"
        "  poll_interval_seconds: 20   # keep inline comment\r\n"
        "  display_top_n: 10\r\n"
        "\r\n"
        "source:\r\n"
        '  api_key: "${TEST_HYPIXEL_KEY:-fallback}"  # secret placeholder\r\n'
        "\r\n"
        "market:\r\n"
        "  # Position sizing\r\n"
        "  principal: 8000000\r\n"
        "  max_capital_per_item: 1000000 # removable cap\r\n"
        "  min_flip_roi_pct: 0.05 # profit target\r\n"
        "\r\n"
        "paths:\r\n"
        "  watchlist: watchlist.json\r\n"
    )
    path.write_bytes(original.encode("utf-8"))

    save_config_updates(
        path,
        {
            "app": {"poll_interval_seconds": 45},
            "market": {"max_capital_per_item": None, "min_flip_roi_pct": 0.06},
        },
    )

    expected = (
        original.replace("poll_interval_seconds: 20   ", "poll_interval_seconds: 45   ")
        .replace("max_capital_per_item: 1000000", "max_capital_per_item: null")
        .replace("min_flip_roi_pct: 0.05", "min_flip_roi_pct: 0.06")
    )
    assert path.read_bytes() == expected.encode("utf-8")
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["app"]["poll_interval_seconds"] == 45
    assert saved["market"]["max_capital_per_item"] is None
    assert saved["market"]["min_flip_roi_pct"] == 0.06
    assert saved["source"]["api_key"] == "${TEST_HYPIXEL_KEY:-fallback}"
    assert saved["paths"]["watchlist"] == "watchlist.json"


def test_save_config_updates_rejects_missing_fields(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("app:\n  poll_interval_seconds: 20\n", encoding="utf-8")

    with pytest.raises(ValueError, match="app.display_top_n"):
        save_config_updates(path, {"app": {"poll_interval_seconds": 45, "display_top_n": 5}})


@pytest.mark.asyncio
async def test_running_app_hot_reloads_validated_config(config, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_bytes(b"# Keep this comment\r\n" + Path("config.yaml").read_bytes())
    config["_config_path"] = str(path)
    app = BazaarApp(config, dashboard_enabled=False)

    await app.update_config(
        {
            "app": {"poll_interval_seconds": 35, "display_top_n": 7},
            "market": {"min_flip_roi_pct": 0.075},
        }
    )

    assert app.config["app"]["poll_interval_seconds"] == 35
    assert app.engine.market["min_flip_roi_pct"] == 0.075
    saved_bytes = path.read_bytes()
    saved = yaml.safe_load(saved_bytes)
    assert saved["app"]["display_top_n"] == 7
    assert saved["market"]["min_flip_roi_pct"] == 0.075
    assert b"# Keep this comment" in saved_bytes


@pytest.mark.asyncio
async def test_running_app_edits_one_basket_without_touching_the_others(config, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_bytes(Path("config.yaml").read_bytes())
    config["_config_path"] = str(path)
    app = BazaarApp(config, dashboard_enabled=False)

    await app.update_config({"baskets": {"long": {"principal": 250_000_000}}})

    assert app.config["baskets"]["long"]["market"]["principal"] == 250_000_000
    assert app.config["baskets"]["fast"].get("market", {}).get("principal") is None
    assert app.engine.baskets["long"].market["principal"] == 250_000_000
    assert app.engine.baskets["long"].market["min_volume_24h"] == 300
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["baskets"]["long"]["market"]["principal"] == 250_000_000
    assert saved["baskets"]["medium"]["market"]["principal"] == config["baskets"]["medium"]["market"]["principal"]


def test_tracked_list_round_trips_and_tolerates_objects(tmp_path):
    path = tmp_path / "tracked.json"
    path.write_text('["BOOSTER_COOKIE", {"item_id": "ENCHANTED_HONEYCOMB"}]', encoding="utf-8")

    assert load_tracked(path) == {"BOOSTER_COOKIE", "ENCHANTED_HONEYCOMB"}

    save_tracked(path, {"FIGSTONE", "BOOSTER_COOKIE"})

    assert json.loads(path.read_text(encoding="utf-8")) == ["BOOSTER_COOKIE", "FIGSTONE"]
    assert load_tracked(path) == {"BOOSTER_COOKIE", "FIGSTONE"}


@pytest.mark.asyncio
async def test_tracking_an_item_persists_and_toggles(config, tmp_path):
    path = tmp_path / "tracked.json"
    path.write_text("[]", encoding="utf-8")
    config["paths"]["tracked"] = str(path)
    app = BazaarApp(config, dashboard_enabled=False)

    assert await app.set_tracked("ENCHANTED_HONEYCOMB") == {"ENCHANTED_HONEYCOMB"}
    assert json.loads(path.read_text(encoding="utf-8")) == ["ENCHANTED_HONEYCOMB"]

    assert await app.set_tracked("ENCHANTED_HONEYCOMB", False) == set()
    assert json.loads(path.read_text(encoding="utf-8")) == []


def test_zero_concurrency_and_scoring_targets_are_rejected(config):
    invalid = deepcopy(config)
    invalid["decisions"]["concurrency"] = 0
    with pytest.raises(ValueError, match="decisions.concurrency"):
        _validate_config(invalid)

    invalid = deepcopy(config)
    invalid["scoring"]["target_depth_units"] = 0
    with pytest.raises(ValueError, match="scoring.target_depth_units"):
        _validate_config(invalid)
