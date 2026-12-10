# In-game alerts (minescript)

`bazaar_alerts.py` pushes the screener's outbid / undercut alerts into Minecraft
chat, so you do not have to watch a browser while flipping.

## Requirements

1. The screener running locally — `start_all.cmd` — which serves
   `http://127.0.0.1:8080/api/state`.
2. [minescript](https://minescript.net) installed for your Fabric version
   (already present at `%APPDATA%\.minecraft\mods\minescript-fabric-*.jar`).

## Install

Copy `bazaar_alerts.py` into `%APPDATA%\.minecraft\minescript\`, then in-game:

```
\py bazaar_alerts.py
```

Stop it with `!bazaar stop` or `\killjob`.

## Alerts only cover your watchlist

The screener only reports outbid/undercut events for orders listed in
`watchlist.json` — it cannot see your Hypixel orders on its own. Each entry is
one order:

```json
[
  { "item_id": "ENCHANTED_HONEYCOMB", "side": "BUY",  "price": 15980.0, "quantity": 16, "enabled": true },
  { "item_id": "ENCHANTED_HONEYCOMB", "side": "SELL", "price": 14500.0, "quantity": 16, "enabled": true }
]
```

`item_id` is the Bazaar product id (the same one the dashboard shows). For a
`BUY` order you are outbid when the best buy order climbs above your price; for
a `SELL` order, when the best sell offer drops below it. `discord.price_tolerance`
in `config.yaml` sets how much movement counts as an event, and
`discord.cooldown_seconds` how often the same order can alert.

## Chat commands

| command | effect |
|---|---|
| `!bazaar` | all three boards at a glance (tracked items are marked `*`) |
| `!bazaar fast` / `medium` / `long` | top picks for one board |
| `!bazaar tracked` | the items you starred in the dashboard |
| `!bazaar alerts` | alerts seen this session |
| `!bazaar stop` | stop the script |

These are intercepted client-side, so nothing is sent to Hypixel.

## Tracked items

Starring an item in the dashboard writes its id to `tracked.json` at the repo
root. Tracked items show in a **Tracked** strip above the table regardless of
whether they are eligible, get a `★` in the terminal dashboard, and are marked
with `*` in the in-game board summaries. They are separate from the order
watchlist above: tracking is just for keeping an eye on things.

