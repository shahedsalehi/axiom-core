"""Intraday alerts (feature #46) + webhook notifications (feature #68).

A JSON store of watchlist alerts (price above/below, day % change) plus a
background checker thread that polls quotes and fires triggers. Triggered
alerts append to a rolling event log the UI reads; one-shot alerts disable
themselves after firing.

Feature #68 adds webhook delivery: the store keeps a list of webhook URLs
(Generic or Discord-style) and every fired alert is POSTed to all of them, so
alerts reach Discord/email-gateways/slack without the UI being open. The
checker runs in-process (daemon thread, started at app startup).
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from pathlib import Path

from ..core.io_utils import atomic_write_json
from .fetcher import get_quotes

log = logging.getLogger("axiom.alerts")

DEFAULT_FILE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "alerts.json"

POLL_SECONDS = 45


def _send_webhook(url: str, title: str, message: str) -> bool:
    """POST one alert to a generic or Discord-style webhook. Never raises."""
    try:
        from . import http_client

        headers = {"Content-Type": "application/json"}
        if "discord.com" in url or "discordapp.com" in url:
            payload = {"content": f"**{title}**\n{message}", "username": "Axiom Alerts"}
        else:
            payload = {"title": title, "message": message, "text": f"{title}\n{message}"}
        r = http_client.post(url, json=payload, headers=headers, timeout=10)
        return r.status_code in (200, 201, 204)
    except Exception as exc:  # noqa: BLE001
        log.warning("webhook send failed to %s: %s", url, exc)
        return False


class AlertStore:
    def __init__(self, path: Path = DEFAULT_FILE, max_events: int = 200) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_events = max_events
        self._lock = threading.Lock()

    def _load(self) -> dict:
        if not self.path.exists():
            return {"alerts": [], "events": [], "webhooks": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {"alerts": [], "events": [], "webhooks": []}
        data.setdefault("webhooks", [])
        return data

    def _save(self, data: dict) -> None:
        data.setdefault("webhooks", [])
        atomic_write_json(self.path, data, indent=2)

    def list(self) -> list[dict]:
        return self._load()["alerts"]

    def events(self) -> list[dict]:
        return self._load()["events"]

    def webhooks(self) -> list[dict]:
        return self._load()["webhooks"]

    def add_webhook(self, url: str, name: str = "") -> dict:
        if not url.startswith(("http://", "https://")):
            raise ValueError("webhook must be an http(s) URL (generic or Discord).")
        wh = {"url": url, "name": name or url.split("//")[1].split("/")[0], "created_at": time.time()}
        with self._lock:
            data = self._load()
            for w in data["webhooks"]:
                if w.get("url") == url:
                    raise ValueError("webhook already configured")
            data["webhooks"].append(wh)
            self._save(data)
        return {"url": wh["url"], "name": wh["name"]}

    def delete_webhook(self, url: str) -> bool:
        with self._lock:
            data = self._load()
            kept = [w for w in data["webhooks"] if w.get("url") != url]
            if len(kept) == len(data["webhooks"]):
                return False
            data["webhooks"] = kept
            self._save(data)
        return True

    def _dispatch_webhooks(self, event: dict) -> int:
        """POST a fired alert to every configured webhook; returns failures."""
        webhooks = self.webhooks()
        if not webhooks:
            return 0
        title = f"ALERT {event['symbol']}"
        message = f"{event['detail']} — price {event['price']}"
        fails = 0
        for w in webhooks:
            if not _send_webhook(w["url"], title, message):
                fails += 1
        return fails

    def add(self, symbol: str, condition: str, value: float, label: str = "", one_shot: bool = False) -> dict:
        condition = condition.lower()
        if condition not in ("price_above", "price_below", "pct_above", "pct_below"):
            raise ValueError("condition must be price_above|price_below|pct_above|pct_below")
        alert = {
            "id": str(uuid.uuid4())[:10],
            "symbol": symbol.upper(),
            "condition": condition,
            "value": float(value),
            "label": label,
            "one_shot": bool(one_shot),
            "enabled": True,
            "created_at": time.time(),
        }
        with self._lock:
            data = self._load()
            data["alerts"].insert(0, alert)
            self._save(data)
        return alert

    def delete(self, aid: str) -> bool:
        with self._lock:
            data = self._load()
            kept = [a for a in data["alerts"] if a.get("id") != aid]
            if len(kept) == len(data["alerts"]):
                return False
            data["alerts"] = kept
            self._save(data)
        return True

    def toggle(self, aid: str) -> bool:
        with self._lock:
            data = self._load()
            for a in data["alerts"]:
                if a.get("id") == aid:
                    a["enabled"] = not a.get("enabled", True)
                    self._save(data)
                    return True
        return False

    def fire(self, alert: dict, price: float, detail: str) -> dict:
        event = {
            "ts": time.time(), "symbol": alert["symbol"], "condition": alert["condition"],
            "value": alert["value"], "price": round(price, 4), "detail": detail,
        }
        with self._lock:
            data = self._load()
            if alert.get("one_shot"):
                data["alerts"] = [a for a in data["alerts"] if a.get("id") != alert["id"]]
            else:
                for a in data["alerts"]:
                    if a.get("id") == alert["id"]:
                        a["last_fired"] = time.time()
            data["events"].insert(0, event)
            data["events"] = data["events"][: self.max_events]
            self._save(data)
        return event

    def check(self) -> list[dict]:
        """Evaluate all enabled alerts against live quotes; returns fired events."""
        data = self._load()
        alerts = [a for a in data["alerts"] if a.get("enabled")]
        if not alerts:
            return []
        symbols = sorted({a["symbol"] for a in alerts})
        try:
            quotes = {q["symbol"]: q for q in get_quotes(symbols)}
        except Exception as exc:  # noqa: BLE001
            log.warning("alert check quotes failed: %s", exc)
            return []
        fired = []
        for a in alerts:
            q = quotes.get(a["symbol"])
            if not q or q.get("price") is None:
                continue
            price = float(q["price"])
            cond, val = a["condition"], float(a["value"])
            hit = False
            detail = ""
            if cond == "price_above" and price >= val:
                hit = True
                detail = f"{a['symbol']} crossed above {val}"
            elif cond == "price_below" and price <= val:
                hit = True
                detail = f"{a['symbol']} crossed below {val}"
            elif cond == "pct_above" and (q.get("change_pct") or 0) * 100 >= val:
                hit = True
                detail = f"{a['symbol']} up {q['change_pct']*100:.2f}% (>= {val}%)"
            elif cond == "pct_below" and (q.get("change_pct") or 0) * 100 <= val:
                hit = True
                detail = f"{a['symbol']} down {q['change_pct']*100:.2f}% (<= {val}%)"
            if hit:
                event = self.fire(a, price, detail)
                self._dispatch_webhooks(event)
                fired.append({"symbol": a["symbol"], "detail": detail, "price": price})
        return fired


class AlertChecker:
    """Daemon thread polling alerts every POLL_SECONDS."""

    def __init__(self, store: AlertStore, poll: int = POLL_SECONDS) -> None:
        self.store = store
        self.poll = poll
        self._running = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        log.info("Alert checker started")

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()  # wake a sleeping poll immediately
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                fired = self.store.check()
                for f in fired:
                    log.info("ALERT: %s", f["detail"])
            except Exception:  # noqa: BLE001
                log.exception("alert check failed")
            self._stop_event.wait(self.poll)


_alerts: AlertStore | None = None


def alert_store() -> AlertStore:
    global _alerts
    if _alerts is None:
        _alerts = AlertStore()
    return _alerts
