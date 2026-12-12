"""Rich terminal rendering for live and one-shot Bazaar analysis."""

from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from data_ingestor import BazaarSnapshot, MayorState
from scoring_engine import FlipScore, ScoreEngine, Side

logger = logging.getLogger(__name__)


def _compact(value: float) -> str:
    if not math.isfinite(value):
        return ">24h" if value > 0 else "--"
    absolute = abs(value)
    if absolute >= 1_000_000_000:
        return f"{value / 1_000_000_000:.0f}B"
    if absolute >= 1_000_000:
        return f"{value / 1_000_000:.0f}M"
    if absolute >= 1_000:
        return f"{value / 1_000:.0f}K"
    return f"{value:.0f}"


def _minutes(value: float) -> str:
    if not math.isfinite(value):
        return ">24h"
    if value >= 60:
        return f"{value / 60:.0f}h"
    return f"{value:.0f}m"


def _duration(value: float) -> str:
    if not math.isfinite(value):
        return ">24h" if value > 0 else "--"
    if value >= 3600:
        return f"{value / 3600:.0f}h"
    if value >= 60:
        return f"{value / 60:.0f}m"
    return f"{max(1, math.ceil(value))}s"


def _score_text(value: float) -> Text:
    color = "green" if value >= 70 else "yellow" if value >= 45 else "red"
    return Text(f"{value:5.0f}", style=color)


def _safety_text(value: str) -> Text:
    return Text(value, style={"SAFE": "green", "WATCH": "yellow", "RISKY": "red"}.get(value, "red"))


class Dashboard:
    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.console = Console()
        self.live: Live | None = None
        self._last_alerts: list[str] = []
        self._tracked: set[str] = set()
        self._last_source_ts_ms: int | None = None
        self._last_source_change = 0.0
        self._calibration_path = Path(config["history"]["database_path"]).with_name("eta_calibration.json")
        self._snapshot_interval_seconds = self._load_snapshot_interval()

    def start(self) -> None:
        self.live = Live(
            self._empty(),
            console=self.console,
            refresh_per_second=self.config["app"]["dashboard_refresh_seconds"],
            transient=False,
        )
        self.live.start(refresh=True)

    def stop(self) -> None:
        if self.live is not None:
            self.live.stop()

    def _load_snapshot_interval(self) -> float:
        fallback = float(self.config["app"]["poll_interval_seconds"])
        try:
            payload = json.loads(self._calibration_path.read_text(encoding="utf-8"))
            interval = float(payload["snapshot_interval_seconds"])
        except (OSError, ValueError, TypeError, KeyError):
            return fallback
        return interval if math.isfinite(interval) and interval >= 1 else fallback

    def _save_snapshot_interval(self) -> None:
        temporary = self._calibration_path.with_suffix(".tmp")
        try:
            self._calibration_path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps({"snapshot_interval_seconds": self._snapshot_interval_seconds}),
                encoding="utf-8",
            )
            temporary.replace(self._calibration_path)
        except OSError as exc:
            logger.warning("Could not persist ETA calibration: %s", type(exc).__name__)

    def _observe_snapshot(self, source_ts_ms: int, observed_at: float, source_age_seconds: float) -> None:
        if self._last_source_ts_ms is None:
            self._last_source_change = observed_at - source_age_seconds
        elif source_ts_ms > self._last_source_ts_ms:
            interval = max(round(observed_at - self._last_source_change, 3), 1.0)
            if not math.isclose(interval, self._snapshot_interval_seconds, abs_tol=0.001):
                self._snapshot_interval_seconds = interval
                self._save_snapshot_interval()
            self._last_source_change = observed_at
        self._last_source_ts_ms = source_ts_ms

    def update(
        self,
        snapshot: BazaarSnapshot,
        scores: list[FlipScore],
        mayor_state: MayorState,
        decision_status: str,
        history_rows: int,
        alerts: list[Any],
        error: str | None = None,
        baskets: dict[str, list[FlipScore]] | None = None,
        tracked: set[str] | None = None,
    ) -> None:
        self._tracked = set(tracked or ())
        self._last_alerts = [
            f"{alert.side} {alert.item_id}: {alert.kind} {alert.my_price:,.0f} -> {alert.new_best_price:,.0f}"
            for alert in alerts
        ][-8:]
        renderable = self.render(snapshot, scores, mayor_state, decision_status, history_rows, error, baskets)
        if self.live is not None:
            self.live.update(renderable, refresh=True)
        else:
            self.console.print(renderable)

    def render(
        self,
        snapshot: BazaarSnapshot,
        scores: list[FlipScore],
        mayor_state: MayorState,
        decision_status: str,
        history_rows: int,
        error: str | None = None,
        baskets: dict[str, list[FlipScore]] | None = None,
    ):
        now = datetime.now(timezone.utc)
        observed_at = time.monotonic()
        source_age = max(0.0, (now.timestamp() * 1000 - snapshot.source_ts_ms) / 1000)
        self._observe_snapshot(snapshot.source_ts_ms, observed_at, source_age)
        fetch_age = max(0.0, (now - snapshot.fetched_at).total_seconds())
        status = Text()
        status.append("Bazaar Flipping Engine", style="bold cyan")
        status.append(f" | products={len(snapshot.products)}")
        status.append(f" | fetch_age={fetch_age:.0f}s source_age={source_age:.0f}s")
        status.append(f" | history_rows={history_rows:,}")
        min_baseline = self.config["filters"]["min_baseline_points"]
        baseline_by_item = {score.item_id: score.metrics.baseline_points for score in scores}
        # Bookless products can never warm; counting them pinned the whole market on "warming".
        book_items = [item_id for item_id, product in snapshot.products.items() if product.has_book]
        warming = sum(baseline_by_item.get(item_id, 0) < min_baseline for item_id in book_items)
        market_items = len(snapshot.products)
        baseline_status = "waiting" if market_items == 0 else "ready" if warming == 0 else "warming"
        status.append(f" | warming={warming}/{market_items}")
        status.append(
            f" baseline={baseline_status} ({min_baseline}+ pts/item)",
            style={"ready": "green", "warming": "yellow", "waiting": "red"}[baseline_status],
        )
        remaining_snapshots = max(
            0,
            max(
                (min_baseline - baseline_by_item.get(item_id, 0) for item_id in book_items),
                default=0,
            ),
        )
        if market_items == 0:
            eta_text = "--"
        elif remaining_snapshots == 0:
            eta_text = "0m"
        else:
            interval = self._snapshot_interval_seconds
            since_source = max(0.0, observed_at - self._last_source_change)
            eta_seconds = max(0.0, interval - since_source) + (remaining_snapshots - 1) * interval
            eta_text = f"~{_duration(eta_seconds)}"
        status.append(
            f" eta={eta_text}",
            style={"ready": "green", "warming": "yellow", "waiting": "red"}[baseline_status],
        )
        status.append(f" | mayor={','.join(mayor_state.active) or 'none'}")
        if mayor_state.upcoming:
            status.append(f" upcoming={','.join(mayor_state.upcoming)}")
        status.append(f" | decisions={decision_status}")
        if error:
            status.append(f" | ERROR={error}", style="bold red")

        buy_table = self._score_table(scores, "BUY")
        sell_table = self._score_table(scores, "SELL")
        buy_panel = Panel(buy_table, title="Buy-order entries", border_style="green")
        sell_panel = Panel(sell_table, title="Sell-offer exits", border_style="cyan")
        if self.console.width >= 120:
            tables = Table.grid(expand=True)
            tables.add_column(ratio=1)
            tables.add_column(ratio=1)
            tables.add_row(buy_panel, sell_panel)
            score_panels = tables
        else:
            score_panels = Group(buy_panel, sell_panel)

        decision_lines: list[str] = []
        seen: set[str] = set()
        for score in sorted(scores, key=lambda item: item.score, reverse=True):
            if score.item_id in seen or score.decision is None:
                continue
            if score.decision.regime == "neutral" and not score.patch_adjustment:
                continue
            seen.add(score.item_id)
            decision = score.decision
            decision_lines.append(
                f"{score.item_id}: {decision.regime} dir={decision.directional_score:+.2f} "
                f"sustain={decision.sustained_probability:.0%} conf={decision.confidence:.0%} "
                f"[{decision.provider}] patch={score.patch_adjustment:+.1f}"
            )
            if len(decision_lines) >= 6:
                break
        decision_panel = Panel(
            "\n".join(decision_lines) if decision_lines else "No patch/model alerts. Deterministic patch rules remain active.",
            title="Patch / decision alerts",
            border_style="magenta",
        )
        watch_panel = Panel(
            "\n".join(self._last_alerts) if self._last_alerts else "No outbid/undercut alerts this session.",
            title="Watchlist alerts",
            border_style="yellow",
        )
        if self.console.width >= 100:
            bottom = Table.grid(expand=True)
            bottom.add_column(ratio=3)
            bottom.add_column(ratio=2)
            bottom.add_row(decision_panel, watch_panel)
            alert_panels = bottom
        else:
            alert_panels = Group(decision_panel, watch_panel)
        recommendations = self._recommendation_table(scores) if self.console.width >= 110 else self._recommendation_cards(scores)
        recommendation_panel = Panel(
            recommendations,
            title="Trade recommendations",
            border_style="blue",
        )
        parts: list[Any] = [Panel(status, title="Status", border_style="blue"), score_panels]
        if baskets and len(baskets) > 1:
            parts.append(Panel(self._basket_table(baskets), title="Baskets", border_style="green"))
        parts.extend([recommendation_panel, alert_panels])
        return Group(*parts)

    def _basket_table(self, baskets: dict[str, list[FlipScore]]) -> Table:
        """One compact block per horizon so the terminal shows all three boards at once."""
        table = Table(box=box.SIMPLE_HEAD, expand=True, show_edge=False)
        table.add_column("Basket")
        table.add_column("Side")
        table.add_column("Item", overflow="ellipsis", max_width=24)
        table.add_column("Score", justify="right")
        table.add_column("Turnover", justify="right")
        table.add_column("Eligible", justify="right")
        for name, scores in baskets.items():
            eligible = sum(1 for score in scores if score.eligible)
            top = self._top_recommendations(scores)[:3]
            if not top:
                table.add_row(name, "-", "no eligible items", "-", "-", str(eligible))
                continue
            for index, score in enumerate(top):
                table.add_row(
                    name if index == 0 else "",
                    score.side,
                    Text(self._label(score), overflow="ellipsis"),
                    _score_text(score.score),
                    _minutes(score.turnover_minutes),
                    str(eligible) if index == 0 else "",
                )
        return table

    def _label(self, score: FlipScore) -> str:
        """Pinned items get a star so they are findable in a long table."""
        return f"★ {score.display_name}" if score.item_id in self._tracked else score.display_name

    def _score_table(self, scores: list[FlipScore], side: Side) -> Table:
        table = Table(box=box.SIMPLE_HEAD, expand=True, show_edge=False)
        table.add_column("Item", overflow="ellipsis", max_width=24)
        table.add_column("Score", justify="right")
        table.add_column("Net/u", justify="right")
        table.add_column("ROI", justify="right")
        table.add_column("Fill", justify="right")
        table.add_column("Safety", justify="center")
        table.add_column("Vol24h", justify="right")
        top = ScoreEngine.top(
            scores,
            side,
            self.config["app"].get("display_top_n", 10),
            float(self.config["market"]["min_score"]),
        )
        if not top:
            table.add_row("No eligible items", "-", "-", "-", "-", "-", "-")
            return table
        for score in top:
            warning = ""
            # Decision gating notes have their own panel below; keep the score table to
            # liquidity/velocity warnings so rows do not wrap over their neighbours.
            for note in score.warnings:
                if not note.startswith("decision_"):
                    warning = f" {note}"
                    break
            table.add_row(
                Text(self._label(score) + warning, overflow="ellipsis"),
                _score_text(score.score),
                _compact(score.net_profit_per_unit),
                f"{score.roi_pct * 100:.0f}%",
                _minutes(score.turnover_minutes),
                _safety_text(score.liquidity_rating),
                _compact(score.volume_24h),
            )
        return table

    def _top_recommendations(self, scores: list[FlipScore]) -> list[FlipScore]:
        best_by_item: dict[str, FlipScore] = {}
        for score in scores:
            if not score.eligible:
                continue
            current = best_by_item.get(score.item_id)
            if current is None or score.score > current.score:
                best_by_item[score.item_id] = score
        return sorted(best_by_item.values(), key=lambda score: score.score, reverse=True)[: self.config["app"].get("display_top_n", 10)]

    def _recommendation_table(self, scores: list[FlipScore]) -> Table:
        table = Table(box=box.SIMPLE_HEAD, expand=True, show_edge=False)
        table.add_column("Item", overflow="ellipsis", max_width=24)
        table.add_column("Buy qty", justify="right")
        table.add_column("Entry", justify="right")
        table.add_column("Capital", justify="right")
        table.add_column("Sell", justify="right")
        table.add_column("Net profit", justify="right")
        table.add_column("Est fill", justify="right")
        top = self._top_recommendations(scores)
        if not top:
            table.add_row("No eligible items", "-", "-", "-", "-", "-", "-")
            return table
        for score in top:
            table.add_row(
                Text(self._label(score), overflow="ellipsis"),
                f"{score.target_units:,}",
                f"{score.best_bid:,.0f}",
                _compact(score.capital_used),
                f"{score.best_ask:,.0f}",
                _compact(score.net_profit_per_flip),
                _minutes(score.turnover_minutes),
            )
        return table

    def _recommendation_cards(self, scores: list[FlipScore]) -> Group:
        top = self._top_recommendations(scores)
        if not top:
            return Group(Text("No eligible items", style="yellow"))
        lines: list[Text] = []
        for score in top:
            lines.append(Text(self._label(score), style="bold cyan"))
            lines.append(Text(f"  Buy {score.target_units:,} @ {score.best_bid:,.0f}  |  Capital {_compact(score.capital_used)}"))
            lines.append(Text(f"  Sell {score.target_units:,} @ {score.best_ask:,.0f}  |  Net {_compact(score.net_profit_per_flip)}  |  Est fill {_minutes(score.turnover_minutes)}"))
        return Group(*lines)

    def _empty(self):
        return Panel(Text("Waiting for first Bazaar poll...", style="cyan"), title="Bazaar Flipping Engine")
