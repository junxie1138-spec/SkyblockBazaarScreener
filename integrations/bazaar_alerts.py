"""Bazaar Screen alerts inside Minecraft chat.

Usage in-game:

    \\py bazaar_alerts.py

Reads the local screener dashboard, so start that first (start_all.cmd ->
http://127.0.0.1:8080). Outbid and undercut alerts for your watchlist show up
in chat with a beep. These commands are swallowed before they reach the
server, so nothing is sent to Hypixel:

    !bazaar                   all three boards at a glance
    !bazaar fast|medium|long  top picks for one board
    !bazaar tracked           the items you starred in the dashboard
    !bazaar alerts            the alerts seen this session
    !bazaar copy              re-copy the last suggested relist price
    !bazaar stop              stop the script

Stop it with `\\killjob` too, or `!bazaar stop` from chat.
"""

import json
import queue
import re
import subprocess
import time
import urllib.error
import urllib.request

import minescript
from minescript import EventQueue, EventType

API_URL = "http://127.0.0.1:8080/api/state"
PREFIX = "!bazaar"
POLL_SECONDS = 2.0
ALERT_TTL_SECONDS = 240.0
OFFLINE_REPEAT_SECONDS = 60.0

_seen_alerts = {}
_recent_alerts = []
_last_poll_stamp = None
_last_suggestion = None
_offline_since = 0.0
_offline_warned = False


def _echo(text, color=None):
    if color:
        minescript.echo_json(json.dumps({"text": text, "color": color}))
    else:
        minescript.echo(text)


def _beep(times=1):
    try:
        import winsound
    except ImportError:
        return
    for _ in range(times):
        try:
            winsound.Beep(880, 90)
        except Exception:
            return


def _coins(value):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "-"
    if amount >= 1_000_000_000:
        return f"{amount / 1_000_000_000:.2f}B"
    if amount >= 1_000_000:
        return f"{amount / 1_000_000:.2f}M"
    if amount >= 1_000:
        return f"{amount / 1_000:.0f}k"
    return f"{amount:.0f}"


def _minutes(value):
    if value is None:
        return "?"
    hours = float(value) / 60.0
    if hours >= 24:
        return f"{hours / 24:.1f}d"
    if hours >= 1:
        return f"{hours:.1f}h"
    return f"{value:.0f}m"


def _fetch():
    try:
        with urllib.request.urlopen(API_URL, timeout=4) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _copy_to_clipboard(text):
    """Put a paste-ready price on the Windows clipboard; False if that fails."""
    try:
        completed = subprocess.run(
            ["clip"], input=text, text=True, timeout=3, creationflags=0x08000000
        )
        return completed.returncode == 0
    except Exception:
        return False


def _suggest_from_text(line):
    """Fallback for older payloads: derive the relist price from the alert text."""
    match = re.search(r"->\s*([\d,]+(?:\.\d+)?)", line)
    if match is None:
        return None
    try:
        best = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    if "UNDERCUT" in line:
        return max(round(best - 0.1, 1), 0.1)
    return round(best + 0.1, 1)


def _details_by_key(payload):
    details = {}
    for detail in payload.get("alert_details") or []:
        if not isinstance(detail, dict):
            continue
        key = (detail.get("side"), detail.get("item_id"), detail.get("kind"))
        details[key] = detail
    return details


def _copy_chip(price):
    """A clickable chat chip that puts the price on the clipboard.

    Emitted after the plain alert so a rejected component can never hide the alert
    itself.
    """
    component = {
        "text": f"[copy {price}]",
        "color": "aqua",
        "underlined": True,
        "click_event": {"action": "copy_to_clipboard", "value": price},
        "hover_event": {"action": "show_text", "value": f"Click to copy {price}"},
    }
    try:
        minescript.echo_json(component)
    except Exception:
        pass


def _announce_alert(line, details):
    global _last_suggestion
    words = line.split()
    key = (words[0] if words else None, words[1].rstrip(":") if len(words) > 1 else None,
           "UNDERCUT" if "UNDERCUT" in line else "OUTBID")
    suggestion = None
    detail = details.get(key)
    if isinstance(detail, dict):
        suggestion = detail.get("suggested_price")
    if suggestion is None:
        suggestion = _suggest_from_text(line)
    suffix = ""
    if suggestion:
        _last_suggestion = float(suggestion)
        price = f"{float(suggestion):.1f}"
        suffix = f" | relist {price}"
        if _copy_to_clipboard(price):
            suffix += " (copied)"
        _echo(f"[Bazaar] {line}{suffix}", "red")
        _copy_chip(price)
        return
    _echo(f"[Bazaar] {line}", "red")


def _alert_lines(payload):
    """Return alerts this poll produced, skipping ones already echoed."""
    global _last_poll_stamp
    status = payload.get("status") or {}
    stamp = status.get("last_poll_at")
    if stamp is None or stamp == _last_poll_stamp:
        return []
    _last_poll_stamp = stamp
    now = time.time()
    for key in [key for key, seen in _seen_alerts.items() if now - seen > ALERT_TTL_SECONDS]:
        _seen_alerts.pop(key, None)
    fresh = []
    for line in payload.get("alerts") or []:
        if not isinstance(line, str) or not line.strip():
            continue
        if line in _seen_alerts:
            continue
        _seen_alerts[line] = now
        fresh.append(line)
    return fresh


def _basket_lines(payload, names=None, limit=3):
    baskets = payload.get("baskets") or {}
    if not baskets:
        return ["No boards yet - the screener is still warming up."]
    tracked = set(payload.get("tracked_ids") or [])
    lines = []
    for name, basket in baskets.items():
        if names and name not in names:
            continue
        label = str(basket.get("label") or name.title())
        horizon = str(basket.get("horizon") or "")
        picks = basket.get("recommendations") or []
        top = ", ".join(
            f"{'* ' if pick.get('item_id') in tracked else ''}"
            f"{pick.get('display_name', pick.get('item_id'))} {pick.get('side','')[:1]}"
            f" {int(pick.get('target_units') or 0):,}u"
            for pick in picks[:limit]
        )
        header = f"{label} ({horizon}) {basket.get('eligible_items', 0)} eligible"
        lines.append(f"{header}: {top}" if top else f"{header}: nothing eligible")
    return lines or [f"No board named {'/'.join(sorted(names))}."]


def _tracked_lines(payload):
    items = payload.get("tracked") or []
    if not items:
        return ["Nothing tracked yet - star items in the dashboard."]
    lines = []
    for item in items:
        status = "" if item.get("eligible") else " (not eligible)"
        lines.append(
            f"{item.get('display_name', item.get('item_id'))}: {item.get('side','')}"
            f" entry {item.get('best_bid', 0):,.0f} exit {item.get('best_ask', 0):,.0f}"
            f" score {item.get('score', 0):.0f}{status}"
        )
    return lines


def _handle_command(message, payload):
    """Returns False when the script should stop."""
    words = message[len(PREFIX):].strip().lower().split()
    if not words:
        for line in _basket_lines(payload, limit=2):
            _echo(line, "gold")
        return True
    command = words[0]
    if command in ("stop", "quit", "exit"):
        _echo("Bazaar alerts stopped.", "gray")
        return False
    if command in ("fast", "medium", "long"):
        for line in _basket_lines(payload, names={command}, limit=5):
            _echo(line, "aqua")
        return True
    if command in ("tracked", "pins", "watch"):
        for line in _tracked_lines(payload):
            _echo(line, "yellow")
        return True
    if command == "copy":
        if _last_suggestion is None:
            _echo("No relist price to copy yet.", "gray")
        elif _copy_to_clipboard(f"{_last_suggestion:.1f}"):
            _echo(f"Copied {_last_suggestion:.1f}", "aqua")
        else:
            _echo("Could not reach the clipboard.", "red")
        return True
    if command in ("alerts", "history"):
        if not _recent_alerts:
            _echo("No outbid alerts yet this session.", "gray")
        for line in _recent_alerts[-6:]:
            _echo(line, "yellow")
        return True
    if command in ("help", "?"):
        _echo("!bazaar | !bazaar fast|medium|long | !bazaar tracked | !bazaar alerts | !bazaar copy | !bazaar stop", "gray")
        return True
    _echo(f"Unknown option: {command}", "red")
    return True


def main():
    global _offline_since, _offline_warned
    payload = None
    next_poll = 0.0
    running = True
    _echo("Bazaar alerts armed - !bazaar for the boards, !bazaar stop to quit.", "gold")

    with EventQueue() as events:
        events.register_outgoing_chat_interceptor(prefix=PREFIX)
        while running:
            now = time.monotonic()
            if now >= next_poll:
                next_poll = now + POLL_SECONDS
                fresh = _fetch()
                if fresh is None:
                    if not _offline_warned:
                        _offline_warned = True
                        _offline_since = now
                        _echo(
                            "Bazaar alert feed offline - start the screener (start_all.cmd) on port 8080.",
                            "red",
                        )
                    elif now - _offline_since > OFFLINE_REPEAT_SECONDS:
                        _offline_since = now
                        _echo("Bazaar alert feed still offline.", "red")
                else:
                    if _offline_warned:
                        _offline_warned = False
                        _echo("Bazaar alert feed back online.", "green")
                    payload = fresh
                    details = _details_by_key(fresh)
                    for line in _alert_lines(fresh):
                        _recent_alerts.append(line)
                        _announce_alert(line, details)
                        _beep()
            try:
                event = events.get(block=True, timeout=0.25)
            except queue.Empty:
                continue
            if event.type == EventType.OUTGOING_CHAT_INTERCEPT and payload is not None:
                running = _handle_command(event.message, payload)


if __name__ == "__main__":
    main()
