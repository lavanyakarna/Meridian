
"""
ACID SQLite WAL Ledger, SHA-256 Audit Hash Chain & Analytical SQL Runner.

Uses strictly raw parameterized SQL (zero ORM) loading DDL and analytical
queries directly from `sql/schema_sqlite.sql` and `sql/analytics_queries.sql`.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import math
import pathlib
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from portfolio_sim.models import (
    FEE_BPS,
    SLIPPAGE_BPS,
    Asset,
    ClientAccount,
    DailyNavSnapshot,
    DecisionStatus,
    GateDecision,
    HashChainResult,
    MarketBar,
    OrderSide,
    PortfolioState,
    RegimeSignal,
)

GENESIS_HASH = "0" * 64
RISK_FREE_ANNUAL = 0.063  # 6.3% India 91-day T-bill baseline for Sharpe ratio

# Locate `sql/` directory relative to repo root
_DEFAULT_SQL_DIR = pathlib.Path(__file__).resolve().parents[2] / "sql"


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _safe_sql_float(val: float) -> float:
    """
    SQLite binds Python NaN as NULL, breaking NOT NULL REAL columns.
    Sanitize non-finite values to 0.0 while keeping raw text in audit detail.
    """
    if not math.isfinite(val):
        return 0.0
    # Clamp astronomically large adversarial numbers for reproducible .6f hashing
    return round(max(-1e12, min(1e12, float(val))), 6)


def compute_audit_hash(
    prev_hash: str,
    day_index: int,
    trade_date: str,
    client_id: str,
    order_id: int | None,
    asset_id: str,
    side: str,
    decision: str,
    rule_codes: str,
    proposed_qty: float,
    approved_qty: float,
    detail: str,
) -> str:
    """Compute canonical SHA-256 digest linking an audit row to its predecessor."""
    payload = "|".join(
        [
            prev_hash,
            str(day_index),
            trade_date,
            client_id,
            "" if order_id is None else str(order_id),
            asset_id,
            side,
            decision,
            rule_codes,
            f"{proposed_qty:.6f}",
            f"{approved_qty:.6f}",
            detail,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SettlementOutcome:
    """Result returned after persisting a GateDecision inside the ledger."""

    executed: bool
    was_duplicate: bool
    order_id: int | None
    trade_id: int | None
    net_cash_delta_inr: float


class PortfolioLedger:
    """ACID SQLite repository with WAL mode, append-only audit chain, and SQL analytics."""

    def __init__(self, db_path: str | pathlib.Path, sql_dir: pathlib.Path | None = None) -> None:
        self.db_path = str(db_path)
        self.sql_dir = sql_dir or _DEFAULT_SQL_DIR

        if self.db_path != ":memory:":
            pathlib.Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        # isolation_level=None gives explicit control over BEGIN / COMMIT / SAVEPOINT
        self.conn = sqlite3.connect(self.db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self._apply_pragmas()
        self._savepoint_seq = 0
        self._head_hash: str = GENESIS_HASH
        self._known_assets: set[str] = set()
        self._queries: dict[str, str] = {}

    def _apply_pragmas(self) -> None:
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA synchronous = NORMAL;")
        self.conn.execute("PRAGMA temp_store = MEMORY;")
        self.conn.execute("PRAGMA cache_size = -32000;")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> PortfolioLedger:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """Atomic transaction context supporting nested calls via SQL SAVEPOINT."""
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE;")
            try:
                yield
                self.conn.execute("COMMIT;")
            except Exception:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK;")
                raise
        else:
            self._savepoint_seq += 1
            sp = f"sp_{self._savepoint_seq}"
            self.conn.execute(f"SAVEPOINT {sp};")
            try:
                yield
                self.conn.execute(f"RELEASE SAVEPOINT {sp};")
            except Exception:
                self.conn.execute(f"ROLLBACK TO SAVEPOINT {sp};")
                self.conn.execute(f"RELEASE SAVEPOINT {sp};")
                raise

    def init_schema(self) -> None:
        """Create tables, indexes, constraints, and append-only triggers from DDL."""
        schema_path = self.sql_dir / "schema_sqlite.sql"
        self.conn.executescript(schema_path.read_text(encoding="utf-8"))
        self._apply_pragmas()
        self._refresh_runtime_state()

    def _refresh_runtime_state(self) -> None:
        """Sync in-memory hash-chain head and known asset IDs from database."""
        row = self.conn.execute(
            "SELECT record_hash FROM compliance_audit ORDER BY seq_id DESC LIMIT 1"
        ).fetchone()
        self._head_hash = str(row["record_hash"]) if row else GENESIS_HASH

        asset_rows = self.conn.execute("SELECT asset_id FROM assets").fetchall()
        self._known_assets = {str(r["asset_id"]) for r in asset_rows}

    def seed_assets(self, assets: list[Asset]) -> None:
        with self.transaction():
            self.conn.executemany(
                """
                INSERT OR IGNORE INTO assets (
                    asset_id, symbol, asset_name, asset_class, issuer, sector,
                    initial_rating, initial_rating_rank, duration_years,
                    is_esg_eligible, annual_fee_bps
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        a.asset_id,
                        a.symbol,
                        a.asset_name,
                        a.asset_class.value,
                        a.issuer,
                        a.sector,
                        a.initial_rating,
                        a.initial_rating_rank,
                        a.duration_years,
                        1 if a.is_esg_eligible else 0,
                        a.annual_fee_bps,
                    )
                    for a in assets
                ],
            )
        self._known_assets.update(a.asset_id for a in assets)

    def seed_clients(self, clients: list[ClientAccount], start_date: str) -> None:
        with self.transaction():
            self.conn.executemany(
                """
                INSERT OR IGNORE INTO clients (
                    client_id, client_name, profile_type, risk_tier,
                    initial_cash_inr, horizon_years, esg_restricted
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        c.client_id,
                        c.client_name,
                        c.profile_type.value,
                        c.risk_tier,
                        c.initial_cash_inr,
                        c.horizon_years,
                        1 if c.esg_restricted else 0,
                    )
                    for c in clients
                ],
            )
            self.conn.executemany(
                """
                INSERT OR IGNORE INTO ips_constraints (
                    client_id, max_equity_pct, min_cash_pct,
                    max_single_issuer_pct, max_sector_pct,
                    min_bond_rating_rank, max_portfolio_duration,
                    drift_band_pct, min_trade_inr
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        c.client_id,
                        c.ips.max_equity_pct,
                        c.ips.min_cash_pct,
                        c.ips.max_single_issuer_pct,
                        c.ips.max_sector_pct,
                        c.ips.min_bond_rating_rank,
                        c.ips.max_portfolio_duration,
                        c.ips.drift_band_pct,
                        c.ips.min_trade_inr,
                    )
                    for c in clients
                ],
            )
            # Record opening double-entry cash deposit if client has no ledger rows yet
            for c in clients:
                exists = self.conn.execute(
                    "SELECT 1 FROM cash_ledger WHERE client_id = ? LIMIT 1",
                    (c.client_id,),
                ).fetchone()
                if not exists:
                    self.conn.execute(
                        """
                        INSERT INTO cash_ledger (
                            client_id, day_index, trade_date, entry_type,
                            delta_inr, balance_after_inr, ref_trade_id, note
                        ) VALUES (?, 0, ?, 'INITIAL_DEPOSIT', ?, ?, NULL, 'Opening mandate deposit')
                        """,
                        (c.client_id, start_date, c.initial_cash_inr, c.initial_cash_inr),
                    )

    def insert_market_bars(self, bars: list[MarketBar]) -> None:
        with self.transaction():
            self.conn.executemany(
                """
                INSERT OR IGNORE INTO market_prices (
                    day_index, trade_date, asset_id, close_price,
                    rating_rank, rating_label, yield_bps, shock_tag
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        b.day_index,
                        b.trade_date,
                        b.asset_id,
                        b.close_price,
                        b.rating_rank,
                        b.rating_label,
                        b.yield_bps,
                        b.shock_tag,
                    )
                    for b in bars
                ],
            )

    def insert_regime(self, regime: RegimeSignal) -> None:
        with self.transaction():
            self.conn.execute(
                """
                INSERT OR IGNORE INTO market_regimes (
                    day_index, trade_date, regime_label,
                    volatility_20d, momentum_20d, bond_trend_20d, confidence
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    regime.day_index,
                    regime.trade_date,
                    regime.regime_label.value,
                    regime.volatility_20d,
                    regime.momentum_20d,
                    regime.bond_trend_20d,
                    regime.confidence,
                ),
            )

    def settle_decision(
        self,
        decision: GateDecision,
        state: PortfolioState,
        exec_price: float | None = None,
        timestamp_utc: str | None = None,
    ) -> SettlementOutcome:
        """
        Atomically persist an evaluated order, append to the SHA-256 hash chain,
        and (if APPROVED/CLIPPED) settle trade, position, and double-entry cash ledger.

        Idempotent: re-submitting an existing `idempotency_key` is a safe no-op.
        """
        order = decision.order
        ts = timestamp_utc or _utc_now_iso()
        known_asset = order.asset_id in self._known_assets
        safe_prop_qty = _safe_sql_float(order.proposed_qty)
        safe_appr_qty = _safe_sql_float(decision.approved_qty)
        safe_ref_price = _safe_sql_float(order.ref_price)
        rule_codes_str = decision.rule_codes_str

        with self.transaction():
            # Idempotency check (backed by UNIQUE constraint on orders.idempotency_key)
            if known_asset:
                dup = self.conn.execute(
                    "SELECT order_id FROM orders WHERE idempotency_key = ?",
                    (order.idempotency_key,),
                ).fetchone()
                if dup is not None:
                    return SettlementOutcome(
                        executed=False,
                        was_duplicate=True,
                        order_id=int(dup["order_id"]),
                        trade_id=None,
                        net_cash_delta_inr=0.0,
                    )

                cur = self.conn.execute(
                    """
                    INSERT INTO orders (
                        idempotency_key, day_index, trade_date, client_id, asset_id,
                        side, proposed_qty, approved_qty, ref_price, reason_tag,
                        status, rule_codes, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order.idempotency_key,
                        order.day_index,
                        order.trade_date,
                        order.client_id,
                        order.asset_id,
                        order.side.value,
                        safe_prop_qty,
                        safe_appr_qty,
                        safe_ref_price,
                        order.reason_tag.value,
                        decision.status.value,
                        rule_codes_str,
                        ts,
                    ),
                )
                order_id: int | None = int(cur.lastrowid)
            else:
                # Unknown asset cannot enter `orders` due to strict FK; still log audit row!
                order_id = None

            trade_id: int | None = None
            net_delta = 0.0
            executed = False

            if decision.status in (DecisionStatus.APPROVED, DecisionStatus.CLIPPED) and safe_appr_qty > 0.0:
                price = float(exec_price if exec_price is not None else order.ref_price)
                gross = safe_appr_qty * price
                fee = gross * (FEE_BPS / 10_000.0)
                slippage = gross * (SLIPPAGE_BPS / 10_000.0)

                if order.side == OrderSide.BUY:
                    net_delta = -(gross + fee + slippage)
                    new_cash = state.cash_inr + net_delta
                    if -1e-4 <= new_cash < 0.0:
                        net_delta = -state.cash_inr
                        new_cash = 0.0
                    entry_type = "BUY_SETTLEMENT"

                    old_qty = state.positions.get(order.asset_id, 0.0)
                    old_avg = state.avg_costs.get(order.asset_id, 0.0)
                    new_qty = old_qty + safe_appr_qty
                    new_avg = ((old_qty * old_avg) + gross) / new_qty if new_qty > 0.0 else 0.0
                else:
                    net_delta = gross - fee - slippage
                    new_cash = state.cash_inr + net_delta
                    entry_type = "SELL_SETTLEMENT"

                    old_qty = state.positions.get(order.asset_id, 0.0)
                    old_avg = state.avg_costs.get(order.asset_id, 0.0)
                    new_qty = old_qty - safe_appr_qty
                    if new_qty <= 1e-7:
                        new_qty = 0.0
                        new_avg = 0.0
                    else:
                        new_avg = old_avg

                t_cur = self.conn.execute(
                    """
                    INSERT INTO trades (
                        order_id, day_index, trade_date, client_id, asset_id,
                        side, quantity, exec_price, gross_amount_inr,
                        fee_inr, slippage_inr, net_cash_delta_inr, executed_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        order.day_index,
                        order.trade_date,
                        order.client_id,
                        order.asset_id,
                        order.side.value,
                        safe_appr_qty,
                        price,
                        gross,
                        fee,
                        slippage,
                        net_delta,
                        ts,
                    ),
                )
                trade_id = int(t_cur.lastrowid)

                self.conn.execute(
                    """
                    INSERT INTO positions (client_id, asset_id, quantity, avg_cost_inr, updated_day)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(client_id, asset_id) DO UPDATE SET
                        quantity = excluded.quantity,
                        avg_cost_inr = excluded.avg_cost_inr,
                        updated_day = excluded.updated_day
                    """,
                    (order.client_id, order.asset_id, new_qty, new_avg, order.day_index),
                )

                self.conn.execute(
                    """
                    INSERT INTO cash_ledger (
                        client_id, day_index, trade_date, entry_type,
                        delta_inr, balance_after_inr, ref_trade_id, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order.client_id,
                        order.day_index,
                        order.trade_date,
                        entry_type,
                        net_delta,
                        new_cash,
                        trade_id,
                        f"{order.side.value} {safe_appr_qty:.4f} {order.asset_id} @ {price:.2f}",
                    ),
                )

                # Sync in-memory portfolio state ONLY after SQL statements succeed
                state.cash_inr = new_cash
                if new_qty > 0.0:
                    state.positions[order.asset_id] = new_qty
                    state.avg_costs[order.asset_id] = new_avg
                else:
                    state.positions.pop(order.asset_id, None)
                    state.avg_costs.pop(order.asset_id, None)
                executed = True

            # Append tamper-evident SHA-256 hash-chained audit record
            prev_hash = self._head_hash
            record_hash = compute_audit_hash(
                prev_hash=prev_hash,
                day_index=order.day_index,
                trade_date=order.trade_date,
                client_id=order.client_id,
                order_id=order_id,
                asset_id=order.asset_id,
                side=order.side.value,
                decision=decision.status.value,
                rule_codes=rule_codes_str,
                proposed_qty=safe_prop_qty,
                approved_qty=safe_appr_qty,
                detail=decision.detail,
            )
            self.conn.execute(
                """
                INSERT INTO compliance_audit (
                    day_index, trade_date, client_id, order_id, asset_id, side,
                    decision, rule_codes, proposed_qty, approved_qty, detail,
                    prev_hash, record_hash, recorded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order.day_index,
                    order.trade_date,
                    order.client_id,
                    order_id,
                    order.asset_id,
                    order.side.value,
                    decision.status.value,
                    rule_codes_str,
                    safe_prop_qty,
                    safe_appr_qty,
                    decision.detail,
                    prev_hash,
                    record_hash,
                    ts,
                ),
            )
            self._head_hash = record_hash

        return SettlementOutcome(
            executed=executed,
            was_duplicate=False,
            order_id=order_id,
            trade_id=trade_id,
            net_cash_delta_inr=net_delta,
        )

    def insert_daily_nav_batch(self, snapshots: list[DailyNavSnapshot]) -> None:
        with self.transaction():
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO daily_nav (
                    day_index, trade_date, client_id, cash_inr, holdings_value_inr,
                    nav_inr, equity_pct, cash_pct, max_issuer_pct, max_sector_pct,
                    min_held_bond_rating, bond_count_held, portfolio_duration,
                    esg_violation_count, regime_label
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        s.day_index,
                        s.trade_date,
                        s.client_id,
                        s.cash_inr,
                        s.holdings_value_inr,
                        s.nav_inr,
                        s.equity_pct,
                        s.cash_pct,
                        s.max_issuer_pct,
                        s.max_sector_pct,
                        s.min_held_bond_rating,
                        s.bond_count_held,
                        s.portfolio_duration,
                        s.esg_violation_count,
                        s.regime_label.value,
                    )
                    for s in snapshots
                ],
            )

    def verify_hash_chain(self) -> HashChainResult:
        """Walk every row of `compliance_audit` verifying cryptographic chain continuity."""
        rows = self.conn.execute(
            """
            SELECT seq_id, day_index, trade_date, client_id, order_id, asset_id,
                   side, decision, rule_codes, proposed_qty, approved_qty, detail,
                   prev_hash, record_hash
            FROM compliance_audit
            ORDER BY seq_id ASC
            """
        ).fetchall()

        total = len(rows)
        if total == 0:
            return HashChainResult(valid=True, total_rows=0, verified_rows=0, head_hash=GENESIS_HASH)

        expected_prev = GENESIS_HASH
        verified = 0
        for r in rows:
            seq_id = int(r["seq_id"])
            if r["prev_hash"] != expected_prev:
                return HashChainResult(
                    valid=False,
                    total_rows=total,
                    verified_rows=verified,
                    first_corrupted_seq_id=seq_id,
                    failure_reason=f"prev_hash mismatch at seq_id={seq_id}",
                    head_hash=expected_prev,
                )
            recomputed = compute_audit_hash(
                prev_hash=str(r["prev_hash"]),
                day_index=int(r["day_index"]),
                trade_date=str(r["trade_date"]),
                client_id=str(r["client_id"]),
                order_id=None if r["order_id"] is None else int(r["order_id"]),
                asset_id=str(r["asset_id"]),
                side=str(r["side"]),
                decision=str(r["decision"]),
                rule_codes=str(r["rule_codes"]),
                proposed_qty=float(r["proposed_qty"]),
                approved_qty=float(r["approved_qty"]),
                detail=str(r["detail"]),
            )
            if r["record_hash"] != recomputed:
                return HashChainResult(
                    valid=False,
                    total_rows=total,
                    verified_rows=verified,
                    first_corrupted_seq_id=seq_id,
                    failure_reason=f"record_hash tamper detected at seq_id={seq_id}",
                    head_hash=expected_prev,
                )
            expected_prev = str(r["record_hash"])
            verified += 1

        return HashChainResult(
            valid=True,
            total_rows=total,
            verified_rows=verified,
            head_hash=expected_prev,
        )

    def _load_queries(self) -> dict[str, str]:
        if not self._queries:
            raw = (self.sql_dir / "analytics_queries.sql").read_text(encoding="utf-8")
            parts = re.split(r"(?m)^--\s*name:\s*(\w+)\s*$", raw)
            for name, body in zip(parts[1::2], parts[2::2], strict=True):
                self._queries[name.strip()] = body.strip()
        return self._queries

    def query_names(self) -> list[str]:
        return list(self._load_queries().keys())

    def run_named_query(self, name: str) -> list[dict[str, Any]]:
        """Execute a named query directly from `sql/analytics_queries.sql`."""
        queries = self._load_queries()
        if name not in queries:
            raise KeyError(f"Unknown analytical SQL query: '{name}'")
        rows = self.conn.execute(queries[name]).fetchall()
        return [dict(r) for r in rows]

    def get_enriched_client_leaderboard(self) -> list[dict[str, Any]]:
        """Attach annualized volatility & Sharpe ratio (computed from pure-SQL variance)."""
        rows = self.run_named_query("client_performance_summary")
        for r in rows:
            mean_d = float(r.get("mean_daily_ret") or 0.0)
            var_d = max(0.0, float(r.get("var_daily_ret") or 0.0))
            ann_ret = mean_d * 252.0
            ann_vol = math.sqrt(var_d * 252.0)
            sharpe = (ann_ret - RISK_FREE_ANNUAL) / ann_vol if ann_vol > 1e-8 else 0.0
            r["ann_vol_pct"] = round(ann_vol * 100.0, 2)
            r["sharpe_ratio"] = round(sharpe, 2)
        return rows

    def get_enriched_regime_attribution(self) -> list[dict[str, Any]]:
        """Attach annualized volatility per ML-detected regime."""
        rows = self.run_named_query("regime_performance_attribution")
        for r in rows:
            var_d = max(0.0, float(r.get("var_daily_ret") or 0.0))
            r["ann_vol_pct"] = round(math.sqrt(var_d * 252.0) * 100.0, 2)
        return rows