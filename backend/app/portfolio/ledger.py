"""Position ledger: the link between an idea, an order and a fill.

Why it exists: research produced ideas, the executor placed orders, and the broker held
positions — three truths with no key between them. The portfolio review therefore could not
say why a position was opened, the journal had to be typed by hand, and outcomes were scored
on a fixed 5-day horizon rather than on the trade that was actually taken.

Every row here carries an ``idea_id``/``plan_id``/``session_id`` and the thesis, the stop and
the invalidation rule. ``tradable = 0`` marks an imported external holding (the Questrade core
sleeve): it counts toward NAV and the bucket bands, and it is never ordered.

Storage rules (AGENTS.md): STRICT tables declared in ``core/db.py`` (schema v23), named
parameters only, ``seq`` computed inside the INSERT, owner bucket in ``owner_user``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from typing import Any

log = logging.getLogger("axiom.portfolio.ledger")

_LEDGER_COLUMNS = (
    "id, seq, owner_user, broker, account_mode, tradable, symbol, bucket, status, idea_id, "
    "plan_id, session_id, setup_type, thesis, invalidation, entry_plan, stop_plan, "
    "target_plan, initial_stop, horizon_days, opened_at, closed_at, qty, avg_entry, avg_exit, realized_pl, "
    "r_multiple, exit_reason, doc"
)

_SEQ_EXPR = "(SELECT COALESCE(MAX(seq), 0) + 1 FROM positions_ledger)"


def _num_or_none(value) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _row(row: sqlite3.Row | None) -> dict | None:
    """Column row → the flat dict the API returns (doc merged underneath)."""
    if row is None:
        return None
    out = {key: row[key] for key in row.keys()}
    try:
        doc = json.loads(out.pop("doc") or "{}")
    except Exception:  # noqa: BLE001
        doc = {}
    if isinstance(doc, dict):
        for key, value in doc.items():
            out.setdefault(key, value)
    out["tradable"] = bool(out.get("tradable"))
    return out


class LedgerStore:
    """CRUD + lifecycle for ``positions_ledger`` and its two child tables."""
    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path

    # -- plumbing -----------------------------------------------------------
    def _conn(self):
        from ..core import db

        return db.connect_ready(self.db_path)

    def fingerprint(self) -> tuple:
        """Change detector for explain.py-style caches: (count, max seq, max opened/closed)."""
        try:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS n, COALESCE(MAX(seq), 0) AS seq, "
                    "COALESCE(MAX(opened_at), 0) AS opened, COALESCE(MAX(closed_at), 0) AS closed "
                    "FROM positions_ledger"
                ).fetchone()
            return (row["n"], row["seq"], row["opened"], row["closed"])
        except Exception:  # noqa: BLE001
            return (0, 0, 0.0, 0.0)

    # -- reads --------------------------------------------------------------
    def get(self, ledger_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {_LEDGER_COLUMNS} FROM positions_ledger WHERE id = :id",
                {"id": ledger_id},
            ).fetchone()
        return _row(row)

    def list(
        self,
        status: str | None = None,
        *,
        symbol: str | None = None,
        owner: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": int(limit)}
        if status and str(status).lower() != "all":
            clauses.append("status = :status")
            params["status"] = status
        if symbol:
            clauses.append("symbol = :symbol")
            params["symbol"] = str(symbol).upper()
        if owner:
            from ..core.accounts import owner_where

            where, owner_params = owner_where(owner, "owner_user")
            if where:
                clauses.append(where)
                params.update(owner_params)
        sql = f"SELECT {_LEDGER_COLUMNS} FROM positions_ledger"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY seq DESC LIMIT :limit"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row(r) for r in rows]

    def orders(self, ledger_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT client_order_id, ledger_id, broker_order_id, role, status, qty, "
                "filled_qty, price, submitted_at, filled_at, raw "
                "FROM ledger_orders WHERE ledger_id = :lid ORDER BY submitted_at",
                {"lid": ledger_id},
            ).fetchall()
        out = []
        for row in rows:
            item = {key: row[key] for key in row.keys()}
            try:
                item["raw"] = json.loads(item.get("raw") or "{}")
            except Exception:  # noqa: BLE001
                item["raw"] = {}
            out.append(item)
        return out

    def order(self, client_order_id: str) -> dict | None:
        """One order row by client id (the idempotency key the broker echoes on a fill)."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT client_order_id, ledger_id, broker_order_id, role, status, qty, "
                "filled_qty, price, submitted_at, filled_at, raw "
                "FROM ledger_orders WHERE client_order_id = :cid",
                {"cid": str(client_order_id or "")},
            ).fetchone()
        if row is None:
            return None
        item = {key: row[key] for key in row.keys()}
        try:
            item["raw"] = json.loads(item.get("raw") or "{}")
        except Exception:  # noqa: BLE001
            item["raw"] = {}
        return item

    def events(self, ledger_id: str, limit: int = 200) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, seq, ts, kind, payload FROM ledger_events "
                "WHERE ledger_id = :lid ORDER BY seq DESC LIMIT :limit",
                {"lid": ledger_id, "limit": int(limit)},
            ).fetchall()
        out = []
        for row in rows:
            item = {key: row[key] for key in row.keys()}
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except Exception:  # noqa: BLE001
                item["payload"] = {}
            out.append(item)
        return out

    def open_rows(self) -> list[dict]:
        return self.list(status="open", limit=1000)

    # -- writes -------------------------------------------------------------
    def open(
        self,
        *,
        symbol: str,
        qty: float,
        avg_entry: float | None = None,
        bucket: str = "satellite",
        broker: str = "alpaca",
        account_mode: str = "paper",
        tradable: bool = True,
        idea_id: str = "",
        plan_id: str = "",
        session_id: str = "",
        setup_type: str = "",
        thesis: str = "",
        invalidation: str = "",
        entry_plan: float | None = None,
        stop_plan: float | None = None,
        target_plan: float | None = None,
        horizon_days: int | None = None,
        owner_user: str = "",
        status: str = "open",
        extra: dict | None = None,
        reuse: bool = False,
    ) -> dict:
        """Create the ledger row for a position, or hand back the existing one.

        ``reuse=True`` (the order path) attaches to the held position instead of creating a
        second row: an *add* is an order against the position, and the quantity changes only when
        it fills (``add_fill``). ``reuse=False`` (import/sync) never silently overwrites a row:
        it inserts, so a mistaken second call cannot reset qty, bucket or status (review #2 F5).
        """
        lid = uuid.uuid4().hex[:16]
        doc = dict(extra or {})
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT id FROM positions_ledger WHERE symbol = :sym AND broker = :broker "
                "AND account_mode = :mode AND status IN ('open', 'pending') AND owner_user = :owner",
                {
                    "sym": str(symbol).upper(),
                    "broker": broker,
                    "mode": account_mode,
                    "owner": owner_user or "",
                },
            ).fetchone()
            if existing and reuse:
                # Attach: do NOT touch qty, bucket, setup or status. The fill does that.
                return self.get(existing["id"]) or {}
            if existing:
                # A second row for the same symbol is a separate lot; never mutate the first.
                log.warning(
                    "ledger already has an open %s row; inserting a second lot instead of overwriting",
                    str(symbol).upper(),
                )
            conn.execute(
                f"INSERT INTO positions_ledger ({_LEDGER_COLUMNS}) VALUES ("
                ":id, " + _SEQ_EXPR + ", :owner, :broker, :mode, :tradable, :symbol, :bucket, "
                ":status, :idea_id, :plan_id, :session_id, :setup_type, :thesis, "
                ":invalidation, :entry_plan, :stop_plan, :target_plan, :initial_stop, :horizon_days, "
                ":opened_at, NULL, :qty, :avg_entry, NULL, NULL, NULL, '', :doc)",
                {
                    "id": lid,
                    "owner": owner_user or "",
                    "broker": broker,
                    "mode": account_mode,
                    "tradable": 1 if tradable else 0,
                    "symbol": str(symbol).upper(),
                    "bucket": bucket,
                    "status": status,
                    "idea_id": idea_id or "",
                    "plan_id": plan_id or "",
                    "session_id": session_id or "",
                    "setup_type": setup_type or "",
                    "thesis": thesis or "",
                    "invalidation": invalidation or "",
                    "entry_plan": entry_plan,
                    "stop_plan": stop_plan,
                    "target_plan": target_plan,
                    "initial_stop": stop_plan,
                    "horizon_days": horizon_days,
                    "opened_at": time.time(),
                    "qty": float(qty),
                    "avg_entry": avg_entry,
                    "doc": json.dumps(doc, sort_keys=True),
                },
            )
            self._event(conn, lid, "opened", {"qty": qty, "avg_entry": avg_entry, "bucket": bucket})
        return self.get(lid) or {}

    def update(self, ledger_id: str, **fields: Any) -> dict:
        """Patch the columns that are allowed to change (never the identity columns)."""
        allowed = {
            "status",
            "qty",
            "avg_entry",
            "avg_exit",
            "stop_plan",
            "target_plan",
            "bucket",
            "tradable",
            "thesis",
            "invalidation",
            "setup_type",
            "horizon_days",
            "realized_pl",
            "r_multiple",
            "exit_reason",
            "closed_at",
            "opened_at",
        }
        patch = {k: v for k, v in fields.items() if k in allowed}
        if not patch:
            return self.get(ledger_id) or {}
        sets = ", ".join(f"{key} = :{key}" for key in patch)
        patch["id"] = ledger_id
        with self._conn() as conn:
            conn.execute(f"UPDATE positions_ledger SET {sets} WHERE id = :id", patch)
        return self.get(ledger_id) or {}

    def close(
        self,
        ledger_id: str,
        *,
        avg_exit: float | None = None,
        exit_reason: str = "",
        qty: float | None = None,
    ) -> dict:
        """Close a row, compute realised P&L and R, and journal it (guarded)."""
        row = self.get(ledger_id)
        if row is None:
            return {}
        closed_qty = float(qty if qty is not None else (row.get("qty") or 0.0))
        entry = row.get("avg_entry")
        pl = None
        r_mult = None
        lot_pl = self.realize_fifo(ledger_id, closed_qty, avg_exit) if avg_exit is not None else 0.0
        if entry and avg_exit is not None:
            side = 1.0 if float(closed_qty) >= 0 else -1.0
            pl = lot_pl if lot_pl else round((float(avg_exit) - float(entry)) * abs(closed_qty) * side, 2)
            # R uses the stop at ENTRY. Tightening a stop must not inflate the R of a later exit.
            stop = row.get("initial_stop") if row.get("initial_stop") is not None else row.get("stop_plan")
            risk_per_share = abs(float(entry) - float(stop)) if stop else None
            if risk_per_share and risk_per_share > 0:
                r_mult = round((float(avg_exit) - float(entry)) / risk_per_share, 3)
        with self._conn() as conn:
            conn.execute(
                "UPDATE positions_ledger SET status = 'closed', closed_at = :at, "
                "avg_exit = COALESCE(:exit, avg_exit), realized_pl = :pl, r_multiple = :r, "
                "exit_reason = :reason WHERE id = :id",
                {
                    "id": ledger_id,
                    "at": time.time(),
                    "exit": avg_exit,
                    "pl": pl,
                    "r": r_mult,
                    "reason": exit_reason or "",
                },
            )
            self._event(
                conn,
                ledger_id,
                "closed",
                {"avg_exit": avg_exit, "realized_pl": pl, "r_multiple": r_mult, "reason": exit_reason},
            )
        self._journal(row, avg_exit, pl, r_mult, exit_reason)
        return self.get(ledger_id) or {}

    def add_order(
        self,
        ledger_id: str,
        client_order_id: str,
        *,
        role: str = "entry",
        qty: float = 0.0,
        price: float | None = None,
        status: str = "pending",
        broker_order_id: str = "",
        raw: dict | None = None,
        plan_id: str = "",
        idea_id: str = "",
    ) -> dict:
        """Record an order *before* it is sent, so a crash cannot orphan a fill."""
        if not plan_id or not idea_id:
            plan_id = idea_id = ""
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO ledger_orders (client_order_id, ledger_id, broker_order_id, role, "
                "status, qty, filled_qty, price, submitted_at, filled_at, raw, plan_id, idea_id) VALUES "
                "(:cid, :lid, :bid, :role, :status, :qty, 0, :price, :at, NULL, :raw, :plan_id, :idea_id) "
                "ON CONFLICT(client_order_id) DO UPDATE SET "
                "ledger_id = excluded.ledger_id, "
                "broker_order_id = excluded.broker_order_id, status = excluded.status, "
                "filled_qty = excluded.filled_qty, raw = excluded.raw",
                {
                    "cid": client_order_id,
                    "lid": ledger_id,
                    "bid": broker_order_id or "",
                    "role": role,
                    "status": status,
                    "qty": float(qty),
                    "price": price,
                    "at": time.time(),
                    "raw": json.dumps(raw or {}, sort_keys=True),
                    "plan_id": plan_id,
                    "idea_id": idea_id,
                },
            )
        return {"client_order_id": client_order_id, "ledger_id": ledger_id, "role": role, "status": status}

    def plan_orders(self, plan_id: str, *, owner: str | None = None) -> list[dict]:
        """Orders explicitly attributed to an idea when the order was prepared."""
        from ..core.accounts import owner_where

        scope, params = owner_where(owner, "pl.owner_user")
        scope_clause = f" AND {scope}" if scope else ""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT lo.client_order_id, lo.broker_order_id, lo.idea_id, lo.raw, pl.account_mode FROM ledger_orders lo "
                "JOIN positions_ledger pl ON pl.id = lo.ledger_id "
                "WHERE lo.plan_id = :plan_id AND lo.idea_id <> '' AND pl.broker = 'alpaca'"
                f"{scope_clause} ORDER BY lo.submitted_at",
                {"plan_id": plan_id, **params},
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_filled(self, client_order_id: str, *, filled_qty: float, price: float | None = None) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE ledger_orders SET status = 'filled', filled_qty = :filled, "
                "filled_at = :at, price = COALESCE(:price, price) WHERE client_order_id = :cid",
                {"cid": client_order_id, "filled": float(filled_qty), "at": time.time(), "price": price},
            )

    def find_open(self, symbol: str, *, broker: str = "alpaca", account_mode: str = "paper", owner_user: str = "") -> dict | None:
        """The open/pending row for a symbol in one account, if any (one row per position)."""
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {_LEDGER_COLUMNS} FROM positions_ledger WHERE symbol = :sym "
                "AND broker = :broker AND account_mode = :mode AND status IN ('open', 'pending', 'closing') "
                "AND owner_user = :owner ORDER BY seq LIMIT 1",
                {
                    "sym": str(symbol).upper(),
                    "broker": broker,
                    "mode": account_mode,
                    "owner": owner_user or "",
                },
            ).fetchone()
        return _row(row)

    def add_fill(self, ledger_id: str, qty: float, price: float | None) -> dict:
        """Apply a fill to a position: quantity-weighted average, never on submit.

        A second entry in a held name is an **add**, not an overwrite (review #2 F5). The bucket,
        setup and thesis of the existing row are preserved.
        """
        row = self.get(ledger_id)
        if row is None:
            return {}
        held = abs(float(row.get("qty") or 0.0))
        old_avg = _num_or_none(row.get("avg_entry"))
        price = _num_or_none(price)
        fill_qty = abs(float(qty or 0.0))
        if fill_qty <= 0:
            return row
        new_qty = held + fill_qty
        if price is None:
            new_avg = old_avg
        elif old_avg is None or held <= 0:
            new_avg = price
        else:
            new_avg = (old_avg * held + price * fill_qty) / new_qty
        with self._conn() as conn:
            conn.execute(
                "UPDATE positions_ledger SET qty = :qty, avg_entry = :avg, status = 'open' "
                "WHERE id = :id",
                {"id": ledger_id, "qty": new_qty, "avg": new_avg},
            )
            self._insert_lot(conn, ledger_id, fill_qty, price)
        return self.get(ledger_id) or {}

    def _insert_lot(self, conn, ledger_id: str, qty: float, price: float | None, source_order: str = "") -> None:
        conn.execute(
            "INSERT INTO ledger_lots (id, ledger_id, opened_at, qty, price, closed_qty, realized_pl, "
            "source_order, doc) VALUES (:id, :lid, :at, :qty, :price, 0, NULL, :src, '{}')",
            {
                "id": uuid.uuid4().hex[:16],
                "lid": ledger_id,
                "at": time.time(),
                "qty": float(qty or 0.0),
                "price": price,
                "src": source_order or "",
            },
        )

    def realize_fifo(self, ledger_id: str, qty: float, price: float | None) -> float:
        """Realise P&L on ``qty`` shares FIFO. Returns the realised amount.

        FIFO on lots is what makes a trim's P&L exact: the old code closed the whole row on the
        first partial sell and lost the rest (review #2 §4.3).
        """
        price = _num_or_none(price)
        remaining = abs(float(qty or 0.0))
        if price is None or remaining <= 0:
            return 0.0
        realized = 0.0
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, qty, price, closed_qty FROM ledger_lots WHERE ledger_id = :lid "
                "ORDER BY opened_at, id",
                {"lid": ledger_id},
            ).fetchall()
            for lot in rows:
                if remaining <= 0:
                    break
                open_qty = abs(float(lot["qty"] or 0)) - abs(float(lot["closed_qty"] or 0))
                if open_qty <= 0:
                    continue
                take = min(open_qty, remaining)
                lot_price = _num_or_none(lot["price"])
                if lot_price is not None:
                    pnl = (price - lot_price) * take
                    realized += pnl
                    conn.execute(
                        "UPDATE ledger_lots SET closed_qty = closed_qty + :take, "
                        "realized_pl = COALESCE(realized_pl, 0) + :pnl WHERE id = :id",
                        {"take": take, "pnl": pnl, "id": lot["id"]},
                    )
                remaining -= take
        return round(realized, 2)

    def lots(self, ledger_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, opened_at, qty, price, closed_qty, realized_pl, source_order "
                "FROM ledger_lots WHERE ledger_id = :lid ORDER BY opened_at, id",
                {"lid": ledger_id},
            ).fetchall()
        return [{k: r[k] for k in r.keys()} for r in rows]

    def ledger_id_for_order(self, client_order_id: str) -> str:
        """Which ledger row an order belongs to (empty when unknown).

        Resolved through this store's own connection, not a fresh default one: a redirected
        store (tests, an alternate database) would otherwise look in the wrong database and
        report every fill as unattributable.
        """
        if not client_order_id:
            return ""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT ledger_id FROM ledger_orders WHERE client_order_id = :cid",
                {"cid": client_order_id},
            ).fetchone()
        return row["ledger_id"] if row else ""

    def record_issues(self, issues: list[dict]) -> None:
        """Replace the open reconciliation issues with this sync's findings (Q1-3).

        A sync is a snapshot: issues it did not find are resolved, and the ones it did find are
        inserted. That makes "0 open issues for 10 sessions" checkable instead of a log line.
        """
        now = time.time()
        with self._conn() as conn:
            conn.execute("UPDATE reconcile_issues SET resolved_at = :at WHERE resolved_at IS NULL", {"at": now})
            for issue in issues or []:
                conn.execute(
                    "INSERT INTO reconcile_issues (id, ts, kind, symbol, ledger_id, detail) "
                    "VALUES (:id, :ts, :kind, :symbol, :lid, :detail)",
                    {
                        "id": uuid.uuid4().hex[:16],
                        "ts": now,
                        "kind": str(issue.get("kind") or ""),
                        "symbol": str(issue.get("symbol") or ""),
                        "lid": str(issue.get("ledger_id") or ""),
                        "detail": str(issue.get("detail") or "")[:500],
                    },
                )

    def open_issues(self) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, ts, kind, symbol, ledger_id, detail FROM reconcile_issues "
                "WHERE resolved_at IS NULL ORDER BY ts DESC"
            ).fetchall()
        return [{k: r[k] for k in r.keys()} for r in rows]

    def ledger_id_for_broker_order(self, broker_order_id: str) -> str:
        """Which position a broker order (parent OR leg) belongs to.

        Bracket child legs get broker-generated ids, not our ``axm-`` ids, so attribution has to
        fall back to the id Alpaca printed at placement (review #2 F6).
        """
        if not broker_order_id:
            return ""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT ledger_id FROM ledger_orders WHERE broker_order_id = :bid LIMIT 1",
                {"bid": str(broker_order_id)},
            ).fetchone()
        return row["ledger_id"] if row else ""

    def orders_since(self, since: float, *, owner: str = "") -> list[dict]:
        """Order rows submitted or filled after ``since`` (joined with their ledger row)."""
        clause = "COALESCE(lo.filled_at, lo.submitted_at) >= :since"
        params: dict[str, Any] = {"since": float(since)}
        if owner:
            from ..core.accounts import owner_where

            where, owner_params = owner_where(owner, "pl.owner_user")
            if where:
                clause += " AND " + where
                params.update(owner_params)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT lo.client_order_id, lo.ledger_id, lo.broker_order_id, lo.role, lo.status, "
                "lo.qty, lo.filled_qty, lo.price, lo.submitted_at, lo.filled_at, pl.symbol, "
                "pl.bucket, pl.owner_user FROM ledger_orders lo "
                "JOIN positions_ledger pl ON pl.id = lo.ledger_id "
                f"WHERE {clause} ORDER BY lo.submitted_at DESC",
                params,
            ).fetchall()
        return [{key: row[key] for key in row.keys()} for row in rows]

    def entry_orders_today(self, owner: str = "") -> int:
        """Entry orders submitted today that were not rejected/cancelled (the cash-session cap)."""
        start = time.localtime()
        midnight = time.mktime(
            (start.tm_year, start.tm_mon, start.tm_mday, 0, 0, 0, 0, 0, -1)
        )
        return sum(
            1
            for o in self.orders_since(midnight, owner=owner)
            if str(o.get("role")) == "entry"
            and str(o.get("status")) not in ("cancelled", "canceled", "rejected", "expired")
        )

    def record_event(self, ledger_id: str, kind: str, payload: dict | None = None) -> None:
        with self._conn() as conn:
            self._event(conn, ledger_id, kind, payload or {})

    def apply_split(
        self,
        symbol: str,
        ratio: float,
        *,
        ex_date: str = "",
        owner_user: str | None = None,
    ) -> list[str]:
        """Atomically scale open/pending ledger positions, plans, and lots for a stock split."""
        factor = float(ratio)
        if factor <= 0 or factor == 1.0:
            raise ValueError(f"split ratio must be positive and != 1.0, got {ratio!r}")
        sym = str(symbol or "").upper().strip()
        if not sym:
            raise ValueError("symbol is required")
        clauses = ["symbol = :sym", "status IN ('open', 'pending')"]
        params: dict[str, Any] = {"sym": sym}
        if owner_user is not None:
            clauses.append("owner_user = :owner")
            params["owner"] = owner_user
        where = " AND ".join(clauses)
        adjusted: list[str] = []
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT id, qty, avg_entry, entry_plan, stop_plan, initial_stop, target_plan "
                f"FROM positions_ledger WHERE {where}",
                params,
            ).fetchall()
            for r in rows:
                lid = r["id"]
                conn.execute(
                    "UPDATE positions_ledger SET "
                    "qty = qty * :r, "
                    "avg_entry = CASE WHEN avg_entry IS NOT NULL THEN avg_entry / :r ELSE NULL END, "
                    "entry_plan = CASE WHEN entry_plan IS NOT NULL THEN entry_plan / :r ELSE NULL END, "
                    "stop_plan = CASE WHEN stop_plan IS NOT NULL THEN stop_plan / :r ELSE NULL END, "
                    "initial_stop = CASE WHEN initial_stop IS NOT NULL THEN initial_stop / :r ELSE NULL END, "
                    "target_plan = CASE WHEN target_plan IS NOT NULL THEN target_plan / :r ELSE NULL END "
                    "WHERE id = :id",
                    {"r": factor, "id": lid},
                )
                conn.execute(
                    "UPDATE ledger_lots SET "
                    "qty = qty * :r, "
                    "closed_qty = closed_qty * :r, "
                    "price = CASE WHEN price IS NOT NULL THEN price / :r ELSE NULL END "
                    "WHERE ledger_id = :lid",
                    {"r": factor, "lid": lid},
                )
                self._event(conn, lid, "split", {"ratio": factor, "ex_date": ex_date})
                adjusted.append(lid)
        return adjusted

    def _event(self, conn, ledger_id: str, kind: str, payload: dict) -> None:
        conn.execute(
            "INSERT INTO ledger_events (id, seq, ledger_id, ts, kind, payload) VALUES ("
            ":id, (SELECT COALESCE(MAX(seq), 0) + 1 FROM ledger_events WHERE ledger_id = :lid), "
            ":lid, :ts, :kind, :payload)",
            {
                "id": uuid.uuid4().hex[:16],
                "lid": ledger_id,
                "ts": time.time(),
                "kind": kind,
                "payload": json.dumps(payload, sort_keys=True, default=str),
            },
        )

    def _journal(self, row: dict, avg_exit, pl, r_mult, exit_reason: str) -> None:
        """Write the closed trade to the journal so per-setup stats use real fills."""
        try:
            from ..agent.journal import trade_journal

            entry = row.get("avg_entry")
            # The journal's risk must match R's denominator in `close()`: the stop at entry.
            stop = row.get("initial_stop") if row.get("initial_stop") is not None else row.get("stop_plan")
            qty = abs(float(row.get("qty") or 0))
            risk_total = None
            if entry is not None and stop is not None and qty:
                risk_total = round(abs(float(entry) - float(stop)) * qty, 2)
            trade_journal().add(
                {
                    "symbol": row.get("symbol"),
                    "side": "long",
                    "entry": entry,
                    "exit": avg_exit,
                    "qty": qty,
                    # Journal R is computed from entry/exit/qty and this total risk.
                    "risk": risk_total,
                    "setup": row.get("setup_type") or "unclassified",
                    "notes": "auto-recorded from the position ledger ({})".format(exit_reason or "closed"),
                }
            )
        except Exception as exc:  # noqa: BLE001 — the journal is a convenience, not the truth
            log.debug("journal auto-entry skipped: %s", exc)

    # -- external holdings (Questrade core, read-only) ----------------------
    def import_holdings(
        self,
        rows: list[dict],
        *,
        broker: str = "questrade",
        owner_user: str = "",
        account_mode: str = "live",
    ) -> dict:
        """Upsert an external broker's positions as ``tradable = 0`` ledger rows.

        ``rows`` items: ``{symbol, qty, avg_cost?, bucket?, currency?, market_value?}``.
        A row that is already in the ledger is updated in place (same broker+symbol), never
        duplicated, and its tradable flag is forced to 0 — an imported holding is a fact
        about the portfolio, not a permission to trade.
        """
        from .policy import bucket_of, load as load_policy

        policy = load_policy(owner_user)
        imported = 0
        updated = 0
        skipped: list[dict] = []
        # One read, not one per imported row. The old `self.list(...)` inside the loop made a
        # 30-position Questrade import issue 30 full scans and could miss a duplicate past the
        # 1000-row limit.
        existing_by_key: dict[tuple[str, str, str], dict] = {}
        for seen in self.list(status=None, limit=5000):
            key = (str(seen.get("symbol")), str(seen.get("broker")), str(seen.get("account_mode")))
            if str(seen.get("status")) in ("open", "pending"):
                existing_by_key.setdefault(key, seen)
        for raw in rows or []:
            symbol = str(raw.get("symbol") or "").upper().strip()
            try:
                qty = float(raw.get("qty") or raw.get("quantity") or 0)
            except (TypeError, ValueError):
                qty = 0.0
            if not symbol or qty == 0:
                skipped.append({"symbol": symbol, "reason": "missing symbol or quantity"})
                continue
            avg = raw.get("avg_cost", raw.get("average_cost", raw.get("avg_price")))
            try:
                avg = float(avg) if avg not in (None, "") else None
            except (TypeError, ValueError):
                avg = None
            bucket = str(raw.get("bucket") or "").strip().lower() or bucket_of(symbol, policy)
            if bucket not in ("core", "satellite", "speculative"):
                bucket = bucket_of(symbol, policy)
            key = (symbol, broker, account_mode)
            existing = existing_by_key.get(key)
            if existing:
                self.update(
                    existing["id"],
                    qty=qty,
                    avg_entry=avg,
                    bucket=bucket,
                    tradable=False,
                    status="open",
                )
                updated += 1
            else:
                created = self.open(
                    symbol=symbol,
                    qty=qty,
                    avg_entry=avg,
                    bucket=bucket,
                    broker=broker,
                    account_mode=account_mode,
                    tradable=False,
                    status="open",
                    owner_user=owner_user,
                    extra={
                        "currency": raw.get("currency") or "CAD",
                        "market_value": raw.get("market_value"),
                        "imported_from": broker,
                    },
                )
                existing_by_key[key] = created
                imported += 1
        return {"imported": imported, "updated": updated, "skipped": skipped}


#: Process-wide default store. Tests redirect it via conftest (like every other store).
_LEDGER: LedgerStore | None = None


def ledger_store() -> LedgerStore:
    """The application's ledger store (created once, redirected in tests)."""
    global _LEDGER
    if _LEDGER is None:
        _LEDGER = LedgerStore()
    return _LEDGER


#: Header aliases for `parse_holdings_csv` (case/space/punctuation-insensitive).
_CSV_ALIASES: dict[str, tuple[str, ...]] = {
    "symbol": ("symbol", "ticker", "security", "code", "instrument"),
    "qty": ("qty", "quantity", "units", "shares", "position", "openqty"),
    # Per-share price columns only. "Book Cost" is a TOTAL in a Questrade export; mapping it to a
    # per-share average multiplied the NAV by qty (review #2 F8).
    "avg_cost": ("avgcost", "averagecost", "avgprice", "averageprice"),
    "book_cost_total": ("bookcost", "totalcost", "costbase", "cost", "totbookcost"),
    "currency": ("currency", "ccy"),
    "market_value": ("marketvalue", "currentvalue", "value", "positionvalue"),
    "bucket": ("bucket", "sleeve"),
}


def _norm_header(text: str) -> str:
    return "".join(ch for ch in str(text or "").lower() if ch.isalnum())


def parse_holdings_csv(text: str) -> list[dict]:
    """Parse a broker positions export into import rows, tolerating its headers.

    Questrade's export carries `Symbol`, `Quantity`, `Book Cost`, `Currency`, `Market Value`
    among others; the alias map covers those and the obvious English variants. A row without
    a symbol or a numeric quantity is skipped (the caller reports it), never guessed at.
    """
    import csv as _csv
    import io

    text = (text or "").strip()
    if not text:
        return []
    # Some exports start with a title line before the header row; pick the first line that
    # contains a symbol-ish and a quantity-ish header.
    lines = text.splitlines()
    header_idx = 0
    for idx, line in enumerate(lines[:10]):
        normed = {_norm_header(cell) for cell in next(_csv.reader([line]))}
        if any(alias in normed for alias in _CSV_ALIASES["symbol"]) and any(
            alias in normed for alias in _CSV_ALIASES["qty"]
        ):
            header_idx = idx
            break
    reader = _csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))
    index = {_norm_header(name): name for name in (reader.fieldnames or [])}

    def pick(row: dict, key: str) -> str:
        for alias in _CSV_ALIASES[key]:
            source = index.get(alias)
            if source and row.get(source) not in (None, ""):
                return str(row[source])
        return ""

    out: list[dict] = []
    for row in reader:
        symbol = pick(row, "symbol").upper().strip()
        qty_text = pick(row, "qty").replace(",", "").replace("$", "").strip()
        if not symbol or not qty_text:
            continue
        try:
            qty = float(qty_text)
        except ValueError:
            continue
        if qty == 0:
            continue
        cost_text = pick(row, "avg_cost").replace(",", "").replace("$", "").strip()
        total_text = pick(row, "book_cost_total").replace(",", "").replace("$", "").strip()
        avg_cost = cost_text or None
        if not avg_cost and total_text:
            # A "Book Cost" column is the position's total: divide by qty for a per-share cost.
            try:
                avg_cost = str(round(float(total_text) / qty, 6))
            except (TypeError, ValueError, ZeroDivisionError):
                avg_cost = None
        mv_text = pick(row, "market_value").replace(",", "").replace("$", "").strip()
        out.append(
            {
                "symbol": symbol,
                "qty": qty,
                "avg_cost": avg_cost,
                "book_cost_total": total_text or None,
                "currency": (pick(row, "currency") or "CAD").upper(),
                "market_value": mv_text or None,
                "bucket": pick(row, "bucket").lower() or None,
            }
        )
    return out
