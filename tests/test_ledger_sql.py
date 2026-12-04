"""Database-level invariants: ACID, CHECK constraints, triggers, idempotency, hash chain, determinism."""

from __future__ import annotations

import pathlib
import sqlite3

import pytest

from portfolio_sim.compliance_gate import ComplianceGate
from portfolio_sim.engine import run_simulation
from portfolio_sim.ledger import PortfolioLedger
from portfolio_sim.models import (
    DecisionStatus,
    OrderReason,
    OrderSide,
    PortfolioState,
    ProposedOrder,
)
from portfolio_sim.simulator import simulate_universe


def _build_small_db(tmp_path: pathlib.Path, name: str = "small.db") -> pathlib.Path:
    db = tmp_path / name
    run_simulation(db_path=db, seed=42, n_days=40, num_clients=10)
    return db


def test_append_only_triggers_block_update_and_delete(tmp_path: pathlib.Path) -> None:
    """SQL triggers MUST forbid UPDATE and DELETE on trades, cash_ledger, compliance_audit."""
    db = _build_small_db(tmp_path)
    with PortfolioLedger(db) as ledger:
        for table, id_col, set_expr in [
            ("trades", "trade_id", "fee_inr = 0.0"),
            ("cash_ledger", "entry_id", "delta_inr = 0.0"),
            ("compliance_audit", "seq_id", "decision = 'APPROVED'"),
        ]:
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                ledger.conn.execute(f"UPDATE {table} SET {set_expr} WHERE {id_col} = 1")
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                ledger.conn.execute(f"DELETE FROM {table} WHERE {id_col} = 1")


def test_check_constraints_reject_negative_cash_and_positions(tmp_path: pathlib.Path) -> None:
    """Even raw SQL writes bypassing Python cannot store negative cash or short quantities."""
    db = _build_small_db(tmp_path)
    with PortfolioLedger(db) as ledger:
        with pytest.raises(sqlite3.IntegrityError):
            ledger.conn.execute(
                """
                INSERT INTO cash_ledger (
                    client_id, day_index, trade_date, entry_type,
                    delta_inr, balance_after_inr, ref_trade_id, note
                ) VALUES ('CLT-001', 99, '2026-01-01', 'BUY_SETTLEMENT', -100.0, -1.0, NULL, 'bad')
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            ledger.conn.execute(
                """
                INSERT INTO positions (client_id, asset_id, quantity, avg_cost_inr, updated_day)
                VALUES ('CLT-001', 'LIQ-TBILL', -5.0, 1000.0, 99)
                ON CONFLICT(client_id, asset_id) DO UPDATE SET quantity = -5.0
                """
            )


def test_idempotent_order_replay_prevents_double_trades(tmp_path: pathlib.Path) -> None:
    """Re-submitting an identical idempotency_key must be a safe no-op with zero double fills."""
    u = simulate_universe(seed=42, n_days=5, num_clients=2)
    gate = ComplianceGate(u.asset_map)
    client = u.clients[0]
    prices = {a.asset_id: float(u.prices_matrix[0, i]) for i, a in enumerate(u.assets)}
    ratings = u.ratings_by_day[0]
    state = PortfolioState(client_id=client.client_id, cash_inr=client.initial_cash_inr)

    db = tmp_path / "idem.db"
    with PortfolioLedger(db) as ledger:
        ledger.init_schema()
        ledger.seed_assets(u.assets)
        ledger.seed_clients([client], start_date=u.trade_dates[0])

        order = ProposedOrder(
            idempotency_key="d0000:CLT-001:INITIAL_DEPLOY:BUY:LIQ-TBILL",
            day_index=0,
            trade_date=u.trade_dates[0],
            client_id=client.client_id,
            asset_id="LIQ-TBILL",
            side=OrderSide.BUY,
            proposed_qty=100.0,
            ref_price=prices["LIQ-TBILL"],
            reason_tag=OrderReason.INITIAL_DEPLOY,
        )
        dec = gate.evaluate_order(order, client, state, prices, ratings)
        assert dec.status == DecisionStatus.APPROVED

        out1 = ledger.settle_decision(dec, state, exec_price=prices["LIQ-TBILL"])
        cash_after_first = state.cash_inr
        out2 = ledger.settle_decision(dec, state, exec_price=prices["LIQ-TBILL"])

        assert out1.executed is True and out1.was_duplicate is False
        assert out2.executed is False and out2.was_duplicate is True
        assert state.cash_inr == cash_after_first

        trade_count = ledger.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        assert trade_count == 1
        assert ledger.verify_hash_chain().valid is True


def test_hash_chain_detects_exact_tampered_row(tmp_path: pathlib.Path) -> None:
    """Simulates a rogue DBA dropping the trigger and altering 1 character in row `target_seq`."""
    db = _build_small_db(tmp_path)
    with PortfolioLedger(db) as ledger:
        before = ledger.verify_hash_chain()
        assert before.valid is True
        assert before.total_rows >= 5

        target_seq = before.total_rows // 2
        # Bypass append-only trigger deliberately to simulate offline file tampering
        ledger.conn.execute("DROP TRIGGER trg_compliance_audit_no_update;")
        ledger.conn.execute(
            "UPDATE compliance_audit SET detail = detail || ' [TAMPERED]' WHERE seq_id = ?",
            (target_seq,),
        )

        after = ledger.verify_hash_chain()
        assert after.valid is False
        assert after.first_corrupted_seq_id == target_seq


def test_unknown_asset_rejection_audited_without_fk_failure(tmp_path: pathlib.Path) -> None:
    """Orders referencing unknown assets bypass `orders` FK yet still append to hash chain."""
    u = simulate_universe(seed=42, n_days=2, num_clients=1)
    gate = ComplianceGate(u.asset_map)
    client = u.clients[0]
    prices = {a.asset_id: float(u.prices_matrix[0, i]) for i, a in enumerate(u.assets)}
    state = PortfolioState(client_id=client.client_id, cash_inr=client.initial_cash_inr)

    db = tmp_path / "unknown.db"
    with PortfolioLedger(db) as ledger:
        ledger.init_schema()
        ledger.seed_assets(u.assets)
        ledger.seed_clients([client], start_date=u.trade_dates[0])

        bad = ProposedOrder(
            idempotency_key="bad-asset-1",
            day_index=0,
            trade_date=u.trade_dates[0],
            client_id=client.client_id,
            asset_id="FAKE-CRYPTO",
            side=OrderSide.BUY,
            proposed_qty=50.0,
            ref_price=100.0,
            reason_tag=OrderReason.ADVERSARIAL_TEST,
        )
        dec = gate.evaluate_order(bad, client, state, prices, u.ratings_by_day[0])
        assert dec.status == DecisionStatus.REJECTED
        assert "UNKNOWN_ASSET" in dec.rule_codes

        out = ledger.settle_decision(dec, state)
        assert out.executed is False
        assert out.order_id is None
        chain = ledger.verify_hash_chain()
        assert chain.valid is True and chain.total_rows == 1


def test_exact_determinism_including_hash_chain_head(tmp_path: pathlib.Path) -> None:
    """Two runs with the same seed produce identical trades, NAVs, and SHA-256 chain head."""
    db1 = tmp_path / "det1.db"
    db2 = tmp_path / "det2.db"
    s1 = run_simulation(db_path=db1, seed=77, n_days=80, num_clients=15)
    s2 = run_simulation(db_path=db2, seed=77, n_days=80, num_clients=15)

    assert s1.orders_total == s2.orders_total
    assert s1.trades_executed == s2.trades_executed
    assert s1.avg_return_pct == s2.avg_return_pct
    assert s1.worst_drawdown_pct == s2.worst_drawdown_pct

    with PortfolioLedger(db1) as l1, PortfolioLedger(db2) as l2:
        assert l1.verify_hash_chain().head_hash == l2.verify_hash_chain().head_hash
        nav1 = l1.conn.execute("SELECT client_id, nav_inr FROM daily_nav WHERE day_index = 79 ORDER BY client_id").fetchall()
        nav2 = l2.conn.execute("SELECT client_id, nav_inr FROM daily_nav WHERE day_index = 79 ORDER BY client_id").fetchall()
        assert [(r[0], round(r[1], 6)) for r in nav1] == [(r[0], round(r[1], 6)) for r in nav2]


def test_all_named_sql_analytics_queries_execute(tmp_path: pathlib.Path) -> None:
    """Verify every query in sql/analytics_queries.sql runs and respects invariants."""
    db = _build_small_db(tmp_path)
    with PortfolioLedger(db) as ledger:
        names = ledger.query_names()
        assert len(names) == 8
        for name in names:
            res = ledger.run_named_query(name)
            assert isinstance(res, list)
        assert ledger.run_named_query("zero_breach_proof") == []
        assert ledger.run_named_query("cash_ledger_reconciliation") == []
        assert ledger.run_named_query("accounting_reconciliation")[0]["mismatched_rows"] == 0
        assert len(ledger.get_enriched_client_leaderboard()) == 10