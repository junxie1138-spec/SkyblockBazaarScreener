from __future__ import annotations

import time

import pytest

from data_ingestor import OrderLevel
from discord_watcher import DiscordNotifier, OutbidWatcher, WatchItem


class FailingNotifier:
    enabled = True

    async def send(self, alert):
        return False


@pytest.mark.asyncio
async def test_failed_delivery_retries_instead_of_waiting_out_the_cooldown(config, make_product, make_snapshot):
    product = make_product(
        buy_summary=(
            OrderLevel(101.0, 500, 5),
            OrderLevel(99.0, 300, 3),
        )
    )
    watcher = OutbidWatcher(config, FailingNotifier())
    item = WatchItem(product.product_id, "BUY", 99.0, 10)
    snapshot = make_snapshot({product.product_id: product})

    assert len(await watcher.process(snapshot, [], [item])) == 1
    assert watcher.state[(product.product_id, "BUY")].last_sent == 0.0
    assert len(await watcher.process(snapshot, [], [item])) == 1


def test_buy_outbid_alert_includes_depth_at_users_price(config, make_product, make_snapshot):
    product = make_product(
        buy_summary=(
            OrderLevel(101.0, 500, 5),
            OrderLevel(99.0, 300, 3),
            OrderLevel(98.0, 1000, 10),
        )
    )
    watcher = OutbidWatcher(config, DiscordNotifier(config))
    item = WatchItem(product.product_id, "BUY", 99.0, 10)

    alerts = watcher.detect(make_snapshot({product.product_id: product}), [], [item])

    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.kind == "OUTBID"
    assert alert.new_best_price == 101.0
    assert alert.coin_delta_per_unit == 2.0
    assert alert.coin_delta_total == 20.0
    assert alert.top_amount == 500
    assert alert.level_amount == 300
    assert alert.level_orders == 3


def test_sell_undercut_alert_includes_depth_at_users_price(config, make_product, make_snapshot):
    product = make_product(
        sell_summary=(
            OrderLevel(109.0, 500, 5),
            OrderLevel(111.0, 400, 4),
            OrderLevel(112.0, 1000, 10),
        )
    )
    watcher = OutbidWatcher(config, DiscordNotifier(config))
    item = WatchItem(product.product_id, "SELL", 111.0, 10)

    alerts = watcher.detect(make_snapshot({product.product_id: product}), [], [item])

    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.kind == "UNDERCUT"
    assert alert.new_best_price == 109.0
    assert alert.coin_delta_per_unit == 2.0
    assert alert.coin_delta_total == 20.0
    assert alert.top_amount == 500
    assert alert.level_amount == 400
    assert alert.level_orders == 4


def test_watchlist_cooldown_suppresses_repeat_alert(config, make_product, make_snapshot):
    product = make_product(
        buy_summary=(
            OrderLevel(101.0, 500, 5),
            OrderLevel(99.0, 300, 3),
        )
    )
    watcher = OutbidWatcher(config, DiscordNotifier(config))
    item = WatchItem(product.product_id, "BUY", 99.0, 10)
    snapshot = make_snapshot({product.product_id: product})

    assert len(watcher.detect(snapshot, [], [item])) == 1
    watcher.state[(product.product_id, "BUY")].last_sent = time.monotonic() + 1000
    assert watcher.detect(snapshot, [], [item]) == []
