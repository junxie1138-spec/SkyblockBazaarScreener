# Skyblock Bazaar Screener

A deterministic Hypixel SkyBlock Bazaar screener for Windows. It polls the public
Bazaar API, scores every product as a flip, and serves a local dashboard with
three holding-horizon boards (**Fast**, **Medium**, **Long**), a Discord
outbid/undercut feed, and an optional in-game chat bridge.

This README is the operator's runbook: how to start it, read it, tune it, and
keep its alerts pointed at the orders you actually have listed.

> The screener only reads public market data. It never logs into Hypixel, places
> orders, or moves coins; you place every order yourself. Not affiliated with
> Hypixel or Mojang.

## Operator instructions

### One-time setup

Install Python 3.11 or newer. Then, from the repository root:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If PowerShell refuses to run the activation script, allow it for the current
shell only:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
```

`start_all.cmd` uses the first `python` on `PATH`. If you keep dependencies in
`.venv`, launch the app from an activated terminal; double-clicking
`start_all.cmd` will use the system Python instead.

### Start and stop

The normal start, without the optional decision model:

```powershell
python main.py --web-dashboard
```

Open <http://127.0.0.1:8080>. Stop with `Ctrl+C` in that console.

The full start, which first launches the local Laya decision server and then
the screener:

```bat
.\start_all.cmd
```

PowerShell does not run programs from the current folder unless you prefix
them with `.\`; in `cmd.exe` the plain `start_all.cmd` also works. You can also
double-click the file in Explorer.

`start_all.cmd` waits up to 60 seconds for Laya on <http://127.0.0.1:8000> and
needs the `.venv-laya` environment. If Laya is not installed it opens an error
window and the launcher exits without starting the screener. For a first run,
or if you do not want Laya, use `python main.py --web-dashboard` directly.

`start_all.cmd` opens Laya in its own window. Closing the screener console does
not close Laya; close both windows when you are done.

There is no port setting for the dashboard: it always binds
`127.0.0.1:8080`, and a second copy will fail to start. The server is
localhost-only: requests carrying another Host name are rejected, as are
cross-site requests from other web pages.

### First results

The first poll loads up to 72 hours of stored history into memory, so on a
large database it can take up to about a minute; later polls only read the new
rows and are much faster. On a completely fresh install the first eight polls
(about two to three minutes at the default 20-second interval) leave items
**warming** because the scorer needs baseline history. The status strip shows
`Warming` and a `Full-market ETA` until every tradeable item has enough points.
Rows can still appear during warm-up, but they carry a `baseline_warming`
warning and have not been checked against their own price baseline yet, so wait
for the ETA to reach `Ready` before trusting the scores. The history is stored in
`data/bazaar_history.sqlite`, so a restart with stored history is usually ready
after the first poll.

Products with no order book are not counted as warming or in the ETA, because
they cannot be traded until one side appears.

If the board stays empty after warming, thresholds are too tight. Lower
**Minimum score** first, then **Minimum profit / flip**, and check that you are
looking at the board you meant to tune.

### A session, start to finish

1. Start the screener and open the dashboard. Confirm the top bar says `Live`,
   snapshot age is small, and the decision engine shows what you expect.
2. Pick **Fast**, **Medium**, or **Long** and set that board's **Principal**.
3. Read the top rows and place your orders in game.
4. Add every live order to `watchlist.json` with its real price and quantity.
   The screener cannot see your Hypixel orders; alerts only know what you give
   them.
5. Keep the dashboard open, and use Discord and/or the in-game bridge for
   outbid/undercut alerts.
6. When an alert fires, use the suggested relist price (in game) or recompute
   from the new best price, relist, and update `watchlist.json`.
7. When you are done, stop the screener. Disable or remove watchlist entries
   for orders you no longer have.

## The dashboard

The page refreshes every two seconds; the market poll runs every 20 seconds by
default. The poll is scheduled from the start of the previous one, so a slow
poll shortens the wait instead of pushing the next poll back. Everything is
served from the machine running the screener.

### Status strip

| Field | Meaning |
|---|---|
| Market items | Products in the latest Hypixel snapshot. |
| Eligible now | Items passing filters and scoring on the selected board. |
| Warming | Items with an order book that do not yet have the required baseline points. |
| Full-market ETA | Estimated time until every tradeable item has a baseline. |
| Snapshot age | Age of Hypixel's `lastUpdated` timestamp, counted live. A snapshot older than 120 seconds is rejected and shown as a poll error. |
| Decision engine | The configured provider (`laya_http`, `laya_local`, `jev`, or `off/deterministic`). This is configuration, not a health check. |

`Live` means the last poll succeeded. `Poll error` means the last poll failed;
the page keeps showing the last good results and the error banner names the
failure.

### Boards

Each board is the same market viewed over a different holding horizon:

| Board | Horizon | Default principal |
|---|---|---|
| Fast | minutes | 8,000,000 coins |
| Medium | hours | 30,000,000 coins |
| Long | days | 8,000,000 coins |

The selected board's **Principal** is the budget used to size that board's
recommendations. Change it in the field next to the board tabs; it saves
immediately. Quantity is reduced when book depth or estimated fill time cannot
absorb the whole principal.

### Table columns

| Column | Meaning |
|---|---|
| ★ | Pin the item. Tracked items stay in the **Tracked** strip above the table even when they are not eligible. Stored in `tracked.json`. |
| Item | Display name; warnings such as `liquidity limited` or `wide spread` appear below it (hover for all warnings). |
| Side | Which side of the flip the row is scored for. Each product is scored once for a buy-order entry and once for a sell-offer exit. |
| Score | 0-100 normalized score. Eligibility is separate from the score. |
| Qty | Target units for the full principal, after depth and fill-time limits. |
| Entry | Best bid: the price your buy order would pay. |
| Exit | Best ask: the price your sell offer would receive before the 1.25% Bazaar tax. Net profit already accounts for the tax. |
| Capital | Qty × Entry. |
| Net profit | Profit for the whole sized flip, after tax. |
| ROI | Net profit per unit divided by entry price. |
| Est. fill | Estimated queue/fill time for entry plus exit. |
| Safety | `SAFE`, `WATCH`, or `RISKY`, based on the cushion to the insta-sell/NPC floor and the turnover time. |

The **All / Buy / Sell** buttons filter the table by side; search and column
sorting are client-side. The buy and sell rank lists below the table show the
same board's best entries and exits at a glance.

### Parameters

The **Parameters** panel edits the top-level screening settings. Saving
validates everything, rewrites the matching values in `config.yaml`, and
applies them to the running engine; the change survives a restart. YAML
comments and formatting are preserved.

- **Screening**: minimum score, volume, per-unit profit, ROI, spread, and
  profit-per-flip. The profit-per-flip target is a percentage of the principal,
  so raising the budget also raises the bar.
- **Position sizing**: optional maximum capital per item. Leave **Unlimited
  capital** checked for no per-item cap.
- **Scoring weights**: must total 100%. Use **Normalize to 100%** to fix a
  remainder. These are the top-level weights used by the **Fast** board; the
  **Medium** and **Long** boards keep their own weights in `config.yaml`.
- **Runtime**: poll interval and display limit.

Basket-specific overrides in `config.yaml` still win for that board. Settings
not shown in the panel (filters, scoring targets, mayors, history, Discord,
Laya, paths, tax rate) must be edited in `config.yaml` while the screener is
stopped, then applied by restarting.

The principal field is separate from this form; it edits only the selected
board's principal.

## Alerts

Alerts are for **your live orders**, and the screener only knows about orders
you put in `watchlist.json`. Tracking stars are a watchlist for your eyes, not
for alerts.

### Discord

1. Create a Discord webhook in the channel you want alerts in.
2. Make the webhook URL available to the process and enable Discord in
   `config.yaml`:

   ```powershell
   $env:DISCORD_WEBHOOK_URL = "https://discord.com/api/webhooks/..."
   python main.py --web-dashboard
   ```

   ```yaml
   discord:
     enabled: true
   ```

   Set the variable before the process starts. Use `setx` if you want it to
   persist across terminals, or paste the URL directly into `config.yaml` if
   you keep that file private. If Discord is enabled without a valid webhook
   URL, startup validation fails.

3. Watchlist entries:

   ```json
   [
     { "item_id": "ENCHANTED_HONEYCOMB", "side": "BUY",  "price": 15980.0, "quantity": 16, "enabled": true },
     { "item_id": "ENCHANTED_HONEYCOMB", "side": "SELL", "price": 14500.0, "quantity": 16, "enabled": true }
   ]
   ```

   `item_id` is the Bazaar product id shown in the dashboard. `price` is your
   order's price per unit and `quantity` is its size; both are used in the
   alert's coin-delta fields. `enabled: false` silences an entry without
   deleting it. The file is reloaded when it changes.

4. How detection works:

   - `BUY` means you have a buy order. You are **outbid** when the best buy
     order climbs above your price by more than `discord.price_tolerance`.
   - `SELL` means you have a sell offer. You are **undercut** when the best
     sell offer drops below your price by more than the tolerance.
   - `discord.cooldown_seconds` limits repeats for the same order (default 300
     seconds). `alert_on_tie_depth_change` also alerts when a price ties yours
     and the depth at that price changes.

   Alerts fire only while the screener is running and only for enabled
   watchlist entries. The dashboard's alert list shows the latest poll's
   alerts; Discord keeps them for later, and the in-game bridge keeps the
   current Minecraft session.

### In game (minescript)

The bridge forwards outbid/undercut alerts into Minecraft chat with a beep and
a clickable **copy price** chip, and answers `!bazaar` commands client-side
(nothing is sent to Hypixel).

1. Install [minescript](https://minescript.net) for your Fabric version.
2. Start the screener so `http://127.0.0.1:8080/api/state` is reachable.
3. Copy `integrations/bazaar_alerts.py` to
   `%APPDATA%\.minecraft\minescript\`.
4. In game, run `\py bazaar_alerts.py`.

| Command | Effect |
|---|---|
| `!bazaar` | All three boards at a glance; tracked items are marked `*`. |
| `!bazaar fast` / `medium` / `long` | Top picks for one board. |
| `!bazaar tracked` | The items you starred in the dashboard. |
| `!bazaar alerts` | Alerts seen in this Minecraft session. |
| `!bazaar copy` | Re-copy the last suggested relist price. |
| `!bazaar stop` | Stop the bridge. |

The suggested relist price beats a buy bid by 0.1 coin or undercuts a sell
offer by 0.1 coin. See [integrations/README.md](integrations/README.md) for the
full bridge notes.

## Optional: Laya decision model

The screener is deterministic on its own. Laya is an optional local model that
adds a small, confidence-gated score adjustment per item. With Laya down or
disabled, the deterministic score is used unchanged.

The default configuration enables it (`decisions.enabled: true`,
`provider: laya_http`, base URL `http://127.0.0.1:8000`, model
`typed-decisions`).

### Install and run

```powershell
python -m venv .venv-laya
.venv-laya\Scripts\python.exe -m pip install -r requirements-laya.txt
```

`start_laya.cmd` starts `laya-serve.exe` with the `typed-decisions` model. It
uses CUDA when `torch.cuda.is_available()` is true and falls back to CPU
otherwise, defaults `HF_HOME` to `models\huggingface` (the `models/` directory
is gitignored), and preloads one model. Start it directly, or let
`start_all.cmd` start it.

If you do not use Laya, run `python main.py --web-dashboard`; the screener still
works and logs a warning for each failed decision request. To quiet those
warnings, set:

```yaml
decisions:
  enabled: false
```

### Providers

| Provider | What it uses |
|---|---|
| `laya_http` | The local `laya-serve` HTTP endpoint (default). |
| `laya_local` | An in-process Laya checkpoint at `decisions.laya_checkpoint` (or `LAYA_CHECKPOINT`); the directory must contain `model.safetensors`. |
| `jev` | A remote Jev-compatible endpoint; uses `decisions.api_key` and falls back without one. |
| `disabled` | Deterministic scoring only. |

Confidence gates use Laya's calibrated answer confidence, not the normalized
entropy value: at or above `high_confidence` the adjustment applies; between
`medium_confidence` and `high_confidence` the item is scored but marked with a
confidence warning; below that the deterministic score is kept. Tune
`high_confidence`, `medium_confidence`, `max_adjustment`, `cache_ttl_seconds`,
and `max_items_per_tick` under `decisions` in `config.yaml`.

## Data and persistence

| Path | What it is |
|---|---|
| `data/bazaar_history.sqlite` | Local market history (WAL mode). 14-day retention, 72-hour lookback for scoring. Pruned every six hours. The 72-hour window is loaded once per run and kept in memory; later polls append only new rows. |
| `data/eta_calibration.json` | Learned snapshot cadence used by the ETA display. |
| `data/*.csv` | Exports you request with `--export-csv`; not written automatically. |
| `config.yaml` | Source of truth for every setting. The dashboard edits it in place. |
| `overrides.json` | Optional per-item rules, patch events, and mayor overrides. Reloaded when it changes. |
| `watchlist.json` | The live orders used for outbid/undercut alerts. Reloaded when it changes. |
| `tracked.json` | Items you starred in the dashboard; managed by the app. |
| `models/` | Laya model cache; gitignored. |

The Coflnet adapter fetches external price history for up to ten items every
30 minutes (enabled watchlist items first, then the previous poll's best
candidates). It improves momentum and baseline quality but is not required; if
it is offline the screener logs a warning and uses local history.

To reset history, stop the screener and delete
`data/bazaar_history.sqlite`; the next start begins a fresh warm-up. Export the
full stored history (not just the 72-hour lookback) with:

```powershell
python main.py --export-csv data\bazaar-history.csv
```

That command runs one poll, writes the CSV, and exits.

### Advanced overrides

`overrides.json` is hot-reloaded and is the place for hand-tuned knowledge that
should not live in the shared `config.yaml`. A minimal per-item example:

```json
{
  "items": {
    "ENCHANTED_HONEYCOMB": {
      "npc_sell_price": 12000,
      "demand_multiplier": 1.05
    }
  }
}
```

Supported item keys are `category`, `npc_sell_price`, `drop_rate_multiplier`,
`recipe_delta`, `sink_delta`, `demand_multiplier`, `min_volume_24h`,
`min_net_profit_per_unit`, `min_net_profit_per_flip`, `max_capital`, and
`target_capital`. `patches` applies the rule modifiers (`npc_sell_price`,
`drop_rate_multiplier`, `recipe_delta`, `sink_delta`, `demand_multiplier`)
over a window, matched by `item_ids` or `categories`, with optional
`effective_at` / `expires_at` timestamps. `mayors` overrides the election
result, and `category_multipliers` overrides the mayor perk table. An invalid
file is logged and the previous overrides stay in effect.

## Command line

| Command | Effect |
|---|---|
| `python main.py` | Live web dashboard (same as `--web-dashboard`). |
| `python main.py --web-dashboard` | Explicitly serve the dashboard. |
| `python main.py --no-web-dashboard` | Rich live terminal dashboard instead of the web UI. |
| `python main.py --once` | Poll once, render, and exit. The web dashboard is disabled. |
| `python main.py --export-csv PATH` | Poll once, export all stored history to `PATH`, and exit. |
| `python main.py --no-dashboard --no-web-dashboard` | No live UI; log the top items each poll. |
| `python main.py --config PATH` | Use a different config file. |
| `python main.py --log-level DEBUG` | Override `app.log_level` for this run. |

`--once` still reads stored history, so after a normal run it can produce a
full board immediately; on a completely fresh install it will be warming. The
first load of a large history database can take up to about a minute, and that
applies to `--once` and `--export-csv` too.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `Fatal error: OSError` at startup | Port 8080 is taken. Close the other screener instance (`Get-NetTCPConnection -LocalPort 8080` or `netstat -ano | findstr :8080`). |
| `start_all.cmd` says Laya did not become ready | `.venv-laya` is missing, the model is not available, or Laya crashed. Check the Laya window; install it per the Laya section, or start with `python main.py --web-dashboard` instead. |
| First poll takes about a minute | Expected once per run: the 72-hour history window is loaded into memory. Later polls only read new rows. If every poll is slow, check the console and the database size. |
| Laya warnings in the log every poll | Laya is unreachable but `decisions.enabled` is true. Start Laya, or set `decisions.enabled: false`. |
| `Latest poll failed` / snapshot age grows | Network or Hypixel problem, rate limiting, or a snapshot older than 120 seconds. Check connectivity and system clock; retry. A Hypixel API key can be set with `HYPIXEL_API_KEY`. |
| Warming never finishes | Polls are failing, so no new baseline points are stored. Check the console for poll errors. Products with no order book are excluded, so they no longer hold the status open. |
| No eligible rows | Raise the principal or loosen `min_score`, `min_flip_roi_pct`, `min_volume_24h`, or `max_spread_pct`. Check that the active board is the one you edited. |
| Discord stays silent | `discord.enabled` is false, the webhook env var was set after startup, no watchlist entry is enabled, or the move is inside `price_tolerance`. Look for `Discord alert failed` in the log. |
| In-game bridge says the feed is offline | The screener is not running on 8080, or it was started after the bridge. Start the screener, then run `\py bazaar_alerts.py` again. |
| Settings save rejects weights | The weight fields must total 100%. Press **Normalize to 100%**, then save. |
| Settings save says `could not find config field` | `config.yaml` was restructured or a key was removed. Restore the standard structure or edit the file manually and restart. |
| Dashboard shows old data with an error banner | The last poll failed; the page is intentionally showing the last good snapshot. Fix the poll error. |

## Development

Run the tests with the development dependencies:

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
```

The suite uses fixtures and mocks rather than live Hypixel calls; the web
dashboard tests bind an ephemeral local port. Scoring, ingestion, the decision
client, the Discord watcher, and both dashboards have dedicated test modules
under `tests/`.

Layout:

| Path | Role |
|---|---|
| `main.py` | Config loading, polling loop, CLI, wiring. |
| `scoring_engine.py` | Basket profiles, filters, scoring, sizing, overrides. |
| `data_ingestor.py` | Hypixel client, snapshot model, SQLite history, Coflnet adapter. |
| `web_dashboard.py` + `web/` | Local HTTP API and dashboard assets. |
| `dashboard.py` | Rich terminal rendering. |
| `decision_client.py` | Jev/Laya adapters, confidence gates, fallback. |
| `discord_watcher.py` | Watchlist detection and Discord webhook delivery. |
| `integrations/bazaar_alerts.py` | minescript chat bridge. |
| `config.yaml` | Every runtime setting and its defaults. |
| `start_all.cmd`, `start_laya.cmd` | Windows launchers. |

## Scope and safety

- The dashboard is local-only by design. Do not expose port 8080 to the
  internet; it can rewrite your configuration.
- The screener never logs into a Hypixel account and cannot see your orders.
  Watchlist data and Discord/chat alerts are only as accurate as the entries
  you maintain.
- Bazaar prices, taxes, and fill behavior change. Treat the scores as a filter
  for candidates, not a guarantee; verify the order book in game before
  listing.
