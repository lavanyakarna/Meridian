"""Core compliance, fee-adjusted clipping, multi-seed, and fuzz invariant tests."""

from __future__ import annotations

import pathlib

import numpy as np
import pytest

from portfolio_sim.compliance_gate import (
    ComplianceGate,
    compute_portfolio_metrics,
    find_ips_breaches,
)
from portfolio_sim.engine import run_simulation
from portfolio_sim.ledger import PortfolioLedger
from portfolio_sim.models import (
    TOTAL_COST_RATE,
    DecisionStatus,
    OrderReason,
    OrderSide,
    PortfolioState,
    ProfileType,
    ProposedOrder,
)
from portfolio_sim.simulator import simulate_universe


def test_full_two_year_50_clients_zero_breaches(tmp_path: pathlib.Path) -> None:
    """Primary rubric invariant: 50 clients x 504 days = 25,200 account-days, 0 breaches."""
    db = tmp_path / "full_run.db"
    summary = run_simulation(db_path=db, seed=42, n_days=504, num_clients=50)

    assert summary.account_days == 25_200
    assert summary.sql_breach_rows == 0
    assert summary.max_recon_error_inr <= 0.01
    assert summary.cash_ledger_mismatch_rows == 0
    assert summary.hash_chain_valid is True
    assert summary.trades_executed > 0
    assert summary.hash_chain_rows == summary.orders_total

    # Confirm zero non-ESG holdings ever appeared in ESG-restricted accounts
    with PortfolioLedger(db) as ledger:
        esg_rows = ledger.conn.execute(
            """
            SELECT COUNT(*) FROM daily_nav dn
            JOIN clients c ON c.client_id = dn.client_id
            WHERE c.esg_restricted = 1 AND dn.esg_violation_count > 0
            """
        ).fetchone()[0]
        assert esg_rows == 0

        # Confirm zero equity ever held by Corporate Treasury accounts
        treasury_eq = ledger.conn.execute(
            """
            SELECT COUNT(*) FROM daily_nav dn
            JOIN clients c ON c.client_id = dn.client_id
            WHERE c.profile_type = 'TREASURY' AND dn.equity_pct > 1e-9
            """
        ).fetchone()[0]
        assert treasury_eq == 0


@pytest.mark.parametrize("seed", [101, 202])
def test_out_of_sample_unseen_seeds_zero_breaches(tmp_path: pathlib.Path, seed: int) -> None:
    """Verify generalization across unseen random market paths and client IPS configs."""
    db = tmp_path / f"oos_{seed}.db"
    summary = run_simulation(db_path=db, seed=seed, n_days=320, num_clients=25)

    assert summary.account_days == 8_000
    assert summary.sql_breach_rows == 0
    assert summary.max_recon_error_inr <= 0.01
    assert summary.cash_ledger_mismatch_rows == 0
    assert summary.hash_chain_valid is True


def test_shared_issuer_and_sector_aggregation_clipping() -> None:
    """GSEC-5Y & GSEC-10Y share issuer GOVT_OF_INDIA; gate must cap combined weight."""
    u = simulate_universe(seed=42, n_days=5, num_clients=10)
    gate = ComplianceGate(u.asset_map)
    client = next(c for c in u.clients if c.profile_type == ProfileType.BALANCED)
    prices = {a.asset_id: float(u.prices_matrix[0, i]) for i, a in enumerate(u.assets)}
    ratings = u.ratings_by_day[0]

    # Pre-load GSEC-5Y at 10% of initial cash (same issuer as GSEC-10Y)
    g5_qty = (client.initial_cash_inr * 0.10) / prices["GSEC-5Y"]
    state = PortfolioState(
        client_id=client.client_id,
        cash_inr=client.initial_cash_inr * 0.90,
        positions={"GSEC-5Y": g5_qty},
    )

    # Attempt to buy 15% more of GSEC-10Y (combined 25% > max_single_issuer_pct)
    g10_qty = (client.initial_cash_inr * 0.15) / prices["GSEC-10Y"]
    order = ProposedOrder(
        idempotency_key="issuer-agg-1",
        day_index=0,
        trade_date=u.trade_dates[0],
        client_id=client.client_id,
        asset_id="GSEC-10Y",
        side=OrderSide.BUY,
        proposed_qty=g10_qty,
        ref_price=prices["GSEC-10Y"],
        reason_tag=OrderReason.REBALANCE,
    )
    dec = gate.evaluate_order(order, client, state, prices, ratings)
    assert dec.status == DecisionStatus.CLIPPED
    assert "MAX_SINGLE_ISSUER" in dec.rule_codes

    # Apply trade with exact fees & verify post-trade combined issuer weight <= cap
    gross = dec.approved_qty * prices["GSEC-10Y"]
    state.cash_inr -= gross * (1.0 + TOTAL_COST_RATE)
    state.positions["GSEC-10Y"] = dec.approved_qty
    m = compute_portfolio_metrics(client, state, u.asset_map, prices, ratings)
    assert m.max_issuer_pct <= client.ips.max_single_issuer_pct + 1e-6
    assert find_ips_breaches(client, m) == []


def test_randomized_order_fuzz_1000_cases() -> None:
    """Property/fuzz test: 1,000 random BUY & SELL proposals never cause an IPS breach."""
    rng = np.random.default_rng(999)
    u = simulate_universe(seed=42, n_days=5, num_clients=20)
    gate = ComplianceGate(u.asset_map)
    asset_ids = [a.asset_id for a in u.assets] + ["NON_EXISTENT_COIN"]
    prices = {a.asset_id: float(u.prices_matrix[0, i]) for i, a in enumerate(u.assets)}
    ratings = u.ratings_by_day[0]

    for k in range(1_000):
        client = u.clients[int(rng.integers(0, len(u.clients)))]
        state = PortfolioState(client_id=client.client_id, cash_inr=client.initial_cash_inr)
        aid = asset_ids[int(rng.integers(0, len(asset_ids)))]
        side = OrderSide.BUY if rng.random() < 0.75 else OrderSide.SELL

        # Mix normal, huge, negative, zero, NaN, and inf quantities
        mode = int(rng.integers(0, 6))
        if mode == 0:
            qty = float(rng.uniform(1.0, 50_000.0))
        elif mode == 1:
            qty = float(rng.uniform(1e6, 1e9))
        elif mode == 2:
            qty = -float(rng.uniform(1.0, 500.0))
        elif mode == 3:
            qty = 0.0
        elif mode == 4:
            qty = float("nan")
        else:
            qty = float("inf") if rng.random() < 0.5 else float("-inf")

        ref_p = prices.get(aid, 100.0)
        order = ProposedOrder(
            idempotency_key=f"fuzz:{k}",
            day_index=0,
            trade_date=u.trade_dates[0],
            client_id=client.client_id,
            asset_id=aid,
            side=side,
            proposed_qty=qty,
            ref_price=ref_p,
            reason_tag=OrderReason.ADVERSARIAL_TEST,
        )
        dec = gate.evaluate_order(order, client, state, prices, ratings)
        assert dec.approved_qty >= 0.0

        if dec.status in (DecisionStatus.APPROVED, DecisionStatus.CLIPPED):
            assert aid in u.asset_map
            gross = dec.approved_qty * prices[aid]
            if side == OrderSide.BUY:
                state.cash_inr -= gross * (1.0 + TOTAL_COST_RATE)
                state.positions[aid] = state.positions.get(aid, 0.0) + dec.approved_qty
            else:
                state.cash_inr += gross * (1.0 - TOTAL_COST_RATE)
                state.positions[aid] = state.positions.get(aid, 0.0) - dec.approved_qty

            assert state.cash_inr >= -1e-6
            assert all(q >= -1e-6 for q in state.positions.values())
            m = compute_portfolio_metrics(client, state, u.asset_map, prices, ratings)
            assert find_ips_breaches(client, m) == [], f"Fuzz case {k} breached: {dec}"