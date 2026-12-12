from __future__ import annotations

import pandas as pd
import pytest

from data_ingestor import (
    CoflnetHistoryAdapter,
    CsvHistoryAdapter,
    HistoryRepository,
    depth_within,
    parse_bazaar_payload,
)


def test_parse_normalizes_hypixel_inverted_buy_sell_fields(raw_payload):
    snapshot = parse_bazaar_payload(raw_payload)
    product = snapshot.products["TEST_ITEM"]

    assert product.best_bid == 100.0
    assert product.best_ask == 110.0
    assert product.buy_price == 100.0
    assert product.sell_price == 110.0
    assert product.buy_volume == 2000
    assert product.sell_volume == 1000
    assert product.buy_moving_week == 3360.0
    assert product.sell_moving_week == 1680.0
    assert product.buy_orders == 10
    assert product.sell_orders == 20
    assert [level.price for level in product.buy_summary] == [100.0, 99.0]
    assert [level.price for level in product.sell_summary] == [110.0, 112.0]


def test_depth_within_uses_correct_side_and_inclusive_boundary(make_product):
    product = make_product()

    assert depth_within(product.buy_summary, 100.0, 0.01, buy=True) == (1500, 15)
    assert depth_within(product.sell_summary, 110.0, 0.01, buy=False) == (1500, 15)


@pytest.mark.asyncio
async def test_coflnet_history_is_normalized_to_bid_ask(config, monkeypatch):
    config["history"]["external_request_delay_seconds"] = 0
    adapter = CoflnetHistoryAdapter(config)
    adapter._session = object()

    async def fake_get_json(url, params):
        return [
            {
                "timestamp": "2026-12-10T03:35:36.829",
                "buy": 3.2,
                "sell": 0.5,
                "buyVolume": 5405339,
                "sellVolume": 852773,
                "buyMovingWeek": 3588699,
                "sellMovingWeek": 91443353,
            }
        ]

    monkeypatch.setattr(adapter, "_get_json", fake_get_json)
    frame = await adapter.fetch("WHEAT", 24)

    row = frame.iloc[0]
    assert row["best_bid"] == 0.5
    assert row["best_ask"] == 3.2
    assert row["buy_price"] == 0.5
    assert row["sell_price"] == 3.2
    assert row["buy_listed"] == 852773
    assert row["sell_listed"] == 5405339
    assert row["buy_moving_week"] == 91443353
    assert row["sell_moving_week"] == 3588699


@pytest.mark.asyncio
async def test_history_deduplicates_records_and_exports_csv(config, make_product, make_snapshot, tmp_path):
    repo = HistoryRepository(config)
    snapshot = make_snapshot({"TEST_ITEM": make_product()})

    assert await repo.record(snapshot) == 1
    assert await repo.record(snapshot) == 0
    assert await repo.latest_source_ts() == snapshot.source_ts_ms

    frame = await repo.frame(["TEST_ITEM"], 72)
    assert len(frame) == 1
    assert frame.iloc[0]["best_bid"] == 100.0
    assert frame.iloc[0]["best_ask"] == 110.0

    export_path = tmp_path / "export" / "history.csv"
    assert await repo.export_csv(export_path) == 1
    adapter = CsvHistoryAdapter(export_path)
    exported = await adapter.fetch("TEST_ITEM", 72)
    assert len(exported) == 1
    assert exported.iloc[0]["best_bid"] == 100.0
    assert exported.iloc[0]["best_ask"] == 110.0
    assert pd.notna(exported.iloc[0]["ts"])


@pytest.mark.asyncio
async def test_history_frame_cache_reads_only_new_rows(config, make_product, make_snapshot):
    repo = HistoryRepository(config)
    first = make_snapshot({"TEST_ITEM": make_product()})
    assert await repo.record(first) == 1
    assert len(await repo.frame(["TEST_ITEM"], 72)) == 1

    second = make_snapshot({"TEST_ITEM": make_product()}, source_ts_ms=first.source_ts_ms + 60_000)
    assert await repo.record(second) == 1
    frame = await repo.frame(None, 72)

    assert sorted(frame["source_ts_ms"]) == [first.source_ts_ms, second.source_ts_ms]
    assert len(await repo.frame(["OTHER_ITEM"], 72)) == 0
