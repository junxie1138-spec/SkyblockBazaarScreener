from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import pytest

from data_ingestor import BazaarSnapshot, OrderLevel, ProductSnapshot
from main import load_config


@pytest.fixture
def config(tmp_path):
    loaded = load_config(Path(__file__).parents[1] / "config.yaml")
    loaded = deepcopy(loaded)
    loaded["history"]["database_path"] = str(tmp_path / "history.sqlite")
    loaded["history"]["csv_export_path"] = str(tmp_path / "history.csv")
    loaded["history"]["external_adapter"] = "off"
    loaded["market"]["min_net_profit_per_flip"] = 50.0
    loaded["market"]["min_score"] = 0.0
    loaded["mayors"]["auto_refresh"] = False
    loaded["decisions"]["enabled"] = False
    return loaded


@pytest.fixture
def make_product():
    def factory(**changes):
        values = {
            "product_id": "TEST_ITEM",
            "buy_summary": (
                OrderLevel(100.0, 500, 5),
                OrderLevel(99.5, 1000, 10),
                OrderLevel(95.0, 2000, 20),
            ),
            "sell_summary": (
                OrderLevel(110.0, 500, 5),
                OrderLevel(111.0, 1000, 10),
                OrderLevel(115.0, 2000, 20),
            ),
            "buy_price": 100.0,
            "sell_price": 110.0,
            "buy_volume": 3500,
            "sell_volume": 3500,
            "buy_moving_week": 16800.0,
            "sell_moving_week": 8400.0,
            "buy_orders": 35,
            "sell_orders": 35,
        }
        values.update(changes)
        return ProductSnapshot(**values)

    return factory


@pytest.fixture
def make_snapshot():
    def factory(products, source_ts_ms=1_796_874_576_790):
        return BazaarSnapshot(
            source_ts_ms=source_ts_ms,
            fetched_at=datetime.now(timezone.utc),
            products=products,
        )

    return factory


@pytest.fixture
def raw_payload():
    return {
        "success": True,
        "lastUpdated": 1_796_874_576_790,
        "products": {
            "TEST_ITEM": {
                "quick_status": {
                    "buyPrice": 110.0,
                    "sellPrice": 100.0,
                    "buyVolume": 1000,
                    "sellVolume": 2000,
                    "buyMovingWeek": 1680.0,
                    "sellMovingWeek": 3360.0,
                    "buyOrders": 20,
                    "sellOrders": 10,
                },
                "buy_summary": [
                    {"pricePerUnit": 112.0, "amount": 100, "orders": 2},
                    {"pricePerUnit": 110.0, "amount": 900, "orders": 18},
                ],
                "sell_summary": [
                    {"pricePerUnit": 99.0, "amount": 800, "orders": 8},
                    {"pricePerUnit": 100.0, "amount": 1200, "orders": 2},
                ],
            }
        },
    }
